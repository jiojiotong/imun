import hashlib
import json
import asyncio
import logging
import re
import secrets
import threading
from contextlib import suppress
from datetime import datetime, timedelta
from typing import Annotated
from .admin_auth import router as auth_routes
from .admin import router as admin_routes
from .ops import AUTH_WRITE_LOCK, TokenSession, runtime
from .licensed import mode_info as _partner_mode_info, reload_exports
from contextlib import asynccontextmanager
from fastapi import Depends, FastAPI, Header, HTTPException, Path, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.middleware.gzip import GZipMiddleware
import time as _time
from .catalog import router
from sqlalchemy import and_, delete as sql_delete, inspect as sql_inspect, or_, select, func, text as sql_text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, object_session
from sqlalchemy.orm.exc import StaleDataError
from .config import settings
from typing import Literal
from pydantic import (BaseModel, ConfigDict, Field, field_validator,
                      model_validator)
from . import audio_sources
from .lx_runtime import pool as lx_pool
from .resolve import router as resolve_routes, warm_sources
from . import song_cache
from .song_cache import router as song_cache_routes
from .own_source import router as own_source_routes
from .db import (AudioSource, Base, Favorite, Playlist,
                 PlaylistIdempotency, PlaylistSong, SessionLocal,
                 User, db_session, engine, init_db)
from .schemas import (METADATA_KEYS, CatalogItem, Credentials,
                      coerce_metadata_input,
                      FavoriteCreate, FavoriteResponse, LoginCredentials,
                      ProfileResponse, ProfileUpdate, TokenResponse,
                      clean_display_name, clean_metadata, clean_payload,
                      clean_remote_id, clean_subtitle, clean_text,
                      clean_title, clean_url, prefer_cover)
from .security import (current_user, hash_password, issue_token,
                       password_has_invisible_edge, same_password,
                       verified_subject, verify_password)

log = logging.getLogger("imun.main")

# Repetitive abuse-path warnings (429s, oversized bodies) are
# attacker-paced: one line per request lets a flood fill docker
# logs and bury real errors. One line per key per minute, with
# the suppressed count folded into the next line.
_log_throttle: dict[str, list] = {}


def _log_throttled(key: str, message: str, *args,
                   exc_info=False) -> None:
    now = _time.monotonic()
    state = _log_throttle.get(key)
    if state is not None and now - state[0] < 60:
        state[1] += 1
        return
    suppressed = state[1] if state is not None else 0
    _log_throttle[key] = [now, 0]
    if suppressed:
        log.warning(message + " (suppressed %d similar)",
                    *args, suppressed, exc_info=exc_info)
    else:
        log.warning(message, *args, exc_info=exc_info)

# Path ids bounded to SQLite int64: bigger values fail validation
# (422) instead of overflowing the driver into a 500.
IdPath = Annotated[int, Path(ge=1, le=2**63 - 1)]

# Favorites/playlist writes are check-then-write (cap count, existing
# row, tail position) against SQLite from a threadpool. Serializing
# them process-wide (single worker by design) makes the cap check and
# the insert one atomic step; the unique constraints remain the
# backstop, not the mechanism.
_write_lock = threading.RLock()

# Providers whose remote ids are plain integers upstream. A variant
# copy of the same id with leading zeros ("0123" from an import or
# an older client vs "123" from the catalog) used to store as a
# second favorite / playlist song that neither deduped nor deleted
# with the first. QQ mids and KuGou hashes are alphanumeric and
# case-sensitive, so they are never rewritten.
_NUMERIC_ID_PROVIDERS = frozenset({"netease", "qishui", "bodian"})


def _normalize_remote_id(provider: str, remote_id: str) -> str:
    if provider in _NUMERIC_ID_PROVIDERS:
        # Unicode digit spellings (fullwidth １２３, Arabic-Indic
        # ١٢٣) of the same numeric id stored as a second
        # favorite/song beside the ASCII copy.
        import unicodedata
        digits = []
        for ch in remote_id:
            try:
                digits.append(str(unicodedata.digit(ch)))
            except ValueError:
                digits = None
                break
        if digits:
            return "".join(digits).lstrip("0") or "0"
    return remote_id


def _remote_id_match(column, provider: str, normalized: str):
    """Column predicate matching a normalized id and any legacy
    leading-zero variant row stored before normalization existed,
    so those rows still merge/delete instead of becoming
    undeletable duplicates beside the normalized copy."""
    if provider not in _NUMERIC_ID_PROVIDERS \
            or not normalized.isascii() or not normalized.isdigit():
        return column == normalized
    stripped = func.ltrim(column, "0")
    return or_(column == normalized, stripped == normalized,
               and_(normalized == "0", stripped == ""))


def _canonical_remote_id(provider: str, remote_id: str | None) -> str:
    """The identity a stored row reads back as.

    Rows written before clean_remote_id existed (or hand-edited)
    can carry surrounding/internal whitespace or invisible format
    characters (" 456 ", "4\\u200b56"): normalization alone left
    those spellings intact, so the row read back under a key the
    client never sends -- re-adding created a second copy beside
    it, and playlist delete/reorder matched nothing. Canonicalize
    through the same cleaning new writes get; an id that is empty
    after cleaning (or still overlong) stays visibly unusable for
    the caller's length/empty checks instead of raising here.
    """
    raw = remote_id or ""
    try:
        return _normalize_remote_id(provider, clean_remote_id(raw))
    except ValueError:
        stripped = re.sub(
            r"[\s\x00-\x1f\x7f-\u009f\u2028\u2029\u00ad"
            r"\u061c\u180e\u200b\u200e\u200f\u202a-\u202e"
            r"\u2060-\u2064\u2066-\u206f\ufe00-\ufe0f\ufeff"
            r"\ufff9-\ufffb\U000e0001\U000e0020-\U000e007f"
            r"\U000e0100-\U000e01ef]+",
            "", raw)
        return _normalize_remote_id(provider, stripped)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings.validate_runtime()
    init_db()
    runtime.boot()
    reload_exports()
    worker = asyncio.create_task(runtime.persist_metrics())
    # Startup warm-up/sync failures used to die as unretrieved
    # task/future exceptions: the service looked healthy while
    # sources stayed cold and the NAS catch-up never ran.
    def _startup_done(label):
        def done(task):
            if not task.cancelled() and task.exception() is not None:
                log.warning('startup %s failed', label,
                            exc_info=task.exception())
        return done
    warm = asyncio.create_task(warm_sources())
    warm.add_done_callback(_startup_done('warm_sources'))
    # The qishui account restore (Chromium + profile verify)
    # was lazy: after a restart the first tap paid it serially
    # and concurrent shelf/mode requests queued on its lock
    # (2026-12-22 00:32 CST familiar 4847ms, ~3.1s restore
    # queue). Restore + signer/cookie warm in the background
    # alongside the source warm; no saved session is a no-op.
    from . import account_qishui
    account_warm = asyncio.create_task(
        account_qishui.warm_account())
    account_warm.add_done_callback(
        _startup_done('qishui account warm'))
    sync = asyncio.get_running_loop().run_in_executor(
        None, song_cache.sync_missing_to_nas)
    sync.add_done_callback(_startup_done('song cache NAS sync'))
    # Audio-source auto-update: re-fetch enabled sources with a
    # stored source_url every 6h (first round after warm-up);
    # only a changed script that passes validation + probe is
    # stored, failures keep the working script.
    from . import source_updates
    source_update = asyncio.create_task(source_updates.update_loop())
    source_update.add_done_callback(
        _startup_done('source update loop'))
    try:
        yield
    finally:
        worker.cancel()
        warm.cancel()
        account_warm.cancel()
        source_update.cancel()
        # The NAS catch-up future was never cancelled or awaited:
        # stuck in a CIFS listdir/stat, its executor thread held
        # interpreter exit until docker escalated to SIGKILL.
        # Cancel what has not started, signal the song-cache
        # pools to stop between chunks, and wait only bounded
        # time for the rest.
        sync.cancel()
        song_cache.shutdown()
        with suppress(asyncio.CancelledError):
            await worker
        with suppress(asyncio.CancelledError):
            await warm
        with suppress(asyncio.CancelledError):
            await account_warm
        with suppress(asyncio.CancelledError):
            await source_update
        try:
            await asyncio.wait_for(asyncio.shield(sync), timeout=5)
        except (TimeoutError, asyncio.CancelledError):
            log.warning('startup NAS sync still running at '
                        'shutdown; abandoning it')
        try:
            runtime.flush()
        except Exception:
            log.warning('traffic flush failed at shutdown',
                        exc_info=True)
        try:
            from .providers import PROVIDERS
            PROVIDERS['qishui']._flush_seen_persist(force=True)
        except Exception:
            log.warning('feed seen flush failed at shutdown',
                        exc_info=True)
        await lx_pool.shutdown()

app = FastAPI(title="imun catalog server", version="1.0.0", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


def _route_path(scope):
    """Path as the routers see it, root_path stripped.

    Behind a path-prefix proxy (root_path=/imun) scope["path"]
    still carries the prefix, so every startswith("/admin") /
    "/v1/" decision in the middleware below -- body limits,
    rate buckets, CSP, revoked-token refusal, gzip bypass --
    silently missed and e.g. a 5MB script import hit the
    64KB ordinary-JSON cap."""
    path = scope.get("path", "")
    root = (scope.get("root_path") or "").rstrip("/")
    if root and (path == root or path.startswith(root + "/")):
        return path[len(root):] or "/"
    return path


class _SelectiveGZip(GZipMiddleware):
    """GZipMiddleware compresses synchronously on the event loop.
    Admin responses carry whole audio-source scripts (MBs of JSON,
    ~10-25ms of gzip each) and the signed cache stream is already
    compressed audio; neither belongs on the loop. Public catalog
    and /v1 JSON still compress."""

    async def __call__(self, scope, receive, send):
        path = _route_path(scope)
        if scope.get("type") == "http" and (
                path.startswith("/admin") or "/v1/me/cache/" in path):
            await self.app(scope, receive, send)
            return
        await super().__call__(scope, receive, send)


app.add_middleware(_SelectiveGZip, minimum_size=1024)


class _BodyLimit:
    """Cap request bodies before any parsing happens.

    Ordinary JSON is small; the admin audio-source endpoints carry a
    whole LX script (5 MB cap in validation, 6 MB here for the JSON
    envelope), and playlist reorder carries up to 10000 id pairs.
    The body is pre-read with a hard byte count, so a chunked upload
    without Content-Length is bounded exactly like a declared one --
    checking the header alone would let chunked bodies through
    unbounded. Pre-reading is safe at these sizes and the buffered
    body is replayed to the app unchanged.
    """

    def __init__(self, app):
        self.app = app

    _SCRIPT_PATHS = frozenset({
        "/admin/api/audio-sources",
        "/admin/api/audio-sources/probe",
        "/admin/api/audio-sources/test",
    })
    _ORDER_PATH = re.compile(r"^/v1/me/playlists/\d+/songs/order$")
    _SOURCE_UPDATE_PATH = re.compile(r"^/admin/api/audio-sources/\d+$")

    @classmethod
    def _limit(cls, path: str) -> int:
        if path in cls._SCRIPT_PATHS \
                or cls._SOURCE_UPDATE_PATH.match(path):
            return settings.script_body_limit_bytes
        if path == "/v1/me/avatar":
            # Client downsizes to a small JPEG; 1 MB is headroom,
            # not an invitation to store camera originals.
            return 1024 * 1024
        if path in ("/admin/api/audio-sources/probe-request",
                    "/admin/api/audio-sources/probe-confirm"):
            # probe-confirm carries the script's declared
            # capabilities verbatim from the browser sandbox; a
            # verbose declaration passed the probe and then 413'd
            # at confirm under the ordinary 64 KB cap, so the
            # source could not be imported at all. Sanitizing
            # still bounds what is stored.
            return 1024 * 1024
        if cls._ORDER_PATH.match(path):
            # Scales with the song cap it must carry (~384 bytes a
            # [provider, remote_id] pair at the 256-char id limit),
            # floored at the old 1 MB and capped so a raised cap
            # cannot turn this into an unbounded pre-auth buffer.
            return min(20 * 1024 * 1024,
                       max(1024 * 1024,
                           settings.max_songs_per_playlist * 384))
        return settings.body_limit_bytes

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        limit = self._limit(_route_path(scope))
        declared = None
        for name, value in scope.get("headers", []):
            if name == b"content-length":
                try:
                    declared = int(value)
                except ValueError:
                    declared = None
        if declared is not None and declared > limit:
            await self._reject(send, limit, _route_path(scope))
            return
        if scope.get("method") in ("GET", "HEAD", "OPTIONS"):
            # No pre-read for bodyless methods, but a declared
            # oversize body is still refused above instead of
            # being uploaded whole and discarded unread.
            await self.app(scope, receive, send)
            return
        chunks, total = [], 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            if message["type"] != "http.request":
                continue
            body = message.get("body", b"")
            total += len(body)
            if total > limit:
                await self._reject(send, limit, _route_path(scope))
                return
            chunks.append(body)
            if not message.get("more_body"):
                break
        buffered = b"".join(chunks)
        sent = False

        async def replay():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": buffered,
                        "more_body": False}
            return await receive()

        await self.app(scope, replay, send)

    @staticmethod
    async def _reject(send, limit, path=""):
        _log_throttled("body-limit",
                       "request body over limit path=%s bytes>%d",
                       path, limit)
        # State the limit accurately: limit // 1024 reported a
        # 1500-byte cap as "1 KB" and the 16 MB script envelope as
        # "16384 KB".
        if limit >= 1024 * 1024:
            shown = f"{limit / (1024 * 1024):g} MB"
        elif limit >= 1024:
            shown = f"{limit / 1024:g} KB"
        else:
            shown = f"{limit} 字节"
        payload = json.dumps(
            {"detail": f"请求内容过大（上限 {shown}）"},
            ensure_ascii=False).encode()
        await send({"type": "http.response.start", "status": 413,
                    "headers": [(b"content-type",
                                 b"application/json; charset=utf-8"),
                                (b"content-length",
                                 str(len(payload)).encode())]})
        await send({"type": "http.response.body", "body": payload})


app.add_middleware(_BodyLimit)
app.include_router(router)
app.include_router(auth_routes)
app.include_router(admin_routes)
app.include_router(resolve_routes)
app.include_router(song_cache_routes)
app.include_router(own_source_routes)

@app.middleware('http')
async def controls(request, call_next):
    _started=_time.monotonic()
    path = _route_path(request.scope)
    client = request.client.host if request.client else 'unknown'
    key = None
    if path == '/healthz':
        # Unauthenticated and DB-touching: generous (health checks
        # poll it) but bounded, so it cannot be used as a free
        # request amplifier.
        key = 'healthz'
    elif path.startswith('/admin') and request.method in ('GET', 'HEAD'):
        # Console reads (overview, users, song-cache scan, static
        # files) were unlimited; only POSTs were bucketed.
        key = 'console-get'
    elif path.startswith('/admin/api/') and request.method == 'POST':
        # verify_shot polls ~1.4/s and verify_input carries pointer/text
        # events; sharing the 90/min console bucket starved them into
        # 429s that silently dropped the SMS code (2026-12-18). The same
        # applies to the account check poll (every few seconds per
        # provider while a login is pending) and to batch probing, which
        # spends a reprobe + probe-confirm per source: all of those ride
        # the roomy console-probe bucket, not the 90/min console one.
        # The provider catalog check stays on console: it is a manual,
        # upstream-hammering action, not a poll.
        # Probe prepare ('/audio-sources/probe') belongs in the probe
        # bucket too: a batch import spends one prepare per source,
        # and on the 90/min console bucket it starved mid-batch.
        # Exact admin-auth paths only: endswith('/password')
        # also caught the per-user password reset
        # (/admin/api/users/<id>/password), so resetting a few
        # users shared the 10/min login bucket and 429'd.
        key = 'console-auth' if path in ('/admin/api/activate','/admin/api/login','/admin/api/password') else 'console-probe' if path.endswith(('/audio-sources/probe','/audio-sources/probe-request','/audio-sources/probe-media','/audio-sources/probe-confirm','/reprobe','/verify_shot','/verify_input','/verify_cancel')) or (path.startswith('/admin/api/accounts/') and path.endswith('/check')) else 'console'
    elif path.startswith('/v1/me/cache/'):
        key = None  # signed stream URL; Range requests must not 429
    elif path.startswith('/v1/'):
        # Password change verifies the current password (pbkdf2):
        # it belongs in the tight auth bucket, not the roomy api
        # one where it could be used to guess passwords at
        # 240/min. Refresh/logout get their own buckets: they
        # shared the 12/min auth bucket, so a failed-login flood
        # from the same NAT address 429'd a legitimate logout --
        # and the token the user meant to kill stayed valid --
        # and starved refresh into a forced re-login. Neither
        # endpoint verifies a password; both still require a
        # genuinely signed token before doing any DB work.
        key = ('auth-refresh' if path == '/v1/auth/refresh'
               else 'auth-logout' if path == '/v1/auth/logout'
               else 'auth' if (path.startswith('/v1/auth/')
                               or path == '/v1/me/password')
               else 'api')
    else:
        key = 'other'
    try:
        # Server-side logout: a revoked token is refused here, before
        # routing, so it dies on every endpoint at once. The set holds
        # digests only and is reloaded from the DB at boot.
        auth_header = request.headers.get('authorization', '')
        if (path.startswith('/v1/')
                and path != '/v1/auth/logout'
                and auth_header.lower().startswith('bearer ')
                and hashlib.sha256(
                    auth_header[7:].strip().encode()).hexdigest()
                in runtime.revoked_tokens):
            reply = JSONResponse({'detail':'登录已退出，请重新登录'},
                                 status_code=401)
        elif key and not runtime.allowed((key,client), _limit := {'console-auth':10,'console':90,'console-probe':600,'auth':12,'auth-refresh':30,'auth-logout':30,'console-get':600,'healthz':120,'other':300}.get(key,runtime.controls.per_minute)):
            _log_throttled('rate-limit:' + key,
                           'rate limited bucket=%s path=%s client=%s',
                           key, path, client)
            reply = JSONResponse({'detail':'操作频繁，请稍后再试'},status_code=429,headers={'Retry-After':str(runtime.retry_after((key,client),_limit))})
        else:
            reply = await call_next(request)
    except Exception:
        if path.startswith('/v1/'): runtime.count(request,500)
        raise
    if path.startswith('/v1/'):
        runtime.count(request,reply.status_code)
    if path.startswith('/admin'):
        if path.endswith('/admin/probe-worker.js'):
            # Dedicated CSP for the probe sandbox worker only: the untrusted
            # LX script needs eval, but the worker gets no network, no
            # subresources and no nested workers. The admin page CSP below
            # stays strict (no unsafe-eval anywhere near the console).
            reply.headers['Content-Security-Policy'] = "default-src 'none'; script-src 'unsafe-eval'; connect-src 'none'; worker-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'; object-src 'none'; img-src 'none'; style-src 'none'; font-src 'none'; media-src 'none'; manifest-src 'none'"
        else:
            reply.headers['Content-Security-Policy'] = "default-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'; object-src 'none'; worker-src 'self'; style-src 'self'; img-src 'self' data:"
        reply.headers['X-Frame-Options']='DENY'
        reply.headers['Referrer-Policy']='no-referrer'
    # Slow-request visibility: access logs are off and only 5xx
    # were logged, so a catalog/resolve path degrading to 10s+
    # successes was invisible in docker logs. Cache streams are
    # long by design and excluded.
    _dur = _time.monotonic() - _started
    if _dur > 5 and not path.startswith('/v1/me/cache/'):
        _log_throttled('slow:' + ('v1' if path.startswith('/v1/')
                                  else 'admin' if path.startswith('/admin')
                                  else 'other'),
                       'slow request path=%s status=%d dur=%.1fs',
                       path, reply.status_code, _dur)
    reply.headers['Cache-Control']='private, no-store'
    reply.headers['Server-Timing']=f'app;dur={(_time.monotonic()-_started)*1000:.0f}'
    reply.headers['X-Content-Type-Options']='nosniff'
    return reply


# HEAD support for /healthz and the admin static files: FastAPI
# GET routes no longer answer HEAD implicitly (405), which broke
# health probes and cache validators that HEAD first. Rewrite
# those exact paths to GET and strip the body, keeping the GET
# headers (content-length/etag) intact. Other paths keep their
# real method semantics.
_HEAD_AS_GET_PATHS = frozenset({
    '/healthz', '/admin', '/admin/', '/admin/app.js',
    '/admin/probe.js', '/admin/probe-worker.js',
    '/admin/screen.css'})


class _HeadAsGet:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get('type') != 'http' \
                or scope.get('method') != 'HEAD' \
                or _route_path(scope) not in _HEAD_AS_GET_PATHS:
            await self.app(scope, receive, send)
            return
        scope = dict(scope, method='GET')

        async def send_head(message):
            if message['type'] == 'http.response.body':
                message = dict(message, body=b'')
            await send(message)

        await self.app(scope, receive, send_head)


app.add_middleware(_HeadAsGet)


_FIELD_LABELS = {
    "email": "邮箱", "password": "密码", "current": "原密码",
    "title": "标题", "subtitle": "副标题", "remote_id": "歌曲编号",
    "id": "歌曲编号", "provider": "平台", "kind": "类型",
    "metadata": "附加信息", "cover_url": "封面地址", "songs": "排序列表",
    "favorite_id": "收藏编号", "playlist_id": "歌单编号",
    "uid": "用户编号", "source_id": "音源编号", "page": "页码",
    "q": "搜索词", "url": "地址", "script": "脚本", "name": "名称",
    "code": "激活码", "changes": "修改项", "expected": "修改项",
    "artists": "歌手", "album": "专辑", "duration_ms": "时长",
    "platform": "平台", "platform_id": "歌曲编号", "quality": "音质",
    "purpose": "用途", "qq_mid": "QQ 歌曲编号",
    "qq_media_mid": "QQ 媒体编号", "kugou_hash": "酷狗歌曲编号",
    "kugou_album_audio_id": "酷狗专辑编号", "items": "列表",
    "song": "歌曲", "enabled": "启用状态", "force": "强制导入",
    "status": "探活结论", "token": "探活凭证",
    "capabilities": "能力声明", "repo": "仓库地址",
    "method": "请求方法", "headers": "请求头", "body": "请求体",
    "form": "表单", "form_data": "表单", "binary": "二进制标记",
    "timeout_ms": "超时", "day": "日期", "limit": "数量",
    "offset": "偏移量", "refresh": "刷新标记", "exp": "过期时间",
    "sig": "签名", "filename": "文件名", "mode_id": "模式编号",
    "action": "操作", "play_count": "播放量", "track_count": "歌曲数",
    "payload": "附加信息", "active": "启用状态",
    "display_name": "名字", "avatar": "头像",
    "expected_active": "启用状态",
    "expected_password_version": "密码版本",
}


def _validation_detail(exc) -> str:
    """Specific Chinese reason per failed field, never echoing input
    (passwords ride in these bodies). Our own validators already raise
    Chinese messages; pydantic's stock messages are mapped by type."""
    reasons = []
    for error in exc.errors()[:4]:
        kind = error.get("type", "")
        if kind == "json_invalid":
            reasons.append("请求内容不是有效的 JSON")
            continue
        loc = [str(part) for part in error.get("loc", ())
               if part not in ("body", "query", "path", "header")]
        # A trailing index (items.0, songs.3.1, a JSON error
        # position) is not a field name: label by the nearest
        # named ancestor instead of echoing the bare number.
        named = [part for part in loc if not part.isdigit()]
        label = (_FIELD_LABELS.get(named[-1], "参数")
                 if named else "参数")
        if named and named[-1] == "songs" and loc[-1].isdigit():
            # songs.<i>.0 is the provider, .1 the remote id.
            label = "平台" if loc[-1] == "0" else "歌曲编号"
        ctx = error.get("ctx") or {}
        if kind == "missing":
            reasons.append(f"缺少{label}")
        elif kind in ("string_too_short", "too_short"):
            reasons.append(f"{label}太短（至少 {ctx.get('min_length', '?')} 位）")
        elif kind in ("string_too_long", "too_long"):
            reasons.append(f"{label}太长（最多 {ctx.get('max_length', '?')} 位）")
        elif kind in ("greater_than_equal", "greater_than",
                      "less_than_equal", "less_than"):
            reasons.append(f"{label}超出允许范围")
        elif kind == "literal_error":
            reasons.append(f"{label}取值无效")
        elif kind == "extra_forbidden":
            # The field name is attacker-controlled: flatten
            # control characters and cap it before echoing.
            # Bidi/format characters too: U+202E in a field
            # name reversed the echoed detail's rendering.
            field = re.sub(
                r"[\x00-\x1f\x7f\u200b-\u200f\u202a-\u202e"
                r"\u2060-\u2064\ufeff]+", " ",
                loc[-1] if loc else "")[:64]
            reasons.append(f"不认识的字段「{field}」")
        elif kind in ("int_parsing", "int_type", "int_from_float",
                      "float_parsing", "float_type", "bool_parsing",
                      "bool_type", "string_type", "list_type",
                      "dict_type", "tuple_type", "model_type",
                      "string_pattern_mismatch", "date_parsing",
                      "date_type", "datetime_parsing", "enum"):
            reasons.append(f"{label}格式不正确")
        elif "email" in kind or label == "邮箱":
            reasons.append("邮箱格式不正确")
        else:
            message = str(error.get("msg", ""))
            # Value-error messages from our validators are already
            # Chinese and specific; anything else stays generic.
            if any("\u4e00" <= ch <= "\u9fff" for ch in message):
                reasons.append(message.removeprefix("Value error, "))
            else:
                reasons.append(f"{label}格式不正确")
    return "；".join(dict.fromkeys(reasons)) or "参数格式不正确"


@app.exception_handler(RequestValidationError)
async def bad_input(request, exc):
    return JSONResponse({"detail": _validation_detail(exc)}, status_code=422)


_HTTP_DETAIL_ZH = {
    400: "请求无效", 401: "请先登录", 403: "没有权限",
    404: "请求的接口不存在", 405: "请求方法不支持",
    409: "状态冲突，请刷新后重试", 413: "请求内容过大",
    422: "参数格式不正确", 429: "操作频繁，请稍后再试",
    500: "服务器内部错误，请稍后重试", 502: "上游服务异常，请稍后重试",
    503: "服务暂时不可用，请稍后重试",
}


@app.exception_handler(StarletteHTTPException)
async def http_error(request, exc):
    # Our own HTTPExceptions already carry Chinese detail; framework
    # defaults (404 Not Found, 405 Method Not Allowed...) are mapped.
    detail = exc.detail if isinstance(exc.detail, str) else ""
    if not any("\u4e00" <= ch <= "\u9fff" for ch in detail):
        detail = _HTTP_DETAIL_ZH.get(exc.status_code, "请求失败")
    if exc.status_code >= 500:
        log.error("http %d path=%s detail=%s",
                  exc.status_code, request.url.path, detail)
    return JSONResponse({"detail": detail}, status_code=exc.status_code,
                        headers=getattr(exc, "headers", None) or {})


@app.exception_handler(OverflowError)
async def overflow_error(request, exc):
    # An integer beyond SQLite int64 (e.g. a forged token sub) reaching
    # the driver: an auth failure when a token was presented, a bad
    # parameter otherwise -- never a bare 500.
    log.warning("integer overflow path=%s", request.url.path)
    if request.headers.get("authorization"):
        return JSONResponse({"detail": "登录已失效，请重新登录"},
                            status_code=401)
    return JSONResponse({"detail": "参数超出允许范围"}, status_code=422)


@app.exception_handler(Exception)
async def unhandled_error(request, exc):
    log.exception("unhandled error path=%s method=%s",
                  request.url.path, request.method)
    return JSONResponse({"detail": "服务器内部错误，请稍后重试"},
                        status_code=500)


def _health_observability():
    """NAS mount / disk free / partner-export status for healthz.

    Observability only, never a death sentence: a down NAS, a
    filling disk or an expired partner export must be visible
    here without 503ing (restarting fixes none of them and
    would loop). Nothing here stats the NAS itself -- a dead
    CIFS mount can hang a stat; /proc/mounts answers from the
    kernel's table instead."""
    import os
    import shutil
    fields = {"nas_mounted": False, "disk_free_bytes": None,
              "backup_age_hours": None, "cache_bytes": None,
              "nas_pending": None, "platforms": {},
              "partner_exports": {}}
    nas_dir = (settings.song_cache_nas_dir or "").strip()
    if nas_dir:
        try:
            with open("/proc/mounts", encoding="utf-8") as handle:
                mounts = {}
                for line in handle:
                    parts = line.split()
                    if len(parts) > 2:
                        mounts[parts[1].replace("\\040", " ")] = \
                            parts[2]
            # An ancestor tmpfs/overlay mount (e.g. /tmp) is not
            # the NAS: count a network filesystem anywhere above
            # the dir, or a mount exactly at the dir / its
            # parent (the container's /mnt/nas-music bind).
            target = os.path.abspath(nas_dir)
            near = {target, os.path.dirname(target)}
            path = target
            while path != "/":
                fstype = mounts.get(path)
                if fstype and (path in near or fstype in (
                        "cifs", "smb3", "nfs", "nfs4",
                        "fuse.sshfs")):
                    fields["nas_mounted"] = True
                    break
                path = os.path.dirname(path)
        except OSError:
            # Non-Linux dev host: fall back to ismount on the
            # configured dir and its parent only (still no
            # listing, and no ancestor-mount false positive).
            target = os.path.abspath(nas_dir)
            fields["nas_mounted"] = bool(
                os.path.ismount(target)
                or os.path.ismount(os.path.dirname(target)))
    try:
        cache_dir = settings.song_cache_dir
        probe = cache_dir
        while probe and not os.path.isdir(probe):
            parent = os.path.dirname(probe)
            if parent == probe:
                break
            probe = parent
        fields["disk_free_bytes"] = \
            shutil.disk_usage(probe or "/").free
    except OSError:
        fields["disk_free_bytes"] = None
    # Signer + source-update round observability: counts and
    # cooldowns only, never URLs/tokens/messages. A signer in
    # cooldown or an update round stuck running used to be
    # invisible here while healthz stayed green.
    try:
        from . import account_qishui
        fields["qishui_signer"] = \
            account_qishui.signer_observability()
    except Exception:
        fields["qishui_signer"] = {"configured": False,
                                   "cooling_down": False,
                                   "cooldown_seconds": 0}
    try:
        from . import source_updates
        fields["source_updates"] = \
            source_updates.update_observability()
    except Exception:
        fields["source_updates"] = {"running": False}
    # Partner EXPORTS (optional signed catalog files), not
    # platform health: the old "partners: absent" read as
    # both platforms down while they were fine. Named for
    # what it is, with the licensed flag that decides
    # whether absence matters at all.
    partner_exports = {}
    for provider in ("netease", "qishui"):
        try:
            info = _partner_mode_info(provider)
            partner_exports[provider] = {
                "status": info.get("status"),
                "licensed": bool(info.get("licensed"))}
        except Exception:
            partner_exports[provider] = {
                "status": "unknown", "licensed": False}
    fields["partner_exports"] = partner_exports
    # Platform account/degraded status (no account ids): a
    # logged-out qishui/netease silently serving anonymous
    # draws was invisible here.
    platforms = {}
    try:
        from . import account_qishui, account_netease
        from .providers import PROVIDERS
        for name, account in (("qishui", account_qishui),
                              ("netease", account_netease)):
            adapter = PROVIDERS.get(name)
            platforms[name] = {
                "account": bool(account.account_identity()),
                "degraded": bool(
                    getattr(adapter, "degraded_shelf", False)
                    or getattr(adapter, "degraded_search",
                               False)
                    or getattr(adapter, "degraded_radios",
                               False)
                    or getattr(adapter, "degraded_modes",
                               False))}
    except Exception:
        platforms = {}
    fields["platforms"] = platforms
    # Newest DB backup age (auto or manual, dig round 8:
    # a fresh manual backup beside a stalled daily job
    # still means a restorable copy exists): the daily
    # backup silently stopping was invisible until a
    # restore was needed.
    try:
        import glob as _glob
        import time as _time_mod
        db_path = settings.database_url.split("sqlite:///", 1)[-1]
        backup_dir = os.path.join(
            os.path.dirname(db_path), "backups") \
            if db_path and not db_path.startswith(":") else ""
        stamps = [os.path.getmtime(path) for path in
                  _glob.glob(os.path.join(
                      backup_dir, "imun-*.db"))]
        if stamps:
            fields["backup_age_hours"] = round(
                max(0.0, (_time_mod.time() - max(stamps)) / 3600),
                2)
    except Exception:
        fields["backup_age_hours"] = None
    try:
        from . import song_cache
        fields.update(song_cache.observability())
    except Exception:
        pass
    return fields


def _healthz_detailed(request) -> bool:
    """Detailed observability only for loopback (the Docker
    healthcheck / local curl; uvicorn proxy-headers rewrite
    request.client to the real public IP behind nginx) or a
    valid admin session. Public anonymous callers get ok /
    service / database only (dig round 7): disk free, cache
    size, NAS/backup/platform account state are operator
    facts, not a public status page. A direct internal call
    (request None, tests) is detailed. Existing consumers
    checked: Docker HEALTHCHECK and README curl are loopback,
    the App does not read healthz fields."""
    if request is None:
        return True
    host = request.client.host if request.client else ""
    if host in ("127.0.0.1", "::1", "localhost"):
        return True
    try:
        from .admin_auth import COOKIE, digest as _admin_digest
        from .ops import AdminSession, Operator
        token = request.cookies.get(COOKIE, "")
        if not token:
            return False
        with SessionLocal() as db:
            operator = db.get(Operator, 1)
            record = db.get(AdminSession, _admin_digest(token))
            return bool(operator and operator.password_hash
                        and record
                        and record.expires > _time.time())
    except Exception:
        return False


@app.api_route("/healthz", methods=["GET", "HEAD"])
def healthz(request: Request = None):
    # Real check, still light. Counting sqlite_master was not
    # enough: if the DB file is lost, SQLite recreates an empty
    # one on connect and the count succeeds -- green health over
    # an empty database. Require every model table to exist (the
    # old four-table list stayed green with e.g. the token-session
    # or traffic table gone) and prove the database is writable:
    # a read-only mount / full disk passed the SELECT checks
    # while every write 500ed. Cache-dir writability and uptime
    # ride along as observability only: a full cache disk must
    # not restart-loop the container.
    import os
    detailed = _healthz_detailed(request)
    checks = {"database": "error",
              **(_health_observability() if detailed else {})}
    # Observability only, like song_cache_writable below: a
    # missing Node/worker must be visible here (it used to boot
    # green while every resolve failed), but must not 503 --
    # restarting cannot install Node and would loop.
    try:
        from .lx_runtime import node_available
        checks["lx_node_available"] = bool(node_available())
    except Exception:
        checks["lx_node_available"] = False
    try:
        with engine.connect() as connection:
            if engine.dialect.name == "sqlite":
                names = {row[0] for row in connection.execute(sql_text(
                    "SELECT name FROM sqlite_master WHERE type='table'"))}
                missing = set(Base.metadata.tables) - names
                if missing:
                    raise RuntimeError(
                        f"missing tables: {sorted(missing)}")
            else:
                # Same every-table check as SQLite: SELECT 1
                # FROM users stayed green with the token-session
                # or traffic table gone on Postgres.
                names = set(sql_inspect(connection).get_table_names())
                missing = set(Base.metadata.tables) - names
                if missing:
                    raise RuntimeError(
                        f"missing tables: {sorted(missing)}")
        if engine.dialect.name == "sqlite":
            # BEGIN IMMEDIATE takes the reserved lock without
            # writing anything; rollback releases it. A locked
            # database is writable-but-busy (a writer is mid-
            # transaction), not unhealthy. Short busy timeout so
            # the probe itself never stalls the health check.
            raw = engine.raw_connection()
            try:
                cursor = raw.cursor()
                # Save/restore: the raw connection returns to
                # the pool, and a bare PRAGMA set left every
                # later user of that connection with a 1s busy
                # timeout instead of the configured one.
                cursor.execute("PRAGMA busy_timeout")
                _saved_timeout = cursor.fetchone()[0]
                cursor.execute("PRAGMA busy_timeout=1000")
                try:
                    cursor.execute("BEGIN IMMEDIATE")
                    cursor.execute("ROLLBACK")
                except Exception as exc:
                    if "locked" not in str(exc).lower():
                        raise
                finally:
                    try:
                        cursor.execute(
                            f"PRAGMA busy_timeout={int(_saved_timeout)}")
                    except Exception:
                        pass
                    cursor.close()
            finally:
                raw.close()
        checks["database"] = "ok"
        checks["database_writable"] = True
    except Exception:
        # Throttled: a DB outage with a 10s health poll wrote a
        # full traceback per poll into docker logs.
        _log_throttled("healthz-db",
                       "healthz database check failed",
                       exc_info=True)
        if not detailed:
            return JSONResponse(
                {"ok": False, "service": "imun-server",
                 "database": "error"}, status_code=503)
        return JSONResponse({"ok": False, "service": "imun-server",
                             **checks}, status_code=503)
    # The cache dir is created lazily by the first lookup/
    # download, so on a fresh deploy it may not exist yet:
    # os.access on the missing dir reported not-writable while
    # the parent mount was fine. A missing dir under a writable
    # parent is writable-in-effect.
    if not detailed:
        return {"ok": True, "service": "imun-server",
                "database": "ok"}
    cache_dir = settings.song_cache_dir
    checks["song_cache_writable"] = os.access(
        cache_dir if os.path.isdir(cache_dir)
        else os.path.dirname(cache_dir) or "/", os.W_OK)
    return {"ok": True, "service": "imun-server", **checks,
            "uptime_seconds": max(
                0, int(_time.time()) - runtime.started)}

def _token_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _presented_token(request: Request) -> str:
    header = request.headers.get("authorization", "")
    return header[7:].strip() if header.lower().startswith("bearer ") else ""


def _token_claims(token: str) -> dict:
    """iat/exp of an already-verified token (current_user checked the
    signature on this same header before any caller gets here)."""
    import base64
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload))
    except Exception:
        return {}


def auth_result(user: User, db: Session | None = None,
                origin: int | None = None,
                chain: str | None = None,
                expected_hash: str | None = None,
                presented_digest: str | None = None) -> TokenResponse:
    # Issuance + session recording under the auth lock, with the
    # account state re-read inside it: verification (pbkdf2) happens
    # before the lock, so a password change / disable / logout that
    # landed while it ran must not be overwritten by a token bound
    # to the pre-change state. expected_hash is the hash the caller
    # verified against; presented_digest (refresh) must not have
    # been revoked by a logout that raced this renewal.
    with AUTH_WRITE_LOCK:
        if db is not None:
            fresh = db.get(User, user.id, populate_existing=True)
            if (fresh is None or not fresh.is_active
                    or (expected_hash is not None
                        and fresh.password_hash != expected_hash)):
                raise HTTPException(401, "账号不可用，请重新登录")
            user = fresh
            if presented_digest is not None:
                presented = db.get(TokenSession, presented_digest,
                                   populate_existing=True)
                if (presented_digest in runtime.revoked_tokens
                        or (presented is not None and presented.revoked)):
                    raise HTTPException(401, "登录已退出，请重新登录")
        issued = issue_token(user)
        now = int(_time.time())
        if db is not None:
            # Record the issuance so refresh can enforce the absolute
            # cap and logout can revoke this exact token (see
            # ops.TokenSession). Every token carries a jti, so each
            # login/refresh is its own row and chain member; a fresh
            # login starts a new chain, a refresh carries its
            # chain/origin over explicitly. The recorded expiry is
            # the JWT's own exp plus a day's grace: pruning the row
            # at (or a second before) the JWT expiry used to drop
            # the revocation while the token was still valid, and a
            # logged-out token briefly revived at the boundary.
            digest = _token_digest(issued)
            recorded_expires = int(
                _token_claims(issued).get("exp")
                or now + settings.access_token_minutes * 60) + 86400
            # A future origin (clock rollback between login and
            # refresh, a hand-edited row) made the chain age
            # negative and pushed the absolute cap out by the
            # offset on every refresh. Anchor at now instead.
            chain_origin = origin if origin is not None else now
            if chain_origin <= 0 or chain_origin > now:
                chain_origin = now
            recorded = False
            for _attempt in range(2):
                existing = db.get(TokenSession, digest)
                if existing is not None:
                    existing.chain = chain or secrets.token_hex(16)
                    existing.user_id = user.id
                    existing.origin = chain_origin
                    existing.expires = recorded_expires
                    existing.revoked = False
                    runtime.revoked_tokens.discard(digest)
                else:
                    db.add(TokenSession(
                        digest=digest,
                        chain=chain or secrets.token_hex(16),
                        user_id=user.id,
                        origin=chain_origin,
                        expires=recorded_expires,
                        revoked=False))
                try:
                    db.commit()
                    recorded = True
                    break
                except IntegrityError:
                    # Belt and braces behind the lock (a second
                    # process sharing the DB): re-read the winner's
                    # row instead of 500ing the login.
                    db.rollback()
            if not recorded:
                # Never hand out an unrecorded token: refresh
                # would anchor its absolute cap at each token's
                # own iat (renewable forever) and logout could
                # not revoke the chain. A retryable 503 beats a
                # silently unrevocable login.
                raise HTTPException(503, "登录状态保存失败，请重试")
        return TokenResponse(
            access_token=issued,
            expires_in=settings.access_token_minutes * 60,
            user_id=user.id,
            display_name=clean_display_name(user.display_name or ""),
            has_avatar=_has_avatar(user),
            avatar_version=user.avatar_version or 0)


def _user_by_email(db: Session, email: str) -> User | None:
    # Accounts created before emails were lowercased on write (or
    # restored from an older database) can carry a mixed-case
    # address: an exact match on the lowercased login email missed
    # them entirely (401 with the right password), and the
    # registration duplicate check missed them too, minting a
    # second account for the same address. Match case-insensitively;
    # the oldest row wins if duplicates already exist.
    if not settings.database_is_sqlite:
        # Postgres lower() is Unicode-aware; the match below is
        # already the whole story there.
        return db.scalar(select(User).where(
            func.lower(User.email) == email.lower()).order_by(User.id))
    # SQLite lower() folds ASCII only: a legacy row stored as
    # "\u00c4LICE@EXAMPLE.COM" never matched the lowercased login
    # email (401 with the right password), and the registration
    # duplicate check minted a second account for the address.
    # Candidates are the SQL match plus every non-ASCII address
    # (rare); Python lower() decides, oldest row wins.
    candidates = db.execute(
        select(User.id, User.email).where(or_(
            func.lower(User.email) == email.lower(),
            User.email.op("GLOB")("*[^ -~]*"))).order_by(User.id))
    for user_id, stored in candidates:
        if stored and stored.lower() == email.lower():
            return db.get(User, user_id)
    return None


def create_user(credentials: Credentials, db: Session) -> User:
    if not settings.register_enabled or not runtime.controls.registration: raise HTTPException(403, "注册暂未开放")
    # Same rule as password change / admin reset: leading/trailing
    # whitespace (including an all-spaces password) is refused at
    # registration, because the user will type it back without the
    # spaces and never get in. Login stays lenient so accounts
    # created before this rule can still sign in.
    if credentials.password != credentials.password.strip() \
            or not credentials.password.strip() \
            or password_has_invisible_edge(credentials.password):
        raise HTTPException(422, "密码不要带首尾空格或不可见字符")
    if credentials.display_name.strip() \
            and not clean_display_name(credentials.display_name):
        # A name made only of invisible format characters used
        # to register as nameless while the client believed the
        # required name was set (profile rename already refuses
        # it). A blank/whitespace name stays the documented
        # email-prefix fallback for older clients.
        raise HTTPException(422, "名字不能为空")
    email = credentials.email.lower()
    if _user_by_email(db, email) is not None:
        raise HTTPException(409, "这个邮箱已经注册")
    hashed = hash_password(credentials.password)
    # Hashing takes ~270ms: an admin closing registration in that
    # window must stop this signup too, not just the next one --
    # the gate was only checked before the hash started.
    if not settings.register_enabled \
            or not runtime.controls.registration:
        raise HTTPException(403, "注册暂未开放")
    user = User(email=email, password_hash=hashed,
                display_name=clean_display_name(credentials.display_name))
    db.add(user)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "这个邮箱已经注册") from exc
    db.refresh(user)
    return user

@app.post("/v1/auth/register", response_model=TokenResponse)
def register(request: Request, credentials: Credentials,
             db: Session = Depends(db_session)):
    user = create_user(credentials, db)
    log.info("user registered id=%s client=%s", user.id,
             request.client.host if request.client else "unknown")
    # expected_hash like login/refresh: an admin reset/disable that
    # landed between the create commit and issuance must not mint
    # a token bound to the new state for the registrant.
    return auth_result(user, db, expected_hash=user.password_hash)

# Verified against when the email is unknown/disabled so login
# latency does not reveal whether an account exists (pbkdf2 at
# 600k rounds is the dominant cost of the endpoint).
_DUMMY_HASH = hash_password("imun-login-timing-equalizer")


@app.post("/v1/auth/login", response_model=TokenResponse)
def login(request: Request, credentials: LoginCredentials,
          db: Session = Depends(db_session)):
    user = _user_by_email(db, credentials.email)
    encoded = user.password_hash if user is not None and user.is_active else _DUMMY_HASH
    # Verify unconditionally, before the existence/active check:
    # `user is None or not user.is_active or not verify(...)`
    # short-circuited, so unknown and disabled emails answered in
    # ~7ms while a wrong password took the full pbkdf2 ~270ms --
    # the dummy hash never ran and login latency enumerated
    # accounts despite the generic 401.
    verified = verify_password(credentials.password, encoded)
    if user is None or not user.is_active or not verified:
        log.warning("login failed user=%s client=%s",
                    user.id if user is not None else "unknown",
                    request.client.host if request.client else "unknown")
        raise HTTPException(401, "邮箱或密码错误")
    log.info("login ok user=%s client=%s", user.id,
             request.client.host if request.client else "unknown")
    return auth_result(user, db, expected_hash=encoded)


@app.post("/v1/auth/refresh", response_model=TokenResponse)
def refresh_token(request: Request, user: User = Depends(current_user),
                  db: Session = Depends(db_session)):
    # Sliding renewal for a still-valid token: the client refreshes
    # well before the 14-day expiry, so an actively used device
    # never drops to the login screen. An expired, disabled or
    # password-rotated token fails current_user exactly like any
    # other request -- refresh is not a grace period. The chain has
    # an absolute cap, though: origin (the original login) is carried
    # across refreshes in TokenSession, and past
    # refresh_absolute_days the user must sign in again, so a stolen
    # token cannot be renewed forever. Tokens issued before session
    # recording existed anchor at their own iat.
    token = _presented_token(request)
    session = db.get(TokenSession, _token_digest(token)) if token else None
    if session is not None and session.user_id != user.id:
        # The row does not belong to this token's account (a
        # restore that mixed tables, a hand-edited row): adopting
        # its chain/origin would let the other account's logout
        # revoke this device and anchor the absolute cap on a
        # stranger's login. Ignore the row and anchor at iat,
        # like a pre-recording token.
        log.warning("refresh session row user mismatch user=%s",
                    user.id)
        session = None
    claims = _token_claims(token)
    origin = session.origin if session is not None else int(
        claims.get("iat") or _time.time())
    if origin <= 0 or origin > _time.time():
        # A future origin (clock rollback, hand-edited row) must
        # not push the absolute cap out; anchor at the presented
        # token's issue time instead.
        origin = min(int(claims.get("iat") or _time.time()),
                     int(_time.time()))
    if session is not None and not session.chain:
        # A legacy/hand-edited row with an empty chain: minting the
        # refreshed token under a fresh chain (auth_result's
        # fallback) unlinked it from this token, so logging out the
        # new token left this one valid for its whole lifetime.
        # Stamp a real chain on the presented row first so both
        # tokens share it. A logout racing this either revokes the
        # row before auth_result rechecks it (refused there) or
        # after issuance (and revokes the whole chain).
        session.chain = secrets.token_hex(16)
        db.commit()
    chain = session.chain if session is not None else None
    if _time.time() - origin > settings.refresh_absolute_days * 86400:
        log.warning("refresh refused past absolute cap user=%s "
                    "chain_age_days=%d", user.id,
                    int((_time.time() - origin) // 86400))
        raise HTTPException(
            401, f"登录已超过 {settings.refresh_absolute_days} 天，请重新登录")
    return auth_result(user, db, origin=origin, chain=chain,
                       expected_hash=user.password_hash,
                       presented_digest=_token_digest(token) if token
                       else None)


@app.post("/v1/auth/logout")
def logout(request: Request, db: Session = Depends(db_session)):
    # Server-side logout: revoke the whole refresh chain this token
    # belongs to (earlier tokens in the chain are still inside their
    # 14-day JWT lifetime), effective immediately via the middleware
    # digest set. Other devices have their own chains and stay in.
    # Under the auth lock so a refresh racing this logout either
    # records its new token first (and is revoked here with the
    # chain) or rechecks afterwards and is refused.
    #
    # Idempotent: the token is verified by signature only, ignoring
    # expiry and revocation, so a repeated logout (retry after a
    # lost response, second tap, already-expired token) answers ok
    # instead of the 401 the revoked-token gate used to produce.
    # The middleware exempts this path from that gate for the same
    # reason. A missing/forged token is still 401.
    presented = _presented_token(request)
    user_id = verified_subject(presented)
    if user_id is None:
        raise HTTPException(401, "登录已失效，请重新登录")
    digest = _token_digest(presented)
    with AUTH_WRITE_LOCK:
        session = db.get(TokenSession, digest, populate_existing=True)
        now = int(_time.time())
        if session is not None and session.user_id != user_id:
            # Row mislabelled with another account (mixed restore,
            # hand edit): possession of the signed token is proven,
            # so revoke this exact digest -- but not the chain,
            # which may hold the other account's live tokens.
            # Answering 401 here left the presented token
            # unrevocable by its owner.
            log.warning("logout session row user mismatch user=%s",
                        user_id)
            rows = [session]
        elif session is not None and session.chain:
            # Filter by account as well as chain: an empty or
            # collided chain value shared with another account's
            # rows (legacy rows, a mixed restore) made one user's
            # logout revoke every token carrying that chain.
            rows = list(db.scalars(select(TokenSession).where(
                TokenSession.chain == session.chain,
                TokenSession.user_id == user_id)))
        elif session is not None:
            # Empty chain names no family; revoke only the
            # presented token instead of every empty-chain row.
            rows = [session]
        else:
            claims = _token_claims(presented)
            rows = [TokenSession(
                digest=digest, chain=secrets.token_hex(16),
                user_id=user_id,
                origin=int(claims.get("iat") or now),
                # Grace past the JWT exp, like issuance recording:
                # the revocation row must outlive the token.
                expires=int(claims.get("exp") or now + 86400) + 86400,
                revoked=True)]
            db.add(rows[0])
        for row in rows:
            row.revoked = True
            runtime.revoked_tokens.add(row.digest)
        db.commit()
    log.info("logout user=%s revoked_tokens=%d", user_id, len(rows))
    return {"ok": True}


class PasswordChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    current: str = Field(min_length=1, max_length=256)
    password: str = Field(min_length=10, max_length=256)


@app.post("/v1/me/password", response_model=TokenResponse)
def change_password(value: PasswordChange, user: User = Depends(current_user),
                    db: Session = Depends(db_session)):
    snapshot = user.password_hash
    if not verify_password(value.current, snapshot):
        raise HTTPException(403, "原密码不正确")
    if same_password(value.password, value.current):
        raise HTTPException(422, "新密码须与原密码不同")
    if value.password != value.password.strip() \
            or password_has_invisible_edge(value.password):
        raise HTTPException(422, "新密码不要带首尾空格或不可见字符")
    # Hash outside the lock (pbkdf2 is the slow part); commit inside
    # it after re-reading the row. Concurrent changes used to all
    # return 200 with fresh tokens while only the last hash
    # survived -- the other callers' new passwords and tokens were
    # dead on arrival. Now the first commit wins and the rest are
    # refused as a stale current password. The token binding hashes
    # the password hash, so rotating it revokes every other device;
    # this device gets a fresh token.
    new_hash = hash_password(value.password)
    with AUTH_WRITE_LOCK:
        fresh = db.get(User, user.id, populate_existing=True)
        if (fresh is None or not fresh.is_active
                or fresh.password_hash != snapshot):
            raise HTTPException(403, "原密码不正确")
        fresh.password_hash = new_hash
        db.commit()
        log.info("password changed user=%s", fresh.id)
        return auth_result(fresh, db, expected_hash=new_hash)


def _has_avatar(user: User) -> bool:
    """Whether avatar bytes are actually stored.

    avatar_version is a change counter, not a presence flag:
    deleting used to reset it to 0, so a delete+re-upload inside
    one second could reproduce the pre-delete version and a
    client comparing versions never refetched. The version now
    only moves forward (delete bumps it too) and presence is
    read from the data column's length, without dragging the
    deferred image bytes into every profile/token response."""
    db = object_session(user)
    if db is None:
        return bool(user.avatar_data)
    length = db.scalar(select(func.length(User.avatar_data))
                       .where(User.id == user.id))
    return bool(length)


def _profile_response(user: User) -> ProfileResponse:
    return ProfileResponse(
        user_id=user.id, email=user.email,
        display_name=clean_display_name(user.display_name or ""),
        has_avatar=_has_avatar(user),
        avatar_version=user.avatar_version or 0)


def _require_active_user(db: Session, user_id: int) -> User:
    """Re-read account state inside the write lock.

    current_user checked is_active when the request started; an
    admin disable (or account deletion) landing while the request
    queued on _write_lock must not let the write through anyway --
    profile/avatar already rechecked, favorites/playlists did not.
    """
    fresh = db.get(User, user_id, populate_existing=True)
    if fresh is None or not fresh.is_active:
        raise HTTPException(401, "账号不可用，请重新登录")
    return fresh


@app.get("/v1/me/profile", response_model=ProfileResponse)
def my_profile(user: User = Depends(current_user)):
    return _profile_response(user)


@app.patch("/v1/me/profile", response_model=ProfileResponse)
def update_profile(value: ProfileUpdate,
                   user: User = Depends(current_user),
                   db: Session = Depends(db_session)):
    name = clean_display_name(value.display_name)
    if not name:
        raise HTTPException(422, "名字不能为空")
    # Serialized with avatar writes: two concurrent uploads read
    # the same avatar_version and both wrote version+1, so the
    # second image landed under the first's version and clients
    # comparing versions never refetched it.
    with _write_lock:
        fresh = db.get(User, user.id, populate_existing=True)
        if fresh is None or not fresh.is_active:
            raise HTTPException(401, "账号不可用，请重新登录")
        fresh.display_name = name
        db.commit()
        log.info("profile renamed user=%s", fresh.id)
        return _profile_response(fresh)


# Avatar upload: raw image bytes (client downsizes/crops to a
# small JPEG). The decoded format decides the type, never the
# header the client claims; anything else is refused before
# storage.
_AVATAR_MAX_BYTES = 512 * 1024
_AVATAR_MAX_SIDE = 2048


def _avatar_content_type(data: bytes) -> str | None:
    """Real image check, not magic+trailer.

    A 4-byte "JPEG" (SOI+EOI) and a signature+IEND "PNG" passed
    the old magic/trailer test, stored happily, and left
    has_avatar true over an image no client could render. Decode
    with Pillow (already a dependency via qrcode[pil]): format
    must be JPEG/PNG, dimensions bounded (a tiny compressed file
    can declare a 10000x10000 canvas the phone then tries to
    decode), and the pixel data must actually load.
    """
    import io
    try:
        from PIL import Image
        with Image.open(io.BytesIO(data)) as image:
            kind = {"JPEG": "image/jpeg",
                    "PNG": "image/png"}.get(image.format or "")
            width, height = image.size
            if (kind is None or width < 1 or height < 1
                    or width > _AVATAR_MAX_SIDE
                    or height > _AVATAR_MAX_SIDE):
                return None
            image.verify()
        # verify() leaves the image unusable; reopen and load the
        # pixels so a truncated scan/IDAT is refused too.
        with Image.open(io.BytesIO(data)) as image:
            image.load()
        return kind
    except Exception:
        return None


def _next_avatar_version(current: int | None) -> int:
    """Monotonic avatar version, clamped to int64.

    A hand-edited (or far-future-clock) version at the int64
    ceiling made every later upload/delete overflow the driver
    on commit, which the OverflowError handler reported as a
    misleading 401 -- the avatar could never change again.
    Staying at the ceiling keeps the write working; the image
    bytes and has_avatar still update.
    """
    return min(2**63 - 1,
               max(int(_time.time()), (current or 0) + 1))


def _store_avatar(user_id: int, data: bytes) -> ProfileResponse:
    # Validate in this worker thread, not on the event loop.
    content_type = _avatar_content_type(data)
    if content_type is None:
        raise HTTPException(422, "头像只支持 JPG 或 PNG 图片")
    with _write_lock, SessionLocal() as db:
        fresh = db.get(User, user_id, populate_existing=True)
        if fresh is None or not fresh.is_active:
            raise HTTPException(401, "账号不可用，请重新登录")
        if fresh.avatar_data == data \
                and fresh.avatar_content_type == content_type:
            # Re-uploading the identical image bumped the version
            # every time, so every other device refetched an
            # avatar that had not changed.
            return _profile_response(fresh)
        fresh.avatar_data = data
        fresh.avatar_content_type = content_type
        # Monotonic even for two uploads inside the same second, so
        # clients can compare versions to detect a changed avatar.
        fresh.avatar_version = _next_avatar_version(
            fresh.avatar_version)
        db.commit()
        log.info("avatar updated user=%s bytes=%d", fresh.id, len(data))
        return _profile_response(fresh)


@app.put("/v1/me/avatar", response_model=ProfileResponse)
async def upload_avatar(request: Request,
                        user: User = Depends(current_user)):
    data = await request.body()
    if not data:
        raise HTTPException(422, "头像图片为空，请换一张")
    if len(data) > _AVATAR_MAX_BYTES:
        raise HTTPException(422, "头像图片过大，请换一张")
    # Validation + DB write run in a thread: this handler is
    # async, and decoding/taking _write_lock/committing inline
    # blocked the event loop for every concurrent request.
    return await asyncio.to_thread(_store_avatar, user.id, data)


@app.delete("/v1/me/avatar", response_model=ProfileResponse)
def delete_avatar(user: User = Depends(current_user),
                  db: Session = Depends(db_session)):
    with _write_lock:
        fresh = db.get(User, user.id, populate_existing=True)
        if fresh is None or not fresh.is_active:
            raise HTTPException(401, "账号不可用，请重新登录")
        if fresh.avatar_data or fresh.avatar_content_type:
            fresh.avatar_data = None
            fresh.avatar_content_type = ""
            # The version only moves forward (see _has_avatar): a
            # reset to 0 let a same-second re-upload reproduce the
            # pre-delete version. Deleting when there is no avatar
            # is a no-op and must not bump it either: every repeat
            # delete made other devices refetch a 404.
            fresh.avatar_version = _next_avatar_version(
                fresh.avatar_version)
        db.commit()
        return _profile_response(fresh)


@app.get("/v1/me/avatar")
def my_avatar(user: User = Depends(current_user),
              db: Session = Depends(db_session)):
    fresh = db.get(User, user.id, populate_existing=True)
    if fresh is None or not fresh.avatar_data:
        raise HTTPException(404, "还没有设置头像")
    # No Cache-Control here: the controls middleware stamps
    # private/no-store on every reply, and a day-long private
    # cache would serve the previous avatar after another device
    # changed it (the client's version check triggers a fetch,
    # the HTTP cache would answer it stale). The route used to
    # set max-age=86400 that the middleware silently overwrote.
    # Whitelist the stored type: a hand-edited row must not turn
    # this authenticated route into an arbitrary-content one.
    media_type = fresh.avatar_content_type
    if media_type not in ("image/jpeg", "image/png"):
        media_type = ("image/png"
                      if fresh.avatar_data.startswith(
                          b"\x89PNG\r\n\x1a\n")
                      else "image/jpeg")
    return Response(content=fresh.avatar_data,
                    media_type=media_type)


def _favorite_response(row: Favorite) -> FavoriteResponse:
    # Legacy variant rows ("0123") read back under the normalized
    # id, so the client's provider/kind/id key matches the catalog
    # item it came from instead of lighting up as a second song.
    # Legacy/hand-edited display fields get the same cleaning
    # new writes do: a stored bidi-override title reversed the
    # rendering of everything after it in the client's list,
    # and a javascript: cover rode through to the image loader.
    return FavoriteResponse(
        id=row.id, kind=row.kind or "song", provider=row.provider or "",
        remote_id=_canonical_remote_id(row.provider, row.remote_id),
        title=clean_title(row.title or ""),
        subtitle=clean_subtitle(row.subtitle or ""),
        cover_url=clean_url(row.cover_url or ""), payload=row.payload,
        created_at=row.created_at)


@app.get("/v1/me/favorites", response_model=list[FavoriteResponse])
def favorites(limit: int | None = Query(default=None, ge=1, le=10000),
              offset: int = Query(default=0, ge=0, le=100000),
              user: User = Depends(current_user),
              db: Session = Depends(db_session)):
    # One row per normalized identity, newest first: legacy
    # variant rows ("0123" beside "123") read back as two
    # favorites with one client key (duplicate list ids, the
    # song twice in liked songs) for what add/delete treat as
    # one favorite.
    rows, slots = [], {}
    for row in db.scalars(
            select(Favorite).where(Favorite.user_id == user.id)
            .order_by(Favorite.created_at.desc(), Favorite.id.desc())):
        response = _favorite_response(row)
        key = (response.provider, response.kind, response.remote_id)
        slot = slots.get(key)
        if slot is None:
            slots[key] = len(rows)
            rows.append((response, row.remote_id == response.remote_id))
        elif not rows[slot][1] \
                and row.remote_id == response.remote_id:
            # The exact row is the one re-add refreshes; a newer
            # legacy variant (" 456 " inserted after "456") used
            # to shadow it, so the refreshed title/cover never
            # showed. Exact content wins, at the variant's slot.
            rows[slot] = (response, True)
    # Optional paging over the deduped list (dig round 8);
    # no limit keeps the historical whole-list answer.
    page = rows[offset:offset + limit] if limit is not None \
        else rows[offset:]
    return [response for response, _exact in page]

def _refresh_favorite(existing: Favorite, value: FavoriteCreate, db: Session) -> FavoriteResponse:
    """Re-adding a favorite refreshes its display data in place.

    Another device (or an older client) may have stored a stale
    title/cover or metadata without the playback handles; returning
    the old row forever kept that stale copy. Non-empty incoming
    fields win, metadata merges key-wise so handles already stored
    are never dropped by a poorer copy, and created_at (the list
    order) does not move."""
    if value.title and value.title != "未知标题":
        existing.title = value.title
    if value.subtitle:
        existing.subtitle = value.subtitle
    # A plain-http cover from an older client never overwrites a
    # stored https one (prefer_cover/clean_url bar).
    merged_cover = prefer_cover(value.cover_url, existing.cover_url)
    if merged_cover:
        existing.cover_url = merged_cover
    try:
        merged = json.loads(existing.payload or "{}")
        if not isinstance(merged, dict):
            merged = {}
    except ValueError:
        merged = {}
    # Whitelist on merge: unknown keys stored by older builds (or a
    # hand-edited row) used to survive every refresh forever, since
    # clean_payload keeps any key. A known key sent empty clears
    # the stored value explicitly; an absent key leaves it alone.
    merged = {k: v for k, v in clean_payload(merged).items()
              if k in METADATA_KEYS}
    for key, item in value.metadata.items():
        if item:
            merged[key] = item
        else:
            merged.pop(key, None)
    existing.payload = json.dumps(merged, ensure_ascii=False)
    # Repair a legacy spelling (" 456 ") to the canonical id the
    # client sends, so the row stops being a second identity.
    existing.remote_id = value.remote_id
    # Other variant rows of the same favorite ("0456" beside
    # "456") read back as one favorite and delete already
    # removes them together; leaving them on a re-add let the
    # variant shadow the refreshed row in the list (and hold a
    # cap slot) forever. The merge commit below persists this.
    variant_ids = [row.id for row in db.scalars(select(Favorite).where(
        Favorite.user_id == existing.user_id,
        Favorite.provider == existing.provider,
        Favorite.kind == existing.kind,
        Favorite.id != existing.id))
        if _canonical_remote_id(existing.provider,
                                row.remote_id) == value.remote_id]
    if variant_ids:
        db.execute(sql_delete(Favorite).where(
            Favorite.id.in_(variant_ids)))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "收藏冲突，请重试")
    except StaleDataError:
        # Deleted on another device between the lookup and here.
        db.rollback()
        raise HTTPException(404, "收藏不存在")
    db.refresh(existing)
    # A re-add that merged into the existing row used to leave no
    # log line at all, so "favorite added" missing from the log
    # could not tell a lost write from a deduped one.
    log.info("favorite refreshed user=%s id=%s provider=%s kind=%s",
             existing.user_id, existing.id, existing.provider,
             existing.kind)
    return _favorite_response(existing)


@app.post("/v1/me/favorites", response_model=FavoriteResponse)
def add_favorite(value: FavoriteCreate, user: User = Depends(current_user), db: Session = Depends(db_session)):
    # Cap check + insert under the write lock, same transaction:
    # concurrent adds could otherwise both pass the cap.
    with _write_lock:
        return _add_favorite(value, user, db)


def _find_favorite(db, user_id, provider, kind, remote_id):
    rows = list(db.scalars(select(Favorite).where(and_(
        Favorite.user_id == user_id, Favorite.provider == provider,
        Favorite.kind == kind,
        _remote_id_match(Favorite.remote_id, provider, remote_id)))))
    for row in rows:
        if row.remote_id == remote_id:
            return row
    if rows:
        return rows[0]
    # Legacy spellings the SQL predicate cannot see (whitespace /
    # format characters inside the stored id): compare canonical
    # identities in Python. Columns only; this runs on a miss.
    for row in db.scalars(select(Favorite).where(and_(
            Favorite.user_id == user_id,
            Favorite.provider == provider,
            Favorite.kind == kind))):
        if _canonical_remote_id(provider, row.remote_id) == remote_id:
            return row
    return None


def _add_favorite(value, user, db):
    _require_active_user(db, user.id)
    value.remote_id = _normalize_remote_id(value.provider,
                                           value.remote_id)
    existing = _find_favorite(db, user.id, value.provider,
                              value.kind, value.remote_id)
    if existing: return _refresh_favorite(existing, value, db)
    count = db.scalar(select(func.count(Favorite.id)).where(Favorite.user_id == user.id))
    if count >= settings.max_favorites_per_user:
        # Legacy variant rows ("0123" beside "123") read back as
        # one favorite; counting rows left the user stuck at the
        # cap with fewer visible favorites and no way to free a
        # slot by unliking (delete already removes both variants).
        # Recount what actually reads back, like the playlist-song
        # cap; the decode pass only runs at the cap.
        visible = {
            (provider, kind,
             _canonical_remote_id(provider, remote_id))
            for provider, kind, remote_id in db.execute(
                select(Favorite.provider, Favorite.kind,
                       Favorite.remote_id)
                .where(Favorite.user_id == user.id))}
        if len(visible) >= settings.max_favorites_per_user:
            raise HTTPException(413, "收藏数量已达到上限")
    favorite = Favorite(user_id=user.id, provider=value.provider, kind=value.kind, remote_id=value.remote_id,
                        title=value.title, subtitle=value.subtitle, cover_url=value.cover_url,
                        # Empty entries are clear signals for the
                        # merge path; a fresh row stores none.
                        payload=json.dumps(
                            {k: v for k, v in value.metadata.items() if v},
                            ensure_ascii=False))
    db.add(favorite)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = _find_favorite(db, user.id, value.provider,
                                  value.kind, value.remote_id)
        if existing is not None:
            return _refresh_favorite(existing, value, db)
        raise HTTPException(409, "收藏冲突，请重试")
    db.refresh(favorite)
    log.info("favorite added user=%s id=%s provider=%s kind=%s",
             user.id, favorite.id, value.provider, value.kind)
    return _favorite_response(favorite)

@app.delete("/v1/me/favorites/{favorite_id}", status_code=204)
def delete_favorite(favorite_id: IdPath, user: User = Depends(current_user), db: Session = Depends(db_session)):
    with _write_lock:
        _require_active_user(db, user.id)
        favorite = db.scalar(select(Favorite).where(and_(Favorite.id == favorite_id, Favorite.user_id == user.id)))
        if favorite is None:
            # Idempotent delete (dig round 6): a repeat delete
            # (another device already removed it, a sync retry)
            # has reached the desired state -- 204, not 404,
            # matching delete_playlist_song.
            return
        # Legacy variant rows of the same song ("0123" or " 123 "
        # beside "123") read back as one favorite; deleting only
        # the named row let the variant reappear on the next
        # refresh as if the unlike never happened.
        canonical = _canonical_remote_id(favorite.provider,
                                         favorite.remote_id)
        ids = [row.id for row in db.scalars(select(Favorite).where(
            Favorite.user_id == user.id,
            Favorite.provider == favorite.provider,
            Favorite.kind == favorite.kind))
            if _canonical_remote_id(favorite.provider,
                                    row.remote_id) == canonical]
        if ids:
            db.execute(sql_delete(Favorite).where(
                Favorite.id.in_(ids)))
        db.commit()
    log.info("favorite deleted user=%s id=%s", user.id, favorite_id)


# NOTE: there is deliberately no POST /v1/me/playback-logs. Playback
# verdicts are recorded server-side by the resolve pipeline itself;
# the old client-report endpoint let any logged-in user forge source
# health (fake failures could get a good source suggested for
# disabling), and the client never called it. Admin reads remain at
# GET /admin/api/playback-logs.


@app.get("/v1/me/audio-sources")
def my_audio_sources(user: User = Depends(current_user), db: Session = Depends(db_session)):
    # Enabled sources only; disabled ones stay invisible to normal users.
    # Metadata only: playback resolves on the server, so the script body
    # and its source URL never leave the admin console. The allowlist is
    # explicit so a future serialize() field cannot leak by default.
    rows = db.scalars(select(AudioSource).where(AudioSource.enabled.is_(True))
                      .order_by(AudioSource.id))
    return [{key: item[key] for key in
             ("id", "name", "version", "enabled", "capabilities", "updated_at")}
            for item in (audio_sources.serialize(row) for row in rows)]


def _clean_playlist_title(value: str) -> str:
    # Control characters (newlines, tabs, NULs from a paste) are
    # flattened before the length/empty checks, so a title that is
    # only control characters is empty, not a 1-char invisible name.
    cleaned = clean_text(value, 10**9)
    if not cleaned:
        raise ValueError("歌单名称不能为空")
    if len(cleaned) > 512:
        raise ValueError("歌单名称太长（最多 512 位）")
    return cleaned


class PlaylistCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str
    _clean_title = field_validator("title")(_clean_playlist_title)


class PlaylistResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    title: str

    @field_validator("title", mode="before")
    @classmethod
    def _clean_legacy_title(cls, value):
        # Rows stored before title cleaning (or hand-edited) can
        # carry an empty/control-only/bidi title: the list showed
        # a blank, unidentifiable row the user could still rename
        # or delete by id. Read it back cleaned, with a visible
        # fallback, like every other display field.
        if isinstance(value, str):
            return clean_text(value, 512) or "未命名歌单"
        return value


class SongCreate(CatalogItem):
    # Personal playlists accept songs from every provider the client
    # can carry, not just the two server catalogs: a QQ/KuGou/Bodian
    # track long-pressed in the app saves under its own provider, with
    # its playback handles in metadata. Playlist song reads validate
    # against SongCreate too, or replaying such a list would fail
    # response validation on the stored provider.
    #
    # Unlike CatalogItem (server-generated, trusted shapes), this is
    # client-supplied and stored verbatim as JSON: unbounded title /
    # subtitle / metadata let one song carry a ~450KB payload
    # (measured) and every list read paid for it. Fields are
    # sanitized rather than rejected -- a long artist string must
    # not make a song unsavable -- and sanitizing on read also
    # repairs rows stored before these bounds existed.
    # extra=forbid: a typo'd field (duraton_ms=) used to be
    # silently swallowed and the song stored without it. Stored
    # payloads are read back through _decode_song, which strips
    # unknown keys first so legacy rows still decode.
    model_config = ConfigDict(extra="forbid")
    provider: Literal["netease", "qishui", "qq", "kugou", "bodian"]
    kind: Literal["song"]
    # Same sanitize-then-store rules as favorites (schemas.clean_*):
    # special characters in ids are allowed, overlong ids truncate to
    # the column width, empty-after-cleaning is the only rejection.
    id: str
    @field_validator("id", "title", "subtitle", mode="before")
    @classmethod
    def _truncate_display(cls, value, info):
        # CatalogItem truncates ids to 256; a client-supplied song
        # id must reach clean_remote_id whole so an overlong one
        # is rejected instead of merging with its 256-char prefix.
        if info.field_name == "id":
            return value
        return CatalogItem._truncate_display.__func__(cls, value, info)

    _clean_id = field_validator("id")(clean_remote_id)
    _clean_title = field_validator("title")(clean_title)

    @model_validator(mode="after")
    def _normalize_id(self):
        # Same variant-id rule as favorites (see
        # _normalize_remote_id): "0123" and "123" are one song.
        self.id = _normalize_remote_id(self.provider, self.id)
        return self
    _clean_subtitle = field_validator("subtitle")(clean_subtitle)

    @field_validator("metadata", mode="before")
    @classmethod
    def _truncate_metadata(cls, value):
        # CatalogItem's before-validator drops empty values;
        # here they are clear signals and must survive to the
        # merge. Numeric entries coerce and unrepresentable ones
        # drop, the same rule favorites apply (they used to
        # 422 there and vanish here).
        return coerce_metadata_input(value)

    @field_validator("metadata")
    @classmethod
    def _clean_metadata(cls, value):
        # Empty known keys stay, like favorites: they are the
        # explicit clear signal the merge path honors. Stripping
        # them here made a stale playback handle (qq_mid from a
        # wrong match) impossible to clear by re-adding the song
        # without it. Storage strips empties again (see
        # _stored_song), so a fresh row never persists one.
        return clean_metadata(value)

    @field_validator("duration_ms", "play_count", "track_count",
                     mode="before")
    @classmethod
    def _reject_bool_counts(cls, value):
        # bool is an int subclass: duration_ms=true stored as 1ms.
        if isinstance(value, bool):
            raise ValueError("数量格式不正确")
        return value

    @field_validator("duration_ms", mode="after")
    @classmethod
    def _bound_duration(cls, value):
        if value is None or value <= 0:
            return None
        return min(value, 86_400_000)

    @field_validator("play_count", "track_count", mode="after")
    @classmethod
    def _bound_counts(cls, value: int) -> int:
        return max(0, min(value, 10**12))


def _stored_song(value: SongCreate) -> SongCreate:
    """The song as persisted/returned: empty metadata entries are
    merge-time clear signals, never stored state."""
    if any(not item for item in value.metadata.values()):
        return value.model_copy(update={
            "metadata": {k: v for k, v in value.metadata.items() if v}})
    return value


@app.get("/v1/me/playlists", response_model=list[PlaylistResponse])
def playlists(user: User = Depends(current_user), db: Session = Depends(db_session)):
    return list(db.scalars(select(Playlist).where(Playlist.user_id == user.id).order_by(Playlist.id.desc())))


def _check_playlist_cap(user: User, db: Session) -> None:
    count = db.scalar(select(func.count(Playlist.id)).where(Playlist.user_id == user.id))
    if count >= settings.max_playlists_per_user:
        raise HTTPException(413, "歌单数量已达到上限")


_IDEMPOTENCY_KEY = re.compile(r"^[A-Za-z0-9_\-:.]{1,128}$")


def _idempotent_replay(user, db, key, fingerprint, response):
    """The playlist an earlier attempt with this key created, or None.

    Same key + same request shape replays; same key + different shape
    is a client bug and 409s instead of returning the wrong playlist.
    """
    if key is None:
        return None
    if not _IDEMPOTENCY_KEY.match(key):
        raise HTTPException(422, "Idempotency-Key 格式不正确")
    row = db.get(PlaylistIdempotency, (user.id, key))
    if row is None:
        return None
    if row.fingerprint != fingerprint:
        raise HTTPException(409, "Idempotency-Key 已用于另一次创建")
    playlist = db.get(Playlist, row.playlist_id, populate_existing=True)
    if playlist is None or playlist.user_id != user.id:
        # Stale row (playlist deleted without the cascade firing,
        # a restore that kept one table and not the other):
        # returning None let the create proceed and then die on
        # the idempotency primary key as a 500. Drop the stale
        # row so this create starts fresh, as the cascade
        # semantics promise.
        db.delete(row)
        db.commit()
        return None
    response.headers["Idempotent-Replay"] = "true"
    return playlist


def _recent_same_title(user, db, title):
    """Double-submit fallback for clients not sending a key yet: a
    same-title playlist created seconds ago is the same intent.
    Intentional same-name duplicates need distinct Idempotency-Keys
    (or a wait past the window)."""
    window = settings.playlist_dedupe_seconds
    if window <= 0:
        return None
    now = datetime.utcnow()
    since = now - timedelta(seconds=window)
    # Upper bound too: a future-dated row (clock rollback after
    # creation, a restored backup, a hand edit) satisfied
    # created_at >= since forever, so every later same-title
    # create replayed that playlist and a new one could never
    # be made. A minute of skew keeps a just-created row
    # deduping across a small rollback.
    return db.scalar(select(Playlist).where(
        Playlist.user_id == user.id, Playlist.title == title,
        Playlist.created_at.is_not(None), Playlist.created_at >= since,
        Playlist.created_at <= now + timedelta(seconds=60))
        .order_by(Playlist.id.desc()))


def _record_idempotency(user, db, key, fingerprint, playlist):
    if key is not None:
        db.add(PlaylistIdempotency(user_id=user.id, key=key,
                                   playlist_id=playlist.id,
                                   fingerprint=fingerprint))


@app.post("/v1/me/playlists", response_model=PlaylistResponse)
def create_playlist(value: PlaylistCreate, response: Response,
                    user: User = Depends(current_user),
                    db: Session = Depends(db_session),
                    idempotency_key: str | None = Header(
                        default=None, alias="Idempotency-Key")):
    fingerprint = hashlib.sha256(
        f"playlist\0{value.title}".encode()).hexdigest()
    with _write_lock:
        _require_active_user(db, user.id)
        replay = _idempotent_replay(user, db, idempotency_key,
                                    fingerprint, response)
        if replay is not None:
            return replay
        if idempotency_key is None:
            recent = _recent_same_title(user, db, value.title)
            if recent is not None:
                response.headers["Idempotent-Replay"] = "true"
                return recent
        _check_playlist_cap(user, db)
        playlist = Playlist(user_id=user.id, title=value.title)
        db.add(playlist)
        try:
            db.flush()
            _record_idempotency(user, db, idempotency_key,
                                fingerprint, playlist)
            db.commit()
        except IntegrityError:
            # A second process sharing the DB won the same
            # idempotency key (or the account went away): replay
            # the winner when there is one, else a clean 409 --
            # the with-song route already answered this way, the
            # plain create 500ed.
            db.rollback()
            replay = _idempotent_replay(user, db, idempotency_key,
                                        fingerprint, response)
            if replay is not None:
                return replay
            raise HTTPException(409, "歌单创建冲突，请重试")
        db.refresh(playlist)
    log.info("playlist created user=%s id=%s", user.id, playlist.id)
    return playlist


class PlaylistWithSongCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str
    song: SongCreate
    _clean_title = field_validator("title")(_clean_playlist_title)


# Declared before the {playlist_id} routes so "with-song" is never captured
# as a playlist id.
@app.post("/v1/me/playlists/with-song", response_model=PlaylistResponse)
def create_playlist_with_song(value: PlaylistWithSongCreate,
                              response: Response,
                              user: User = Depends(current_user),
                              db: Session = Depends(db_session),
                              idempotency_key: str | None = Header(
                                  default=None, alias="Idempotency-Key")):
    fingerprint = hashlib.sha256(
        f"with-song\0{value.title}\0{value.song.provider}\0"
        f"{value.song.id}".encode()).hexdigest()
    with _write_lock:
        _require_active_user(db, user.id)
        replay = _idempotent_replay(user, db, idempotency_key,
                                    fingerprint, response)
        if replay is not None:
            # The fingerprint names the song, so a replay is the
            # same create-with-song intent: make sure the song is
            # actually in the list (it may have been removed since
            # the first attempt) instead of reporting success for
            # a list that no longer holds it. Adding is idempotent.
            _add_playlist_song(value.song, replay, db)
            return replay
        if idempotency_key is None:
            recent = _recent_same_title(user, db, value.title)
            if recent is not None:
                # Same-title double-submit window: the playlist is
                # the earlier attempt's, but the song still has to
                # land in it -- returning the bare playlist used to
                # swallow a different song the user meant to add.
                response.headers["Idempotent-Replay"] = "true"
                _add_playlist_song(value.song, recent, db)
                return recent
        _check_playlist_cap(user, db)
        playlist = Playlist(user_id=user.id, title=value.title)
        db.add(playlist)
        try:
            db.flush()
            db.add(PlaylistSong(playlist_id=playlist.id, provider=value.song.provider,
                                remote_id=value.song.id, payload=_stored_song(value.song).model_dump_json(),
                                position=0))
            _record_idempotency(user, db, idempotency_key, fingerprint,
                                playlist)
            db.commit()
        except IntegrityError:
            db.rollback()
            raise HTTPException(409, "歌单创建冲突，请重试")
        db.refresh(playlist)
    log.info("playlist created with song user=%s id=%s", user.id, playlist.id)
    return playlist


def owned_playlist(playlist_id: IdPath, user: User = Depends(current_user), db: Session = Depends(db_session)) -> Playlist:
    playlist = db.scalar(select(Playlist).where(Playlist.id == playlist_id, Playlist.user_id == user.id))
    if playlist is None:
        raise HTTPException(404, "歌单不存在")
    return playlist


def _fresh_playlist(db: Session, playlist_id: int,
                    user_id: int | None = None) -> Playlist:
    """Re-read a playlist inside the write lock, bypassing the
    identity map. A plain db.get() returns the session's cached
    object even when another session deleted the row, so the
    recheck passed and the commit died as a 500 (StaleDataError /
    FK violation) instead of the unified 404."""
    current = db.get(Playlist, playlist_id, populate_existing=True)
    if current is None or (user_id is not None
                           and current.user_id != user_id):
        # Ownership re-check inside the lock: the dependency
        # checked the owner, but a delete + id-reuse by another
        # user between dependency and lock made rename/add/
        # reorder/delete operate on the OTHER user's playlist
        # (measured _fresh returned B's list to A's request).
        raise HTTPException(404, "歌单不存在")
    _require_active_user(db, current.user_id)
    return current


@app.patch("/v1/me/playlists/{playlist_id}", response_model=PlaylistResponse)
def rename_playlist(value: PlaylistCreate, playlist: Playlist = Depends(owned_playlist),
                    db: Session = Depends(db_session)):
    with _write_lock:
        # Re-read inside the lock: the dependency snapshot may predate
        # a concurrent delete.
        current = _fresh_playlist(db, playlist.id, playlist.user_id)
        current.title = value.title
        try:
            db.commit()
        except StaleDataError:
            db.rollback()
            raise HTTPException(404, "歌单不存在")
        db.refresh(current)
    log.info("playlist renamed id=%s", current.id)
    return current


def _decode_song(payload: str, row: PlaylistSong | None = None
                 ) -> SongCreate | None:
    try:
        # Strip unknown keys before validating: SongCreate forbids
        # extras on input, but a row stored by an older build (or
        # hand-edited) may carry some, and that must not make the
        # song vanish from the playlist read.
        data = json.loads(payload)
        if isinstance(data, dict):
            data = {k: v for k, v in data.items()
                    if k in SongCreate.model_fields}
            song = SongCreate.model_validate(data)
        else:
            song = SongCreate.model_validate_json(payload)
        if row is not None:
            # The row key is the identity delete/reorder match on.
            # A payload whose provider/id drifted from its row
            # (legacy write, hand edit) read back under the payload
            # key, so the client could neither delete nor reorder
            # that song: both silently matched nothing. The row
            # wins; display fields still come from the payload.
            canonical = _canonical_remote_id(row.provider,
                                             row.remote_id)
            if row.provider in ("netease", "qishui", "qq",
                                "kugou", "bodian") \
                    and canonical and len(canonical) <= 256:
                song.provider = row.provider
                song.id = canonical
            else:
                # The row identity itself is unusable (unknown
                # provider, empty/overlong id): showing the song
                # under its payload identity left a row the
                # client could neither delete (422 on the query)
                # nor reorder. Skip it like a corrupt payload.
                raise ValueError("unusable playlist song row identity")
        return _stored_song(song)
    except Exception:
        # One corrupt/legacy row must not brick the whole playlist
        # read (500 on every open); skip it and leave a trace.
        logging.getLogger("imun.playlists").warning(
            "skipping undecodable playlist song payload bytes=%d", len(payload or ""))
        return None


def _decode_rows(rows) -> list[SongCreate]:
    """Decoded songs, one per normalized identity.

    Legacy variant rows ("0123" beside "123") both read back
    under the normalized id: the client list then held two rows
    with one identity (duplicate SwiftUI ids, the song twice in
    the play queue) for what delete/reorder treat as one song.
    First by playlist order wins."""
    songs, slots = [], {}
    for row in rows:
        song = _decode_song(row.payload, row)
        if song is None:
            continue
        key = (song.provider, song.id)
        slot = slots.get(key)
        if slot is None:
            slots[key] = len(songs)
            songs.append((song, row.remote_id == song.id))
        elif not songs[slot][1] and row.remote_id == song.id:
            # Exact row wins over an earlier legacy variant, at
            # the variant's position: re-add refreshes the exact
            # row, and its new title/cover must be what reads
            # back instead of the variant's stale copy.
            songs[slot] = (song, True)
    return [song for song, _exact in songs]


@app.get("/v1/me/playlists/{playlist_id}/songs", response_model=list[SongCreate])
def playlist_songs(playlist: Playlist = Depends(owned_playlist), db: Session = Depends(db_session)):
    _fresh_playlist(db, playlist.id, playlist.user_id)
    query = (select(PlaylistSong)
             .where(PlaylistSong.playlist_id == playlist.id)
             .order_by(PlaylistSong.position, PlaylistSong.id))
    return _decode_rows(db.scalars(query))


def _merge_song(existing: PlaylistSong, value: SongCreate, db: Session) -> SongCreate:
    """Re-adding a song refreshes its stored copy in place (same
    position): non-empty incoming fields win and metadata merges
    key-wise, so a copy carrying playback handles is never
    downgraded by a poorer one, and a stale cover/title heals."""
    # Repair a legacy spelling to the canonical id (see
    # _canonical_remote_id) so delete/reorder match the row.
    existing.provider = value.provider
    existing.remote_id = value.id
    old = _decode_song(existing.payload, existing)
    if old is None:
        existing.payload = _stored_song(value).model_dump_json()
        _commit_song_merge(db)
        return _stored_song(value)
    metadata = {k: v for k, v in old.metadata.items() if v}
    for key, item in value.metadata.items():
        if item:
            metadata[key] = item
        else:
            metadata.pop(key, None)
    merged = old.model_copy(update={
        "title": value.title if value.title != "未知标题" else old.title,
        "subtitle": value.subtitle or old.subtitle,
        "cover_url": prefer_cover(value.cover_url, old.cover_url),
        "duration_ms": value.duration_ms or old.duration_ms,
        "play_count": value.play_count or old.play_count,
        "track_count": value.track_count or old.track_count,
        "metadata": metadata,
    })
    existing.payload = merged.model_dump_json()
    _commit_song_merge(db)
    return merged


def _commit_song_merge(db):
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "歌单歌曲冲突，请重试")
    except StaleDataError:
        db.rollback()
        raise HTTPException(404, "歌单不存在")


@app.post("/v1/me/playlists/{playlist_id}/songs", response_model=SongCreate)
def add_playlist_song(value: SongCreate, playlist: Playlist = Depends(owned_playlist), db: Session = Depends(db_session)):
    # Existing-check, cap count and tail position are one atomic step
    # under the write lock; concurrent adds used to race all three
    # (duplicate positions, cap overshoot).
    with _write_lock:
        _fresh_playlist(db, playlist.id, playlist.user_id)
        return _add_playlist_song(value, playlist, db)


def _add_playlist_song(value, playlist, db):
    key = dict(playlist_id=playlist.id, provider=value.provider, remote_id=value.id)
    matches = list(db.scalars(select(PlaylistSong).where(
        PlaylistSong.playlist_id == playlist.id,
        PlaylistSong.provider == value.provider,
        _remote_id_match(PlaylistSong.remote_id, value.provider,
                         value.id))))
    existing = next((row for row in matches
                     if row.remote_id == value.id),
                    matches[0] if matches else None)
    if existing is None:
        # Legacy whitespace/format spellings (see _find_favorite).
        for row in db.scalars(select(PlaylistSong).where(
                PlaylistSong.playlist_id == playlist.id,
                PlaylistSong.provider == value.provider)):
            if _canonical_remote_id(value.provider,
                                    row.remote_id) == value.id:
                existing = row
                break
    if existing is not None:
        # Variant rows of the same song ("0123" / " 123 " beside
        # "123") read back as one song and delete removes them
        # together; leaving them on a re-add let a variant shadow
        # the refreshed row and hold a cap slot. The merge commit
        # in _merge_song persists the cleanup.
        variant_ids = [row.id for row in db.scalars(
            select(PlaylistSong).where(
                PlaylistSong.playlist_id == playlist.id,
                PlaylistSong.provider == value.provider,
                PlaylistSong.id != existing.id))
            if _canonical_remote_id(value.provider,
                                    row.remote_id) == value.id]
        if variant_ids:
            db.execute(sql_delete(PlaylistSong).where(
                PlaylistSong.id.in_(variant_ids)))
        # Adding to a playlist used to log nothing on either path,
        # so a landed add and a deduped re-add were both invisible
        # in production logs (unlike favorite added / song deleted).
        log.info("playlist song already present playlist=%s provider=%s",
                 playlist.id, value.provider)
        return _merge_song(existing, value, db)
    count = db.scalar(select(func.count(PlaylistSong.id))
                      .where(PlaylistSong.playlist_id == playlist.id))
    if count >= settings.max_songs_per_playlist:
        # Rows the read path skips (unusable identity, undecodable
        # payload) are invisible and, for identity-broken rows,
        # undeletable through the API: counting them left a
        # playlist stuck at the cap with far fewer visible songs
        # and no way to free a slot. Recount what actually reads
        # back; the decode pass only runs at the cap. The rows
        # themselves stay (a newer build may read them again).
        rows = db.scalars(select(PlaylistSong)
                          .where(PlaylistSong.playlist_id
                                 == playlist.id))
        if len(_decode_rows(rows)) >= settings.max_songs_per_playlist:
            raise HTTPException(413, "歌单歌曲数量已达到上限")
    tail = db.scalar(select(func.max(PlaylistSong.position))
                     .where(PlaylistSong.playlist_id == playlist.id))
    if tail is not None and tail >= 2**62:
        # A legacy/hand-edited position near int64 max made the
        # append overflow the driver (surfaced as a misleading
        # 401 by the OverflowError handler) and the song could
        # never be added. Renumber in current order, then append.
        rows = list(db.scalars(
            select(PlaylistSong)
            .where(PlaylistSong.playlist_id == playlist.id)
            .order_by(PlaylistSong.position, PlaylistSong.id)))
        for index, row in enumerate(rows):
            row.position = index
        db.flush()
        tail = len(rows) - 1
    db.add(PlaylistSong(**key, payload=_stored_song(value).model_dump_json(),
                        position=(tail if tail is not None else -1) + 1))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = db.scalar(select(PlaylistSong).filter_by(**key))
        if existing is None:
            # FK violation from a concurrent playlist delete (other
            # process) is the unified 404, not a bare 500.
            _fresh_playlist(db, playlist.id, playlist.user_id)
            raise HTTPException(409, "歌单歌曲冲突，请重试")
        log.info("playlist song already present playlist=%s provider=%s",
                 playlist.id, value.provider)
        return _merge_song(existing, value, db)
    log.info("playlist song added playlist=%s provider=%s",
             playlist.id, value.provider)
    return _stored_song(value)


class PlaylistOrder(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # [provider, remote_id] pairs in the desired order. Songs the
    # client did not list (added on another device since it loaded)
    # keep their relative order after the listed ones; listed songs
    # that no longer exist are ignored, so a stale client can
    # neither resurrect nor drop songs by reordering.
    # Provider is a closed set, like every other song surface: an
    # unbounded provider string per pair was stored nowhere but
    # still parsed/compared 10000 times, and a typo'd provider
    # silently matched nothing instead of failing validation.
    songs: list[tuple[Literal["netease", "qishui", "qq", "kugou",
                               "bodian"], str]] = Field(max_length=50000)

    @field_validator("songs", mode="after")
    @classmethod
    def _clean_pairs(cls, value):
        # The list cap is the playlist song cap itself, not a
        # hardcoded 10000 that drifted from it: raising
        # max_songs_per_playlist used to leave reorder unable to
        # name every song, lowering it left reorder accepting
        # lists longer than any playlist may hold.
        if len(value) > settings.max_songs_per_playlist:
            raise ValueError(
                f"排序列表太长（最多 {settings.max_songs_per_playlist} 首）")
        # Match the stored (cleaned, normalized) ids.
        return [(provider, _normalize_remote_id(
                    provider, clean_remote_id(remote_id)))
                for provider, remote_id in value]


@app.put("/v1/me/playlists/{playlist_id}/songs/order", response_model=list[SongCreate])
def reorder_playlist_songs(value: PlaylistOrder, playlist: Playlist = Depends(owned_playlist),
                           db: Session = Depends(db_session)):
    with _write_lock:
        return _reorder_playlist_songs(value, playlist, db)


def _reorder_playlist_songs(value, playlist, db):
    _fresh_playlist(db, playlist.id, playlist.user_id)
    rows = list(db.scalars(select(PlaylistSong)
                           .where(PlaylistSong.playlist_id == playlist.id)
                           .order_by(PlaylistSong.position, PlaylistSong.id)))
    # Keyed by the normalized row identity the read path reports,
    # so a legacy variant row ("0123") is reorderable by the id
    # the client actually saw ("123"). If both variants somehow
    # exist, the first keeps the listed slot and the other stays
    # in the unlisted tail instead of being dropped or doubled.
    def row_key(row):
        return (row.provider, _canonical_remote_id(row.provider,
                                                   row.remote_id))
    by_key = {}
    for row in rows:
        by_key.setdefault(row_key(row), row)
    seen: set[tuple[str, str]] = set()
    ordered: list[PlaylistSong] = []
    for pair in value.songs:
        key = (pair[0], pair[1])
        if key in seen:
            raise HTTPException(422, "排序列表有重复歌曲")
        seen.add(key)
        row = by_key.get(key)
        if row is not None:
            ordered.append(row)
    ordered_ids = {row.id for row in ordered}
    ordered.extend(row for row in rows if row.id not in ordered_ids)
    for index, row in enumerate(ordered):
        row.position = index
    try:
        db.commit()
    except StaleDataError:
        db.rollback()
        raise HTTPException(404, "歌单不存在")
    return _decode_rows(ordered)


@app.delete("/v1/me/playlists/{playlist_id}/songs", status_code=204)
def delete_playlist_song(playlist_id: IdPath,
                         provider: Literal["netease", "qishui", "qq", "kugou", "bodian"] = Query(),
                         remote_id: str = Query(min_length=1, max_length=4096),
                         user: User = Depends(current_user),
                         db: Session = Depends(db_session)):
    # Idempotent: deleting a song another device already removed
    # is still success, so sync retries converge. The playlist
    # itself already deleted (another device, a replayed sync)
    # is the same desired end state: 204, not the owned_playlist
    # dependency's 404 (dig round 7, mirroring delete_playlist).
    try:
        remote_id = _normalize_remote_id(
            provider, clean_remote_id(remote_id))
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    with _write_lock:
        _require_active_user(db, user.id)
        playlist = db.scalar(select(Playlist).where(
            Playlist.id == playlist_id,
            Playlist.user_id == user.id))
        if playlist is None:
            log.info("playlist song deleted playlist=%s "
                     "provider=%s rows=0", playlist_id, provider)
            return
        # Canonical scan: a legacy " 456 " row reads back as 456,
        # so deleting 456 must remove it (the SQL predicate only
        # knew leading-zero variants).
        ids = [row.id for row in db.scalars(select(PlaylistSong).where(
            PlaylistSong.playlist_id == playlist.id,
            PlaylistSong.provider == provider))
            if _canonical_remote_id(provider,
                                    row.remote_id) == remote_id]
        if ids:
            db.execute(sql_delete(PlaylistSong).where(
                PlaylistSong.id.in_(ids)))
        db.commit()
    log.info("playlist song deleted playlist=%s provider=%s "
             "rows=%d", playlist.id, provider, len(ids))


@app.delete("/v1/me/playlists/{playlist_id}", status_code=204)
def delete_playlist(playlist_id: IdPath, user: User = Depends(current_user), db: Session = Depends(db_session)):
    # Idempotent (dig round 6): no owned_playlist dependency --
    # it 404ed a repeat delete before the handler ran. A
    # playlist that is gone (or was never this user's) is the
    # desired end state: 204 either way, nothing deleted.
    with _write_lock:
        _require_active_user(db, user.id)
        current = db.scalar(select(Playlist).where(
            Playlist.id == playlist_id,
            Playlist.user_id == user.id))
        if current is None:
            return
        db.execute(sql_delete(PlaylistSong).where(PlaylistSong.playlist_id == playlist_id))
        db.delete(current)
        db.commit()
    log.info("playlist deleted id=%s", playlist_id)
