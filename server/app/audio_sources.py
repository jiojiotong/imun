"""LX audio-source script validation and restricted import.

Scripts are stored and handed to logged-in clients, which execute them in
the iOS LX runtime; the server also executes them in isolated Node
workers for /v1/me/resolve (see lx_runtime.py), forwarding their
lx.request calls through probe_request below. Script content is never
logged. Imports come from raw.githubusercontent.com (any public
GitHub repository the admin picks) or from an https script direct link on
any public host, fetched behind the SSRF guard below.
"""
import hashlib
import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from urllib.parse import parse_qs, quote, unquote, urlsplit

import httpx
from fastapi import HTTPException

# Matches CustomSourceStore.maximumScriptSize on the client.
MAX_SCRIPT_BYTES = 5 * 1024 * 1024
IMPORT_HOST = "raw.githubusercontent.com"
IMPORT_TIMEOUT = httpx.Timeout(15.0, connect=5.0)


class ScriptError(ValueError):
    """Validation/import failure with a client-safe message (no script echo)."""

    def __init__(self, message, status=422, kind=None):
        super().__init__(message)
        self.status = status
        # Definitive-vs-transient classification for probe_media:
        # "dead" failures (NXDOMAIN, refused, bad cert, redirect
        # loop) must never become the race's unconfirmed fallback;
        # "network"/"timeout" may still play on the phone.
        self.kind = kind

    def http(self):
        return HTTPException(self.status, str(self))


def parse_header(script):
    """Read @name/@version etc. from the leading /* */ block, like the client."""
    # A pasted script may carry a BOM (fetched ones are utf-8-sig
    # decoded); it is not whitespace, so it used to hide the header
    # and the name fell back to "please fill in a name".
    script = script.lstrip("\ufeff")
    # A shebang or // banner lines before the header block hid
    # it entirely (the prefix was not whitespace).
    lines = script.split("\n")
    while lines and (lines[0].startswith("#!")
                     or lines[0].strip().startswith("//")):
        lines.pop(0)
    script = "\n".join(lines)
    start = script.find("/*")
    if start < 0 or script[:start].strip():
        return {}
    end = script.find("*/", start + 2)
    if end < 0:
        return {}
    fields = {}
    for line in script[start + 2:end].splitlines():
        # Strip the comment frame from the LEFT only: stripping
        # "*!" from both ends ate a trailing "!" or "*" that
        # belonged to the value (@name Foo! read as "Foo", a
        # homepage ending in * lost it). A one-line header's
        # closing frame is already excluded by `end` above.
        trimmed = line.lstrip("* \t!").rstrip()
        if not trimmed.startswith("@"):
            continue
        parts = trimmed[1:].split(None, 1)
        if not parts:
            continue
        # "@name: Foo" and "@Name Foo" are the same declaration
        # spelled the way other LX hosts accept; keying them
        # literally hid the name and demanded a manual one.
        key = parts[0].rstrip(":").lower()
        if not key or key in fields:
            continue
        value = parts[1].strip() if len(parts) > 1 else ""
        if value.startswith(":"):
            value = value[1:].strip()
        fields[key] = value
    return fields


def clean_name(value):
    # Single line, no control characters: names land in audit targets and UI.
    if not isinstance(value, str):
        return ""
    return re.sub(r"[\x00-\x1f\x7f]+", " ", value).strip()[:200]


_NAME_VERSION_SUFFIX = re.compile(
    r"[\s_\-·.]*[\(\[【（]?\s*[vV]?\d+(?:\.\d+){1,3}"
    r"(?:[-+][0-9A-Za-z.]+)?\s*[\)\]】）]?\s*$"
    r"|[\s_\-·.]+[vV]\d+\s*$")


def name_without_version(name):
    """Name with a trailing version suffix stripped.

    Some authors bake the version into @name （墨澜音乐源
    v2.4.0): every release then reads as a different source
    -- auto-update refused the rename, and a re-import
    created a second row instead of upgrading (dig
    round 8). Only a trailing dotted version (or a
    separated vN) strips; the base must keep a non-digit,
    so a name that IS a version never collapses to empty.
    """
    text = str(name or "").strip()
    stripped = _NAME_VERSION_SUFFIX.sub("", text).strip(
        " \t_-·.")
    if stripped and any(not ch.isdigit() for ch in stripped):
        return stripped
    return text


def names_match_modulo_version(left, right):
    """Same source name, ignoring a baked-in version suffix."""
    a = name_without_version(left).casefold()
    b = name_without_version(right).casefold()
    return bool(a) and a == b


def source_origin_label(source_url):
    """Host-only origin label for the admin list.

    The stored URL can carry a panel key in its path/query;
    the list shows where a source came from, never the
    credential-bearing address (dig round 8). GitHub raw
    reads as GitHub; a panel direct link shows host:port.
    """
    url = str(source_url or "").strip()
    if not url:
        return ""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        port = parts.port
    except ValueError:
        return ""
    if not host:
        return ""
    if host == IMPORT_HOST:
        return "GitHub"
    return f"{host}:{port}" if port else host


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
    # Either marker passes the static gate: obfuscated sources hide the
    # musicUrl literal behind encoding but still register via lx.on/inited,
    # and the liveness probe is what actually proves a source works.
    if "musicUrl" not in script and not any(
            marker in script for marker in ("inited", "EVENT_NAMES", "lx.on")):
        raise ScriptError("不是有效的 LX 音源脚本（没有 musicUrl，也没有初始化标记）")
    header = parse_header(script)
    resolved = clean_name(name or "") or clean_name(header.get("name", "")) \
        or clean_name(fallback_name or "")
    if not resolved:
        raise ScriptError("无法从脚本头部解析音源名称，请填写名称")
    version = re.sub(r"[\x00-\x1f\x7f]+", " ", header.get("version", "")).strip()[:64]
    return {"name": resolved, "version": version, "bytes": size}


# GitHub owner/repository names: alphanumerics plus - _ . , never "..".
_REPO_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _valid_repo_segment(segment, allow_dot_start=False):
    # Repository names may start with a dot (the canonical
    # owner/.github repo); owner names may not. The old single
    # rule refused importing from .github at all.
    if allow_dot_start and segment.startswith("."):
        segment = segment[1:]
        if not segment:
            return False
    return (bool(segment) and len(segment) <= 100 and ".." not in segment
            and not segment.endswith(".") and bool(_REPO_SEGMENT.match(segment)))


def validate_import_url(url):
    """Only https://raw.githubusercontent.com/<owner>/<repo>/<ref>/<path>.js."""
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
            or parts.netloc.lower() != IMPORT_HOST
            or parts.username or parts.password
            or port is not None or parts.query or parts.fragment):
        raise ScriptError("只允许导入 GitHub 仓库的 Raw 地址")
    # Decode repeatedly so %2e%2e / double-encoding cannot hide traversal,
    # then validate the decoded path (the fetched URL stays the original).
    path = parts.path
    for _ in range(4):
        decoded = unquote(path)
        if decoded == path:
            break
        path = decoded
    segments = path.split("/")[1:]
    if (len(segments) < 4 or not path.lower().endswith(".js")
            or segments[-1].lower() == ".js"
            or not _valid_repo_segment(segments[0])
            or not _valid_repo_segment(segments[1],
                                       allow_dot_start=True)
            or ".." in segments or "." in segments or "" in segments
            or "\\" in path or "?" in path or "#" in path
            or any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in path)):
        raise ScriptError("只允许导入 GitHub 仓库内的 .js 文件")
    return value


def _http_client():
    # Redirects are refused outright: a 3xx must never bounce the fetch to
    # another host/path than the one that passed validate_import_url.
    return httpx.Client(follow_redirects=False, trust_env=False, timeout=IMPORT_TIMEOUT,
                        transport=_pinned_transport(),
                        headers={"Accept": "text/plain",
                                 "User-Agent": "imun-server audio-source import"})


def fetch_import_script(url):
    """Download a validated import URL. Module-level so tests can mock it."""
    chunks, total = [], 0
    deadline = time.monotonic() + IMPORT_TIMEOUT.read
    try:
        with _http_client() as client:
            with client.stream("GET", url) as response:
                if 300 <= response.status_code < 400:
                    raise ScriptError("导入地址发生重定向，已拒绝")
                if response.status_code != 200:
                    # Name the real upstream status: a missing file is a
                    # 404, not a generic gateway failure.
                    code = response.status_code
                    if code == 404:
                        raise ScriptError(
                            "下载音源失败：文件不存在（HTTP 404），请检查 Raw 地址",
                            status=404)
                    if code in (403, 429):
                        raise ScriptError(
                            f"下载音源失败：GitHub 限流或拒绝访问（HTTP {code}），"
                            "请稍等几分钟再试", status=502)
                    if code >= 500:
                        raise ScriptError(
                            f"下载音源失败：GitHub 上游错误（HTTP {code}），"
                            "请稍后重试", status=502)
                    raise ScriptError(
                        f"下载音源失败（HTTP {code}）", status=502)
                _watchdog, _fired = _arm_deadline_watchdog(
                    response, deadline)
                try:
                    for chunk in response.iter_bytes(64 * 1024):
                        if _fired["hit"] or \
                                time.monotonic() > deadline:
                            raise ScriptError(
                                "下载音源超时，请稍后重试",
                                status=502)
                        total += len(chunk)
                        if total > MAX_SCRIPT_BYTES:
                            raise ScriptError("脚本超过 5 MB")
                        chunks.append(chunk)
                except httpx.HTTPError:
                    if _fired["hit"]:
                        raise ScriptError(
                            "下载音源超时，请稍后重试",
                            status=502)
                    raise
                finally:
                    if _watchdog is not None:
                        _watchdog.cancel()
    except ScriptError:
        raise
    except httpx.HTTPError:
        raise ScriptError("下载音源失败，请稍后重试", status=502)
    try:
        text = b"".join(chunks).decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ScriptError("脚本不是有效的 UTF-8 文本")
    return text


# --- Script direct links: any https public URL serving one LX script -----
# Some sources publish only a direct link (no GitHub repository). The admin
# pastes it into the repository box or the Raw-address page; the fetch goes
# through fetch_public, so every redirect hop is re-checked against the
# SSRF guard and must stay https. validate_script + the browser probe still
# gate storing, exactly like a repository import.

def validate_direct_script_url(url):
    """https public address only; returns the trimmed URL."""
    if not isinstance(url, str):
        raise ScriptError("脚本直链无效")
    value = url.strip()
    if not value or len(value) > 2048:
        raise ScriptError("脚本直链无效")
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        raise ScriptError("脚本直链无效")
    if parts.scheme != "https":
        raise ScriptError("脚本直链只允许 https 地址")
    if (not parts.hostname or parts.username or parts.password
            or port not in (None, 443) or parts.fragment):
        raise ScriptError("脚本直链无效")
    # SSRF: every resolved address must be global (also rejects
    # backslashes, control characters and non-standard ports).
    return validate_public_url(value)


def fetch_direct_script(url):
    """Download a validated direct link. Module-level so tests can mock it."""
    result = fetch_public(
        url, headers={"Accept": "application/javascript, text/plain, */*",
                      "User-Agent": "imun-server audio-source import"},
        max_bytes=MAX_SCRIPT_BYTES, timeout=IMPORT_TIMEOUT, https_only=True)
    code = result["status"]
    if result["truncated"] and code == 200:
        # Never store a cut-off script: over the cap is an error, not a
        # shorter source. A non-200 keeps its own verdict below: a
        # 404 page padded past the cap is still "file not found",
        # not "script too large".
        raise ScriptError("脚本超过 5 MB")
    if code != 200:
        if code == 404:
            raise ScriptError(
                "下载音源失败：文件不存在（HTTP 404），请检查脚本直链",
                status=404)
        if code in (403, 429):
            raise ScriptError(
                f"下载音源失败：对方限流或拒绝访问（HTTP {code}），"
                "请稍等几分钟再试", status=502)
        if code >= 500:
            raise ScriptError(
                f"下载音源失败：对方服务器错误（HTTP {code}），请稍后重试",
                status=502)
        raise ScriptError(f"下载音源失败（HTTP {code}）", status=502)
    try:
        return result["body"].decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ScriptError("脚本不是有效的 UTF-8 文本")


def fetch_script_url(url):
    """(canonical_url, script) for a Raw address or an https direct link.

    raw.githubusercontent.com keeps the strict repository-file guard (no
    query strings, no traversal, redirects refused); every other host is a
    direct link behind the SSRF guard."""
    if not isinstance(url, str) or not url.strip():
        raise ScriptError("导入地址无效")
    value = url.strip()
    try:
        host = urlsplit(value).hostname
    except ValueError:
        host = None
    if host == IMPORT_HOST:
        canonical = validate_import_url(value)
        return canonical, fetch_import_script(canonical)
    canonical = validate_direct_script_url(value)
    return canonical, fetch_direct_script(canonical)


def fetch_update_script(url):
    """(canonical_url, script) for re-fetching a STORED source_url.

    Auto-update only ever re-reads an address the admin already
    stored on a source row, so one narrow exception to the
    https-only direct-link rule is safe here: an http address
    whose exact host:port is on _PANEL_PORT_ALLOWLIST (the Hei
    Music panel, which serves its frequently-updated script
    only over http on :5000). The public-IP SSRF check still
    applies, redirects must stay on that same host:port, and
    every other http / non-standard-port address is refused
    exactly as before -- this is not a general relaxation.
    """
    if not isinstance(url, str) or not url.strip():
        raise ScriptError("导入地址无效")
    value = url.strip()
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        raise ScriptError("脚本直链无效")
    if parts.scheme == "https":
        return fetch_script_url(value)
    if (parts.scheme != "http" or not parts.hostname
            or parts.username or parts.password or parts.fragment
            or (parts.hostname, port) not in _PANEL_PORT_ALLOWLIST):
        raise ScriptError("脚本直链只允许 https 地址")
    # Purpose-scoped panel allowance: only re-fetching a stored
    # source_url (this function) may reach the panel host:port;
    # the generic SSRF guard no longer waves it through for
    # every caller/script (see _panel_request_allowed).
    canonical = validate_public_url(value, allow_panel=True)
    result = fetch_public(
        canonical,
        headers={"Accept": "application/javascript, text/plain, */*",
                 "User-Agent": "imun-server audio-source update"},
        max_bytes=MAX_SCRIPT_BYTES, timeout=IMPORT_TIMEOUT,
        allow_panel=True,
        redirect_pin=(parts.hostname, port))
    final = urlsplit(result["url"])
    if (final.hostname, final.port) != (parts.hostname, port):
        raise ScriptError("脚本直链重定向到其他地址，已拒绝")
    code = result["status"]
    if result["truncated"] and code == 200:
        raise ScriptError("脚本超过 5 MB")
    if code != 200:
        raise ScriptError(f"下载音源失败（HTTP {code}）", status=502)
    try:
        return canonical, result["body"].decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ScriptError("脚本不是有效的 UTF-8 文本")


# --- Repository browsing: fill in the repo address, pick a source to import ---
# Any public GitHub repository the admin names. The listing comes from the
# GitHub API (repo info for the default branch, then git trees); importing a
# picked entry still goes through validate_import_url + fetch_import_script.

EXAMPLE_REPO = "pdone/lx-music-source"
EXAMPLE_REPO_URL = "https://github.com/" + EXAMPLE_REPO
REPO_API_MAX_BYTES = 2 * 1024 * 1024
REPO_CACHE_SECONDS = 600
# Directories that never hold importable sources.
REPO_SKIP_DIRS = {"tests", "archive", ".github"}
_repo_cache = {}


def parse_repo_address(value):
    """Accept a github.com repo URL or owner/repo shorthand; return owner/repo."""
    hint = ("仓库地址无效，请填写 GitHub 仓库地址（如 " + EXAMPLE_REPO_URL
            + "）或 https 脚本直链")
    if not isinstance(value, str):
        raise ScriptError(hint)
    text = value.strip()
    if (not text or len(text) > 512 or "\\" in text
            or any(ord(ch) <= 0x20 or ord(ch) == 0x7f for ch in text)):
        raise ScriptError(hint)
    if "://" in text:
        try:
            parts = urlsplit(text)
            port = parts.port
        except ValueError:
            raise ScriptError(hint)
        if (parts.scheme != "https" or parts.hostname not in ("github.com", "www.github.com")
                or parts.username or parts.password or port is not None
                or parts.query or parts.fragment):
            raise ScriptError(hint)
        path = parts.path
    else:
        path = "/" + text
    segments = [seg for seg in path.split("/") if seg]
    # The address bar on a repo page often reads
    # github.com/owner/repo/tree/<branch>/... -- that is the
    # same repository, not an invalid address.
    if len(segments) >= 4 and segments[2] == "tree":
        segments = segments[:2]
    if len(segments) == 2 and segments[1].endswith(".git"):
        segments[1] = segments[1][:-4]
    if (len(segments) != 2
            or not _valid_repo_segment(segments[0])
            or not _valid_repo_segment(segments[1],
                                       allow_dot_start=True)):
        raise ScriptError(hint)
    return segments[0] + "/" + segments[1]


def _repo_http_client():
    return httpx.Client(follow_redirects=False, trust_env=False, timeout=IMPORT_TIMEOUT,
                        transport=_pinned_transport(),
                        headers={"Accept": "application/vnd.github+json",
                                 "User-Agent": "imun-server audio-source import"})


def _github_json(url, deadline=None):
    """GET one api.github.com URL as JSON. Redirects are refused outright."""
    chunks, total = [], 0
    if deadline is None:
        deadline = time.monotonic() + IMPORT_TIMEOUT.read
    try:
        with _repo_http_client() as client:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ScriptError("读取仓库列表超时，请稍后重试",
                                  status=502)
            with client.stream(
                    "GET", url,
                    timeout=httpx.Timeout(
                        remaining,
                        connect=min(5.0, remaining))) as response:
                if 300 <= response.status_code < 400:
                    raise ScriptError("GitHub 接口发生重定向，已拒绝", status=502)
                if response.status_code in (403, 429):
                    raise ScriptError(
                        "GitHub 接口请求太频繁（速率限制），请稍等几分钟再点「列出音源」",
                        status=502)
                if response.status_code == 404:
                    raise ScriptError("仓库不存在或不是公开仓库", status=404)
                if response.status_code != 200:
                    raise ScriptError(
                        f"读取仓库列表失败（HTTP {response.status_code}）", status=502)
                _watchdog, _fired = _arm_deadline_watchdog(
                    response, deadline)
                try:
                    for chunk in response.iter_bytes(64 * 1024):
                        if _fired["hit"] or \
                                time.monotonic() > deadline:
                            raise ScriptError(
                                "读取仓库列表超时，请稍后重试",
                                status=502)
                        total += len(chunk)
                        if total > REPO_API_MAX_BYTES:
                            raise ScriptError(
                                "仓库列表过大，已拒绝",
                                status=502)
                        chunks.append(chunk)
                except httpx.HTTPError:
                    if _fired["hit"]:
                        raise ScriptError(
                            "读取仓库列表超时，请稍后重试",
                            status=502)
                    raise
                finally:
                    if _watchdog is not None:
                        _watchdog.cancel()
    except ScriptError:
        raise
    except httpx.HTTPError:
        raise ScriptError("读取仓库列表失败，请稍后重试", status=502)
    try:
        data = json.loads(b"".join(chunks).decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise ScriptError("仓库列表返回异常，请稍后重试", status=502)
    if not isinstance(data, dict):
        raise ScriptError("仓库列表返回异常，请稍后重试", status=502)
    return data


def fetch_repo_tree(repo):
    """(default_branch, tree) for a public repo via api.github.com. Mockable."""
    # Two serial GitHub calls share one 20s budget: each used to
    # get its own 15s inactivity allowance.
    deadline = time.monotonic() + 20
    info = _github_json("https://api.github.com/repos/" + repo,
                        deadline=deadline)
    branch = info.get("default_branch")
    if (not isinstance(branch, str) or not branch or len(branch) > 255
            or "\\" in branch or branch.startswith(("/", "."))
            or branch.endswith(("/", "."))
            or ".." in branch.split("/")
            or any(ord(ch) <= 0x20 or ord(ch) == 0x7f for ch in branch)):
        raise ScriptError("仓库列表返回异常，请稍后重试", status=502)
    data = _github_json("https://api.github.com/repos/" + repo + "/git/trees/"
                        + quote(branch, safe="") + "?recursive=1",
                        deadline=deadline)
    tree = data.get("tree")
    if not isinstance(tree, list):
        raise ScriptError("仓库列表返回异常，请稍后重试", status=502)
    if data.get("truncated"):
        # GitHub caps recursive trees; a truncated listing presented
        # as complete hid every source past the cap ("没有可导入的
        # 音源" for a repo that has them). Refuse with the real
        # reason instead of listing a silent subset.
        raise ScriptError(
            "仓库文件太多，GitHub 返回的列表不完整，无法列全音源；"
            "请改用脚本直链导入", status=502)
    return branch, tree


def repo_items_from_tree(tree, repo, branch):
    """Filter tree entries to importable .js sources, latest first."""
    items = []
    for entry in tree:
        if not isinstance(entry, dict) or entry.get("type") != "blob":
            continue
        path = entry.get("path")
        if not isinstance(path, str) or not path.lower().endswith(".js"):
            continue
        segments = path.split("/")
        if ((len(segments) > 1 and segments[0] in REPO_SKIP_DIRS)
                or any(seg in ("", ".", "..") for seg in segments)
                or "\\" in path
                or any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in path)):
            continue
        filename = segments[-1]
        if filename.lower() == ".js":
            continue
        size = entry.get("size")
        if isinstance(size, int) and size > MAX_SCRIPT_BYTES:
            # Listed as importable, then refused at fetch time
            # for exceeding the 5MB cap the tree already knew.
            continue
        latest = filename == "latest.js"
        root = len(segments) == 1
        url = ("https://" + IMPORT_HOST + "/" + repo + "/"
               + "/".join(quote(seg, safe="") for seg in branch.split("/"))
               + "/" + "/".join(quote(seg, safe="") for seg in segments))
        # The generated URL must pass the same guard as a hand-typed import.
        try:
            validate_import_url(url)
        except ScriptError:
            continue
        items.append({
            "name": filename[:-3] if root else segments[0],
            "path": path,
            "url": url,
            "latest": latest,
            "version": "" if latest else filename[:-3],
            # Git blob SHA from the tree: lets the console mark the exact
            # same script as imported even under a different file name.
            # Only a well-formed blob SHA may act as an identity
            # signal; anything else from the tree is dropped
            # rather than cached/echoed at arbitrary length.
            "sha": entry["sha"] if isinstance(entry.get("sha"), str)
            and re.fullmatch(r"[0-9a-f]{40}", entry["sha"]) else "",
            "_tier": 0 if latest else (1 if root else 2),
        })
    # Latest of each source first, then root-level files, then older versions.
    items.sort(key=lambda item: (item["_tier"], item["name"].lower(),
                                 item["path"].lower()))
    for item in items:
        del item["_tier"]
    return items


_repo_cache_lock = threading.Lock()


_repo_flights = {}


def repo_source_list(repo):
    """Cached listing per repo so repeated clicks stay under the rate limit.

    Single-flight per repo: concurrent cache misses (two console
    windows, a double-click) used to each fire the two GitHub API
    calls, burning the unauthenticated rate budget the cache
    exists to protect. Waiters share the leader's outcome --
    including its failure -- but failures are not cached: the next
    click after a failure retries for real."""
    key = repo.lower()
    while True:
        with _repo_cache_lock:
            cached = _repo_cache.get(key)
            if (cached is not None
                    and time.monotonic() - cached["at"]
                    < REPO_CACHE_SECONDS):
                return [dict(item) for item in cached["items"]]
            flight = _repo_flights.get(key)
            if flight is None:
                flight = {"event": threading.Event(), "items": None,
                          "error": None}
                _repo_flights[key] = flight
                leader = True
            else:
                leader = False
        if not leader:
            if not flight["event"].wait(30):
                raise ScriptError("读取仓库列表超时，请稍后重试",
                                  status=502)
            if flight["error"] is not None:
                raise ScriptError(flight["error"][0],
                                  status=flight["error"][1])
            if flight["items"] is not None:
                return [dict(item) for item in flight["items"]]
            continue  # leader vanished without an outcome; retry
        try:
            branch, tree = fetch_repo_tree(repo)
            items = repo_items_from_tree(tree, repo, branch)
        except ScriptError as exc:
            flight["error"] = (str(exc), exc.status)
            raise
        except BaseException:
            flight["error"] = ("读取仓库列表失败，请稍后重试", 502)
            raise
        else:
            with _repo_cache_lock:
                # Sync routes run in a threadpool: two listings
                # racing the eviction used to be able to pop each
                # other's entry.
                if key not in _repo_cache:
                    while len(_repo_cache) >= 64:
                        _repo_cache.pop(next(iter(_repo_cache)), None)
                _repo_cache[key] = {"at": time.monotonic(),
                                    "items": items}
            flight["items"] = items
            return [dict(item) for item in items]
        finally:
            with _repo_cache_lock:
                if _repo_flights.get(key) is flight:
                    del _repo_flights[key]
            flight["event"].set()


def script_sha256(script):
    return hashlib.sha256(script.encode("utf-8")).hexdigest()


def git_blob_sha(script):
    """Git blob SHA-1 of the script bytes, matching tree entry SHAs."""
    raw = script.encode("utf-8")
    return hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()


# --- Declared capabilities --------------------------------------------------
# Shape shared with the client: {"wy": {"actions": ["musicUrl", "search"],
# "qualitys": ["128k", "320k", "flac"]}, ...} or None when unknown. The
# probe sandbox reports whatever the script declares in its inited payload;
# anything outside these whitelists is dropped, never stored. Invalid input
# sanitizes to None instead of failing the import: capabilities are a label,
# not a reason to refuse a script the probe just verified.
CAPABILITY_PLATFORMS = ("wy", "tx", "kg", "kw", "mg", "qs")
CAPABILITY_ACTIONS = ("musicUrl", "search", "musicSearch", "lyric", "pic")
# Same order as the client's CustomUnblockSource.tokenOrder.
CAPABILITY_QUALITYS = ("128k", "320k", "flac", "flac24bit")


def sanitize_capabilities(value):
    """Whitelist-filter a capabilities payload; None when nothing usable."""
    if not isinstance(value, dict) or len(value) > 32:
        return None
    cleaned = {}
    for platform in CAPABILITY_PLATFORMS:
        entry = value.get(platform)
        if not isinstance(entry, dict):
            continue
        actions = entry.get("actions")
        qualitys = entry.get("qualitys")
        # Oversized lists are forged/broken, not declarations: drop the
        # field rather than scanning unbounded input.
        if not isinstance(actions, list) or len(actions) > 64:
            actions = []
        if not isinstance(qualitys, list) or len(qualitys) > 64:
            qualitys = []
        entry_cleaned = {
            "actions": [a for a in CAPABILITY_ACTIONS if a in actions],
            "qualitys": [q for q in CAPABILITY_QUALITYS if q in qualitys],
        }
        if entry_cleaned["actions"] or entry_cleaned["qualitys"]:
            cleaned[platform] = entry_cleaned
    return cleaned or None


def encode_capabilities(value):
    """Sanitized capabilities as JSON text for the column, or None."""
    cleaned = sanitize_capabilities(value)
    return json.dumps(cleaned, separators=(",", ":")) if cleaned else None


def decode_capabilities(stored):
    """Column value (JSON text or None) back to the shared shape or None.

    Stored garbage (hand-edited rows, older formats) reads as unknown
    instead of leaking an unvalidated shape to clients."""
    if isinstance(stored, dict):
        return sanitize_capabilities(stored)
    if not isinstance(stored, str) or not stored or len(stored) > 4096:
        return None
    try:
        return sanitize_capabilities(json.loads(stored))
    except ValueError:
        return None


# --- Auto-update check state (written by source_updates) -------------------
# Persisted per-source last-check outcome so the admin list can show
# it after a restart, not only in the check-updates response. The
# writer lives in source_updates (which imports this module), so the
# path + reader live here to keep serialize() free of a cycle.
UPDATE_STATE_ENV = "IMUN_SOURCE_UPDATE_STATE_FILE"
_UPDATE_STATE_DEFAULT = "/data/source-update-state.json"
_update_state_cache = {"key": None, "data": {}}
_update_state_lock = threading.Lock()


def update_state_path():
    return os.getenv(UPDATE_STATE_ENV, "").strip() \
        or _UPDATE_STATE_DEFAULT


def _iso_epoch(value):
    try:
        stamp = float(value)
    except (TypeError, ValueError):
        return None
    if stamp <= 0:
        return None
    return datetime.fromtimestamp(stamp, timezone.utc) \
        .isoformat().replace("+00:00", "Z")


def sanitize_update_message(message):
    """Update-check message safe to persist/log/show (dig round 4).

    Fetch/probe errors can embed the source_url (panel key
    included) or a bare key=value pair a script threw
    (``key=...``, ``token: ...``, ``Authorization: Bearer ...``):
    the persisted/admin-visible message keeps the reason, never
    the credential. Applied on write (source_updates) AND on
    read (last_update_check), so a state file written by an older
    build is re-sanitized before it reaches the admin list.
    """
    text = re.sub(r"https?://\S+", "<url>", str(message or ""))
    # Bare host/path?key=... shapes (no scheme) leak the same key.
    text = re.sub(r"[\w-]+(?:\.[\w-]+)+(?::\d+)?/\S+", "<url>", text)
    text = re.sub(r"(?i)\b(bearer)\s+\S+", r"\1 <redacted>", text)
    text = re.sub(
        r"(?i)\b(access[_-]?key|api[_-]?key|auth[_-]?token|"
        r"refresh[_-]?token|token|secret|password|passwd|pwd|"
        r"cookie|session|authorization|sign|key)"
        r"(\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|\S+)",
        r"\1\2<redacted>", text)
    return text[:300]


def last_update_check(source_id):
    """Sanitized last auto-update outcome for one source, or None.

    Read-only and best-effort: a missing/corrupt state file reads
    as "never checked" instead of breaking the admin list. Cached
    by (path, mtime, size) so listing every source does not
    re-parse the file per row."""
    path = update_state_path()
    try:
        stat = os.stat(path)
        key = (path, stat.st_mtime_ns, stat.st_size)
    except OSError:
        return None
    with _update_state_lock:
        if _update_state_cache["key"] != key:
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    raw = json.load(handle)
                sources = raw.get("sources") \
                    if isinstance(raw, dict) else None
                data = sources if isinstance(sources, dict) else {}
            except (OSError, ValueError):
                data = {}
            _update_state_cache.update(key=key, data=data)
        entry = _update_state_cache["data"].get(str(source_id))
    if not isinstance(entry, dict):
        return None
    status = entry.get("last_status")
    if status not in ("updated", "unchanged", "failed", "skipped"):
        return None
    try:
        failures = max(0, min(int(entry.get("consecutive_failures")
                                  or 0), 10 ** 6))
    except (TypeError, ValueError):
        failures = 0
    return {
        "checked_at": _iso_epoch(entry.get("last_check_at")),
        "status": status,
        "message": sanitize_update_message(entry.get("message")),
        "consecutive_failures": failures,
        "next_due_at": _iso_epoch(entry.get("next_due_at")),
        "version": str(entry.get("version") or "")[:64],
    }


def serialize(source, admin=False, detail=True):
    """Admin/client row shape.

    detail=False is the admin LIST shape (dig round 8):
    no script body (up to 5MB per row, every list load)
    and no source_url (panel links carry a key); the
    origin label and has_source_url carry what the list
    displays, and editing fetches the detail row on
    demand. Single-row write responses keep detail."""
    item = {
        "id": source.id,
        "name": source.name,
        "version": source.version or "",
        "enabled": bool(source.enabled),
        "capabilities": decode_capabilities(getattr(source, "capabilities", None)),
        "updated_at": source.updated_at.isoformat() + "Z",
    }
    if detail:
        item["script"] = source.script
        item["source_url"] = source.source_url or ""
    if admin:
        item["source_origin"] = source_origin_label(
            source.source_url)
        item["has_source_url"] = bool(
            (source.source_url or "").strip())
    if admin:
        item["created_at"] = source.created_at.isoformat() + "Z"
        item["script_sha256"] = script_sha256(source.script)
        item["git_blob_sha"] = git_blob_sha(source.script)
        # Admin-only: clients never see update-check internals.
        item["update_check"] = last_update_check(source.id)
    return item


# --- Import liveness probe -------------------------------------------------
# The script itself runs only in the admin's browser sandbox. The server
# fetches/stashes the exact script bytes under a one-time token, proxies the
# script's lx.request calls and Range-verifies the playback address, both
# behind SSRF guards. Nothing is stored until the probe passes (or the admin
# explicitly forces it) and the token is confirmed.

import ipaddress
import secrets
import socket
from urllib.parse import urlencode, urljoin

PROBE_TOKEN_SECONDS = 600
PROBE_REQUEST_MAX_BYTES = 2 * 1024 * 1024
PROBE_BODY_MAX_BYTES = 256 * 1024
# Head read cap: past the placeholder floor, so a truncated
# body by itself proves the file is not a placeholder clip
# even when the server declares no total size.
PROBE_MEDIA_MAX_BYTES = 384 * 1024
PROBE_TIMEOUT = httpx.Timeout(10.0, connect=5.0)
# Client parity (SourceHealthCheck / probeURL): below 96 kbps over the
# track's duration, or under 300 KB with unknown duration, is a placeholder.
PROBE_MIN_BITRATE = 96_000
PROBE_PLACEHOLDER_FLOOR = 300_000
_pending_probes = {}
# Prepare/confirm run in the sync threadpool (batch probing prepares
# two at a time): iterating the dict for expiry while another thread
# inserts raised "dictionary changed size during iteration".
_pending_probes_lock = threading.Lock()


def create_pending_probe(script, name, version, source_url, source_id=None):
    # source_id set means a re-probe of an already-imported source: confirm
    # then only refreshes that row's capabilities (bound to this exact
    # script hash) instead of importing a new row.
    now = time.monotonic()
    token = secrets.token_urlsafe(32)
    entry = {
        "script": script, "name": name, "version": version,
        "source_url": source_url, "source_id": source_id,
        "sha256": hashlib.sha256(script.encode("utf-8")).hexdigest(),
        "expires": now + PROBE_TOKEN_SECONDS,
    }
    with _pending_probes_lock:
        for old in [t for t, p in _pending_probes.items()
                    if p["expires"] < now]:
            del _pending_probes[old]
        # Each pending probe pins a whole script (up to 5MB) for
        # 10 minutes; repeated prepare clicks must not pin memory
        # without bound. Refuse the new probe explicitly instead
        # of silently evicting the oldest: an evicted token only
        # surfaced at confirm time as a confusing "探活已过期"
        # after the admin had already run the whole sandbox probe.
        if len(_pending_probes) >= 32:
            raise ScriptError(
                "待确认的探活任务太多，请先完成或等待过期后再试",
                status=429)
        _pending_probes[token] = entry
    return token


def peek_pending_probe(token):
    if not isinstance(token, str):
        return None
    with _pending_probes_lock:
        pending = _pending_probes.get(token)
    if pending is None or pending["expires"] < time.monotonic():
        return None
    return pending


def take_pending_probe(token):
    if not isinstance(token, str):
        return None
    with _pending_probes_lock:
        pending = _pending_probes.pop(token, None)
    if pending is None or pending["expires"] < time.monotonic():
        return None
    return pending


_dns_cache = {}
_dns_failures = {}
_DNS_CACHE_SECONDS = 120.0
_DNS_FAILURE_SECONDS = 30.0
# getaddrinfo has no timeout of its own: a hung resolver pinned
# the calling executor thread (resolve race / probe forward) for
# as long as the OS felt like it. Resolution runs on a small
# dedicated pool with a hard wait; the stuck thread is bounded to
# that pool instead of the caller's, and when the pool is saturated
# new lookups fail fast instead of queueing behind dead ones.
_DNS_TIMEOUT_SECONDS = 3.0
_dns_slots = threading.Semaphore(8)
_dns_lock = threading.Lock()


class _DnsBusy(OSError):
    """Resolver pool saturated; the host was never looked up.

    Distinct from a lookup failure: caching this against the
    hostname (the old behaviour) marked a healthy host failed
    for 30s because eight unrelated lookups were stuck."""


class _DnsDead(OSError):
    """The hostname definitively does not exist (NXDOMAIN).

    Distinct from a busy/timed-out resolver: a dead backend host
    (production 2026-12-19: 幻音's music-dl.sayqz.com vanished)
    answers instantly, so its candidate reached the race's
    unconfirmed-fallback slot before any real source could
    confirm, and won every song with an address no phone can
    resolve either. NXDOMAIN is a dead address, not a
    server-network hiccup the phone might not share."""


def _dns_definitive(error):
    return isinstance(error, socket.gaierror) and error.errno in (
        socket.EAI_NONAME, getattr(socket, "EAI_NODATA", -5))


def _dns_key(host):
    # One cache entry per name however it was spelled: case,
    # trailing dot and IDNA-vs-unicode used to split the cache, so
    # validate (unicode host) and the pinned backend (punycode
    # origin) resolved -- and could be rebound -- separately.
    key = str(host).strip().rstrip(".").lower()
    try:
        return key.encode("idna").decode("ascii")
    except (UnicodeError, ValueError):
        return key


def _resolve_host(host):
    host = _dns_key(host)
    # Cached: validate_public_url runs per lx.request and per redirect
    # hop; uncached getaddrinfo added visible latency to every fetch.
    # Failures are cached briefly too: a dead host otherwise pays a
    # full resolver timeout (getaddrinfo has none of its own) on
    # every candidate that names it, pinning an executor thread.
    now = time.monotonic()
    with _dns_lock:
        cached = _dns_cache.get(host)
        if cached and cached[0] > now:
            return list(cached[1])
        failure = _dns_failures.get(host)
        if failure and failure[0] > now:
            if failure[1]:
                raise _DnsDead("cached DNS failure (NXDOMAIN)")
            raise OSError("cached DNS failure")
    if not _dns_slots.acquire(timeout=1.0):
        raise _DnsBusy("DNS resolver busy")
    outcome = {}

    def lookup():
        try:
            outcome["addresses"] = [
                info[4][0] for info in socket.getaddrinfo(host, None)]
        except BaseException as exc:  # surfaced to the caller below
            outcome["error"] = exc
        finally:
            _dns_slots.release()

    worker = threading.Thread(target=lookup, daemon=True,
                              name="imun-dns")
    try:
        worker.start()
    except RuntimeError as exc:
        # The slot is released in lookup()'s finally, which
        # never runs when the thread cannot start: eight such
        # failures wedged DNS for the process lifetime.
        _dns_slots.release()
        raise OSError("DNS resolver unavailable") from exc
    worker.join(_DNS_TIMEOUT_SECONDS)
    if worker.is_alive() or "error" in outcome:
        error = outcome.get("error")
        definitive = _dns_definitive(error)
        with _dns_lock:
            if len(_dns_failures) >= 512:
                _dns_failures.clear()
            _dns_failures[host] = (time.monotonic()
                                   + _DNS_FAILURE_SECONDS, definitive)
        if definitive:
            raise _DnsDead(str(error))
        if isinstance(error, OSError):
            raise error
        raise OSError("DNS resolution timed out")
    addresses = list(dict.fromkeys(outcome["addresses"]))
    if not addresses:
        # An empty answer is NODATA, not a success: it used to be
        # cached as one for 120s and probe_media classified the
        # resulting "地址无法解析" as network, so an address with
        # no A/AAAA at all could win as unconfirmed fallback.
        with _dns_lock:
            if len(_dns_failures) >= 512:
                _dns_failures.clear()
            _dns_failures[host] = (time.monotonic()
                                   + _DNS_FAILURE_SECONDS, True)
        raise _DnsDead("DNS answer contained no addresses")
    with _dns_lock:
        if len(_dns_cache) >= 512:
            _dns_cache.clear()
        _dns_cache[host] = (time.monotonic() + _DNS_CACHE_SECONDS,
                            addresses)
    return list(addresses)


# Exact host:port pairs a known source's own panel listens on a
# non-standard port (Hei Music聚合源 fetches its runtime config from
# its panel at :5000 and fails closed without it; every music
# endpoint it then calls is standard-port). This is deliberately
# NOT a general non-standard-port allowance, and it is no longer
# global either: validate_public_url refuses the panel port
# unless the caller passes allow_panel for a purpose that earned
# it -- fetch_update_script re-fetching a stored source_url, or
# the panel-owning source's own lx.request (probe_request checks
# the calling source; see _panel_request_allowed). Any other
# script asking for the panel IP:5000 is refused, and the
# public-IP check below still applies to these hosts.
_PANEL_PORT_ALLOWLIST = {("154.217.245.200", 5000)}


def _is_panel_host_port(hostname, port):
    return (hostname, port) in _PANEL_PORT_ALLOWLIST


def _panel_owner(source_id):
    """True when source_id's stored source_url is on the panel.

    That row is the one source whose script legitimately talks
    to the panel (its update link lives there); every other
    source reaching for the same host:port is borrowing another
    source's panel. Negative ids are the update probe's
    throwaway worker for that same row."""
    try:
        row_id = abs(int(source_id))
    except (TypeError, ValueError):
        return False
    try:
        from .db import AudioSource, SessionLocal
        with SessionLocal() as db:
            row = db.get(AudioSource, row_id)
            url = (row.source_url or "") if row else ""
    except Exception:
        return False
    try:
        parts = urlsplit(url.strip())
        return _is_panel_host_port(parts.hostname, parts.port)
    except ValueError:
        return False


def _caller_worker_source_id():
    """Source id of the LX worker forwarding this lx.request.

    lx_runtime calls probe_request without an identity argument
    (its fetch closure runs inside _Worker._forward_request), so
    until that call site passes source_id explicitly, recover it
    from the forwarding frame: a `self` carrying source_id +
    script from the lx_runtime module. Returns None for direct
    callers (admin browser-probe sandbox, tests)."""
    import sys
    frame = sys._getframe(1)
    try:
        for _ in range(12):
            if frame is None:
                return None
            owner = frame.f_locals.get("self")
            if owner is not None \
                    and isinstance(getattr(owner, "source_id", None),
                                   int) \
                    and isinstance(getattr(owner, "script", None), str) \
                    and type(owner).__module__.endswith("lx_runtime"):
                return owner.source_id
            frame = frame.f_back
        return None
    finally:
        del frame


def _panel_request_allowed(url, method, source_id=None, purpose=None):
    """May this lx.request reach the panel host:port?

    purpose="fetch_update" is fetch_update_script's stored-URL
    re-fetch (server code, not a script). A script request must
    come from the panel-owning source itself: identified by an
    explicit source_id, or by the forwarding LX worker when the
    caller did not pass one. With no identity at all (the admin
    browser-probe sandbox probing a not-yet-stored script, where
    Hei must still init), only the exact runtime-config shape
    Hei fetches at startup is allowed -- other panel paths stay
    refused, and an identified non-owner source is refused even
    for that shape."""
    if purpose == "fetch_update":
        return True
    effective = source_id if source_id is not None \
        else _caller_worker_source_id()
    if effective is not None:
        return _panel_owner(effective)
    try:
        parts = urlsplit(str(url or ""))
    except ValueError:
        return False
    actions = parse_qs(parts.query).get("action") or []
    return (str(method or "GET").upper() in ("GET", "POST")
            and parts.path == "/api"
            and actions == ["source_runtime_config"])


def validate_public_url(url, allow_panel=False):
    """http/https public addresses only; every resolved IP must be global.

    allow_panel additionally permits the exact panel host:port
    pairs in _PANEL_PORT_ALLOWLIST; callers must have earned it
    (see _panel_request_allowed), it is never the default."""
    if not isinstance(url, str):
        raise ScriptError("地址无效")
    value = url.strip()
    if (not value or len(value) > 4096 or "\\" in value
            or any(ord(ch) <= 0x20 or ord(ch) == 0x7f for ch in value)):
        raise ScriptError("地址无效")
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        raise ScriptError("地址无效")
    if (parts.scheme not in ("http", "https") or not parts.hostname
            or parts.username or parts.password
            or (port not in (None, 80, 443)
                and not (allow_panel
                         and _is_panel_host_port(parts.hostname,
                                                 port)))):
        raise ScriptError("只允许访问公网 http/https 地址")
    host = parts.hostname
    try:
        addresses = [str(ipaddress.ip_address(host))]
    except ValueError:
        try:
            addresses = _resolve_host(host)
        except _DnsDead:
            raise ScriptError("地址域名不存在", status=502, kind="dead")
        except (OSError, UnicodeError):
            raise ScriptError("地址无法解析", status=502)
    if not addresses:
        raise ScriptError("地址域名不存在", status=502, kind="dead")
    for address in addresses:
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            raise ScriptError("地址无效")
        if not _is_public_ip(ip):
            raise ScriptError("拒绝访问内网或保留地址")
    return value


# NAT64 prefixes embed an IPv4 address in the low bits: the
# well-known 64:ff9b::/96 reads as global to ipaddress, so
# 64:ff9b::7f00:1 (= 127.0.0.1) and 64:ff9b::a9fe:a9fe (cloud
# metadata) would sail through an is_global check and a NAT64
# translator on the path would deliver them to the embedded
# address. Refuse both NAT64 prefixes outright, whatever they
# embed; no legitimate audio/script host needs them. IPv4-mapped
# addresses are judged by the embedded IPv4 for the same reason.
_NAT64_NETWORKS = (ipaddress.ip_network("64:ff9b::/96"),
                   ipaddress.ip_network("64:ff9b:1::/48"))
# The deprecated IPv4-compatible ::/96 and IPv4-translated
# ::ffff:0:0:0/96 embed an IPv4 the same way, and ipaddress calls
# ::7f00:1 / ::a9fe:a9fe global -- validate_public_url waved
# http://[::127.0.0.1]/ and the metadata spelling straight
# through (round 6 probe). Refuse both prefixes outright.
_EMBEDDED_V4_NETWORKS = (ipaddress.ip_network("::/96"),
                         ipaddress.ip_network("::ffff:0:0:0/96"))
# ipaddress calls these global: deprecated site-local
# fec0::/10, documentation 3fff::/20 and SRv6 SIDs
# 5f00::/16 are none of them a public audio/script host.
_SPECIAL_V6_NETWORKS = (ipaddress.ip_network("fec0::/10"),
                        ipaddress.ip_network("3fff::/20"),
                        ipaddress.ip_network("5f00::/16"))


def _is_public_ip(ip):
    if ip.is_multicast:
        # ff02::1 reads is_global=True in ipaddress.
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if any(ip in network for network in _SPECIAL_V6_NETWORKS):
            return False
        if any(ip in network for network in _NAT64_NETWORKS):
            return False
        if any(ip in network for network in _EMBEDDED_V4_NETWORKS):
            return False
        mapped = ip.ipv4_mapped
        if mapped is not None:
            return mapped.is_global
    return ip.is_global


_PROBE_HEADER = re.compile(r"^[A-Za-z0-9-]{1,64}$")
_PROBE_DROP_HEADERS = {"host", "content-length", "connection", "transfer-encoding",
                       "proxy-authorization", "proxy-connection", "te", "trailer",
                       "upgrade", "range"}


def _probe_headers(headers, extra=None):
    cleaned = {}
    seen = {}  # lower-case name -> key currently in cleaned
    if isinstance(headers, dict):
        # First 32 VALID headers, not first 32 keys: 32 junk
        # entries (bad names, dropped hop-by-hop headers) used
        # to consume the whole budget and the script's real
        # User-Agent/Cookie behind them never rode upstream.
        # The scan itself is bounded by the request-body cap
        # that carried the dict here.
        for name, value in headers.items():
            if len(seen) >= 32 and not (
                    isinstance(name, str)
                    and name.lower() in seen):
                continue
            if (isinstance(name, str) and _PROBE_HEADER.match(name)
                    and name.lower() not in _PROBE_DROP_HEADERS
                    and isinstance(value, (str, int, float))):
                if isinstance(value, bool):
                    # bool is an int subclass: str(True) is
                    # "True", which no upstream expects.
                    text = "true" if value else "false"
                elif isinstance(value, int):
                    if abs(value) >= 10 ** 15:
                        continue
                    text = str(value)
                elif isinstance(value, float):
                    if value != value or value in (
                            float("inf"), float("-inf")):
                        continue
                    text = str(int(value)) if value.is_integer() \
                        else repr(value)
                else:
                    text = value[:2048]
                # HTAB is legal inside a field value (RFC 9110)
                # and httpx sends it; dropping the whole header
                # for one tab lost e.g. a tab-joined cookie.
                if any((ord(ch) < 0x20 and ch != "\t")
                       or ord(ch) == 0x7f
                       or ord(ch) > 0x7e for ch in text):
                    # httpx encodes header values as ASCII and
                    # raised UnicodeEncodeError (a 500, not a
                    # script error) on a Chinese header value.
                    continue
                # Case variants of one header ("user-agent" from
                # the script plus the default "User-Agent"
                # below) used to both ride upstream; which one
                # the backend honoured was its choice, not the
                # script's. Last spelling wins, once.
                lower = name.lower()
                if lower in seen:
                    del cleaned[seen[lower]]
                seen[lower] = name
                cleaned[name] = text
    # Same default UA the iOS LX host sends; some backends gate on it.
    if "user-agent" not in seen:
        cleaned["User-Agent"] = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36")
    if extra:
        for name, value in extra.items():
            lower = name.lower()
            if lower in seen:
                del cleaned[seen[lower]]
            seen[lower] = name
            cleaned[name] = value
    return cleaned


# --- DNS-rebinding pin -----------------------------------------------------
# validate_public_url resolves and checks every address, but httpx
# used to resolve AGAIN at connect time: a TTL-0 rebinding answer
# (public for validation, private for connect) walked straight
# into the LAN. Pinning by rewriting the URL host to the validated
# IP would break SNI/cert checks and httpcore's origin-keyed pool
# would reuse one vhost's TLS connection for another host on the
# same IP. Instead the connect itself is pinned: the backend
# resolves through the same cached _resolve_host, re-checks every
# address is public, and dials the IP directly, while the URL
# keeps the hostname -- so Host, SNI, certificate verification
# and pool keying all stay hostname-shaped.
try:
    import httpcore as _httpcore
    from httpcore._backends.sync import SyncBackend as _SyncBackend
    from httpcore._backends.sync import SyncStream as _SyncStream
except Exception:  # pragma: no cover - httpcore ships with httpx
    _httpcore = None


class _NonPublicAddress(OSError):
    """Connect-time resolution landed on a non-public address."""


if _httpcore is not None:
    class _PinnedBackend(_SyncBackend):
        def connect_tcp(self, host, port, timeout=None,
                        local_address=None, socket_options=None):
            deadline = (time.monotonic() + timeout
                        if timeout is not None else None)
            try:
                addresses = [str(ipaddress.ip_address(host))]
                hostname = None
            except ValueError:
                hostname = host
                try:
                    addresses = _resolve_host(host)
                except OSError as exc:
                    raise _httpcore.ConnectError(str(exc)) from exc
            tried = set()
            last_error = None
            for round_ in range(2):
                for address in addresses:
                    try:
                        parsed = ipaddress.ip_address(address)
                    except ValueError:
                        parsed = None
                    if parsed is None or not _is_public_ip(parsed):
                        # One private answer poisons the name, same
                        # as validate_public_url: never dial the
                        # public siblings of a rebinding answer.
                        raise _httpcore.ConnectError(
                            "refused non-public address") from \
                            _NonPublicAddress(address)
                for address in addresses:
                    if address in tried:
                        continue
                    tried.add(address)
                    remaining = (deadline - time.monotonic()
                                 if deadline is not None else None)
                    if remaining is not None and remaining <= 0:
                        raise _httpcore.ConnectTimeout(
                            "connect timed out") from last_error
                    # Split the budget across untried addresses so
                    # one blackholed A record cannot eat the whole
                    # connect timeout ahead of a working sibling
                    # (IPv6-only/broken-v6 hosts included).
                    untried = sum(1 for a in addresses
                                  if a not in tried) + 1
                    per_try = (remaining / untried
                               if remaining is not None else None)
                    source = ((local_address, 0)
                              if local_address else None)
                    try:
                        sock = socket.create_connection(
                            (address, port), per_try,
                            source_address=source)
                    except OSError as exc:
                        last_error = exc
                        continue
                    try:
                        for option in socket_options or []:
                            sock.setsockopt(*option)
                        sock.setsockopt(socket.IPPROTO_TCP,
                                        socket.TCP_NODELAY, 1)
                    except OSError:
                        sock.close()
                        raise
                    return _SyncStream(sock)
                if hostname is None or round_:
                    break
                # Every cached address refused/timed out: the CDN
                # may have rotated since the 120s cache entry.
                # Evict and re-resolve once; only genuinely new
                # addresses are retried, still inside the budget.
                with _dns_lock:
                    _dns_cache.pop(_dns_key(hostname), None)
                try:
                    fresh = _resolve_host(hostname)
                except OSError as exc:
                    raise _httpcore.ConnectError(str(exc)) from exc
                if not [a for a in fresh if a not in tried]:
                    break
                addresses = fresh
            if isinstance(last_error, (socket.timeout, TimeoutError)):
                raise _httpcore.ConnectTimeout(
                    "connect timed out") from last_error
            raise _httpcore.ConnectError(
                str(last_error or "connect failed")) from last_error


def _pinned_transport(**kwargs):
    """httpx transport whose connects dial validated addresses only."""
    kwargs.setdefault("trust_env", False)
    transport = httpx.HTTPTransport(**kwargs)
    if _httpcore is None:
        # No httpcore means no pin: dialing unvalidated
        # addresses behind a guard that believes it pinned
        # them is worse than refusing the fetch outright.
        raise RuntimeError(
            "httpcore unavailable; refusing unpinned fetch")
    pool = getattr(transport, "_pool", None)
    if pool is None or not hasattr(pool, "_network_backend"):
        # An httpx upgrade reshaping its private pool used to
        # silently drop the DNS-rebinding pin while every
        # caller still believed connects were validated.
        raise RuntimeError(
            "httpx transport shape changed; refusing "
            "unpinned fetch")
    pool._network_backend = _PinnedBackend()
    return transport


_shared_probe_client = None
_probe_client_lock = threading.Lock()


def _probe_http_client(timeout=None):
    # One keep-alive client for all lx.request/probe fetches: a fresh
    # client per fetch paid TCP+TLS to the same upstreams every time.
    # Per-request timeouts are passed to stream() by fetch_public.
    # Locked: executor threads race the first creation and the loser
    # used to leak a whole connection pool.
    global _shared_probe_client
    if _shared_probe_client is None:
        with _probe_client_lock:
            if _shared_probe_client is None:
                _shared_probe_client = httpx.Client(
                    follow_redirects=False, trust_env=False,
                    timeout=PROBE_TIMEOUT,
                    transport=_pinned_transport(
                        limits=httpx.Limits(
                            max_connections=64,
                            # Segmented downloads hold up to 12
                            # connections to one CDN host while
                            # probes/lx.request reuse the same
                            # pool; 32 keepalive evicted warm
                            # connections between a probe and the
                            # download segments that followed it.
                            max_keepalive_connections=48,
                            # httpx's default keepalive_expiry is
                            # 5s: between songs every lx.request
                            # and probe re-paid TCP+TLS (measured
                            # 2026-12-27: first probe to the
                            # Qishui CDN 2.48s, reuse 0.26s; the
                            # Molan backend handshake alone is
                            # ~0.35s of its 1.2-1.9s answer).
                            # 120s covers a song's prefetch batch
                            # and the next tap; stale connections
                            # surface as ordinary network errors
                            # the race already handles.
                            keepalive_expiry=120)))
    return _shared_probe_client


def _arm_deadline_watchdog(response, deadline):
    """Timer that shuts the socket down at the deadline.

    httpx read timeouts are per-read inactivity allowances:
    a chunk arriving just inside the total budget restarted
    a full budget of waiting for the next one, so a slow
    drip held the fetch thread up to 2x its budget (the
    deadline check only runs after a chunk lands). Closing
    the response from another thread does not interrupt a
    blocked recv; shutdown() on the underlying socket does.
    Returns (timer, fired_flag); cancel the timer when the
    body is done. Best-effort: a response without a network
    stream (test doubles) simply gets no watchdog."""
    import threading as _threading
    fired = {"hit": False}
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        fired["hit"] = True
        return None, fired
    def _shutdown():
        fired["hit"] = True
        try:
            stream = response.extensions.get("network_stream")
            sock = getattr(stream, "_sock", None)
            if sock is not None:
                import socket as _socket
                sock.shutdown(_socket.SHUT_RDWR)
        except Exception:
            pass
    timer = _threading.Timer(remaining, _shutdown)
    timer.daemon = True
    timer.start()
    return timer, fired


def fetch_public(url, method="GET", headers=None, body=None,
                 max_bytes=PROBE_REQUEST_MAX_BYTES, timeout=None,
                 https_only=False, allow_panel=False,
                 redirect_pin=None):
    """Fetch a public URL, re-validating every redirect hop against SSRF.

    https_only (script direct links) also refuses a redirect that
    downgrades to http. allow_panel permits the panel host:port
    on the first hop and on redirect hops alike; without it a
    redirect onto the panel port is refused like a direct ask.
    redirect_pin=(hostname, port) refuses any hop leaving that
    exact host:port BEFORE following it: checking only the
    final URL (the old panel-update shape) still sent the
    request -- key-bearing query and all, if the Location
    carried it -- to wherever the panel chose to bounce it.

    The timeout is a TOTAL budget across redirect hops and body
    drip, not a per-hop inactivity allowance: httpx read timeouts
    reset on every chunk, so a 30s script timeout used to hold a
    forward thread for 4 hops x 30s (or unboundedly on a slow
    drip) long after the race that asked for it was abandoned."""
    budget = timeout.read if isinstance(timeout, httpx.Timeout) \
        else timeout
    if budget is None:
        budget = PROBE_TIMEOUT.read
    # An explicit 0 budget is already spent, not the default.
    deadline = time.monotonic() + budget
    panel_kw = {"allow_panel": True} if allow_panel else {}
    current = validate_public_url(url, **panel_kw)
    if https_only and urlsplit(current).scheme != "https":
        raise ScriptError("只允许访问 https 地址")
    payload = body
    # Copy: redirect handling below strips credential headers, and the
    # caller's dict must not lose them for its next request.
    headers = dict(headers) if headers else {}
    for _ in range(4):
        chunks, total = [], 0
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ScriptError("上游请求超时", status=502, kind="timeout")
        hop_timeout = httpx.Timeout(
            remaining, connect=min(5.0, remaining))
        try:
            client = _probe_http_client(timeout)
            if True:
                with client.stream(method, current, headers=headers,
                                   content=payload,
                                   timeout=hop_timeout) as response:
                    # Only real redirect statuses are followed:
                    # 304 (not modified) / 300 / 305 carrying a
                    # Location header used to be chased as a
                    # redirect, and a 304 answer to a script
                    # request never reached the script.
                    if response.status_code in (301, 302, 303,
                                                307, 308):
                        location = response.headers.get("location")
                        if not location:
                            raise ScriptError("上游重定向无效", status=502,
                                              kind="dead")
                        joined = urljoin(current, location)
                        if redirect_pin is not None:
                            hop = urlsplit(joined)
                            try:
                                hop_port = hop.port
                            except ValueError:
                                hop_port = -1
                            if hop_port is None:
                                hop_port = (443 if hop.scheme
                                            == "https" else 80)
                            if ((hop.hostname or "").lower()
                                    != redirect_pin[0].lower()
                                    or hop_port != redirect_pin[1]):
                                raise ScriptError(
                                    "脚本直链重定向到其他地址，"
                                    "已拒绝")
                        target = validate_public_url(
                            joined, **panel_kw)
                        if https_only and urlsplit(target).scheme != "https":
                            raise ScriptError("脚本直链重定向到非 https 地址，已拒绝")
                        # Credentials belong to the host they were
                        # minted for: a redirect to another host (or a
                        # downgrade to http) must not carry the
                        # script's Authorization/Cookie along -- a
                        # backend could otherwise bounce the fetch
                        # somewhere that harvests them.
                        before, after = urlsplit(current), urlsplit(target)
                        if ((before.hostname or "").lower()
                                != (after.hostname or "").lower()
                                or (before.scheme == "https"
                                    and after.scheme != "https")):
                            # Whitelist, not blacklist: stripping
                            # only Authorization/Cookie left every
                            # custom credential header a script set
                            # (x-api-key, x-sign, ...) riding to
                            # the redirect target. Only headers
                            # that carry no secret survive a
                            # cross-host or downgrade hop.
                            headers = {
                                name: value for name, value in headers.items()
                                if name.lower() in (
                                    "accept", "accept-language",
                                    "user-agent", "range",
                                    "content-type")}
                        current = target
                        if response.status_code in (301, 302, 303) and method not in ("GET", "HEAD"):
                            # URLSession turns these into a bodyless GET.
                            method, payload = "GET", None
                            headers = {
                                name: value for name, value in headers.items()
                                if name.lower() not in (
                                    "content-type", "content-length")}
                        continue
                    truncated = False
                    _watchdog, _fired = _arm_deadline_watchdog(
                        response, deadline)
                    try:
                        for chunk in response.iter_bytes(64 * 1024):
                            if _fired["hit"] or \
                                    time.monotonic() > deadline:
                                raise ScriptError(
                                    "上游请求超时", status=502,
                                    kind="timeout")
                            total += len(chunk)
                            if total > max_bytes:
                                # Keep the head and stop reading: scripts that
                                # ask lx.request for a media/redirect URL only
                                # need status + final URL, and the client host
                                # would hand them the whole body anyway.
                                chunks.append(chunk[:max_bytes - (total - len(chunk))])
                                truncated = True
                                break
                            chunks.append(chunk)
                    except httpx.HTTPError:
                        # The watchdog's shutdown surfaces as a
                        # protocol/read error; at/past the
                        # deadline it is a timeout, not a
                        # network failure the race may fallback on.
                        if _fired["hit"] or \
                                time.monotonic() > deadline:
                            raise ScriptError(
                                "上游请求超时", status=502,
                                kind="timeout")
                        raise
                    finally:
                        if _watchdog is not None:
                            _watchdog.cancel()
                    return {
                        "status": response.status_code,
                        "headers": {k.lower(): v for k, v in response.headers.items()},
                        "body": b"".join(chunks),
                        "url": current,
                        "truncated": truncated,
                    }
        except ScriptError:
            raise
        except httpx.TimeoutException:
            raise ScriptError("上游请求超时", status=502, kind="timeout")
        except httpx.HTTPError as exc:
            # Definitive connect failures are dead addresses, not
            # server-network hiccups: a refused port / bad cert /
            # NXDOMAIN at connect time answers instantly, so as
            # "network" it stole the race's unconfirmed-fallback
            # slot from slower real sources exactly like the
            # NXDOMAIN bug. SERVFAIL/unreachable stay network --
            # the phone's resolver/route may genuinely differ.
            import errno as _errno
            import ssl as _ssl
            cause, seen = exc, set()
            while cause is not None and id(cause) not in seen:
                seen.add(id(cause))
                if isinstance(cause, _DnsDead) or _dns_definitive(cause):
                    raise ScriptError("地址域名不存在", status=502,
                                      kind="dead")
                if isinstance(cause, _NonPublicAddress):
                    raise ScriptError("拒绝访问内网或保留地址",
                                      status=422, kind="dead")
                if isinstance(cause, _ssl.SSLCertVerificationError):
                    raise ScriptError("上游证书校验失败", status=502,
                                      kind="dead")
                if "without sending complete message body" in str(cause):
                    # Content-Length promised megabytes, the peer
                    # closed after a placeholder-sized body: as
                    # "network" the lying placeholder became the
                    # unconfirmed fallback winner.
                    raise ScriptError("上游响应不完整", status=502,
                                      kind="dead")
                if (isinstance(cause, ConnectionRefusedError)
                        or getattr(cause, "errno", None)
                        == _errno.ECONNREFUSED):
                    raise ScriptError("上游连接被拒绝", status=502,
                                      kind="dead")
                cause = cause.__cause__ or cause.__context__
            raise ScriptError("上游请求失败", status=502, kind="network")
    # A redirect loop is definitive on any network; as "network"
    # it became the unconfirmed fallback winner.
    raise ScriptError("上游重定向过多", status=502, kind="dead")


def _json_body_size(value, cap=PROBE_BODY_MAX_BYTES):
    """Upper-bound JSON byte size without serializing (UTF-8
    bytes plus escape headroom), stopping past the cap."""
    total = 0
    stack = [(value, 0)]
    while stack:
        item, depth = stack.pop()
        if depth > 200:
            # json.dumps raised RecursionError on a
            # 20000-deep body that measured under the cap.
            return cap + 1
        if isinstance(item, str):
            total += len(item.encode("utf-8", "surrogatepass")) + 2
            total += sum(1 for ch in item
                         if ch in ('"', chr(92)) or ord(ch) < 0x20) * 5
        elif isinstance(item, dict):
            total += 2
            for key, sub in item.items():
                total += len(str(key).encode(
                    "utf-8", "surrogatepass")) + 3
                stack.append((sub, depth + 1))
        elif isinstance(item, (list, tuple)):
            total += 2
            stack.extend((sub, depth + 1) for sub in item)
        elif isinstance(item, bool) or item is None:
            total += 5
        elif isinstance(item, int):
            # repr() of a >4300-digit int raises ValueError;
            # estimate the digit count from the bit length.
            total += int(item.bit_length() * 0.30103) + 2
        elif isinstance(item, float):
            # json.dumps spells these Infinity/-Infinity/NaN
            # (8/9/3 chars); repr's inf/nan under-measured a
            # list of them 2.6x past the cap it guards.
            total += 9 if item in (float('inf'), float('-inf')) \
                else len(repr(item))
        else:
            total += 8
        if total > cap:
            return total
    return total


def _js_number_str(value):
    """JS String(number) for a finite float.

    Python repr switches to exponent form at 1e16 / 1e-5 and
    zero-pads the exponent (1e-07); JS stays decimal until
    1e21 / 1e-7 and never pads (1e-7). A form field signed
    over its string form missed upstream when the two
    spellings diverged."""
    if value == 0:
        return "0"
    from decimal import Decimal
    sign, digits, exp = Decimal(repr(abs(value))).as_tuple()
    digits = list(digits)
    while len(digits) > 1 and digits[-1] == 0:
        digits.pop()
        exp += 1
    text = "".join(str(d) for d in digits)
    k = len(text)
    n = k + exp  # value == text * 10^(n-k), JS spec terms
    if k <= n <= 21:
        out = text + "0" * (n - k)
    elif 0 < n <= 21:
        out = text[:n] + "." + text[n:]
    elif -6 < n <= 0:
        out = "0." + "0" * (-n) + text
    else:
        mantissa = text[0] + ("." + text[1:] if k > 1 else "")
        out = mantissa + "e" + ("+" if n - 1 >= 0 else "-") \
            + str(abs(n - 1))
    return ("-" if value < 0 else "") + out


def probe_request(url, method, headers, body, form, form_data=None,
                  binary=False, timeout_ms=0, source_id=None,
                  purpose=None):
    """Forward one lx.request from the probe sandbox, client-host shaped.

    Mirrors LXScriptRuntime.perform: script headers pass through, a dict
    body is JSON, form/formData are urlencoded, binary answers come back
    base64, and the script's own timeout is honoured (capped).
    source_id/purpose identify the calling source for the panel
    allowance (see _panel_request_allowed); lx_runtime does not
    pass them yet, so the forwarding worker is identified from
    the call stack as a fallback."""
    method = str(method or "GET").upper()
    if method not in ("GET", "POST", "PUT", "DELETE", "HEAD", "OPTIONS", "PATCH"):
        raise ScriptError("请求方法无效")
    # Panel host:port is purpose-scoped, not a global allowance:
    # only the panel-owning source's own lx.request (Hei pulling
    # its runtime config) may reach it; another script asking
    # for the same IP:5000 is refused before any fetch.
    allow_panel = False
    try:
        _parts = urlsplit(str(url or ""))
        _panel = _is_panel_host_port(_parts.hostname, _parts.port)
    except ValueError:
        _panel = False
    if _panel:
        if not _panel_request_allowed(url, method,
                                      source_id=source_id,
                                      purpose=purpose):
            raise ScriptError("拒绝访问该音源面板地址")
        allow_panel = True
    # Shapes the workers already refuse must not silently
    # degrade to a bodyless request here (the admin probe API
    # takes these fields from JSON directly): a list formData
    # or a numeric body used to POST nothing upstream.
    if form is not None and not isinstance(form, dict):
        raise ScriptError("请求体无效")
    if form_data is not None and not isinstance(form_data, (dict, str)):
        raise ScriptError("请求体无效")
    if body is not None and not isinstance(
            body, (str, bytes, bytearray, dict, list)):
        raise ScriptError("请求体无效")
    payload = None
    cleaned = _probe_headers(headers)
    form_values = form if isinstance(form, dict) and form else None
    if form_values is None and isinstance(form_data, dict) and form_data:
        form_values = form_data
    # Every body shape shares one cap: the dict/form paths used to
    # encode unbounded script-supplied values, so a source could
    # make the server POST megabytes upstream (and hold them in
    # memory twice) while str/bytes bodies were capped.
    if form_values:
        # Scalar values only, JS-shaped: str(True)="True" and
        # str({...})="{'a': 1}" used to be POSTed upstream as
        # form fields no backend could parse.
        def _form_scalar(v):
            if isinstance(v, bool):
                return "true" if v else "false"
            if isinstance(v, float):
                # JS String(1.0) is "1", not Python's "1.0";
                # backends comparing the field verbatim missed.
                # JS String(Infinity) is "Infinity", not repr's
                # "inf" (same for NaN), and the exponent
                # thresholds/spelling differ (see _js_number_str).
                if v != v:
                    return "NaN"
                if v in (float("inf"), float("-inf")):
                    return "Infinity" if v > 0 else "-Infinity"
                return _js_number_str(v)
            if isinstance(v, int):
                # A JS number past 1e21 spells exponentially;
                # str() of an admin-JSON int with thousands of
                # digits raised ValueError (digit cap) as a 500,
                # and silently dropping >=1e15 fields (the old
                # filter) POSTed a form missing its timestamp.
                if abs(v) < 10 ** 21:
                    return str(v)
                if v.bit_length() > 1024:
                    raise ScriptError("请求体无效")
                return _js_number_str(float(v))
            return v
        # Non-scalar fields drop (dig100 behaviour), but a
        # form whose EVERY field is nested must not POST an
        # empty form and swallow a real body behind it. And
        # every scalar field rides: the old [:64] slice
        # silently dropped field 65+ of a wide form; the byte
        # cap below is the bound, not a field count.
        items = []
        size = 0
        for key, value in form_values.items():
            if not isinstance(value, (str, int, float, bool)):
                continue
            pair = (str(key), _form_scalar(value))
            size += len(pair[0]) + len(pair[1])
            if size > PROBE_BODY_MAX_BYTES:
                raise ScriptError("请求体过大")
            items.append(pair)
        if not items:
            raise ScriptError("请求体无效")
        try:
            payload = urlencode(dict(items)).encode()
        except UnicodeEncodeError:
            raise ScriptError("请求体无效")
        if not any(k.lower() == "content-type" for k in cleaned):
            cleaned["Content-Type"] = \
                "application/x-www-form-urlencoded"
    elif isinstance(form_data, str) and form_data:
        try:
            payload = form_data.encode("utf-8")
        except UnicodeEncodeError:
            raise ScriptError("请求体无效")
        if not any(k.lower() == "content-type" for k in cleaned):
            cleaned["Content-Type"] = \
                "application/x-www-form-urlencoded"
    elif isinstance(body, (bytes, bytearray)) and body:
        payload = bytes(body)
    elif isinstance(body, str) and body:
        try:
            payload = body.encode("utf-8")
        except UnicodeEncodeError:
            # Lone surrogate from a JSON \ud800 escape: a
            # script error, not a 500.
            raise ScriptError("请求体无效")
    elif isinstance(body, (dict, list)):
        # Measure before serializing: json.dumps of an
        # over-cap body built the whole string (and its UTF-8
        # copy) only for the length check below to refuse it.
        if _json_body_size(body) > PROBE_BODY_MAX_BYTES:
            raise ScriptError("请求体过大")
        try:
            payload = json.dumps(body).encode("utf-8")
        except (UnicodeEncodeError, RecursionError, ValueError):
            raise ScriptError("请求体无效")
        if not any(k.lower() == "content-type" for k in cleaned):
            cleaned["Content-Type"] = "application/json"
    if payload is not None and len(payload) > PROBE_BODY_MAX_BYTES:
        raise ScriptError("请求体过大")
    timeout = None
    capped = False
    if isinstance(timeout_ms, (int, float)) \
            and not isinstance(timeout_ms, bool) and timeout_ms > 0:
        # The 30s cap is stated in the result, not silent: a
        # script asking for 120s used to be cut at 30 with no
        # signal anywhere (admin probe console included).
        capped = float(timeout_ms) > 30_000
        seconds = min(float(timeout_ms) / 1000, 30.0)
        timeout = httpx.Timeout(seconds, connect=min(5.0, seconds))
    # Only pass allow_panel when earned: the default call shape
    # stays exactly what it was for every non-panel request.
    result = fetch_public(
        url, method=method, headers=cleaned, body=payload,
        timeout=timeout,
        **({"allow_panel": True} if allow_panel else {}))
    raw = result.pop("body")
    if binary:
        import base64
        result["body_base64"] = base64.b64encode(raw).decode()
        result["body"] = None
    else:
        try:
            result["body"] = raw.decode("utf-8")
        except UnicodeDecodeError:
            import base64
            result["body_base64"] = base64.b64encode(raw).decode()
            result["body"] = None
    # All response headers, like the client host (capped); scripts read
    # location/content-type and occasionally custom signing headers.
    result["headers"] = {k: v[:2048] for k, v in list(result["headers"].items())[:64]}
    result["statusMessage"] = httpx.codes.get_reason_phrase(result["status"]) or ""
    if capped:
        result["timeout_capped"] = True
        result["timeout_cap_ms"] = 30_000
    return result

# Content types a playable address may carry. Generic octet-stream
# (and a missing type) is allowed only with a recognised audio
# magic below; anything else -- text/html error pages, JSON
# envelopes, images -- is not audio however large it claims to be.
_PROBE_AUDIO_MIMES = {
    "audio/mpeg", "audio/mp3", "audio/x-mp3", "audio/flac",
    "audio/x-flac", "audio/mp4", "audio/mp4a-latm", "audio/x-m4a",
    "audio/m4a", "audio/aac", "audio/x-aac", "audio/wav",
    "audio/x-wav", "audio/wave", "audio/vnd.wave", "audio/aiff",
    "audio/x-aiff", "audio/caf", "audio/x-caf", "audio/ape",
    "audio/x-ape", "audio/x-ms-wma", "audio/basic", "audio/amr",
    "audio/midi", "audio/x-midi",
    # Spellings real CDNs use for the same containers above:
    # missing from the whitelist, a playable MP3/AAC was refused
    # on its label alone before the magic check ever ran.
    "audio/x-mpeg", "audio/mpeg3", "audio/x-mpeg-3", "audio/aacp",
    "audio/3gpp", "audio/3gpp2", "audio/mp4a", "audio/x-aacp",
}
_PROBE_GENERIC_MIMES = {
    "", "application/octet-stream", "binary/octet-stream",
    "application/x-octet-stream",
}
_ASF_GUID = bytes.fromhex("3026b2758e66cf11a6d900aa0062ce6c")


def _is_mp4_box(head):
    if len(head) < 8 or head[4:8] not in (
            b"ftyp", b"free", b"skip", b"wide", b"mdat",
            b"moov", b"styp"):
        return False
    box_size = int.from_bytes(head[:4], "big")
    # 0 = extends to EOF, 1 = 64-bit largesize follows;
    # otherwise the box holds at least its own header and
    # no real first box is gigabytes of header. Any text
    # whose bytes 4-8 spell "ftyp" (size = ASCII, billions)
    # used to pass as an MP4 container.
    return box_size in (0, 1) or 8 <= box_size <= 64 * 1024 * 1024


def _audio_magic(body):
    """True when the head bytes are a container iOS can play.

    A 200 alone proves nothing: dead backends answer 200 with an
    HTML/JSON error page (sometimes mislabelled audio/*, sometimes
    padded past the placeholder floor), and such an address used
    to win the race and then fail on the phone. Ogg is recognised
    here only to be refused by the caller (iOS cannot play it)."""
    if not body or len(body) < 4:
        return False
    head = bytes(body[:16])
    if head.startswith((b"fLaC", b"ID3", b"APETAGEX", b"MAC ",
                        b"wvpk", b"DSD ", b"ADIF", b"#!AMR",
                        b".snd", b"MThd", b"caff", _ASF_GUID)):
        return True
    if head[:4] in (b"RIFF", b"RF64", b"BW64") and head[8:12] == b"WAVE":
        return True
    if head[:4] == b"FORM" and head[8:12] in (b"AIFF", b"AIFC"):
        return True
    # MP4 family (m4a): a box header first, usually ftyp,
    # sometimes a free/skip/wide box ahead of it.
    if _is_mp4_box(head):
        return True
    # MP3 frame sync (no ID3 tag) or ADTS AAC: 11 sync bits, then
    # layer/bitrate/sample-rate fields that must be sane -- a bare
    # 0xFFEx is too weak (random binary and UTF-16 text hit it).
    if head[0] == 0xFF and head[1] & 0xE0 == 0xE0:
        layer = (head[1] >> 1) & 0x03
        bitrate = (head[2] >> 4) & 0x0F
        sample_rate = (head[2] >> 2) & 0x03
        if layer == 0:  # ADTS
            # Profile bits 3 is reserved and sampling index
            # 15 is forbidden; both passed as AAC before.
            profile = (head[2] >> 6) & 0x03
            return (head[1] & 0x06 == 0 and profile != 3
                    and ((head[2] >> 2) & 0x0F) != 15)
        return bitrate not in (0, 15) and sample_rate != 3
    return False


def flac_bits_per_sample(head):
    """Bits per sample from a FLAC STREAMINFO block, or 0.
    Layout: fLaC + block header (4) + STREAMINFO: block sizes
    (4) + frame sizes (6) = 18 bytes, then a 64-bit field of
    20 bits sample rate, 3 bits channels-1, 5 bits bps-1 and
    36 bits total samples. bps therefore straddles bytes 20/21;
    reading bytes 18/19 parsed the sample rate as a bit depth
    (44.1kHz/24-bit read as 13, 48kHz/16-bit as 28), so real
    flac24bit was demoted and plain 48kHz flac promoted."""
    if len(head) < 22 or not head.startswith(b"fLaC"):
        return 0
    if head[4] & 0x7F != 0:  # first block is not STREAMINFO
        return 0
    return (((head[20] & 0x01) << 4) | (head[21] >> 4)) + 1


def _pcm_bits_per_sample(head):
    """Bits per sample from a WAV fmt / AIFF COMM chunk, or 0.

    Both chunks normally sit first, inside the 42-byte probe
    head (WAV bits at fmt+14, AIFF sampleSize at COMM+6); a
    24-bit WAV/AIFF used to classify as plain flac, so an
    explicit flac24bit request demoted its own win and
    re-raced the upgrade spell for a tier already in hand."""
    if len(head) < 36:
        return 0
    if head[:4] in (b"RIFF", b"RF64", b"BW64") \
            and head[8:12] == b"WAVE":
        offset = 12
        while offset + 24 <= len(head):
            chunk = head[offset:offset + 4]
            size = int.from_bytes(
                head[offset + 4:offset + 8], "little")
            if chunk == b"fmt ":
                return int.from_bytes(
                    head[offset + 22:offset + 24], "little")
            if size > len(head):
                return 0
            offset += 8 + size + (size & 1)
        return 0
    if head[:4] == b"FORM" and head[8:12] in (b"AIFF", b"AIFC"):
        offset = 12
        while offset + 18 <= len(head):
            chunk = head[offset:offset + 4]
            size = int.from_bytes(
                head[offset + 4:offset + 8], "big")
            if chunk == b"COMM":
                return int.from_bytes(
                    head[offset + 14:offset + 16], "big")
            if size > len(head):
                return 0
            offset += 8 + size + (size & 1)
    return 0


def probe_actual_quality(body, total, duration_ms):
    """Tier the probed bytes actually are, or None when the head
    cannot prove it. The probe used to verify only playability:
    a "flac" address serving 320k MP3 bytes won the race AS
    flac -- starting the higher-tier grace clock early enough
    to cut the real flac24bit candidate, filing the resolved
    cache under flac, and (auto: flac is desired) scheduling
    no upgrade at all; only the whole-song download later
    measured the truth and landed a 320k file (production
    2026-12-20 寂静之空 claimed flac, actual 320k). Container
    decides lossless vs lossy, FLAC STREAMINFO decides
    24-bit, measured bitrate (total/duration) decides the
    lossy tier. An m4a head alone cannot split AAC from ALAC,
    so it only classifies with a measured bitrate (ALAC runs
    well above AAC's ceiling). Unknown bitrate still caps a
    proven-lossy container at 320k, mirroring the download
    landing rule in song_cache._actual_quality."""
    if not body or len(body) < 4:
        return None
    head = bytes(body[:64])
    bitrate = (total * 8 / (duration_ms / 1000)
               if total and duration_ms else None)
    if head.startswith(b"fLaC"):
        return "flac24bit" if flac_bits_per_sample(head) > 16 \
            else "flac"
    if (head[:4] in (b"RIFF", b"RF64", b"BW64")
            and head[8:12] == b"WAVE") or (
            head[:4] == b"FORM" and head[8:12] in (b"AIFF", b"AIFC")):
        # Lossless container, flac-tier equivalent; the fmt/COMM
        # chunk decides 24-bit like FLAC STREAMINFO does.
        return "flac24bit" if _pcm_bits_per_sample(head) > 16 \
            else "flac"
    if head.startswith((b"MAC ", b"wvpk")):
        # APE/WavPack are lossless, like the download landing;
        # wvpk used to claim no tier, so a flac request
        # re-raced its own lossless win looking for better.
        return "flac"
    if _is_mp4_box(head):
        if bitrate is None:
            return None  # AAC or ALAC: the head cannot say
        if bitrate >= 500_000:
            return "flac"  # ALAC, not AAC
    elif not (head.startswith((b"ID3", b"ADIF", b"#!AMR", _ASF_GUID))
              or (head[0] == 0xFF and head[1] & 0xE0 == 0xE0)):
        return None  # dsd/...: no tier claim either way
    if bitrate is None:
        return "320k"
    if bitrate >= 500_000:
        # No MP3/AAC stream runs this hot: an ID3-tagged
        # lossless file (or lying duration metadata). Not
        # proof of a lossy tier -- do not demote.
        return None
    # Same threshold as the download landing: a true 320k file
    # measures ~310-330k, a 192k file must not pass as 320k.
    return "320k" if bitrate >= 240_000 else "128k"


def probe_media(url, duration_ms=0, timeout_seconds=6.0):
    """Strict address verdict, mirroring the client's probeURL.

    timeout_seconds is the caller's whole budget: the race
    waits 1s (foreground) / 2s (background) / 4s (confirm)
    for this verdict, but the fetch used to run its full 6s
    regardless -- the abandoned thread held a shared
    executor slot (and a pool connection) for seconds after
    the candidate was already judged a timeout, and a burst
    of grace-cut candidates stacked those threads against
    the next race's probes. Cutting the fetch at the
    caller's budget loses nothing: a verdict landing after
    it was already discarded."""
    budget = max(0.05, min(6.0, timeout_seconds or 6.0))
    deadline = time.monotonic() + budget
    try:
        # 6s like the client verification session, not the 10s request cap.
        result = fetch_public(url, headers=_probe_headers({"User-Agent": "Mozilla/5.0"}, {"Range": "bytes=0-41"}),
                              max_bytes=PROBE_MEDIA_MAX_BYTES,
                              timeout=httpx.Timeout(
                                  budget, connect=min(5.0, budget)))
    except ScriptError as exc:
        if exc.kind == "timeout" or (exc.status == 502
                                     and "超时" in str(exc)):
            return {"ok": False, "kind": "timeout", "message": "后端无响应（超时）"}
        if exc.kind == "dead" or "域名不存在" in str(exc):
            # NXDOMAIN/refused/bad-cert/redirect-loop are
            # definitive on any network; classifying them
            # "network" made the instant dead address the race's
            # unconfirmed fallback winner (2026-12-19, round 6).
            detail = str(exc).removeprefix("地址").removeprefix("上游")
            return {"ok": False, "kind": "dead",
                    "message": f"播放地址已失效（{detail}）"}
        if exc.status == 502:
            return {"ok": False, "kind": "network", "message": "网络错误"}
        return {"ok": False, "kind": "invalid", "message": "音源没有返回有效地址"}
    status = result["status"]
    if not 200 <= status <= 299:
        if status in (410, 404):
            message = f"播放地址已失效（HTTP {status}）"
        else:
            message = f"后端错误（HTTP {status}）"
        return {"ok": False, "kind": "dead", "status": status, "message": message}
    headers = result["headers"]
    mime = (headers.get("content-type") or "").split(";")[0].strip().lower()
    suffix = urlsplit(result["url"]).path.rsplit(".", 1)[-1].lower() \
        if "." in urlsplit(result["url"]).path.rsplit("/", 1)[-1] else ""
    if suffix in ("ogg", "opus", "ogv", "webm", "m4v", "mov", "mkv"):
        return {"ok": False, "kind": "not_audio", "status": status,
                "message": f"地址是 .{suffix}，iOS 无法播放"}
    if mime in ("audio/ogg", "audio/opus"):
        return {"ok": False, "kind": "not_audio", "status": status,
                "message": f"地址是 {mime}，iOS 无法播放"}
    if mime.startswith("video/"):
        # CDNs routinely label an m4a audio file video/mp4 (the
        # container's registered type); refusing on the label
        # killed playable AAC before magic ran. Only the mp4
        # container with an audio suffix/brand is exempt -- a
        # real video file keeps the refusal, and the magic +
        # size checks below still judge the bytes.
        head = bytes((result.get("body") or b"")[:16])
        audio_mp4 = mime == "video/mp4" and (
            suffix in ("m4a", "m4b", "aac", "3gp")
            or head[8:12] in (b"M4A ", b"M4B ", b"mp4a"))
        if not audio_mp4:
            return {"ok": False, "kind": "not_audio",
                    "status": status,
                    "message": f"地址是 {mime}，iOS 无法播放"}
    # Non-audio 200s (HTML/JSON error pages, captchas, images) are
    # refused by mime whitelist AND by magic: a whitelisted mime
    # with an HTML head is a mislabelled error page, and a generic
    # mime needs recognised audio bytes to be believed.
    if mime not in _PROBE_AUDIO_MIMES \
            and mime not in _PROBE_GENERIC_MIMES \
            and mime != "video/mp4":
        return {"ok": False, "kind": "not_audio", "status": status,
                "message": "地址不是音频"}
    if (result.get("body") or b"").startswith(b"OggS"):
        # Ogg/Opus bytes under a generic mime and a suffixless
        # URL slipped past the suffix/mime refusals above and
        # read as a generic not_audio; name the container.
        return {"ok": False, "kind": "not_audio", "status": status,
                "message": "地址是 ogg 容器，iOS 无法播放"}
    if not _audio_magic(result.get("body") or b""):
        return {"ok": False, "kind": "not_audio", "status": status,
                "message": "地址不是音频"}
    total = None
    content_range = headers.get("content-range") or ""
    # Upstream headers are untrusted: a 5000-digit content-length
    # made int() raise ValueError (Python's digit cap) and turned
    # the verdict into a 500. Anything past 19 digits is not a real
    # byte count; treat the size as unknown.
    def _byte_count(text):
        text = (text or "").strip()
        return int(text) if text.isdigit() and len(text) <= 19 else None
    body = result.get("body") or b""
    if status == 206:
        # Only a well-formed range starting where we asked
        # (bytes=0-41) proves a total: "bytes abc/5000000" and
        # offset slices used to lend their claimed total to a
        # head that was never served.
        match = re.fullmatch(
            r"bytes (\d{1,19})-(\d{1,19})/(\d{1,19}|\*)",
            content_range.strip())
        if match:
            start, end = int(match.group(1)), int(match.group(2))
            claimed = _byte_count(match.group(3))
            # The slice must match the bytes actually served:
            # "bytes 0-41/99000000" over a whole 350KB
            # placeholder body lent the placeholder a 99MB
            # total and it passed the size floor. A truncated
            # head likewise cannot exceed the declared slice.
            slice_len = end - start + 1
            body_len = len(result.get("body") or b"")
            consistent = (body_len <= slice_len
                          if result.get("truncated")
                          else body_len == slice_len)
            if start == 0 and end >= start and consistent and (
                    claimed is None or end < claimed):
                total = claimed
    elif not result.get("truncated"):
        # A 2xx body read to the end IS the whole file, whatever
        # Content-Length claimed: a placeholder declaring 99 MB
        # and serving 350 KB whole used to pass as playable, and
        # a real file declaring 100 bytes read as placeholder.
        total = len(body)
    else:
        total = _byte_count(headers.get("content-length"))
    if total is not None and total < len(body):
        # Declared total contradicted by bytes already in hand
        # (206 total=42 with a truncated 384 KB head): the header
        # is lying, so the size is unknown again -- proven bytes
        # or a HEAD decide, not the lie.
        total = None
    # Evidence floor: bytes already in hand. A truncated read
    # proves the file is larger than the head cap; a 206 slice
    # proves only its own length.
    proven = len(body)
    def _size_ok(size):
        if duration_ms and duration_ms > 0:
            return size * 8 / (duration_ms / 1000) >= PROBE_MIN_BITRATE
        return size >= PROBE_PLACEHOLDER_FLOOR
    if total is None and not _size_ok(proven):
        # Unknown total used to pass as playable, so a placeholder
        # served chunked (or 206 with content-range */*) bypassed
        # the size check entirely. One HEAD inside the same 6s
        # budget usually declares the length; still unknown after
        # that is unverified, not playable.
        remaining = deadline - time.monotonic()
        if remaining > 0.5:
            try:
                head = fetch_public(
                    result["url"], method="HEAD",
                    headers=_probe_headers({"User-Agent": "Mozilla/5.0"}),
                    max_bytes=1024,
                    timeout=httpx.Timeout(remaining,
                                          connect=min(5.0, remaining)))
                if 200 <= head["status"] <= 299:
                    claimed = _byte_count(
                        head["headers"].get("content-length"))
                    if claimed is not None and claimed >= len(body):
                        total = claimed
            except ScriptError:
                pass
    if total is not None:
        if not _size_ok(total):
            return {"ok": False, "kind": "placeholder", "status": status,
                    "message": "地址是试听/占位音频"}
    elif not _size_ok(proven):
        return {"ok": False, "kind": "unverified", "status": status,
                "actual_quality": probe_actual_quality(
                    body, total, duration_ms),
                "message": "无法确认音频大小，疑似试听/占位音频"}
    return {"ok": True, "kind": "playable", "status": status,
            "total": total, "content_type": mime, "message": "地址可播",
            "actual_quality": probe_actual_quality(
                body, total, duration_ms)}
