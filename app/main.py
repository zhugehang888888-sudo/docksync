"""飞牛 fnOS 镜像更新管家 —— 后端服务。"""
from __future__ import annotations

import asyncio
import base64
import fnmatch
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import hmac
import json
import os
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import docker_client, state
from .registry import load_docker_auths, parse_image, get_remote_digest
from .version import APP_VERSION

STATIC_DIR = Path(__file__).parent / "static"
APP_PORT = int(os.environ.get("APP_PORT", os.environ.get("PORT", "9999")))
ADMIN_USER = os.environ.get("ADMIN_USER", "admin").strip() or "admin"
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "admin123")
SELF_CONTAINER = os.environ.get("SELF_CONTAINER", "docksync").strip()
_SELF_BASE = "docksync"


def _current_password() -> str:
    """当前生效的管理员密码：面板内修改过的优先，否则用环境变量默认值。"""
    return state.get_admin_password() or ADMIN_PASSWORD


def _secret() -> str:
    # 令牌密钥与当前密码绑定：修改密码后所有旧登录态立即失效
    return hashlib.sha256(f"{_SELF_BASE}|{ADMIN_USER}|{_current_password()}".encode("utf-8")).hexdigest()


def make_token() -> str:
    exp = int(time.time()) + 30 * 86400
    payload = f"{ADMIN_USER}|{exp}"
    sig = hmac.new(_secret().encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(f"{payload}|{sig}".encode("utf-8")).decode("ascii").rstrip("=")


def verify_token(token: str) -> bool:
    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode("utf-8")
        user, exp, sig = raw.rsplit("|", 2)
        if user != ADMIN_USER or int(exp) < int(time.time()):
            return False
        expect = hmac.new(_secret().encode("utf-8"), f"{user}|{exp}".encode("utf-8"), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, expect)
    except Exception:
        return False

_SUBSCRIBERS: set[asyncio.Queue] = set()
_LOOP: asyncio.AbstractEventLoop | None = None
_BUSY = False
_BUSY_LOCK = threading.Lock()
_STOP_EVENT = threading.Event()


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def broadcast(payload: dict[str, Any]) -> None:
    if _LOOP is None:
        return

    def _enqueue() -> None:
        for queue in list(_SUBSCRIBERS):
            try:
                queue.put_nowait(payload)
            except asyncio.QueueFull:
                pass

    try:
        _LOOP.call_soon_threadsafe(_enqueue)
    except RuntimeError:
        pass


def log(level: str, text: str) -> None:
    line = f"[{now_iso()}] {text}"
    print(f"[{level.upper()}] {line}", flush=True)
    broadcast({"type": "log", "level": level, "time": now_iso(), "text": text})


def set_busy(value: bool) -> None:
    global _BUSY
    with _BUSY_LOCK:
        _BUSY = value
    broadcast({"type": "busy", "busy": value})


def is_busy() -> bool:
    with _BUSY_LOCK:
        return _BUSY


def check_one(container: dict[str, Any], settings: dict[str, Any], daemon: dict[str, Any], auths: dict) -> dict[str, Any]:
    name = container["name"]
    ref = parse_image(container.get("origin_image") or container["image"])
    local = container.get("local_digest") or ""
    item: dict[str, Any] = {
        "name": name,
        "id": container["id"],
        "image": container["image"],
        "origin_image": container.get("origin_image") or "",
        "canonical": container["canonical"],
        "registry": container["registry"],
        "repository": container["repository"],
        "tag": container["tag"],
        "state": container["state"],
        "status_text": container["status"],
        "compose_project": container["compose_project"],
        "compose_service": container["compose_service"],
        "local_digest": local,
        "remote_digest": "",
        "checked_via": "",
        "image_created": container["image_created"],
        "checked_at": now_iso(),
        "status": "up_to_date",
        "error": "",
        "error_kind": "",
        "error_detail": "",
    }
    if container["pinned"]:
        item["status"] = "pinned"
        item["remote_digest"] = ref.digest
        item["checked_via"] = "pinned"
        return item

    if not local:
        item["status"] = "local"
        item["error_kind"] = "local_image"
        item["error"] = "本地导入或自建镜像，未关联在线仓库，不参与云端版本比对"
        item["error_detail"] = "该镜像没有 RepoDigest 签名记录，通常由 docker load 导入或本地构建生成；如需排除可点「忽略」。"
        return item

    try:
        remote, via = get_remote_digest(ref, settings, daemon, auths)
        item["remote_digest"] = remote
        item["checked_via"] = via
        if local == remote:
            item["status"] = "up_to_date"
        else:
            item["status"] = "update_available"
    except Exception as exc:
        kind = getattr(exc, "kind", "unreachable")
        item["error_detail"] = getattr(exc, "detail", str(exc))
        if kind == "not_found" and local:
            # 本地镜像带有该仓库的拉取签名(RepoDigests)，证明仓库真实存在过：
            # 此时远端 404 几乎必然是“标签被改名/加速站标签不同”，按标签缺失提示
            kind = "tag_missing"
            item["error_detail"] = (
                f"本地镜像带有仓库 {ref.registry}/{ref.repository} 的拉取签名记录，仓库真实存在，"
                f"但远端当前查不到标签 {ref.tag}（可能是镜像站或打包者改过标签名），无法比对版本。"
                + str(item["error_detail"])
            )
        item["error_kind"] = kind
        if kind == "tag_missing":
            item["status"] = "tag_missing"
            item["error"] = "在线仓库存在，但没有当前使用的这个标签（可能是镜像站或打包者改过标签名），无法比对版本，可点「忽略」跳过"
        elif kind == "not_found":
            item["status"] = "error"
            item["error"] = "在线仓库找不到该镜像，可能是本地导入、私有仓库或镜像已下架，可忽略此项"
        elif kind == "auth":
            item["status"] = "error"
            item["error"] = "该仓库需要登录授权才能检查版本，请先在飞牛 Docker 中登录或忽略此项"
        elif kind == "blocked":
            item["status"] = "error"
            item["error"] = "镜像加速站拒绝了本次查询（限流或不在白名单），已跳过本次检测，稍后会自动重试"
        else:
            item["status"] = "error"
            item["error"] = "暂时无法连接远端仓库检查更新，已跳过本次检测；可稍后重试或调整加速源"
    return item


def check_all(trigger: str = "manual") -> dict[str, Any]:
    """全量巡检：digest 级比对，只记录提示，不自动重启任何容器。"""
    if is_busy():
        return {"started": False, "reason": "已有任务执行中"}

    set_busy(True)
    try:
        settings = state.get_settings()
        daemon = docker_client.daemon_info()
        auths = load_docker_auths()
        containers = docker_client.list_containers(include_stopped=settings.get("include_stopped", True))
        ignored = set(settings.get("ignored_containers") or [])
        patterns = settings.get("skip_image_patterns") or []

        results: dict[str, dict[str, Any]] = {}
        active_names: set[str] = set()
        updates_before = {
            name for name, item in state.get_results().items() if item.get("status") == "update_available"
        }
        updates_now: list[str] = []

        pending: list[dict[str, Any]] = []
        for container in containers:
            name = container["name"]
            active_names.add(name)
            if name == SELF_CONTAINER:
                results[name] = {
                    "name": name,
                    "id": container["id"],
                    "image": container["image"],
                    "canonical": container["canonical"],
                    "registry": container["registry"],
                    "repository": container["repository"],
                    "tag": container["tag"],
                    "state": container["state"],
                    "status_text": container["status"],
                    "compose_project": container["compose_project"],
                    "compose_service": container["compose_service"],
                    "local_digest": container["local_digest"],
                    "remote_digest": "",
                    "status": "ignored",
                    "error": "本工具容器，自动跳过",
                    "checked_at": now_iso(),
                }
                continue
            if name in ignored:
                results[name] = {
                    "name": name,
                    "id": container["id"],
                    "image": container["image"],
                    "canonical": container["canonical"],
                    "registry": container["registry"],
                    "repository": container["repository"],
                    "tag": container["tag"],
                    "state": container["state"],
                    "status_text": container["status"],
                    "compose_project": container["compose_project"],
                    "compose_service": container["compose_service"],
                    "local_digest": container["local_digest"],
                    "remote_digest": "",
                    "status": "ignored",
                    "error": "",
                    "checked_at": now_iso(),
                }
                continue
            if any(fnmatch.fnmatch(container["image"], pat) for pat in patterns):
                continue
            pending.append(container)

        with ThreadPoolExecutor(max_workers=6) as pool:
            futures = {pool.submit(check_one, c, settings, daemon, auths): c for c in pending}
            for fut in as_completed(futures):
                c = futures[fut]
                try:
                    item = fut.result()
                except Exception as exc:
                    item = {
                        "name": c["name"],
                        "id": c["id"],
                        "image": c["image"],
                        "canonical": c["canonical"],
                        "registry": c["registry"],
                        "repository": c["repository"],
                        "tag": c["tag"],
                        "state": c["state"],
                        "status_text": c["status"],
                        "compose_project": c["compose_project"],
                        "compose_service": c["compose_service"],
                        "local_digest": c["local_digest"],
                        "remote_digest": "",
                        "checked_via": "",
                        "checked_at": now_iso(),
                        "status": "error",
                        "error": "暂时无法连接远端仓库检查更新，已跳过本次检测；可稍后重试或调整加速源",
                        "error_kind": "unreachable",
                        "error_detail": str(exc),
                    }
                results[c["name"]] = item
                if item["status"] == "update_available":
                    updates_now.append(c["name"])

        state.replace_results(results)
        state.set_last_check(now_iso())

        fresh = sorted(set(updates_now) - updates_before)
        summary = {
            "total": len(results),
            "updates": len(updates_now),
            "errors": sum(1 for r in results.values() if r["status"] == "error"),
            "fresh": fresh,
            "trigger": trigger,
        }
        log(
            "info",
            f"巡检完成（{trigger}）：共 {summary['total']} 个容器，发现 {summary['updates']} 个可更新，"
            f"{summary['errors']} 个检测失败",
        )
        if fresh:
            log("warn", "新发现可更新容器：" + "、".join(fresh))
        broadcast({"type": "check_done", "summary": summary})
        broadcast({"type": "state_changed"})
        return {"started": True, "summary": summary}
    except Exception as exc:
        log("error", f"巡检异常: {exc}")
        broadcast({"type": "state_changed"})
        return {"started": False, "reason": str(exc)}
    finally:
        set_busy(False)


def run_updates(ids: list[str]) -> None:
    """批量手动更新：串行拉取与重建，失败自动回滚，实时推送日志。"""
    if is_busy():
        log("warn", "已有任务执行中，本次更新请求被忽略")
        return
    settings = state.get_settings()
    results = state.get_results()
    targets = [cid for cid in ids if cid]
    if not targets:
        return
    set_busy(True)
    log("info", f"开始手动更新 {len(targets)} 个容器")
    try:
        for cid in targets:
            name = cid[:12]
            try:
                attrs = docker_client.inspect_container(cid)
                name = (attrs.get("Name") or "").lstrip("/")
                if name == SELF_CONTAINER:
                    log("warn", f"跳过本工具自身容器 {name}")
                    continue
                old_image = (attrs.get("Config") or {}).get("Image") or ""
                old_digest = (results.get(name) or {}).get("local_digest", "")
                remote_digest = (results.get(name) or {}).get("remote_digest", "")
                log("info", f"===== 更新 {name} =====")
                res = docker_client.update_container(cid, settings, log)
                state.set_rollback(
                    name,
                    {
                        "image": old_image,
                        "rollback_image": res.get("rollback_image", ""),
                        "image_id": res.get("old_image_id", ""),
                        "digest": old_digest,
                        "updated_at": now_iso(),
                    },
                )
                state.add_history(
                    {
                        "time": now_iso(),
                        "name": name,
                        "action": "update",
                        "status": "success",
                        "old_image": old_image,
                        "new_image": res["new_image"],
                        "old_digest": old_digest,
                        "new_digest": remote_digest,
                        "detail": "",
                    }
                )
                cur = dict(results.get(name) or {"name": name})
                cur.update(
                    {
                        "id": res["id"],
                        "image": res["new_image"],
                        "local_digest": remote_digest or cur.get("local_digest", ""),
                        "status": "up_to_date",
                        "error": "",
                        "error_kind": "",
                        "error_detail": "",
                        "checked_at": now_iso(),
                    }
                )
                state.set_result(name, cur)
                results[name] = cur
                log("ok", f"✓ {name} 更新成功")
                broadcast({"type": "update_done", "name": name, "ok": True})
            except Exception as exc:
                cause = getattr(exc, "__cause__", None) or exc
                friendly = str(exc)
                detail = getattr(cause, "detail", "") or getattr(exc, "detail", "") or friendly
                kind = getattr(cause, "kind", "") or getattr(exc, "kind", "update_error")
                log("error", f"✗ {name} 更新失败：{friendly}")
                if detail and detail != friendly:
                    log("debug", f"诊断详情：{detail[:400]}")
                state.add_history(
                    {
                        "time": now_iso(),
                        "name": name,
                        "action": "update",
                        "status": "failed",
                        "detail": friendly,
                        "error_kind": kind,
                        "error_detail": detail,
                    }
                )
                broadcast({"type": "update_done", "name": name, "ok": False, "error": friendly})
            broadcast({"type": "state_changed"})
        log("info", "批量更新结束")
    finally:
        set_busy(False)
        broadcast({"type": "state_changed"})


def run_rollback(name: str) -> None:
    if is_busy():
        log("warn", "已有任务执行中，回滚请求被忽略")
        return
    rollback = state.get_rollback(name)
    if not rollback:
        log("error", f"容器 {name} 没有可用的回滚点")
        return
    set_busy(True)
    try:
        target = rollback.get("rollback_image") or rollback["image"]
        log("info", f"===== 回滚 {name} → {target} =====")
        res = docker_client.rollback_container(name, target, log)
        state.add_history(
            {
                "time": now_iso(),
                "name": name,
                "action": "rollback",
                "status": "success",
                "old_image": rollback["image"],
                "new_image": rollback["image"],
                "detail": "",
            }
        )
        state.clear_rollback(name)
        log("ok", f"✓ {name} 已回滚")
        broadcast({"type": "update_done", "name": name, "ok": True})
    except Exception as exc:
        log("error", f"✗ {name} 回滚失败: {exc}")
        state.add_history(
            {"time": now_iso(), "name": name, "action": "rollback", "status": "failed", "detail": str(exc)}
        )
    finally:
        set_busy(False)
        broadcast({"type": "state_changed"})


def scheduler_loop() -> None:
    settings = state.get_settings()
    if settings.get("check_on_start", True):
        _STOP_EVENT.wait(4)
        if not _STOP_EVENT.is_set():
            check_all("startup")
    while not _STOP_EVENT.is_set():
        try:
            interval = max(1, int(state.get_settings().get("check_interval_min", 30)))
        except Exception:
            interval = 30
        if _STOP_EVENT.wait(interval * 60):
            break
        check_all("schedule")


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _LOOP
    _LOOP = asyncio.get_running_loop()
    state.load()
    thread = threading.Thread(target=scheduler_loop, name="docksync-scheduler", daemon=True)
    thread.start()
    log("info", f"DockSync v{APP_VERSION} 已启动（端口 {APP_PORT}，账号 {ADMIN_USER}）：默认只提示、不自动重启容器")
    yield
    _STOP_EVENT.set()
    log("info", "服务已停止")


app = FastAPI(title="DockSync", version=APP_VERSION, lifespan=lifespan)


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    path = request.url.path
    if path.startswith("/api/") and path not in ("/api/health", "/api/login"):
        auth = request.headers.get("Authorization", "")
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        token = token or request.headers.get("X-Auth-Token", "") or request.query_params.get("token", "")
        if not verify_token(token):
            return JSONResponse({"detail": "未授权，请先登录"}, status_code=401)
    return await call_next(request)


@app.post("/api/login")
async def api_login(request: Request):
    body = await request.json()
    user = str(body.get("username") or "")
    password = str(body.get("password") or "")
    if hmac.compare_digest(user, ADMIN_USER) and hmac.compare_digest(password, _current_password()):
        return {"ok": True, "token": make_token(), "username": ADMIN_USER}
    return JSONResponse({"detail": "账号或密码错误"}, status_code=401)


@app.post("/api/change-password")
async def api_change_password(request: Request):
    body = await request.json()
    old_pw = str(body.get("old_password") or "")
    new_pw = str(body.get("new_password") or "")
    if not hmac.compare_digest(old_pw, _current_password()):
        return JSONResponse({"detail": "当前密码不正确"}, status_code=400)
    if len(new_pw) < 6:
        return JSONResponse({"detail": "新密码至少 6 位"}, status_code=400)
    if hmac.compare_digest(new_pw, old_pw):
        return JSONResponse({"detail": "新密码不能与当前密码相同"}, status_code=400)
    state.set_admin_password(new_pw)
    log("info", "管理员密码已在面板内修改，所有登录态已失效，请重新登录")
    broadcast({"type": "state_changed"})
    return {"ok": True, "message": "密码已修改，请重新登录"}


@app.get("/api/health")
def api_health():
    return {"ok": True, "busy": is_busy(), "port": APP_PORT, "version": APP_VERSION}


@app.get("/api/snapshot")
def api_snapshot():
    settings = state.get_settings()
    results = state.get_results()
    containers = docker_client.list_containers(include_stopped=settings.get("include_stopped", True))
    ignored = set(settings.get("ignored_containers") or [])
    for c in containers:
        r = results.get(c["name"])
        if r:
            c.update(
                {
                    "status": "ignored" if c["name"] in ignored else r.get("status", "unknown"),
                    "remote_digest": r.get("remote_digest", ""),
                    "checked_via": r.get("checked_via", ""),
                    "checked_at": r.get("checked_at", ""),
                    "error": r.get("error", ""),
                    "error_kind": r.get("error_kind", ""),
                    "error_detail": r.get("error_detail", ""),
                }
            )
        else:
            c["status"] = "ignored" if (c["name"] in ignored or c["name"] == SELF_CONTAINER) else "pending"
            c["remote_digest"] = ""
            c["checked_via"] = ""
            c["checked_at"] = ""
            c["error"] = "本工具容器，自动跳过" if c["name"] == SELF_CONTAINER else ""
            c["error_kind"] = ""
            c["error_detail"] = ""
    return {
        "containers": containers,
        "settings": settings,
        "daemon": docker_client.daemon_info(),
        "last_check": state.load()["last_check"],
        "history": state.load()["history"],
        "rollback": state.load()["rollback"],
        "busy": is_busy(),
        "auth_required": True,
        "username": ADMIN_USER,
        "port": APP_PORT,
        "version": APP_VERSION,
    }


@app.get("/api/images")
def api_images():
    return {"images": docker_client.list_images()}


@app.post("/api/check")
def api_check():
    threading.Thread(target=check_all, args=("manual",), daemon=True).start()
    return {"ok": True}


@app.post("/api/update")
async def api_update(request: Request):
    body = await request.json()
    ids = body.get("ids") or []
    if not isinstance(ids, list):
        return JSONResponse({"detail": "ids 必须是数组"}, status_code=400)
    threading.Thread(target=run_updates, args=(ids,), daemon=True).start()
    return {"ok": True, "count": len(ids)}


@app.post("/api/rollback")
async def api_rollback(request: Request):
    body = await request.json()
    name = body.get("name") or ""
    if not name:
        return JSONResponse({"detail": "缺少容器名"}, status_code=400)
    threading.Thread(target=run_rollback, args=(name,), daemon=True).start()
    return {"ok": True}


@app.post("/api/ignore")
async def api_ignore(request: Request):
    body = await request.json()
    name = (body.get("name") or "").strip()
    ignored = bool(body.get("ignored", True))
    if not name:
        return JSONResponse({"detail": "缺少容器名"}, status_code=400)
    settings = state.get_settings()
    items = list(settings.get("ignored_containers") or [])
    if ignored and name not in items:
        items.append(name)
    elif not ignored and name in items:
        items.remove(name)
    state.update_settings({"ignored_containers": items})
    broadcast({"type": "state_changed"})
    return {"ok": True, "ignored_containers": items}


@app.post("/api/ignore-local")
def api_ignore_local():
    """一键忽略所有本地导入/自建镜像及仓库中不存在的镜像。"""
    targets = [
        name for name, r in state.get_results().items()
        if r.get("status") == "local" or r.get("status") == "tag_missing" or r.get("error_kind") in ("local_image", "not_found", "tag_missing")
    ]
    settings = state.get_settings()
    items = list(dict.fromkeys(list(settings.get("ignored_containers") or []) + targets))
    state.update_settings({"ignored_containers": items})
    broadcast({"type": "state_changed"})
    return {"ok": True, "count": len(targets), "ignored_containers": items}


@app.put("/api/settings")
async def api_settings(request: Request):
    body = await request.json()
    allowed = {
        "check_interval_min",
        "check_on_start",
        "include_stopped",
        "check_via_mirror",
        "pull_prefix",
        "pull_prefix_registries",
        "skip_image_patterns",
    }
    patch = {k: v for k, v in body.items() if k in allowed}
    if "check_interval_min" in patch:
        try:
            patch["check_interval_min"] = max(1, min(1440, int(patch["check_interval_min"])))
        except Exception:
            return JSONResponse({"detail": "检查间隔必须是分钟数"}, status_code=400)
    updated = state.update_settings(patch)
    broadcast({"type": "state_changed"})
    return {"ok": True, "settings": updated}


@app.post("/api/images/prune")
def api_prune_images():
    if is_busy():
        return JSONResponse({"detail": "有任务执行中，请稍后"}, status_code=409)
    try:
        result = docker_client.prune_dangling_images()
        log("info", f"已清理 {result['deleted']} 个悬空镜像，释放 {result['space_reclaimed'] / 1048576:.1f} MB")
        broadcast({"type": "state_changed"})
        return {"ok": True, **result}
    except Exception as exc:
        return JSONResponse({"detail": str(exc)}, status_code=500)


@app.delete("/api/images/{image_id}")
def api_delete_image(image_id: str):
    if is_busy():
        return JSONResponse({"detail": "有任务执行中，请稍后"}, status_code=409)
    try:
        result = docker_client.delete_image(image_id)
        broadcast({"type": "state_changed"})
        return {"ok": True, **result}
    except Exception as exc:
        return JSONResponse({"detail": str(exc)}, status_code=500)


@app.get("/api/events")
async def api_events(request: Request):
    queue: asyncio.Queue = asyncio.Queue(maxsize=200)
    _SUBSCRIBERS.add(queue)

    async def generator():
        yield f"data: {json.dumps({'type': 'hello'}, ensure_ascii=False)}\n\n"
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=20)
                    yield f"data: {json.dumps(item, ensure_ascii=False)}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            _SUBSCRIBERS.discard(queue)

    return StreamingResponse(generator(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/")
def index():
    return FileResponse(STATIC_DIR / "index.html")
