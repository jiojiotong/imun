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
import hmac
import logging
import os
import secrets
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
_hits: dict[str, deque] = defaultdict(deque)
_lock = asyncio.Lock()
# Short URL cache: CDN links are signed per request but stay valid a
# while; racing tiers ask for the same track seconds apart.
_cache: dict[str, tuple[float, list]] = {}


def own_token() -> str:
    """The bearer token, from env or the 0600 file (created once)."""
    global _token_cache
    if _token_cache:
        return _token_cache
    env = os.getenv("IMUN_OWN_SOURCE_TOKEN", "").strip()
    if env:
        _token_cache = env
        return env
    try:
        value = TOKEN_PATH.read_text().strip()
    except OSError:
        value = ""
    if len(value) < 24:
        value = secrets.token_urlsafe(32)
        TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(TOKEN_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, (value + "\n").encode())
        finally:
            os.close(fd)
        log.info("own source token generated at %s", TOKEN_PATH)
    _token_cache = value
    return value


def _rate_ok(key: str, limit: int, window: float = 60.0) -> bool:
    now = time.monotonic()
    bucket = _hits[key]
    while bucket and bucket[0] <= now - window:
        bucket.popleft()
    if len(bucket) >= limit:
        return False
    bucket.append(now)
    return True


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
    if not token or not hmac.compare_digest(token, own_token()):
        if not _rate_ok(f"authfail:{client}", 30):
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
        from . import account_qishui
        try:
            async with asyncio.timeout(10):
                streams = await account_qishui.track_streams(track_id)
        except Exception:
            log.warning("own source track_streams failed", exc_info=True)
            streams = None
        if streams:
            if len(_cache) > 512:
                _cache.clear()
            _cache[track_id] = (time.monotonic() + 600, streams)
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
