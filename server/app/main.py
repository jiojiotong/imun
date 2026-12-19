import json
import asyncio
from contextlib import suppress
from .admin_auth import router as auth_routes
from .admin import router as admin_routes
from .ops import runtime
from .licensed import reload_exports
from contextlib import asynccontextmanager
from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.middleware.gzip import GZipMiddleware
import time as _time
from .catalog import router
from sqlalchemy import and_, delete as sql_delete, select, func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from .config import settings
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field
from . import audio_sources, playback_logs
from .lx_runtime import pool as lx_pool
from .resolve import router as resolve_routes, warm_sources
from . import song_cache
from .song_cache import router as song_cache_routes
from .db import AudioSource, Favorite, Playlist, PlaylistSong, User, db_session, init_db
from .schemas import CatalogItem, Credentials, FavoriteCreate, FavoriteResponse, TokenResponse
from .security import current_user, hash_password, issue_token, verify_password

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
        key = 'console-auth' if path.endswith(('/activate','/login','/password')) else 'console-probe' if path.endswith(('/audio-sources/probe-request','/audio-sources/probe-media','/audio-sources/probe-confirm','/reprobe','/verify_shot','/verify_input','/verify_cancel')) or (path.startswith('/admin/api/accounts/') and path.endswith('/check')) else 'console'
    elif path.startswith('/v1/me/cache/'):
        key = None  # signed stream URL; Range requests must not 429
    elif path.startswith('/v1/'):
        key = 'auth' if path.startswith('/v1/auth/') else 'api'
    try:
        if key and not runtime.allowed((key,client), {'console-auth':10,'console':90,'console-probe':600,'auth':12}.get(key,runtime.controls.per_minute)):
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


@app.exception_handler(RequestValidationError)
async def bad_input(request, exc):
    # Omit the raw input, especially passwords.
    detail = "请检查邮箱，密码须为 10 到 256 位" if request.url.path.startswith("/v1/auth/") else "参数格式不正确"
    return JSONResponse({"detail": detail}, status_code=422)


@app.get("/healthz")
def healthz():
    return {"ok": True, "service": "imun-server"}

def auth_result(user: User) -> TokenResponse:
    return TokenResponse(access_token=issue_token(user), expires_in=settings.access_token_minutes * 60, user_id=user.id)

def create_user(credentials: Credentials, db: Session) -> User:
    if not settings.register_enabled or not runtime.controls.registration: raise HTTPException(403, "注册暂未开放")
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
def register(credentials: Credentials, db: Session = Depends(db_session)):
    return auth_result(create_user(credentials, db))

@app.post("/v1/auth/login", response_model=TokenResponse)
def login(credentials: Credentials, db: Session = Depends(db_session)):
    user = db.scalar(select(User).where(User.email == credentials.email.lower()))
    if user is None or not user.is_active or not verify_password(credentials.password, user.password_hash):
        raise HTTPException(401, "邮箱或密码错误")
    return auth_result(user)

@app.get("/v1/me/favorites", response_model=list[FavoriteResponse])
def favorites(user: User = Depends(current_user), db: Session = Depends(db_session)):
    return list(db.scalars(select(Favorite).where(Favorite.user_id == user.id).order_by(Favorite.created_at.desc(), Favorite.id.desc())))

@app.post("/v1/me/favorites", response_model=FavoriteResponse)
def add_favorite(value: FavoriteCreate, user: User = Depends(current_user), db: Session = Depends(db_session)):
    existing = db.scalar(select(Favorite).where(and_(Favorite.user_id == user.id, Favorite.provider == value.provider,
                                                     Favorite.kind == value.kind, Favorite.remote_id == value.remote_id)))
    if existing: return existing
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
            return existing
        raise HTTPException(409, "收藏冲突，请重试")
    db.refresh(favorite)
    return favorite

@app.delete("/v1/me/favorites/{favorite_id}", status_code=204)
def delete_favorite(favorite_id: int, user: User = Depends(current_user), db: Session = Depends(db_session)):
    favorite = db.scalar(select(Favorite).where(and_(Favorite.id == favorite_id, Favorite.user_id == user.id)))
    if favorite is None: raise HTTPException(404, "收藏不存在")
    db.delete(favorite); db.commit()


@app.post("/v1/me/playback-logs")
def report_playback_logs(value: playback_logs.PlaybackLogBatch,
                         user: User = Depends(current_user),
                         db: Session = Depends(db_session)):
    # Playback resolves on-device; the client reports which source
    # served or failed each song. Names and verdicts only — the
    # schema forbids extra fields, so no URL/token can land here.
    if not runtime.allowed(('playback-logs', user.id), 120):
        raise HTTPException(429, "操作频繁，请稍后再试")
    return {"recorded": playback_logs.record(db, user.id, value)}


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


class PlaylistCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str = Field(min_length=1, max_length=512)


class PlaylistResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    title: str


class SongCreate(CatalogItem):
    # Personal playlists accept songs from every provider the client
    # can carry, not just the two server catalogs: a QQ/KuGou/Bodian
    # track long-pressed in the app saves under its own provider, with
    # its playback handles in metadata. CatalogItem (and favorites)
    # stay netease/qishui-only. Playlist song reads must therefore
    # validate against SongCreate too, or replaying such a list would
    # fail response validation on the stored provider.
    provider: Literal["netease", "qishui", "qq", "kugou", "bodian"]
    kind: Literal["song"]
    id: str = Field(min_length=1, max_length=256)


@app.get("/v1/me/playlists", response_model=list[PlaylistResponse])
def playlists(user: User = Depends(current_user), db: Session = Depends(db_session)):
    return list(db.scalars(select(Playlist).where(Playlist.user_id == user.id).order_by(Playlist.id.desc())))


@app.post("/v1/me/playlists", response_model=PlaylistResponse)
def create_playlist(value: PlaylistCreate, user: User = Depends(current_user), db: Session = Depends(db_session)):
    playlist = Playlist(user_id=user.id, title=value.title)
    db.add(playlist)
    db.commit()
    return playlist


class PlaylistWithSongCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str = Field(min_length=1, max_length=512)
    song: SongCreate


# Declared before the {playlist_id} routes so "with-song" is never captured
# as a playlist id.
@app.post("/v1/me/playlists/with-song", response_model=PlaylistResponse)
def create_playlist_with_song(value: PlaylistWithSongCreate, user: User = Depends(current_user),
                              db: Session = Depends(db_session)):
    playlist = Playlist(user_id=user.id, title=value.title)
    db.add(playlist)
    try:
        db.flush()
        db.add(PlaylistSong(playlist_id=playlist.id, provider=value.song.provider,
                            remote_id=value.song.id, payload=value.song.model_dump_json()))
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "歌单创建冲突，请重试")
    return playlist


def owned_playlist(playlist_id: int, user: User = Depends(current_user), db: Session = Depends(db_session)) -> Playlist:
    playlist = db.scalar(select(Playlist).where(Playlist.id == playlist_id, Playlist.user_id == user.id))
    if playlist is None:
        raise HTTPException(404, "歌单不存在")
    return playlist


@app.get("/v1/me/playlists/{playlist_id}/songs", response_model=list[SongCreate])
def playlist_songs(playlist: Playlist = Depends(owned_playlist), db: Session = Depends(db_session)):
    query = select(PlaylistSong.payload).where(PlaylistSong.playlist_id == playlist.id).order_by(PlaylistSong.id)
    return [SongCreate.model_validate_json(payload) for payload in db.scalars(query)]


@app.post("/v1/me/playlists/{playlist_id}/songs", response_model=SongCreate)
def add_playlist_song(value: SongCreate, playlist: Playlist = Depends(owned_playlist), db: Session = Depends(db_session)):
    key = dict(playlist_id=playlist.id, provider=value.provider, remote_id=value.id)
    db.add(PlaylistSong(**key, payload=value.model_dump_json()))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = db.scalar(select(PlaylistSong).filter_by(**key))
        if existing is None:
            raise
        return SongCreate.model_validate_json(existing.payload)
    return value


@app.delete("/v1/me/playlists/{playlist_id}/songs", status_code=204)
def delete_playlist_song(provider: str = Query(min_length=1, max_length=32),
                         remote_id: str = Query(min_length=1, max_length=256),
                         playlist: Playlist = Depends(owned_playlist),
                         db: Session = Depends(db_session)):
    db.execute(sql_delete(PlaylistSong).where(
        PlaylistSong.playlist_id == playlist.id,
        PlaylistSong.provider == provider,
        PlaylistSong.remote_id == remote_id))
    db.commit()


@app.delete("/v1/me/playlists/{playlist_id}", status_code=204)
def delete_playlist(playlist: Playlist = Depends(owned_playlist), db: Session = Depends(db_session)):
    db.execute(sql_delete(PlaylistSong).where(PlaylistSong.playlist_id == playlist.id))
    db.delete(playlist)
    db.commit()
