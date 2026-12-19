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
from .ops import TokenSession, runtime
from .licensed import reload_exports
from contextlib import asynccontextmanager
from fastapi import Depends, FastAPI, Header, HTTPException, Path, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.middleware.gzip import GZipMiddleware
import time as _time
from .catalog import router
from sqlalchemy import and_, delete as sql_delete, select, func, text as sql_text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from .config import settings
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, field_validator
from . import audio_sources
from .lx_runtime import pool as lx_pool
from .resolve import router as resolve_routes, warm_sources
from . import song_cache
from .song_cache import router as song_cache_routes
from .db import (AudioSource, Favorite, Playlist, PlaylistIdempotency,
                 PlaylistSong, SessionLocal, User, db_session, engine,
                 init_db)
from .schemas import (CatalogItem, Credentials, FavoriteCreate,
                      FavoriteResponse, TokenResponse, clean_metadata,
                      clean_remote_id, clean_subtitle, clean_text,
                      clean_title)
from .security import current_user, hash_password, issue_token, verify_password

log = logging.getLogger("imun.main")

# Path ids bounded to SQLite int64: bigger values fail validation
# (422) instead of overflowing the driver into a 500.
IdPath = Annotated[int, Path(ge=1, le=2**63 - 1)]

# Favorites/playlist writes are check-then-write (cap count, existing
# row, tail position) against SQLite from a threadpool. Serializing
# them process-wide (single worker by design) makes the cap check and
# the insert one atomic step; the unique constraints remain the
# backstop, not the mechanism.
_write_lock = threading.RLock()

@asynccontextmanager
async def lifespan(app: FastAPI):
    settings.validate_runtime()
    init_db()
    runtime.boot()
    reload_exports()
    worker = asyncio.create_task(runtime.persist_metrics())
    asyncio.create_task(warm_sources())
    asyncio.get_running_loop().run_in_executor(
        None, song_cache.sync_missing_to_nas)
    try:
        yield
    finally:
        worker.cancel()
        with suppress(asyncio.CancelledError):
            await worker
        runtime.flush()
        await lx_pool.shutdown()

app = FastAPI(title="imun catalog server", version="1.0.0", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


class _SelectiveGZip(GZipMiddleware):
    """GZipMiddleware compresses synchronously on the event loop.
    Admin responses carry whole audio-source scripts (MBs of JSON,
    ~10-25ms of gzip each) and the signed cache stream is already
    compressed audio; neither belongs on the loop. Public catalog
    and /v1 JSON still compress."""

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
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

    @staticmethod
    def _limit(path: str) -> int:
        if path.startswith("/admin/api/audio-sources"):
            return settings.script_body_limit_bytes
        if path.endswith("/songs/order"):
            return 1024 * 1024
        return settings.body_limit_bytes

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or scope.get("method") in (
                "GET", "HEAD", "OPTIONS"):
            await self.app(scope, receive, send)
            return
        limit = self._limit(scope.get("path", ""))
        declared = None
        for name, value in scope.get("headers", []):
            if name == b"content-length":
                try:
                    declared = int(value)
                except ValueError:
                    declared = None
        if declared is not None and declared > limit:
            await self._reject(send, limit)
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
                await self._reject(send, limit)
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
    async def _reject(send, limit):
        log.warning("request body over limit bytes>%d", limit)
        payload = json.dumps(
            {"detail": f"请求内容过大（上限 {limit // 1024} KB）"},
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

@app.middleware('http')
async def controls(request, call_next):
    _started=_time.monotonic()
    path = request.scope['path']
    client = request.client.host if request.client else 'unknown'
    key = None
    if path.startswith('/admin/api/') and request.method == 'POST':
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
        key = 'console-auth' if path.endswith(('/activate','/login','/password')) else 'console-probe' if path.endswith(('/audio-sources/probe','/audio-sources/probe-request','/audio-sources/probe-media','/audio-sources/probe-confirm','/reprobe','/verify_shot','/verify_input','/verify_cancel')) or (path.startswith('/admin/api/accounts/') and path.endswith('/check')) else 'console'
    elif path.startswith('/v1/me/cache/'):
        key = None  # signed stream URL; Range requests must not 429
    elif path.startswith('/v1/'):
        key = 'auth' if path.startswith('/v1/auth/') else 'api'
    try:
        # Server-side logout: a revoked token is refused here, before
        # routing, so it dies on every endpoint at once. The set holds
        # digests only and is reloaded from the DB at boot.
        auth_header = request.headers.get('authorization', '')
        if (path.startswith('/v1/')
                and auth_header.lower().startswith('bearer ')
                and hashlib.sha256(
                    auth_header[7:].strip().encode()).hexdigest()
                in runtime.revoked_tokens):
            reply = JSONResponse({'detail':'登录已退出，请重新登录'},
                                 status_code=401)
        elif key and not runtime.allowed((key,client), {'console-auth':10,'console':90,'console-probe':600,'auth':12}.get(key,runtime.controls.per_minute)):
            log.warning('rate limited bucket=%s path=%s client=%s',
                        key, path, client)
            reply = JSONResponse({'detail':'操作频繁，请稍后再试'},status_code=429,headers={'Retry-After':'60'})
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
    reply.headers['Cache-Control']='private, no-store'
    reply.headers['Server-Timing']=f'app;dur={(_time.monotonic()-_started)*1000:.0f}'
    reply.headers['X-Content-Type-Options']='nosniff'
    return reply


_FIELD_LABELS = {
    "email": "邮箱", "password": "密码", "current": "原密码",
    "title": "标题", "subtitle": "副标题", "remote_id": "歌曲编号",
    "id": "歌曲编号", "provider": "平台", "kind": "类型",
    "metadata": "附加信息", "cover_url": "封面地址", "songs": "排序列表",
    "favorite_id": "收藏编号", "playlist_id": "歌单编号",
    "uid": "用户编号", "source_id": "音源编号", "page": "页码",
    "q": "搜索词", "url": "地址", "script": "脚本", "name": "名称",
    "code": "激活码", "changes": "修改项", "expected": "修改项",
}


def _validation_detail(exc) -> str:
    """Specific Chinese reason per failed field, never echoing input
    (passwords ride in these bodies). Our own validators already raise
    Chinese messages; pydantic's stock messages are mapped by type."""
    reasons = []
    for error in exc.errors()[:4]:
        loc = [str(part) for part in error.get("loc", ())
               if part not in ("body", "query", "path", "header")]
        label = _FIELD_LABELS.get(loc[-1], loc[-1]) if loc else "参数"
        kind = error.get("type", "")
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
            reasons.append(f"不认识的字段「{loc[-1] if loc else ''}」")
        elif kind in ("int_parsing", "int_type", "float_parsing",
                      "bool_parsing", "bool_type", "string_type",
                      "list_type", "dict_type", "tuple_type"):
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


@app.get("/healthz")
def healthz():
    # Real check, still light: one indexed lookup against the schema
    # table proves the DB file opens and answers. A wedged/corrupt DB
    # must read as unhealthy, not as a green constant.
    try:
        with engine.connect() as connection:
            if engine.dialect.name == "sqlite":
                connection.execute(sql_text(
                    "SELECT count(*) FROM sqlite_master LIMIT 1"))
            else:
                connection.execute(sql_text("SELECT 1"))
    except Exception:
        log.warning("healthz database check failed", exc_info=True)
        return JSONResponse({"ok": False, "service": "imun-server",
                             "database": "error"}, status_code=503)
    return {"ok": True, "service": "imun-server", "database": "ok"}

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
                chain: str | None = None) -> TokenResponse:
    token = issue_token(user)
    now = int(_time.time())
    if db is not None:
        # Record the issuance so refresh can enforce the absolute cap
        # and logout can revoke this exact token (see ops.TokenSession).
        # Tokens carry no jti, so two logins inside one second mint the
        # identical JWT string and share one row: a fresh login
        # re-anchors it (new chain/origin), a refresh carries its
        # chain/origin over explicitly.
        digest = _token_digest(token)
        existing = db.get(TokenSession, digest)
        if existing is not None:
            existing.chain = chain or secrets.token_hex(16)
            existing.origin = origin if origin is not None else now
            existing.expires = now + settings.access_token_minutes * 60
            existing.revoked = False
            runtime.revoked_tokens.discard(digest)
        else:
            db.add(TokenSession(
                digest=digest,
                chain=chain or secrets.token_hex(16),
                user_id=user.id,
                origin=origin if origin is not None else now,
                expires=now + settings.access_token_minutes * 60,
                revoked=False))
        db.commit()
    return TokenResponse(
        access_token=token,
        expires_in=settings.access_token_minutes * 60,
        user_id=user.id)


def create_user(credentials: Credentials, db: Session) -> User:
    if not settings.register_enabled or not runtime.controls.registration: raise HTTPException(403, "注册暂未开放")
    # Same rule as password change / admin reset: leading/trailing
    # whitespace (including an all-spaces password) is refused at
    # registration, because the user will type it back without the
    # spaces and never get in. Login stays lenient so accounts
    # created before this rule can still sign in.
    if credentials.password != credentials.password.strip() \
            or not credentials.password.strip():
        raise HTTPException(422, "密码不要带首尾空格")
    email = credentials.email.lower()
    if db.scalar(select(User).where(User.email == email)):
        raise HTTPException(409, "这个邮箱已经注册")
    user = User(email=email, password_hash=hash_password(credentials.password))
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
    return auth_result(user, db)

# Verified against when the email is unknown/disabled so login
# latency does not reveal whether an account exists (pbkdf2 at
# 600k rounds is the dominant cost of the endpoint).
_DUMMY_HASH = hash_password("imun-login-timing-equalizer")


@app.post("/v1/auth/login", response_model=TokenResponse)
def login(request: Request, credentials: Credentials,
          db: Session = Depends(db_session)):
    user = db.scalar(select(User).where(User.email == credentials.email.lower()))
    encoded = user.password_hash if user is not None and user.is_active else _DUMMY_HASH
    if user is None or not user.is_active or not verify_password(credentials.password, encoded):
        log.warning("login failed user=%s client=%s",
                    user.id if user is not None else "unknown",
                    request.client.host if request.client else "unknown")
        raise HTTPException(401, "邮箱或密码错误")
    log.info("login ok user=%s client=%s", user.id,
             request.client.host if request.client else "unknown")
    return auth_result(user, db)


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
    claims = _token_claims(token)
    origin = session.origin if session is not None else int(
        claims.get("iat") or _time.time())
    chain = session.chain if session is not None else None
    if _time.time() - origin > settings.refresh_absolute_days * 86400:
        log.warning("refresh refused past absolute cap user=%s "
                    "chain_age_days=%d", user.id,
                    int((_time.time() - origin) // 86400))
        raise HTTPException(
            401, f"登录已超过 {settings.refresh_absolute_days} 天，请重新登录")
    return auth_result(user, db, origin=origin, chain=chain)


@app.post("/v1/auth/logout")
def logout(request: Request, user: User = Depends(current_user),
           db: Session = Depends(db_session)):
    # Server-side logout: revoke the whole refresh chain this token
    # belongs to (earlier tokens in the chain are still inside their
    # 14-day JWT lifetime), effective immediately via the middleware
    # digest set. Other devices have their own chains and stay in.
    token = _presented_token(request)
    digest = _token_digest(token)
    session = db.get(TokenSession, digest)
    now = int(_time.time())
    if session is not None:
        rows = list(db.scalars(select(TokenSession).where(
            TokenSession.chain == session.chain)))
    else:
        claims = _token_claims(token)
        rows = [TokenSession(
            digest=digest, chain=secrets.token_hex(16), user_id=user.id,
            origin=int(claims.get("iat") or now),
            expires=int(claims.get("exp") or now + 86400), revoked=True)]
        db.add(rows[0])
    for row in rows:
        row.revoked = True
        runtime.revoked_tokens.add(row.digest)
    db.commit()
    log.info("logout user=%s revoked_tokens=%d", user.id, len(rows))
    return {"ok": True}


class PasswordChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    current: str = Field(min_length=10, max_length=256)
    password: str = Field(min_length=10, max_length=256)


@app.post("/v1/me/password", response_model=TokenResponse)
def change_password(value: PasswordChange, user: User = Depends(current_user),
                    db: Session = Depends(db_session)):
    if not verify_password(value.current, user.password_hash):
        raise HTTPException(403, "原密码不正确")
    if value.password == value.current:
        raise HTTPException(422, "新密码须与原密码不同")
    if value.password != value.password.strip():
        raise HTTPException(422, "新密码不要带首尾空格")
    # The token binding hashes the password hash, so rotating it
    # revokes every other device; this device gets a fresh token.
    user.password_hash = hash_password(value.password)
    db.commit()
    db.refresh(user)
    log.info("password changed user=%s", user.id)
    return auth_result(user, db)

@app.get("/v1/me/favorites", response_model=list[FavoriteResponse])
def favorites(user: User = Depends(current_user), db: Session = Depends(db_session)):
    return list(db.scalars(select(Favorite).where(Favorite.user_id == user.id).order_by(Favorite.created_at.desc(), Favorite.id.desc())))

def _refresh_favorite(existing: Favorite, value: FavoriteCreate, db: Session) -> Favorite:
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
    if value.cover_url:
        existing.cover_url = value.cover_url
    try:
        merged = json.loads(existing.payload or "{}")
        if not isinstance(merged, dict):
            merged = {}
    except ValueError:
        merged = {}
    merged.update({k: v for k, v in value.metadata.items() if v})
    existing.payload = json.dumps(merged, ensure_ascii=False)
    db.commit()
    db.refresh(existing)
    return existing


@app.post("/v1/me/favorites", response_model=FavoriteResponse)
def add_favorite(value: FavoriteCreate, user: User = Depends(current_user), db: Session = Depends(db_session)):
    # Cap check + insert under the write lock, same transaction:
    # concurrent adds could otherwise both pass the cap.
    with _write_lock:
        return _add_favorite(value, user, db)


def _add_favorite(value, user, db):
    existing = db.scalar(select(Favorite).where(and_(Favorite.user_id == user.id, Favorite.provider == value.provider,
                                                     Favorite.kind == value.kind, Favorite.remote_id == value.remote_id)))
    if existing: return _refresh_favorite(existing, value, db)
    count = db.scalar(select(func.count(Favorite.id)).where(Favorite.user_id == user.id))
    if count >= settings.max_favorites_per_user: raise HTTPException(413, "收藏数量已达到上限")
    favorite = Favorite(user_id=user.id, provider=value.provider, kind=value.kind, remote_id=value.remote_id,
                        title=value.title, subtitle=value.subtitle, cover_url=value.cover_url,
                        payload=json.dumps(value.metadata, ensure_ascii=False))
    db.add(favorite)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = db.scalar(select(Favorite).where(and_(Favorite.user_id == user.id, Favorite.provider == value.provider,
                                                        Favorite.kind == value.kind, Favorite.remote_id == value.remote_id)))
        if existing is not None:
            return _refresh_favorite(existing, value, db)
        raise HTTPException(409, "收藏冲突，请重试")
    db.refresh(favorite)
    log.info("favorite added user=%s id=%s provider=%s kind=%s",
             user.id, favorite.id, value.provider, value.kind)
    return favorite

@app.delete("/v1/me/favorites/{favorite_id}", status_code=204)
def delete_favorite(favorite_id: IdPath, user: User = Depends(current_user), db: Session = Depends(db_session)):
    with _write_lock:
        favorite = db.scalar(select(Favorite).where(and_(Favorite.id == favorite_id, Favorite.user_id == user.id)))
        if favorite is None: raise HTTPException(404, "收藏不存在")
        db.delete(favorite); db.commit()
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
    provider: Literal["netease", "qishui", "qq", "kugou", "bodian"]
    kind: Literal["song"]
    # Same sanitize-then-store rules as favorites (schemas.clean_*):
    # special characters in ids are allowed, overlong ids truncate to
    # the column width, empty-after-cleaning is the only rejection.
    id: str
    _clean_id = field_validator("id")(clean_remote_id)
    _clean_title = field_validator("title")(clean_title)
    _clean_subtitle = field_validator("subtitle")(clean_subtitle)
    _clean_metadata = field_validator("metadata")(clean_metadata)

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
    playlist = db.get(Playlist, row.playlist_id)
    if playlist is None or playlist.user_id != user.id:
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
    since = datetime.utcnow() - timedelta(seconds=window)
    return db.scalar(select(Playlist).where(
        Playlist.user_id == user.id, Playlist.title == title,
        Playlist.created_at.is_not(None), Playlist.created_at >= since)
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
        db.flush()
        _record_idempotency(user, db, idempotency_key, fingerprint, playlist)
        db.commit()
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
            db.add(PlaylistSong(playlist_id=playlist.id, provider=value.song.provider,
                                remote_id=value.song.id, payload=value.song.model_dump_json(),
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


@app.patch("/v1/me/playlists/{playlist_id}", response_model=PlaylistResponse)
def rename_playlist(value: PlaylistCreate, playlist: Playlist = Depends(owned_playlist),
                    db: Session = Depends(db_session)):
    with _write_lock:
        # Re-read inside the lock: the dependency snapshot may predate
        # a concurrent delete.
        current = db.get(Playlist, playlist.id)
        if current is None:
            raise HTTPException(404, "歌单不存在")
        current.title = value.title
        db.commit()
        db.refresh(current)
    log.info("playlist renamed id=%s", current.id)
    return current


def _decode_song(payload: str) -> SongCreate | None:
    try:
        return SongCreate.model_validate_json(payload)
    except Exception:
        # One corrupt/legacy row must not brick the whole playlist
        # read (500 on every open); skip it and leave a trace.
        logging.getLogger("imun.playlists").warning(
            "skipping undecodable playlist song payload bytes=%d", len(payload or ""))
        return None


@app.get("/v1/me/playlists/{playlist_id}/songs", response_model=list[SongCreate])
def playlist_songs(playlist: Playlist = Depends(owned_playlist), db: Session = Depends(db_session)):
    query = (select(PlaylistSong.payload)
             .where(PlaylistSong.playlist_id == playlist.id)
             .order_by(PlaylistSong.position, PlaylistSong.id))
    return [song for payload in db.scalars(query)
            if (song := _decode_song(payload)) is not None]


def _merge_song(existing: PlaylistSong, value: SongCreate, db: Session) -> SongCreate:
    """Re-adding a song refreshes its stored copy in place (same
    position): non-empty incoming fields win and metadata merges
    key-wise, so a copy carrying playback handles is never
    downgraded by a poorer one, and a stale cover/title heals."""
    old = _decode_song(existing.payload)
    if old is None:
        existing.payload = value.model_dump_json()
        db.commit()
        return value
    merged = old.model_copy(update={
        "title": value.title if value.title != "未知标题" else old.title,
        "subtitle": value.subtitle or old.subtitle,
        "cover_url": value.cover_url or old.cover_url,
        "duration_ms": value.duration_ms or old.duration_ms,
        "play_count": value.play_count or old.play_count,
        "track_count": value.track_count or old.track_count,
        "metadata": {**old.metadata,
                     **{k: v for k, v in value.metadata.items() if v}},
    })
    existing.payload = merged.model_dump_json()
    db.commit()
    return merged


@app.post("/v1/me/playlists/{playlist_id}/songs", response_model=SongCreate)
def add_playlist_song(value: SongCreate, playlist: Playlist = Depends(owned_playlist), db: Session = Depends(db_session)):
    # Existing-check, cap count and tail position are one atomic step
    # under the write lock; concurrent adds used to race all three
    # (duplicate positions, cap overshoot).
    with _write_lock:
        if db.get(Playlist, playlist.id) is None:
            raise HTTPException(404, "歌单不存在")
        return _add_playlist_song(value, playlist, db)


def _add_playlist_song(value, playlist, db):
    key = dict(playlist_id=playlist.id, provider=value.provider, remote_id=value.id)
    existing = db.scalar(select(PlaylistSong).filter_by(**key))
    if existing is not None:
        return _merge_song(existing, value, db)
    count = db.scalar(select(func.count(PlaylistSong.id))
                      .where(PlaylistSong.playlist_id == playlist.id))
    if count >= settings.max_songs_per_playlist:
        raise HTTPException(413, "歌单歌曲数量已达到上限")
    tail = db.scalar(select(func.max(PlaylistSong.position))
                     .where(PlaylistSong.playlist_id == playlist.id))
    db.add(PlaylistSong(**key, payload=value.model_dump_json(),
                        position=(tail if tail is not None else -1) + 1))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = db.scalar(select(PlaylistSong).filter_by(**key))
        if existing is None:
            raise
        return _merge_song(existing, value, db)
    return value


class PlaylistOrder(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # [provider, remote_id] pairs in the desired order. Songs the
    # client did not list (added on another device since it loaded)
    # keep their relative order after the listed ones; listed songs
    # that no longer exist are ignored, so a stale client can
    # neither resurrect nor drop songs by reordering.
    songs: list[tuple[str, str]] = Field(max_length=10000)

    @field_validator("songs", mode="after")
    @classmethod
    def _clean_pairs(cls, value):
        # Match the stored (cleaned) ids, so a reorder naming the raw
        # overlong/special-char id still finds its song.
        return [(provider, clean_remote_id(remote_id))
                for provider, remote_id in value]


@app.put("/v1/me/playlists/{playlist_id}/songs/order", response_model=list[SongCreate])
def reorder_playlist_songs(value: PlaylistOrder, playlist: Playlist = Depends(owned_playlist),
                           db: Session = Depends(db_session)):
    with _write_lock:
        return _reorder_playlist_songs(value, playlist, db)


def _reorder_playlist_songs(value, playlist, db):
    if db.get(Playlist, playlist.id) is None:
        raise HTTPException(404, "歌单不存在")
    rows = list(db.scalars(select(PlaylistSong)
                           .where(PlaylistSong.playlist_id == playlist.id)
                           .order_by(PlaylistSong.position, PlaylistSong.id)))
    by_key = {(row.provider, row.remote_id): row for row in rows}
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
    ordered.extend(row for row in rows
                   if (row.provider, row.remote_id) not in seen)
    for index, row in enumerate(ordered):
        row.position = index
    db.commit()
    return [song for row in ordered
            if (song := _decode_song(row.payload)) is not None]


@app.delete("/v1/me/playlists/{playlist_id}/songs", status_code=204)
def delete_playlist_song(provider: Literal["netease", "qishui", "qq", "kugou", "bodian"] = Query(),
                         remote_id: str = Query(min_length=1, max_length=4096),
                         playlist: Playlist = Depends(owned_playlist),
                         db: Session = Depends(db_session)):
    # Idempotent: deleting a song another device already removed
    # is still success, so sync retries converge.
    try:
        remote_id = clean_remote_id(remote_id)
    except ValueError:
        raise HTTPException(422, "歌曲编号不能为空")
    with _write_lock:
        db.execute(sql_delete(PlaylistSong).where(
            PlaylistSong.playlist_id == playlist.id,
            PlaylistSong.provider == provider,
            PlaylistSong.remote_id == remote_id))
        db.commit()
    log.info("playlist song deleted playlist=%s provider=%s",
             playlist.id, provider)


@app.delete("/v1/me/playlists/{playlist_id}", status_code=204)
def delete_playlist(playlist: Playlist = Depends(owned_playlist), db: Session = Depends(db_session)):
    with _write_lock:
        current = db.get(Playlist, playlist.id)
        if current is None:
            raise HTTPException(404, "歌单不存在")
        db.execute(sql_delete(PlaylistSong).where(PlaylistSong.playlist_id == playlist.id))
        db.delete(current)
        db.commit()
    log.info("playlist deleted id=%s", playlist.id)
