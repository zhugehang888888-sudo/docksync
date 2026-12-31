"""OCI / Docker Registry v2 远端 manifest digest 检测。"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests

MANIFEST_ACCEPT = ", ".join(
    [
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
        "application/vnd.docker.distribution.manifest.v1+json",
    ]
)


class RegistryError(Exception):
    """远端仓库检测异常，kind 用于向用户展示友好提示。"""

    def __init__(self, message: str, kind: str = "unreachable", detail: str = ""):
        super().__init__(message)
        self.kind = kind
        self.detail = detail or message


@dataclass(frozen=True)
class ImageRef:
    raw: str
    registry: str
    repository: str
    tag: str
    digest: str = ""

    @property
    def canonical(self) -> str:
        if self.digest:
            return f"{self.registry}/{self.repository}@{self.digest}"
        return f"{self.registry}/{self.repository}:{self.tag}"

    @property
    def pull_name(self) -> str:
        """Docker pull 使用的镜像名（docker.io 省略域名，与飞牛界面显示一致）。"""
        if self.digest:
            suffix = f"@{self.digest}"
        else:
            suffix = f":{self.tag}"
        if self.registry == "docker.io":
            repo = self.repository[len("library/"):] if self.repository.startswith("library/") else self.repository
            return f"{repo}{suffix}"
        return f"{self.registry}/{self.repository}{suffix}"

    @property
    def short_repos(self) -> list[str]:
        """用于匹配本地镜像 RepoDigests 的候选仓库名。"""
        candidates = [self.repository]
        if self.registry == "docker.io":
            if self.repository.startswith("library/"):
                candidates.append(self.repository[len("library/"):])
            candidates.append(f"docker.io/{self.repository}")
            if self.repository.startswith("library/"):
                candidates.append(f"docker.io/{self.repository[len('library/'):]}")
            candidates.append(f"index.docker.io/{self.repository}")
        else:
            candidates.append(f"{self.registry}/{self.repository}")
        return list(dict.fromkeys(candidates))


def parse_image(raw: str) -> ImageRef:
    """解析 Docker 镜像引用，兼容短名、带端口 registry、digest 固定引用。"""
    value = (raw or "").strip()
    if not value:
        raise RegistryError("镜像名为空")

    digest = ""
    if "@" in value:
        value, digest = value.split("@", 1)
        digest = digest.strip()

    tag = ""
    # 只有最后一个路径段里的冒号才是 tag 分隔符
    last_segment = value.rsplit("/", 1)[-1]
    if ":" in last_segment:
        value, tag = value.rsplit(":", 1)

    parts = value.strip("/").split("/")
    first = parts[0]
    if "." in first or ":" in first or first == "localhost":
        registry = first.lower()
        repository = "/".join(parts[1:])
    else:
        registry = "docker.io"
        if len(parts) == 1:
            repository = f"library/{parts[0]}"
        else:
            repository = "/".join(parts)

    if not repository:
        raise RegistryError(f"无法解析镜像名: {raw}")

    if not tag and not digest:
        tag = "latest"

    return ImageRef(raw=raw, registry=registry, repository=repository, tag=tag, digest=digest)


def load_docker_auths(path: str | Path | None = None) -> dict[str, tuple[str, str]]:
    """读取 Docker config.json 的 auths，返回 host -> (username, password)。"""
    candidates = [Path(path)] if path else [
        Path("/host/root/.docker/config.json"),
        Path("/data/docker-config.json"),
        Path.home() / ".docker" / "config.json",
    ]
    result: dict[str, tuple[str, str]] = {}
    for cfg in candidates:
        if not cfg.exists():
            continue
        try:
            data = json.loads(cfg.read_text(encoding="utf-8"))
        except Exception:
            continue
        for host, item in (data.get("auths") or {}).items():
            user, password = "", ""
            auth = item.get("auth") if isinstance(item, dict) else ""
            if auth:
                try:
                    decoded = base64.b64decode(auth).decode("utf-8")
                    user, password = decoded.split(":", 1)
                except Exception:
                    pass
            if not user and isinstance(item, dict):
                user = item.get("username", "")
                password = item.get("password", "")
            key = _normalize_host(host)
            if key and (user or password):
                result[key] = (user, password)
        if result:
            break
    return result


def _normalize_host(host: str) -> str:
    host = host.strip()
    if "://" in host:
        host = urlparse(host).netloc or host
    return host.split("/")[0].lower()


def _auth_for(auths: dict[str, tuple[str, str]], host: str) -> tuple[str, str] | None:
    host = _normalize_host(host)
    if host in auths:
        return auths[host]
    if host == "registry-1.docker.io":
        for key in ("docker.io", "index.docker.io", "https://index.docker.io/v1/"):
            if _normalize_host(key) in auths:
                return auths[_normalize_host(key)]
    return auths.get("*")


def _parse_www_authenticate(header: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for key, value in re.findall(r'(\w+)="([^"]*)"', header):
        result[key.lower()] = value
    return result


def _registry_scheme(host: str, insecure_hosts: set[str]) -> str:
    if host.startswith("http://") or host.startswith("https://"):
        return host
    return "http" if _normalize_host(host) in insecure_hosts else "https"


def _base_url(host: str, insecure_hosts: set[str]) -> str:
    if host.startswith("http://") or host.startswith("https://"):
        return host.rstrip("/")
    # Docker Hub 的 Registry v2 API 入口是 registry-1.docker.io，不是 docker.io
    if host in ("docker.io", "index.docker.io"):
        return "https://registry-1.docker.io"
    return f"{_registry_scheme(host, insecure_hosts)}://{host}"


def _get_token(
    session: requests.Session,
    host: str,
    repository: str,
    challenge: dict[str, str],
    auths: dict[str, tuple[str, str]],
    timeout: int,
) -> str:
    realm = challenge.get("realm")
    if not realm:
        raise RegistryError(f"{host} 的 401 响应缺少 Bearer realm")
    service = challenge.get("service")
    scope = challenge.get("scope") or f"repository:{repository}:pull"
    params: dict[str, str] = {"scope": scope}
    if service:
        params["service"] = service
    credential = _auth_for(auths, realm) or _auth_for(auths, host)
    auth = credential if credential else None
    resp = session.get(realm, params=params, auth=auth, timeout=timeout)
    resp.raise_for_status()
    payload = resp.json()
    token = payload.get("token") or payload.get("access_token")
    if not token:
        raise RegistryError(f"{realm} 未返回 token")
    return token


def _not_found_error(
    ref: ImageRef,
    base: str,
    session: requests.Session,
    headers: dict[str, str],
    timeout: int,
) -> RegistryError:
    """manifest 404 时反查仓库是否真实存在：仓库在、标签不在 → tag_missing（中性提示）。"""
    tags: list[str] | None = None
    if ref.registry == "docker.io":
        # Docker Hub 有公开目录 API，比 registry 的 tags/list 更可靠
        try:
            r = session.get(
                f"https://hub.docker.com/v2/repositories/{ref.repository}/tags",
                params={"page_size": 25, "ordering": "last_updated"},
                timeout=timeout,
            )
            if r.status_code == 404:
                return RegistryError(f"远端不存在镜像 {ref.pull_name}", kind="not_found")
            if r.ok:
                results = (r.json() or {}).get("results") or []
                tags = [str(t.get("name")) for t in results if t.get("name")]
        except Exception:
            pass
    if tags is None:
        # 加速源或其他 registry：直接问 registry 的 tags/list（可能同步不全，仅作参考）
        try:
            r = session.get(f"{base}/v2/{ref.repository}/tags/list", headers=headers, timeout=timeout)
            if r.status_code == 404:
                return RegistryError(f"远端不存在镜像 {ref.pull_name}", kind="not_found")
            if r.ok:
                tags = [str(t) for t in ((r.json() or {}).get("tags") or [])][:25]
        except Exception:
            pass
    if tags:
        shown = ", ".join(tags[:8]) + ("…" if len(tags) > 8 else "")
        return RegistryError(
            f"仓库存在，但没有标签 {ref.tag}",
            kind="tag_missing",
            detail=(
                f"远端仓库 {ref.registry}/{ref.repository} 存在，但没有 {ref.tag} 这个标签"
                f"（可能是镜像加速站或打包者改过标签名）。远端现有标签：{shown}"
            ),
        )
    return RegistryError(f"远端不存在镜像 {ref.pull_name}", kind="not_found")


def _probe_host(
    ref: ImageRef,
    host: str,
    auths: dict[str, tuple[str, str]],
    insecure_hosts: set[str],
    timeout: int,
) -> str:
    """向单个 registry 请求 manifest digest，失败抛异常。"""
    base = _base_url(host, insecure_hosts)
    url = f"{base}/v2/{ref.repository}/manifests/{ref.tag}"
    headers = {"Accept": MANIFEST_ACCEPT}
    session = requests.Session()

    # Docker Hub / GHCR 的常见认证入口（部分镜像站也兼容）
    if host in ("docker.io", "registry-1.docker.io"):
        try:
            r = session.get(
                "https://auth.docker.io/token",
                params={"service": "registry.docker.io", "scope": f"repository:{ref.repository}:pull"},
                auth=_auth_for(auths, "docker.io"),
                timeout=timeout,
            )
            if r.ok:
                token = (r.json() or {}).get("token")
                if token:
                    headers["Authorization"] = f"Bearer {token}"
        except Exception:
            pass
    elif host == "ghcr.io":
        try:
            r = session.get(
                "https://ghcr.io/token",
                params={"service": "ghcr.io", "scope": f"repository:{ref.repository}:pull"},
                auth=_auth_for(auths, "ghcr.io"),
                timeout=timeout,
            )
            if r.ok:
                token = (r.json() or {}).get("token")
                if token:
                    headers["Authorization"] = f"Bearer {token}"
        except Exception:
            pass

    try:
        for attempt in range(2):
            resp = session.get(url, headers=headers, timeout=timeout)
            if resp.status_code == 401 and "www-authenticate" in resp.headers:
                challenge = _parse_www_authenticate(resp.headers["www-authenticate"])
                token = _get_token(session, host, ref.repository, challenge, auths, timeout)
                headers["Authorization"] = f"Bearer {token}"
                continue
            if resp.status_code == 404:
                raise _not_found_error(ref, base, session, headers, timeout)
            if resp.status_code in (401, 403):
                # 只有镜像自身官方 registry 的 401/403 才算“需要登录授权”；
                # 加速/代理站的 401/403 通常是风控、白名单或限流，不是仓库要登录
                official = host == (ref.registry if ref.registry != "docker.io" else "registry-1.docker.io")
                if official:
                    raise RegistryError(f"访问 {host} 需要授权或凭证无效", kind="auth")
                raise RegistryError(f"{host} 拒绝了本次查询 (HTTP {resp.status_code})", kind="blocked")
            if resp.status_code >= 500:
                raise RegistryError(f"{host} 服务暂时不可用 (HTTP {resp.status_code})", kind="unreachable")
            resp.raise_for_status()
            digest = resp.headers.get("Docker-Content-Digest")
            if not digest:
                digest = "sha256:" + hashlib.sha256(resp.content).hexdigest()
            return digest
        raise RegistryError(f"{host} 认证后仍未返回 manifest", kind="unreachable")
    except RegistryError:
        raise
    except Exception as exc:
        raise RegistryError(
            f"连接 {host} 失败: {type(exc).__name__}", kind="unreachable", detail=str(exc)
        ) from exc


_PREFERRED_MIRROR = ""
# 内置兜底公共探测源：daemon 加速源全部失效（限流/白名单/超时）时，用它们直接查 Docker Hub 公开仓库
FALLBACK_MIRRORS = ["docker.1panel.live", "dockerproxy.net"]


def get_remote_digest(
    ref: ImageRef,
    settings: dict[str, Any] | None = None,
    daemon_config: dict[str, Any] | None = None,
    auths: dict[str, tuple[str, str]] | None = None,
    timeout: int = 4,
) -> tuple[str, str]:
    """返回 (digest, 实际请求源)。Docker Hub 自动在飞牛加速源与官方源之间择优回退，并记住可用源。"""
    global _PREFERRED_MIRROR
    settings = settings or {}
    auths = auths or {}
    daemon_config = daemon_config or {}

    if ref.digest:
        return ref.digest, "pinned"

    raw_mirrors = daemon_config.get("registry-mirrors") or daemon_config.get("mirrors") or []
    mirrors = [str(m).strip().rstrip("/") for m in raw_mirrors if str(m).strip()]
    insecure_hosts = {_normalize_host(h) for h in (daemon_config.get("insecure-registries") or [])}

    if ref.registry == "docker.io":
        # registry.hub.docker.com / registry-1.docker.io 是官方入口，不是可用的匿名加速代理
        usable = [
            m for m in mirrors
            if _normalize_host(m) not in ("registry.hub.docker.com", "registry-1.docker.io", "docker.io")
        ]
        prefer_mirror = settings.get("check_via_mirror", True)
        if prefer_mirror:
            candidates = ([_PREFERRED_MIRROR] if _PREFERRED_MIRROR in usable else [])
            candidates += [m for m in usable if m != _PREFERRED_MIRROR]
            candidates += [m for m in FALLBACK_MIRRORS if m not in candidates]
            candidates.append("registry-1.docker.io")
        else:
            candidates = ["registry-1.docker.io"] + [m for m in usable if m != _PREFERRED_MIRROR]
            candidates += [m for m in FALLBACK_MIRRORS if m not in candidates]
    else:
        candidates = [ref.registry]

    errors: list[str] = []
    kinds: set[str] = set()
    tag_missing_exc: RegistryError | None = None
    for host in dict.fromkeys(candidates):
        try:
            digest = _probe_host(ref, host, auths, insecure_hosts, timeout)
            if ref.registry == "docker.io" and host != "registry-1.docker.io":
                _PREFERRED_MIRROR = host
            return digest, host
        except RegistryError as exc:
            kinds.add(exc.kind)
            if exc.kind == "tag_missing" and tag_missing_exc is None:
                tag_missing_exc = exc
            errors.append(f"{host}: {exc.kind}({type(exc).__name__})")
        except Exception as exc:
            kinds.add("unreachable")
            errors.append(f"{host}: {type(exc).__name__}")
    if tag_missing_exc is not None:
        # 任一源确认“仓库在、标签不在”，即以该结论为准（比笼统的 not_found 更准确）
        raise tag_missing_exc
    # 分类优先级：仓库不存在 > 网络/镜像站不可达 > 仅当所有失败都是官方 registry 的 401 才报需登录
    if "not_found" in kinds:
        kind = "not_found"
    elif "unreachable" in kinds:
        kind = "unreachable"
    elif "blocked" in kinds:
        kind = "blocked"
    elif "auth" in kinds:
        kind = "auth"
    else:
        kind = "unreachable"
    raise RegistryError("远端检测全部失败 (" + "; ".join(errors[:3]) + ")", kind=kind)


def local_digest(image_attrs: dict[str, Any], ref: ImageRef) -> str:
    """从本地镜像 RepoDigests 中提取该仓库对应的 digest。"""
    candidates = set(ref.short_repos)
    for entry in image_attrs.get("RepoDigests") or []:
        if "@" not in entry:
            continue
        name, digest = entry.rsplit("@", 1)
        if name in candidates:
            return digest
    return ""


def pull_target(ref: ImageRef, settings: dict[str, Any]) -> tuple[str, str]:
    """返回给 Docker daemon 的 (repository, tag)，保留非 Docker Hub 仓库域名，按设置可加加速前缀。"""
    prefix = (settings.get("pull_prefix") or "").strip().rstrip("/")
    origin = ref.repository if ref.registry == "docker.io" else f"{ref.registry}/{ref.repository}"
    if not prefix:
        return origin, ref.tag
    prefix_registries = set(settings.get("pull_prefix_registries") or [])
    if ref.registry == "docker.io" or ref.registry not in prefix_registries:
        return origin, ref.tag
    if "://" in prefix:
        prefix = urlparse(prefix).netloc
    # 透明代理加速站约定：<mirror>/<原域名>/<原路径>
    return f"{prefix}/{origin}", ref.tag
