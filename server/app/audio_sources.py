"""LX audio-source script validation and restricted import.

Scripts are stored and handed to logged-in clients, which execute them in
the iOS LX runtime. The server never executes a script, never logs script
content, and only imports from one pinned raw.githubusercontent.com path.
"""
import re
from urllib.parse import unquote, urlsplit

import httpx
from fastapi import HTTPException

# Matches CustomSourceStore.maximumScriptSize on the client.
MAX_SCRIPT_BYTES = 5 * 1024 * 1024
IMPORT_HOST = "raw.githubusercontent.com"
IMPORT_PATH_PREFIX = "/pdone/lx-music-source/"
IMPORT_TIMEOUT = httpx.Timeout(15.0, connect=5.0)


class ScriptError(ValueError):
    """Validation/import failure with a client-safe message (no script echo)."""

    def __init__(self, message, status=422):
        super().__init__(message)
        self.status = status

    def http(self):
        return HTTPException(self.status, str(self))


def parse_header(script):
    """Read @name/@version etc. from the leading /* */ block, like the client."""
    start = script.find("/*")
    if start < 0 or script[:start].strip():
        return {}
    end = script.find("*/", start + 2)
    if end < 0:
        return {}
    fields = {}
    for line in script[start + 2:end].splitlines():
        trimmed = line.strip("* \t!")
        if not trimmed.startswith("@"):
            continue
        parts = trimmed[1:].split(None, 1)
        if not parts or parts[0] in fields:
            continue
        fields[parts[0]] = parts[1].strip() if len(parts) > 1 else ""
    return fields


def clean_name(value):
    # Single line, no control characters: names land in audit targets and UI.
    return re.sub(r"[\x00-\x1f\x7f]+", " ", value).strip()[:200]


def validate_script(script, name=None, fallback_name=None):
    """Static checks only; returns {name, version, bytes}. Never executes JS."""
    if not isinstance(script, str) or not script.strip():
        raise ScriptError("脚本为空")
    try:
        size = len(script.encode("utf-8"))
    except UnicodeEncodeError:
        raise ScriptError("脚本不是有效的 UTF-8 文本")
    if size > MAX_SCRIPT_BYTES:
        raise ScriptError("脚本超过 5 MB")
    if "musicUrl" not in script or not any(
            marker in script for marker in ("inited", "EVENT_NAMES", "lx.on")):
        raise ScriptError("不是有效的 LX 音源脚本（缺少 musicUrl 或初始化标记）")
    header = parse_header(script)
    resolved = clean_name(name or "") or clean_name(header.get("name", "")) \
        or clean_name(fallback_name or "")
    if not resolved:
        raise ScriptError("无法从脚本头部解析音源名称，请填写名称")
    version = re.sub(r"[\x00-\x1f\x7f]+", " ", header.get("version", "")).strip()[:64]
    return {"name": resolved, "version": version, "bytes": size}


def validate_import_url(url):
    """Only https://raw.githubusercontent.com/pdone/lx-music-source/**.js."""
    if not isinstance(url, str):
        raise ScriptError("导入地址无效")
    value = url.strip()
    if (not value or len(value) > 2048 or "?" in value
            or "#" in value or "\\" in value
            or any(ord(ch) <= 0x20 or ord(ch) == 0x7f for ch in value)):
        raise ScriptError("导入地址无效")
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        raise ScriptError("导入地址无效")
    if (parts.scheme != "https" or parts.hostname != IMPORT_HOST
            or parts.netloc != IMPORT_HOST or parts.username or parts.password
            or port is not None or parts.query or parts.fragment):
        raise ScriptError("只允许导入 pdone/lx-music-source 的 Raw 地址")
    # Decode repeatedly so %2e%2e / double-encoding cannot hide traversal,
    # then validate the decoded path (the fetched URL stays the original).
    path = parts.path
    for _ in range(4):
        decoded = unquote(path)
        if decoded == path:
            break
        path = decoded
    segments = path.split("/")
    if (not path.startswith(IMPORT_PATH_PREFIX) or not path.endswith(".js")
            or len(path) <= len(IMPORT_PATH_PREFIX) + len(".js")
            or ".." in segments or "." in segments or "" in segments[1:-1]
            or "\\" in path or "?" in path or "#" in path
            or any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in path)):
        raise ScriptError("只允许导入 pdone/lx-music-source 仓库内的 .js 文件")
    return value


def _http_client():
    # Redirects are refused outright: a 3xx must never bounce the fetch to
    # another host/path than the one that passed validate_import_url.
    return httpx.Client(follow_redirects=False, trust_env=False, timeout=IMPORT_TIMEOUT,
                        headers={"Accept": "text/plain",
                                 "User-Agent": "imun-server audio-source import"})


def fetch_import_script(url):
    """Download a validated import URL. Module-level so tests can mock it."""
    chunks, total = [], 0
    try:
        with _http_client() as client:
            with client.stream("GET", url) as response:
                if 300 <= response.status_code < 400:
                    raise ScriptError("导入地址发生重定向，已拒绝")
                if response.status_code != 200:
                    raise ScriptError(
                        f"下载音源失败（HTTP {response.status_code}）", status=502)
                for chunk in response.iter_bytes(64 * 1024):
                    total += len(chunk)
                    if total > MAX_SCRIPT_BYTES:
                        raise ScriptError("脚本超过 5 MB")
                    chunks.append(chunk)
    except ScriptError:
        raise
    except httpx.HTTPError:
        raise ScriptError("下载音源失败，请稍后重试", status=502)
    try:
        text = b"".join(chunks).decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ScriptError("脚本不是有效的 UTF-8 文本")
    return text


def serialize(source, admin=False):
    item = {
        "id": source.id,
        "name": source.name,
        "version": source.version or "",
        "script": source.script,
        "enabled": bool(source.enabled),
        "source_url": source.source_url or "",
        "updated_at": source.updated_at.isoformat() + "Z",
    }
    if admin:
        item["created_at"] = source.created_at.isoformat() + "Z"
    return item
