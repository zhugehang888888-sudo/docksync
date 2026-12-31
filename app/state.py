"""持久化状态管理：设置、检测结果、更新历史、回滚点。"""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
STATE_FILE = DATA_DIR / "state.json"

DEFAULT_SETTINGS: dict[str, Any] = {
    "check_interval_min": 30,
    "check_on_start": True,
    "include_stopped": True,
    "check_via_mirror": True,
    # 非 Docker Hub 仓库（ghcr.io 等）不走 daemon.json 的 registry-mirrors，
    # 如需加速可填支持透明代理的镜像站域名，例如 docker.1ms.run 或 192.168.1.20:5000
    "pull_prefix": "",
    "pull_prefix_registries": ["ghcr.io", "quay.io", "gcr.io", "registry.k8s.io", "nvcr.io"],
    "ignored_containers": [],
    "skip_image_patterns": [],
}

_LOCK = threading.RLock()
_STATE: dict[str, Any] = {}


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _default_state() -> dict[str, Any]:
    return {
        "settings": dict(DEFAULT_SETTINGS),
        "last_check": None,
        "results": {},
        "history": [],
        "rollback": {},
    }


def load() -> dict[str, Any]:
    global _STATE
    with _LOCK:
        if _STATE:
            return _STATE
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        if STATE_FILE.exists():
            try:
                raw = json.loads(STATE_FILE.read_text(encoding="utf-8"))
                state = _default_state()
                for key in ("settings", "results", "rollback"):
                    if isinstance(raw.get(key), dict):
                        state[key].update(raw[key])
                # 合并默认设置，避免旧版本缺字段
                merged = dict(DEFAULT_SETTINGS)
                merged.update(state["settings"])
                state["settings"] = merged
                state["last_check"] = raw.get("last_check")
                state["history"] = raw.get("history", []) if isinstance(raw.get("history"), list) else []
                if isinstance(raw.get("admin_password"), str) and raw["admin_password"]:
                    state["admin_password"] = raw["admin_password"]
                _STATE = state
                return _STATE
            except Exception as exc:  # 损坏时保留备份并重建，避免服务起不来
                backup = STATE_FILE.with_suffix(".json.bak")
                try:
                    STATE_FILE.replace(backup)
                except OSError:
                    pass
                print(f"[state] 读取状态失败，已重建: {exc}", flush=True)
        _STATE = _default_state()
        save()
        return _STATE


def save() -> None:
    with _LOCK:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp = STATE_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(_STATE, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, STATE_FILE)


def get_settings() -> dict[str, Any]:
    with _LOCK:
        return dict(load()["settings"])


def update_settings(patch: dict[str, Any]) -> dict[str, Any]:
    with _LOCK:
        state = load()
        for key, value in patch.items():
            if key in DEFAULT_SETTINGS:
                state["settings"][key] = value
        save()
        return dict(state["settings"])


def get_results() -> dict[str, dict[str, Any]]:
    with _LOCK:
        return dict(load()["results"])


def set_result(container_name: str, result: dict[str, Any]) -> None:
    with _LOCK:
        load()["results"][container_name] = result
        save()


def remove_result(container_name: str) -> None:
    with _LOCK:
        load()["results"].pop(container_name, None)
        save()


def replace_results(results: dict[str, dict[str, Any]]) -> None:
    with _LOCK:
        load()["results"] = results
        save()


def set_last_check(value: str) -> None:
    with _LOCK:
        load()["last_check"] = value
        save()


def add_history(entry: dict[str, Any]) -> None:
    with _LOCK:
        hist = load()["history"]
        hist.insert(0, entry)
        del hist[100:]
        save()


def set_rollback(container_name: str, entry: dict[str, Any]) -> None:
    with _LOCK:
        load()["rollback"][container_name] = entry
        save()


def get_rollback(container_name: str) -> dict[str, Any] | None:
    with _LOCK:
        return load()["rollback"].get(container_name)


def clear_rollback(container_name: str) -> None:
    with _LOCK:
        load()["rollback"].pop(container_name, None)
        save()


def get_admin_password() -> str | None:
    """返回面板内修改过的管理员密码（覆盖环境变量默认值）；未改过返回 None。"""
    with _LOCK:
        value = load().get("admin_password")
        return str(value) if isinstance(value, str) and value else None


def set_admin_password(password: str) -> None:
    with _LOCK:
        load()["admin_password"] = password
        save()
