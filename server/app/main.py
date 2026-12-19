import json
import asyncio
import logging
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
from pydantic import BaseModel, ConfigDict, Field, field_validator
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

# Verified against when the email is unknown/disabled so login
# latency does not reveal whether an account exists (pbkdf2 at
# 600k rounds is the dominant cost of the endpoint).
_DUMMY_HASH = hash_password("imun-login-timing-equalizer")


@app.post("/v1/auth/login", response_model=TokenResponse)
def login(credentials: Credentials, db: Session = Depends(db_session)):
    user = db.scalar(select(User).where(User.email == credentials.email.lower()))
    encoded = user.password_hash if user is not None and user.is_active else _DUMMY_HASH
    if user is None or not user.is_active or not verify_password(credentials.password, encoded):
        raise HTTPException(401, "邮箱或密码错误")
    return auth_result(user)


@app.post("/v1/auth/refresh", response_model=TokenResponse)
def refresh_token(user: User = Depends(current_user)):
    # Sliding renewal for a still-valid token: the client refreshes
    # well before the 14-day expiry, so an actively used device
    # never drops to the login screen. An expired, disabled or
    # password-rotated token fails current_user exactly like any
    # other request -- refresh is not a grace period.
    return auth_result(user)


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
    return auth_result(user)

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
    if value.title:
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


_SONG_METADATA_KEYS = {'artist', 'artists', 'album', 'artist_id', 'album_id',
                       'duration_ms', 'track_count', 'play_count',
                       'qq_mid', 'qq_media_mid', 'kugou_hash',
                       'kugou_album_audio_id', 'bodian_music_id'}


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
    id: str = Field(min_length=1, max_length=256)

    @field_validator("title", mode="after")
    @classmethod
    def _bound_title(cls, value: str) -> str:
        return value.strip()[:512] or "未知歌曲"

    @field_validator("subtitle", mode="after")
    @classmethod
    def _bound_subtitle(cls, value: str) -> str:
        return value[:1024]

    @field_validator("metadata", mode="after")
    @classmethod
    def _bound_metadata(cls, value: dict) -> dict:
        return {k: v[:1024] for k, v in value.items()
                if k in _SONG_METADATA_KEYS and v}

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


@app.post("/v1/me/playlists", response_model=PlaylistResponse)
def create_playlist(value: PlaylistCreate, user: User = Depends(current_user), db: Session = Depends(db_session)):
    _check_playlist_cap(user, db)
    playlist = Playlist(user_id=user.id, title=value.title)
    db.add(playlist)
    db.commit()
    db.refresh(playlist)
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
    _check_playlist_cap(user, db)
    playlist = Playlist(user_id=user.id, title=value.title)
    db.add(playlist)
    try:
        db.flush()
        db.add(PlaylistSong(playlist_id=playlist.id, provider=value.song.provider,
                            remote_id=value.song.id, payload=value.song.model_dump_json(),
                            position=0))
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "歌单创建冲突，请重试")
    db.refresh(playlist)
    return playlist


def owned_playlist(playlist_id: int, user: User = Depends(current_user), db: Session = Depends(db_session)) -> Playlist:
    playlist = db.scalar(select(Playlist).where(Playlist.id == playlist_id, Playlist.user_id == user.id))
    if playlist is None:
        raise HTTPException(404, "歌单不存在")
    return playlist


@app.patch("/v1/me/playlists/{playlist_id}", response_model=PlaylistResponse)
def rename_playlist(value: PlaylistCreate, playlist: Playlist = Depends(owned_playlist),
                    db: Session = Depends(db_session)):
    playlist.title = value.title
    db.commit()
    db.refresh(playlist)
    return playlist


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
        "title": value.title or old.title,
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


@app.put("/v1/me/playlists/{playlist_id}/songs/order", response_model=list[SongCreate])
def reorder_playlist_songs(value: PlaylistOrder, playlist: Playlist = Depends(owned_playlist),
                           db: Session = Depends(db_session)):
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
                         remote_id: str = Query(min_length=1, max_length=256),
                         playlist: Playlist = Depends(owned_playlist),
                         db: Session = Depends(db_session)):
    # Idempotent: deleting a song another device already removed
    # is still success, so sync retries converge.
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
