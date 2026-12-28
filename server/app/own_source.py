"""imun 自有源后端: LX script (server/own-source/imun-own-source.js)
calls POST /source/qs/music-url with a bearer token; we exchange the
qishui track id for a full-length playback URL through the logged-in
qishui account (account_qishui.track_streams). Personal use only:
token lives in /data/own-source-token (0600, generated on first use,
never in git), injected into the stored script at import time.
Preview-only or spade-encrypted streams are refused so the resolve
race falls back to other sources instead of playing a trial clip.
"""
from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
import os
import secrets
import threading
import time
from collections import defaultdict, deque
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

log = logging.getLogger("imun.own_source")
router = APIRouter()

TOKEN_PATH = Path(os.getenv("IMUN_OWN_SOURCE_TOKEN_FILE",
                            "/data/own-source-token"))
# LX quality name -> minimum real bitrate (bps) we will label it.
QUALITY_FLOOR = {"128k": 96_000, "320k": 200_000, "flac": 700_000,
                 "flac24bit": 1_400_000}
QUALITY_ORDER = ["128k", "320k", "flac", "flac24bit"]

_token_cache: str | None = None
_token_lock = threading.Lock()
_hits: dict[str, deque] = defaultdict(deque)
# Last auth-failure log time per client, so a guessing flood is
# visible without one log line per attempt.
_auth_fail_logged: dict[str, float] = {}
_inflight: dict[str, asyncio.Task] = {}  # per-track single-flight
# Short URL cache: CDN links are signed per request but stay valid a
# while; racing tiers ask for the same track seconds apart.
_cache: dict[str, tuple[float, list]] = {}


@contextlib.contextmanager
def _token_file_lock():
    """Cross-process lock around token read/generate.

    Two workers (or a worker plus an admin script) racing first
    use used to both generate and truncate-write the file, so
    the script injected with one token could be served by a
    process holding the other. flock on a sidecar file makes
    read-or-create one atomic step; the in-process lock in
    own_token covers threads. Best-effort where flock is
    unavailable: the O_EXCL create below still prevents a
    silent overwrite."""
    lock_path = TOKEN_PATH.with_name(TOKEN_PATH.name + ".lock")
    try:
        TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True)
        import fcntl
        handle = open(lock_path, "a+")
    except (ImportError, OSError):
        yield
        return
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


def _read_token_file() -> str:
    try:
        return TOKEN_PATH.read_text().strip()
    except OSError:
        return ""


def _create_token_file(value: str) -> bool:
    """Atomically create the token file; False if it appeared."""
    try:
        fd = os.open(TOKEN_PATH,
                     os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return False
    try:
        os.write(fd, (value + "\n").encode())
        os.fsync(fd)
    finally:
        os.close(fd)
    return True


def _replace_token_file(value: str) -> None:
    """Atomically replace a corrupt/short token file (0600)."""
    tmp = TOKEN_PATH.with_name(
        f".{TOKEN_PATH.name}.{os.getpid()}."
        f"{threading.get_ident()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, (value + "\n").encode())
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(tmp, 0o600)
    os.replace(tmp, TOKEN_PATH)


def own_token() -> str:
    """The bearer token, from env or the 0600 file (created once).

    Thread- and process-safe: concurrent first callers all end
    up with the one token that landed in the file, never two
    divergent generations."""
    global _token_cache
    if _token_cache:
        return _token_cache
    with _token_lock:
        if _token_cache:
            return _token_cache
        env = os.getenv("IMUN_OWN_SOURCE_TOKEN", "").strip()
        if env and len(env) >= 24:
            _token_cache = env
            return env
        if env:
            # Same floor as the file path: a short env token
            # must not silently become a guessable bearer.
            log.warning("own source env token too short; ignoring")
        with _token_file_lock():
            value = _read_token_file()
            if len(value) < 24:
                generated = secrets.token_urlsafe(32)
                if value or TOKEN_PATH.exists():
                    # Present but unusable (truncated/corrupt):
                    # replace atomically, never truncate in
                    # place where a reader could see half a
                    # token.
                    _replace_token_file(generated)
                    value = generated
                elif _create_token_file(generated):
                    value = generated
                else:
                    # Lost the create race despite the lock
                    # (flock unavailable): the winner's token
                    # is the token.
                    value = _read_token_file()
                    if len(value) < 24:
                        _replace_token_file(generated)
                        value = generated
                log.info("own source token generated at %s",
                         TOKEN_PATH)
        _token_cache = value
        return value


def _prune_hits(now: float, window: float) -> None:
    """Drop rate-limit buckets whose hits all expired.

    _hits is keyed by client IP (authfail:/ok:): without a
    sweep every distinct source IP ever seen pinned an entry
    for the process lifetime."""
    stale = [key for key, bucket in _hits.items()
             if not bucket or bucket[-1] <= now - window]
    for key in stale:
        del _hits[key]
    stale_logs = [key for key, at in _auth_fail_logged.items()
                  if at <= now - 3600]
    for key in stale_logs:
        del _auth_fail_logged[key]


def _rate_ok(key: str, limit: int, window: float = 60.0) -> bool:
    now = time.monotonic()
    if len(_hits) > 512:
        _prune_hits(now, window)
    bucket = _hits[key]
    while bucket and bucket[0] <= now - window:
        bucket.popleft()
    if len(bucket) >= limit:
        return False
    bucket.append(now)
    return True


def _log_auth_failure(client: str, reason: str,
                      rate_limited: bool) -> None:
    """Auth failures are logged (client + reason only, never
    the presented token), throttled to one line per client per
    minute so guessing floods stay visible, not deafening."""
    now = time.monotonic()
    if len(_auth_fail_logged) > 512:
        _prune_hits(now, 60.0)
    if now - _auth_fail_logged.get(client, 0.0) < 60:
        return
    _auth_fail_logged[client] = now
    log.warning("own source auth failed client=%s reason=%s "
                "rate_limited=%s", client, reason, rate_limited)


def pick_stream(streams: list, quality: str):
    """Best plain (unencrypted) stream at or below the requested tier;
    if every plain stream is above it, the lowest one (real tier is
    reported back, never mislabeled). None when nothing plain."""
    plain = [s for s in streams if not s.get("encrypted") and s.get("url")]
    if not plain:
        return None
    want = QUALITY_ORDER.index(quality) if quality in QUALITY_ORDER else 1
    def tier(s):
        rate = s.get("bitrate") or 0
        level = 0
        for i, name in enumerate(QUALITY_ORDER):
            if rate >= QUALITY_FLOOR[name]:
                level = i
        return level
    plain.sort(key=lambda s: s.get("bitrate") or 0, reverse=True)
    for s in plain:
        if tier(s) <= want:
            return s, QUALITY_ORDER[tier(s)]
    s = plain[-1]
    return s, QUALITY_ORDER[tier(s)]


class MusicUrlRequest(BaseModel):
    track_id: str = Field(min_length=1, max_length=64)
    quality: str = Field(default="320k", max_length=16)


@router.post("/source/qs/music-url")
async def qs_music_url(request: Request, body: MusicUrlRequest):
    client = request.client.host if request.client else "unknown"
    auth = request.headers.get("authorization", "")
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    # Bytes comparison: compare_digest on str raises TypeError
    # for non-ASCII input, so a token with e.g. Chinese chars
    # 500ed before the auth-fail rate limit below ever counted
    # it -- an unthrottled guessing oracle. Encoding both sides
    # makes every presented token a plain mismatch (401, and
    # counted toward the authfail limit).
    if not token or not hmac.compare_digest(
            token.encode("utf-8", "surrogatepass"),
            own_token().encode("utf-8", "surrogatepass")):
        limited = not _rate_ok(f"authfail:{client}", 30)
        _log_auth_failure(client,
                          "missing" if not token else "mismatch",
                          limited)
        if limited:
            return JSONResponse({"error": "rate limited"}, status_code=429)
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    if not _rate_ok(f"ok:{client}", 120):
        return JSONResponse({"error": "rate limited"}, status_code=429)
    track_id = body.track_id.strip()
    if not track_id.isdigit():
        return JSONResponse({"error": "bad track_id"}, status_code=400)
    quality = body.quality if body.quality in QUALITY_ORDER else "320k"
    started = time.monotonic()
    streams = None
    hit = _cache.get(track_id)
    if hit and hit[0] > time.monotonic():
        streams = hit[1]
    else:
        # Per-track single-flight: flac+320k tiers racing the
        # same track used to fire two signed upstream calls;
        # the second now awaits the first. Negative results
        # cache 60s so encrypted/preview-only tracks do not
        # re-hit upstream on every tier of every race.
        task = _inflight.get(track_id)
        if task is None:
            async def fetch():
                # (streams, definitive): an upstream exception /
                # timeout is NOT proof the track has no stream
                # (dig round 4) -- it used to negative-cache for
                # the same 60s as an explicit empty answer, so a
                # transient qishui hiccup refused the track on
                # every tier of every race for a minute.
                from . import account_qishui
                try:
                    async with asyncio.timeout(10):
                        return await account_qishui.track_streams(
                            track_id), True
                except Exception:
                    log.warning("own source track_streams failed",
                                exc_info=True)
                    return None, False
            task = asyncio.ensure_future(fetch())
            _inflight[track_id] = task
            task.add_done_callback(
                lambda _t, tid=track_id: _inflight.pop(tid, None))
        streams, definitive = await asyncio.shield(task)
        if len(_cache) > 512:
            _cache.clear()
        # Positive 600s; explicit no-stream 60s; transient
        # failure only 5s (single-flight already dedupes the
        # racing tiers, so this just absorbs the immediate retry
        # burst without pinning the refusal).
        ttl = 600 if streams else 60 if definitive else 5
        _cache[track_id] = (time.monotonic() + ttl, streams or [])
    if not streams:
        return JSONResponse({"error": "no stream"}, status_code=502)
    picked = pick_stream(streams, quality)
    if not picked:
        kinds = "encrypted" if any(s.get("encrypted") for s in streams) \
            else "preview"
        log.info("own source refused track=%s kind=%s streams=%d",
                 track_id, kinds, len(streams))
        return JSONResponse({"error": f"only {kinds} stream"},
                            status_code=502)
    stream, real_quality = picked
    log.info("own source ok track=%s want=%s real=%s bitrate=%s ms=%d",
             track_id, quality, real_quality, stream.get("bitrate"),
             int((time.monotonic() - started) * 1000))
    return {"url": stream["url"], "quality": real_quality,
            "bitrate": stream.get("bitrate"),
            "format": stream.get("format") or "",
            "duration_ms": stream.get("duration_ms")}
