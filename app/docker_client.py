"""Docker Engine API 封装：容器盘点、镜像拉取、无损重建与回滚。"""
from __future__ import annotations

import copy
import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any, Callable

import docker

from .registry import ImageRef, load_docker_auths, parse_image, pull_target

DOCKER_SOCK = os.environ.get("DOCKER_HOST", "unix:///var/run/docker.sock")
DAEMON_JSON = Path(os.environ.get("HOST_DAEMON_JSON", "/host/etc/docker/daemon.json"))

ORIGIN_LABEL = "docksync.origin_image"
LEGACY_ORIGIN_LABEL = "fnos.updater.origin_image"  # 旧版容器上已写入的标签，读取时向下兼容
LogFn = Callable[[str, str], None]


def _api() -> docker.APIClient:
    return docker.APIClient(base_url=DOCKER_SOCK, timeout=60)


def daemon_info() -> dict[str, Any]:
    """读取飞牛 Docker 的镜像加速源与守护进程信息。"""
    norm = lambda items: list(dict.fromkeys(str(x).strip().rstrip("/") for x in (items or []) if str(x).strip()))
    info: dict[str, Any] = {"mirrors": [], "insecure": [], "data_root": "", "source": "docker.info"}
    try:
        client = _api()
        raw = client.info()
        reg = raw.get("RegistryConfig") or {}
        info["mirrors"] = norm(reg.get("Mirrors"))
        info["insecure"] = norm(reg.get("InsecureRegistryCIDRs"))
        info["data_root"] = raw.get("DockerRootDir") or ""
    except Exception as exc:
        info["error"] = f"读取 Docker info 失败: {exc}"

    file_mirrors: list[str] = []
    file_insecure: list[str] = []
    if DAEMON_JSON.exists():
        try:
            cfg = json.loads(DAEMON_JSON.read_text(encoding="utf-8"))
            file_mirrors = norm(cfg.get("registry-mirrors"))
            file_insecure = norm(cfg.get("insecure-registries"))
        except Exception as exc:
            info["daemon_json_error"] = f"读取 {DAEMON_JSON} 失败: {exc}"

    info["mirrors"] = norm((info.get("mirrors") or []) + file_mirrors)
    info["registry-mirrors"] = list(info["mirrors"])
    info["insecure-registries"] = norm((info.get("insecure") or []) + file_insecure)
    info["daemon_json"] = str(DAEMON_JSON) if DAEMON_JSON.exists() else ""
    return info


def list_containers(include_stopped: bool = True) -> list[dict[str, Any]]:
    client = _api()
    raw = client.containers(all=include_stopped)
    images: dict[str, dict[str, Any]] = {}
    try:
        for img in client.images(all=True):
            for repo_tag in img.get("RepoTags") or []:
                images[repo_tag] = img
            if img.get("Id"):
                images[img["Id"]] = img
    except Exception:
        pass
    inspected: dict[str, dict[str, Any]] = {}

    def _image_meta(image_name: str) -> dict[str, Any]:
        if image_name in images:
            base = images[image_name]
        else:
            base = {}
        if image_name and image_name not in inspected:
            try:
                inspected[image_name] = client.inspect_image(image_name)
            except Exception:
                inspected[image_name] = {}
        meta = dict(base)
        meta.update(inspected.get(image_name) or {})
        return meta

    result: list[dict[str, Any]] = []
    for item in raw:
        names = item.get("Names") or []
        name = names[0].lstrip("/") if names else item.get("Id", "")[:12]
        image_name = item.get("Image") or ""
        labels = item.get("Labels") or {}
        img_meta = _image_meta(image_name)
        origin = labels.get(ORIGIN_LABEL) or labels.get(LEGACY_ORIGIN_LABEL) or ""
        try:
            ref = parse_image(origin or image_name)
        except Exception:
            ref = None
        result.append(
            {
                "id": item.get("Id", ""),
                "name": name,
                "image": image_name,
                "origin_image": origin,
                "canonical": ref.canonical if ref else image_name,
                "registry": ref.registry if ref else "",
                "repository": ref.repository if ref else "",
                "tag": ref.tag if ref else "",
                "pinned": bool(ref and ref.digest),
                "state": item.get("State") or "",
                "status": item.get("Status") or "",
                "created": item.get("Created", 0),
                "labels": labels,
                "compose_project": labels.get("com.docker.compose.project") or "",
                "compose_service": labels.get("com.docker.compose.service") or "",
                "local_digest": _extract_digest(img_meta, image_name),
                "image_created": img_meta.get("Created", 0),
            }
        )
    result.sort(key=lambda c: c["name"].lower())
    return result


def _extract_digest(img_meta: dict[str, Any], image_name: str) -> str:
    from .registry import local_digest

    try:
        ref = parse_image(image_name)
        d = local_digest(img_meta, ref)
        if d:
            return d
    except Exception:
        pass
    digests = img_meta.get("RepoDigests") or []
    if digests and "@" in digests[0]:
        return digests[0].rsplit("@", 1)[1]
    return ""


def inspect_container(container_id: str) -> dict[str, Any]:
    return _api().inspect_container(container_id)


def inspect_image(image_id: str) -> dict[str, Any]:
    return _api().inspect_image(image_id)


def _auth_config(registry: str) -> dict[str, str] | None:
    auths = load_docker_auths()
    host = registry
    if registry == "docker.io":
        host = "docker.io"
    cred = auths.get(host)
    if cred:
        return {"username": cred[0], "password": cred[1]}
    return None


class PullError(RuntimeError):
    """面向用户的拉取异常，携带分类与原始诊断信息。"""

    def __init__(self, message: str, kind: str = "pull_error", detail: str = ""):
        super().__init__(message)
        self.kind = kind
        self.detail = detail or message


def _friendly_pull_error(raw: str, repo: str) -> PullError:
    text = str(raw or "")
    low = text.lower()
    m = re.search(r'https?://([^/\s"\'\)]+)', text)
    first = repo.split("/")[0]
    host = m.group(1) if m else (first if ("." in first or ":" in first or first == "localhost") else "docker.io")
    if any(k in low for k in ("context deadline exceeded", "timeout", "timed out", "i/o timeout")):
        return PullError(
            f"拉取超时：本机 Docker 访问仓库 {host} 超时（网络不通或该仓库当前不可达）。"
            "建议稍后重试、更换可用的镜像加速源，或点「忽略」继续使用现有镜像。",
            kind="pull_timeout",
            detail=text,
        )
    if any(k in low for k in ("unauthorized", "denied", "authentication required", "401", "403")):
        return PullError(
            f"仓库需要授权：{host} 拒绝匿名拉取。请在飞牛 Docker 中登录该仓库，或点「忽略」跳过此容器。",
            kind="pull_auth",
            detail=text,
        )
    if any(k in low for k in ("no such host", "connection refused", "dial tcp", "x509", "tls", "network is unreachable")):
        return PullError(
            f"无法连接仓库 {host}（DNS、网络或证书问题）。建议检查 NAS 网络与加速源配置，或点「忽略」跳过此容器。",
            kind="pull_network",
            detail=text,
        )
    return PullError(
        f"拉取镜像失败：仓库 {host} 返回错误。建议稍后重试、检查该镜像源是否可用，或点「忽略」跳过此容器。",
        kind="pull_error",
        detail=text,
    )


def pull_image(ref: ImageRef, settings: dict[str, Any], log: LogFn) -> str:
    """通过 Docker daemon 拉取镜像（自动复用飞牛 daemon.json 的 registry-mirrors）。"""
    repo, tag = pull_target(ref, settings)
    client = _api()
    auth = _auth_config(ref.registry)
    log("info", f"拉取镜像 {repo}:{tag}（使用飞牛 Docker 守护进程配置的镜像加速源）")
    last_progress = ""
    try:
        for event in client.pull(repo, tag=tag, stream=True, decode=True, auth_config=auth):
            if isinstance(event, dict):
                if event.get("error"):
                    raise _friendly_pull_error(event["error"], repo)
                status = event.get("status") or ""
                progress = event.get("progress") or ""
                line = f"{status} {progress}".strip()
                if line and line != last_progress and ("Downloading" in line or "Extracting" in line or "Pull" in line or "Download" in line or "Status" in line):
                    log("debug", line)
                    last_progress = line
    except PullError:
        raise
    except Exception as exc:
        raise _friendly_pull_error(str(exc), repo) from exc
    if pull_target(ref, settings)[0] != ref.repository:
        return f"{repo}:{tag}"
    return ref.pull_name


def _binds_for_anonymous_volumes(old_attrs: dict[str, Any], host_config: dict[str, Any]) -> None:
    """把原容器的匿名卷转成显式卷绑定，避免重建后数据变成空卷。"""
    binds = list(host_config.get("Binds") or [])
    explicit_mounts = host_config.get("Mounts") or []
    for mount in old_attrs.get("Mounts") or []:
        if mount.get("Type") != "volume" or not mount.get("Name"):
            continue
        target = mount.get("Destination") or ""
        if not target:
            continue
        if any(m.get("Target") == target for m in explicit_mounts):
            continue
        if any(b.split(":", 1)[-1].split(":", 1)[0] == target for b in binds if ":" in b):
            continue
        binds.append(f"{mount['Name']}:{target}")
    if binds:
        host_config["Binds"] = binds


def _create_from_attrs(
    client: docker.APIClient,
    attrs: dict[str, Any],
    image: str,
    name: str,
    restore_network: bool = True,
) -> str:
    config = attrs.get("Config") or {}
    host_config = copy.deepcopy(attrs.get("HostConfig") or {})
    net_settings = attrs.get("NetworkSettings") or {}
    _binds_for_anonymous_volumes(attrs, host_config)

    # docker-py 只在传入 ports 时生成 ExposedPorts；若镜像本身未声明 EXPOSE，
    # 仅靠 HostConfig.PortBindings 不会真正发布端口，必须从原 PortBindings 反推
    exposed_ports: list[Any] = []
    for port_key in (host_config.get("PortBindings") or {}).keys():
        if "/" in port_key:
            num, proto = port_key.rsplit("/", 1)
            try:
                exposed_ports.append((int(num), proto))
                continue
            except ValueError:
                pass
        try:
            exposed_ports.append(int(port_key))
        except ValueError:
            exposed_ports.append(port_key)

    kwargs: dict[str, Any] = {
        "image": image,
        "name": name,
        "command": config.get("Cmd"),
        "entrypoint": config.get("Entrypoint"),
        "environment": config.get("Env"),
        "labels": config.get("Labels"),
        "hostname": config.get("Hostname"),
        "domainname": config.get("Domainname"),
        "user": config.get("User"),
        "working_dir": config.get("WorkingDir"),
        "volumes": list((config.get("Volumes") or {}).keys()) or None,
        "ports": exposed_ports or None,
        "stop_signal": config.get("StopSignal"),
        "stop_timeout": config.get("StopTimeout"),
        "healthcheck": config.get("Healthcheck"),
        "host_config": host_config,
    }
    mac = net_settings.get("MacAddress")
    if mac:
        kwargs["mac_address"] = mac
    kwargs = {k: v for k, v in kwargs.items() if v is not None}

    created = client.create_container(**kwargs)
    new_id = created["Id"]

    # 恢复自定义网络上的别名、静态 IP、链接等端点配置
    if not restore_network:
        return new_id
    network_mode = host_config.get("NetworkMode") or "default"
    for net_name, endpoint in (net_settings.get("Networks") or {}).items():
        ipam = endpoint.get("IPAMConfig") or {}
        aliases = endpoint.get("Aliases") or []
        ipv4 = ipam.get("IPv4Address") or ""
        ipv6 = ipam.get("IPv6Address") or ""
        mac = endpoint.get("MacAddress") or ""
        links = endpoint.get("Links") or []
        driver_opt = endpoint.get("DriverOpts") or {}
        if not any([aliases, ipv4, ipv6, mac, links, driver_opt]):
            continue
        if net_name == network_mode:
            try:
                client.disconnect_container_from_network(new_id, net_name, force=True)
            except Exception:
                pass
        try:
            client.connect_container_to_network(
                new_id,
                net_name,
                aliases=aliases or None,
                ipv4_address=ipv4 or None,
                ipv6_address=ipv6 or None,
                links=links or None,
                driver_opt=driver_opt or None,
                mac_address=mac or None,
            )
        except Exception as exc:
            print(f"[docker] 恢复网络 {net_name} 端点配置失败: {exc}", flush=True)
    return new_id


def _sanitize_host_config(
    client: docker.APIClient,
    host_config: dict[str, Any],
    log: LogFn | None = None,
) -> dict[str, Any]:
    """剔除 HostConfig 中指向已不存在容器的失效引用，避免 create 报 No such container。"""
    emit = log or (lambda level, text: None)
    raw = client.containers(all=True)
    ids = {c.get("Id", "") for c in raw if c.get("Id")}
    names = {n.lstrip("/") for c in raw for n in (c.get("Names") or [])}

    def _exists(ref: str) -> bool:
        ref = str(ref or "").strip().lstrip("/")
        if not ref:
            return False
        return ref in ids or ref in names or any(i.startswith(ref) for i in ids)

    removed: list[str] = []
    nm = str(host_config.get("NetworkMode") or "")
    if nm.startswith("container:") and not _exists(nm.split(":", 1)[1]):
        host_config["NetworkMode"] = "default"
        removed.append(f"NetworkMode={nm}")
    for key in ("IpcMode", "PidMode", "UTSMode"):
        val = str(host_config.get(key) or "")
        if val.startswith("container:") and not _exists(val.split(":", 1)[1]):
            host_config.pop(key, None)
            removed.append(f"{key}={val}")
    for key in ("VolumesFrom", "Links"):
        values = host_config.get(key) or []
        kept: list[Any] = []
        for item in values:
            ref = str(item).split(":", 1)[0].lstrip("/")
            if _exists(ref):
                kept.append(item)
            else:
                removed.append(f"{key}={item}")
        if kept:
            host_config[key] = kept
        else:
            host_config.pop(key, None)
    if removed:
        emit("warn", "已剔除原容器中失效的容器引用：" + "、".join(removed))
    return host_config


def _preflight_create(
    client: docker.APIClient,
    attrs: dict[str, Any],
    image: str,
    log: LogFn,
) -> None:
    """用临时名称试建容器（不启动），确认配置合法后才允许改动旧容器。"""
    tmp_name = f"docksync_probe_{uuid.uuid4().hex[:10]}"
    probe_id = ""
    try:
        probe_id = _create_from_attrs(client, attrs, image, tmp_name, restore_network=False)
    except Exception as exc:
        if probe_id:
            try:
                client.remove_container(probe_id, force=True)
            except Exception:
                pass
        log("error", f"重建预检失败，原容器未做任何改动: {exc}")
        raise RuntimeError(f"重建预检失败（原容器未受影响）: {exc}") from exc
    try:
        client.remove_container(probe_id, force=True)
    except Exception as exc:
        log("warn", f"清理预检临时容器失败: {exc}")
    log("info", "新容器配置预检通过")


def recreate(
    container_id: str,
    new_image: str,
    log: LogFn,
    origin_image: str = "",
    reason: str = "update",
) -> dict[str, Any]:
    """安全重建：先预检配置 → 旧容器改名保留 → 新建并启动 → 失败自动原样恢复。"""
    client = _api()
    old_attrs = inspect_container(container_id)
    old_name = (old_attrs.get("Name") or "").lstrip("/")
    old_image = (old_attrs.get("Config") or {}).get("Image") or ""
    old_state = (old_attrs.get("State") or {}).get("Running", False)

    if origin_image:
        labels = copy.deepcopy((old_attrs.get("Config") or {}).get("Labels") or {})
        labels[ORIGIN_LABEL] = origin_image
        old_attrs.setdefault("Config", {})["Labels"] = labels

    old_attrs["HostConfig"] = _sanitize_host_config(
        client, copy.deepcopy(old_attrs.get("HostConfig") or {}), log
    )
    log("info", f"重建容器 {old_name}: {old_image} → {new_image}")
    _preflight_create(client, old_attrs, new_image, log)

    backup_name = f"docksync_bak_{old_name}_{int(time.time())}"
    try:
        client.stop(container_id, timeout=15)
        log("info", "已停止旧容器")
    except Exception as exc:
        log("warn", f"停止旧容器时出现异常（继续重建）: {exc}")
    try:
        client.rename(container_id, backup_name)
        log("info", f"已保留旧容器备份 {backup_name}")
    except Exception as exc:
        try:
            if old_state:
                client.start(container_id)
        except Exception:
            pass
        raise RuntimeError(f"备份旧容器失败，已中止重建: {exc}") from exc

    new_id = ""
    try:
        new_id = _create_from_attrs(client, old_attrs, new_image, old_name)
        if old_state:
            client.start(new_id)
    except Exception as exc:
        log("error", f"创建新容器失败: {exc}，正在恢复原容器")
        try:
            if new_id:
                client.remove_container(new_id, force=True)
            client.rename(container_id, old_name)
            if old_state:
                client.start(container_id)
            log("warn", f"已自动恢复原容器 {old_name}（原镜像、原配置完全保留）")
        except Exception as rb_exc:
            log(
                "error",
                f"自动恢复失败: {rb_exc}；备份容器 {backup_name} 仍完整保留，可在飞牛 Docker 中手动启动",
            )
        raise RuntimeError(f"重建失败: {exc}") from exc

    log("info", f"容器 {old_name} 已{'启动' if old_state else '创建（保持原停止状态）'}")
    try:
        client.remove_container(container_id, force=True)
        log("info", "新容器运行正常，已清理旧容器备份")
    except Exception as exc:
        log("warn", f"旧容器备份 {backup_name} 清理失败，可手动删除: {exc}")
    return {
        "id": new_id,
        "name": old_name,
        "old_image": old_image,
        "new_image": new_image,
        "reason": reason,
    }


def update_container(
    container_id: str,
    settings: dict[str, Any],
    log: LogFn,
) -> dict[str, Any]:
    """完整更新流程：记录旧镜像 → 拉取 → 保留回滚标签 → 安全重建。"""
    client = _api()
    attrs = inspect_container(container_id)
    name = (attrs.get("Name") or "").lstrip("/")
    raw_image = (attrs.get("Config") or {}).get("Image") or ""
    labels_all = (attrs.get("Config") or {}).get("Labels") or {}
    origin = labels_all.get(ORIGIN_LABEL) or labels_all.get(LEGACY_ORIGIN_LABEL) or raw_image
    ref = parse_image(origin)
    if ref.digest:
        raise RuntimeError(f"容器使用固定 digest 镜像 {raw_image}，不支持按 tag 自动更新")

    old_image_id = ""
    try:
        old_img = inspect_image(raw_image)
        old_image_id = old_img.get("Id", "")
    except Exception:
        pass

    new_image = pull_image(ref, settings, log)
    new_image_id = ""
    try:
        pulled = inspect_image(new_image)
        new_image_id = pulled.get("Id", "")
        log("info", f"新镜像 ID: {new_image_id.replace('sha256:', '')[:12]}")
    except Exception:
        pass

    # 拉取会顶掉原 tag，导致旧镜像变成 <none>；补一个固定回滚标签防止"旧镜像用不起"
    rollback_image = ""
    if old_image_id and old_image_id != new_image_id:
        try:
            after = inspect_image(old_image_id)
            tags = after.get("RepoTags") or []
        except Exception:
            tags = []
        if raw_image not in tags:
            safe = re.sub(r"[^a-z0-9_.-]", "_", name.lower()).strip("_") or "container"
            repo = f"docksync-rollback/{safe}"
            rollback_image = f"{repo}:prev"
            try:
                client.tag(old_image_id, repo, tag="prev", force=True)
                log("info", f"已为旧镜像保留回滚标签 {rollback_image}")
            except Exception as exc:
                log("warn", f"保留旧镜像回滚标签失败: {exc}")
                rollback_image = ""

    result = recreate(container_id, new_image, log, origin_image=ref.pull_name, reason="update")
    result["origin_image"] = ref.pull_name
    result["old_image_id"] = old_image_id
    result["rollback_image"] = rollback_image
    return result


def rollback_container(container_name: str, target_image: str, log: LogFn) -> dict[str, Any]:
    containers = list_containers(include_stopped=True)
    match = next((c for c in containers if c["name"] == container_name), None)
    if not match:
        raise RuntimeError(f"找不到容器 {container_name}")
    return recreate(match["id"], target_image, log, reason="rollback")


def list_images() -> list[dict[str, Any]]:
    """镜像独立管理视图：标签、体积、是否被容器使用。"""
    client = _api()
    containers = client.containers(all=True)
    used_by: dict[str, list[str]] = {}
    for c in containers:
        image_id = c.get("ImageID") or ""
        names = c.get("Names") or []
        if image_id:
            used_by.setdefault(image_id, []).append(names[0].lstrip("/") if names else c.get("Id", "")[:12])
    images = client.images(all=True)
    result: list[dict[str, Any]] = []
    for img in images:
        image_id = img.get("Id", "")
        tags = img.get("RepoTags") or []
        result.append(
            {
                "id": image_id,
                "short_id": image_id.replace("sha256:", "")[:12],
                "repotags": tags,
                "repodigests": [],
                "dangling": not tags or all(t == "<none>:<none>" for t in tags),
                "created": img.get("Created", 0),
                "size": img.get("Size", 0),
                "in_use": image_id in used_by,
                "used_by": used_by.get(image_id, []),
            }
        )
    result.sort(key=lambda x: (x["dangling"], -x["created"]))
    return result


def prune_dangling_images() -> dict[str, Any]:
    """仅清理无容器引用的悬空镜像，不动正在使用的镜像。"""
    client = _api()
    resp = client.prune_images(filters={"dangling": True})
    deleted = resp.get("ImagesDeleted") or []
    return {
        "deleted": len(deleted),
        "space_reclaimed": resp.get("SpaceReclaimed", 0),
        "details": [d.get("Deleted") or d.get("Untagged") for d in deleted],
    }


def delete_image(image_id: str) -> dict[str, Any]:
    client = _api()
    resp = client.remove_image(image_id, force=False)
    return {"deleted": resp or []}
