"""Shared, lazy configuration for the two WeChat read-only skills."""

from __future__ import annotations

import json
import os
from pathlib import Path, PurePosixPath
import subprocess
import tomllib
from urllib.parse import urlsplit


PREFIX = "WECHAT_LINUX_CONTAINER_"
DEFAULT_CONTAINER = "wechat-linux-container"
DEFAULT_URL = "http://127.0.0.1:8899"
API_PORT = "8899/tcp"
CONFIG_PATH = "/home/wechat/config.toml"
DATA_MOUNTS = {"/home/wechat/.xwechat", "/home/wechat/Documents"}


class WeChatConfigError(RuntimeError):
    pass


def _docker(args: list[str], *, optional: bool = False) -> bytes | None:
    try:
        result = subprocess.run(
            ["docker", *args], capture_output=True, timeout=15, check=False)
    except (OSError, subprocess.TimeoutExpired):
        if optional:
            return None
        raise WeChatConfigError("无法访问 Docker，请检查安装、权限及当前 context") from None
    if result.returncode:
        if optional:
            return None
        raise WeChatConfigError("无法读取微信模块容器，请检查容器是否运行及 Docker 权限")
    return result.stdout


def _json(raw: bytes) -> list[dict]:
    try:
        value = json.loads(raw)
        if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
            raise ValueError
        return value
    except (ValueError, UnicodeError):
        raise WeChatConfigError("Docker 返回的容器信息无效") from None


def _read_token(raw: bytes, *, source: str) -> str:
    try:
        value = tomllib.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError):
        raise WeChatConfigError(f"{source} 不是有效的 TOML 配置") from None
    api = value.get("api")
    token = api.get("token") if isinstance(api, dict) else None
    if not isinstance(token, str) or not token:
        raise WeChatConfigError(f"{source} 中缺少有效的 [api] token")
    return _validate_token(token)


def _validate_token(token: str) -> str:
    if any(char in token for char in "\r\n"):
        raise WeChatConfigError(f"{PREFIX}TOKEN 含无效换行符")
    return token


def _validate_url(url: str) -> str:
    url = url.rstrip("/")
    try:
        parsed = urlsplit(url)
        _ = parsed.port
        if (parsed.scheme not in ("http", "https") or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or parsed.query or parsed.fragment or any(char.isspace() for char in url)):
            raise ValueError
    except ValueError:
        raise WeChatConfigError(
            f"{PREFIX}BASE_URL 必须是 HTTP(S) 地址，不含用户信息、查询参数或片段") from None
    return url


def _is_wechat_container(info: dict) -> bool:
    if info.get("Name", "").lstrip("/") == DEFAULT_CONTAINER:
        return True
    ports = set(info.get("Config", {}).get("ExposedPorts") or {})
    ports.update(info.get("NetworkSettings", {}).get("Ports") or {})
    mounts = {item.get("Destination") for item in info.get("Mounts", [])}
    return API_PORT in ports and bool(mounts & DATA_MOUNTS)


def _local_docker() -> bool:
    """Published loopback ports belong to the daemon host, not necessarily this host."""
    endpoint = "" if os.environ.get("DOCKER_CONTEXT") else os.environ.get("DOCKER_HOST", "")
    if not endpoint:
        raw = _docker(["context", "inspect", "--format", "{{.Endpoints.docker.Host}}"], optional=True)
        if raw is None:
            return False
        endpoint = raw.decode("utf-8", errors="replace").strip()
    return endpoint.startswith(("unix://", "npipe://"))


class WeChatContainerRuntime:
    def __init__(self):
        self.env = os.environ
        self._info: dict | None = None
        self._discovered = False

    def _discover(self, *, required: bool) -> dict | None:
        if not self._discovered:
            selected = self.env.get(PREFIX + "CONTAINER", "").strip()
            if selected:
                if selected.startswith("-") or any(char.isspace() for char in selected):
                    raise WeChatConfigError(f"{PREFIX}CONTAINER 必须是单个容器名或 ID")
                raw = _docker(["inspect", "--type", "container", selected])
                candidates = _json(raw)
                if len(candidates) != 1 or not candidates[0].get("State", {}).get("Running"):
                    raise WeChatConfigError("指定的微信模块容器未运行")
            else:
                raw = _docker(["ps", "--quiet"], optional=not required)
                ids = raw.decode("utf-8").split() if raw else []
                raw = _docker(["inspect", *ids]) if ids else None
                candidates = [
                    item for item in (_json(raw) if raw else [])
                    if item.get("State", {}).get("Running") and _is_wechat_container(item)
                ]
            if len(candidates) > 1:
                raise WeChatConfigError(f"发现多个微信模块容器，请设置 {PREFIX}CONTAINER 明确选择")
            self._info = candidates[0] if candidates else None
            self._discovered = True
        if required and not self._info:
            raise WeChatConfigError(f"未发现运行中的微信模块容器；请启动容器或设置 {PREFIX}CONTAINER")
        return self._info

    def container_name(self) -> str:
        info = self._discover(required=True)
        return info["Id"]

    def _published_url(self, info: dict) -> str:
        if not _local_docker():
            raise WeChatConfigError(f"远程 Docker 无法推断本机可达地址，请设置 {PREFIX}BASE_URL")
        bindings = (info.get("NetworkSettings", {}).get("Ports") or {}).get(API_PORT) or []
        for preferred in ("127.0.0.1", "0.0.0.0", "::1", "::"):
            for binding in bindings:
                if binding.get("HostIp") == preferred and binding.get("HostPort", "").isdigit():
                    host = "[::1]" if ":" in preferred else "127.0.0.1"
                    return f"http://{host}:{binding['HostPort']}"
        if info.get("HostConfig", {}).get("NetworkMode") == "host":
            return DEFAULT_URL
        raise WeChatConfigError(f"微信模块 API 没有可用的本机端口映射，请设置 {PREFIX}BASE_URL")

    def _container_token(self, info: dict) -> str:
        mounts = info.get("Mounts", [])
        paths = [item["Destination"] for item in mounts
                 if PurePosixPath(item.get("Destination", "")).name == "config.toml"]
        paths.append(CONFIG_PATH)
        # Older deployments mount an application directory instead of the TOML file.
        for item in mounts:
            dest = item.get("Destination", "").rstrip("/")
            if dest.startswith("/home/wechat/") and dest not in DATA_MOUNTS and not PurePosixPath(dest).suffix:
                paths.append(dest + "/config.toml")
        for path in dict.fromkeys(paths):
            raw = _docker(["exec", info["Id"], "cat", path], optional=True)
            if raw is not None:
                return _read_token(raw, source="微信模块配置")
        raise WeChatConfigError(
            f"无法自动读取微信模块配置，请设置 {PREFIX}TOKEN 或 {PREFIX}CONFIG")

    def api_config(self, *, require_token: bool = True) -> tuple[str, str]:
        explicit_url = self.env.get(PREFIX + "BASE_URL", "")
        url = _validate_url(explicit_url) if explicit_url else ""
        token = self.env.get(PREFIX + "TOKEN", "")
        config = self.env.get(PREFIX + "CONFIG", "")
        if token:
            token = _validate_token(token)
        elif config:
            try:
                raw = Path(config).expanduser().read_bytes()
            except (OSError, ValueError):
                raise WeChatConfigError(f"无法读取 {PREFIX}CONFIG 指定的 TOML 配置") from None
            token = _read_token(raw, source=PREFIX + "CONFIG")

        if not url or (require_token and not token):
            info = self._discover(required=False)
            if not url:
                url = self._published_url(info) if info else DEFAULT_URL
            if require_token and not token and info:
                # Do not forward auto-discovered local credentials to an unrelated URL.
                if explicit_url and url != self._published_url(info):
                    raise WeChatConfigError(f"自定义 API 地址请显式设置 {PREFIX}TOKEN 或 {PREFIX}CONFIG")
                token = self._container_token(info)
        if require_token and not token:
            raise WeChatConfigError(
                f"未发现微信模块 API 凭据，请设置 {PREFIX}TOKEN 或 {PREFIX}CONFIG")
        return url, token
