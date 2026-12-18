"""POST /v1/me/resolve: server-side playback resolution.

Quality tiers flac > flac24bit > 320k > 128k launch staggered by
250ms (not gated on each other), health-ordered sources race, and the
first probe-verified address wins after at most a 300ms grace for a
higher tier already in flight. The carried-platform race and the
cross-platform identity search (tx/kg/kw) plus its alternate race run
fully concurrently; whichever confirms first cancels the other. A
confirmed address is cached 30 minutes and re-probed before reuse.
"""
import asyncio
import hashlib
import json
import re
import time
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select

from . import audio_sources, playback_logs, song_cache
from .db import AudioSource, SessionLocal
from .lx_runtime import EXECUTOR, LXError, LXTimeout, pool
from .ops import runtime
from .security import current_user

router = APIRouter()

AUTO_ORDER = ["flac", "flac24bit", "320k", "128k"]
TOKEN_ORDER = ["128k", "320k", "flac", "flac24bit"]
TIER_LAUNCH_DELAYS = [0.0, 0.4, 0.8, 1.2]  # stagger only; tiers never gate each other
HIGHER_TIER_GRACE = 0.3                    # max wait for a higher tier after a live hit
WAVE_DELAY = 1.6                  # second wave only if first wave has not won by then
FIRST_WAVE = 4
TOTAL_BUDGET = 9.0
LOAD_DEADLINE = 1.5                        # only for sources with no declared capabilities
CANDIDATE_TIMEOUT = 5.0                    # server upstreams are slower than phone-local
PROBE_TIMEOUT = 1.5
FALLBACK_GRACE = 2.0   # unconfirmed address wins if nothing confirms within this
IDENTITY_TIMEOUT = 5.0                     # no carried ID at all
IDENTITY_FALLBACK_TIMEOUT = 3.0            # carried platform may still win
CACHE_TTL = 30 * 60
CACHE_LIMIT = 500
HEALTH_CAP = 20

# In-memory, per-process (single uvicorn worker): health counts, the
# last winner, resolved-address cache, identity cache.
_health = {}
_last_winner = None
_resolved_cache = {}
_identity_cache = {}


class ResolveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    title: str = Field(min_length=1, max_length=512)
    artists: list[str] = Field(default_factory=list, max_length=16)
    album: str = Field(default="", max_length=512)
    duration_ms: int = Field(default=0, ge=0, le=3_600_000)
    platform: Literal["wy", "qs", "tx", "kg", "kw", "mg"] | None = None
    # The client spells absent handles as explicit null.
    platform_id: str = Field(default="", max_length=256)
    qq_mid: str = Field(default="", max_length=256)
    qq_media_mid: str = Field(default="", max_length=256)
    kugou_hash: str = Field(default="", max_length=256)
    kugou_album_audio_id: str = Field(default="", max_length=256)

    @field_validator("album", "platform_id", "qq_mid", "qq_media_mid",
                     "kugou_hash", "kugou_album_audio_id", mode="before")
    @classmethod
    def _null_is_absent(cls, value):
        return "" if value is None else value
    quality: Literal["auto", "128k", "320k", "flac", "flac24bit"] = "auto"


# --- small pure helpers (client parity) ------------------------------------

def _normalized(text):
    return re.sub(r"[\s\W_]+", "", (text or "").lower(), flags=re.UNICODE)


def _title_core_raw(raw):
    text = re.sub(r"\s*[\(\[（【][^\)\]）】]*[\)\]）】]", "", raw or "")
    text = re.sub(r"\s*(feat\.?|ft\.?|featuring)\b.*$", "", text, flags=re.I)
    text = re.sub(r"\s+-\s*(remaster(ed)?|live|acoustic|demo|instrumental)\b.*$",
                  "", text, flags=re.I)
    return text.strip() or (raw or "")


def _artist_matches(want, hit):
    hit_whole = _normalized(hit)
    parts = [_normalized(p) for p in re.split(r"[/、,&]", hit or "")]
    for artist in want:
        wanted = _normalized(artist)
        if wanted and (hit_whole == wanted or wanted in parts or wanted in hit_whole):
            return True
    return False


def _clean_reason(text):
    """Attempt/log reason: short category, never a URL or script echo."""
    cleaned = re.sub(r"https?://\S+", "", str(text or ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip()[:200]
    return cleaned or "音源没有返回有效地址"


def _tokens(quality, declared):
    """Quality tokens to race for one platform, best first."""
    if quality == "auto":
        preferred = [t for t in AUTO_ORDER if t in declared]
        return preferred or ["flac"]
    known = [t for t in TOKEN_ORDER if t in declared]
    if not known:
        return [quality]
    top = TOKEN_ORDER.index(quality)
    at_or_below = [t for t in known if TOKEN_ORDER.index(t) <= top]
    first = at_or_below[-1] if at_or_below else known[0]
    below = [t for t in reversed(TOKEN_ORDER[:TOKEN_ORDER.index(first) + 1])
             if t in declared]
    return below or [first]


def _rank(quality, token, tokens):
    if quality == "auto":
        return AUTO_ORDER.index(token)
    return tokens.index(token)


def _health_score(source_id):
    successes, failures = _health.get(source_id, (0, 0))
    return min(successes, HEALTH_CAP) * 2 - min(failures, HEALTH_CAP)


def _record_health(source_id, success):
    successes, failures = _health.get(source_id, (0, 0))
    if success:
        successes = min(successes + 1, HEALTH_CAP)
    else:
        failures = min(failures + 1, HEALTH_CAP)
    _health[source_id] = (successes, failures)


def _interval(duration_ms):
    seconds = max(0, duration_ms // 1000)
    return f"{seconds // 60:02d}:{seconds % 60:02d}"


def _music_info(req, platform, song_id, extra=None):
    """LX musicInfo, built like CustomUnblockSource.musicInfo."""
    info = {
        "name": req.title,
        "singer": "、".join(req.artists),
        "albumName": req.album,
        "interval": _interval(req.duration_ms),
        "source": platform,
        "img": "",
        "albumId": "",
        "types": [],
        "_types": {},
        "typeUrl": {},
        "songmid": song_id,
        "id": song_id,
    }
    extra = extra or {}
    if platform == "tx":
        info["strMediaMid"] = extra.get("strMediaMid") or req.qq_media_mid or song_id
        info["songId"] = int(req.platform_id) if (
            req.platform == "tx" and req.platform_id.isdigit()) else 0
    elif platform == "kg":
        song_hash = (extra.get("hash") or song_id).upper()
        album_audio_id = extra.get("albumAudioId") or req.kugou_album_audio_id
        info["hash"] = song_hash
        info["songmid"] = album_audio_id or song_hash
        info["albumAudioId"] = album_audio_id or ""
    return info


def _carried_ids(req):
    """platform -> song ID the request already carries."""
    carried = {}
    if req.platform and req.platform_id:
        carried[req.platform] = req.platform_id
    if req.qq_mid:
        carried.setdefault("tx", req.qq_mid)
    if req.kugou_hash:
        carried.setdefault("kg", req.kugou_hash)
    return {p: i for p, i in carried.items() if i.strip()}


# --- candidate race ----------------------------------------------------------

class _Candidate:
    __slots__ = ("source", "platform", "token", "info", "delay", "started", "rank")

    def __init__(self, source, platform, token, info, rank=0):
        self.source = source
        self.platform = platform
        self.token = token
        self.info = info
        self.delay = 0.0
        self.started = False
        self.rank = rank

    def attempt(self, result, reason, duration_ms):
        return {
            "source_name": self.source["name"],
            "source_id": self.source["id"],
            "platform": self.platform,
            "quality": self.token,
            "result": result,
            "reason": reason,
            "duration_ms": duration_ms,
        }


def _cancel_background(tasks):
    """Cancel tasks without awaiting them: pool.call cancellation waits
    out a worker ping grace (~1.5s), which must not sit on the
    playback path once a winner is known."""
    tasks = [t for t in tasks if not t.done()]
    for task in tasks:
        task.cancel()
    if tasks:
        asyncio.ensure_future(
            asyncio.gather(*tasks, return_exceptions=True))


def _build_buckets(req, sources, capabilities, ids, extra_by_platform=None):
    """rank -> candidates (source x platform x quality), health-ordered."""
    buckets = {}
    for source in sources:
        caps = capabilities.get(source["id"]) or {}
        for platform, song_id in ids.items():
            declared = caps.get(platform)
            if not declared or "musicUrl" not in declared.get("actions", []):
                continue
            tokens = _tokens(req.quality, declared.get("qualitys", []))
            extra = (extra_by_platform or {}).get(platform)
            for token in tokens:
                rank = _rank(req.quality, token, tokens)
                buckets.setdefault(rank, []).append(_Candidate(
                    source, platform, token,
                    _music_info(req, platform, song_id, extra), rank))
    for rank, bucket in buckets.items():
        bucket.sort(key=lambda c: -(
            _health_score(c.source["id"])
            + (1000 if c.source["id"] == _last_winner else 0)))
        launch = TIER_LAUNCH_DELAYS[min(rank, len(TIER_LAUNCH_DELAYS) - 1)]
        for index, candidate in enumerate(bucket):
            first_wave = index < FIRST_WAVE or candidate.source["id"] == _last_winner
            candidate.delay = launch + (0.0 if first_wave else WAVE_DELAY)
    return buckets


async def _probe(url, duration_ms, timeout):
    """probe_media verdict, bounded; thread keeps running if abandoned."""
    loop = asyncio.get_running_loop()
    try:
        return await asyncio.wait_for(
            loop.run_in_executor(EXECUTOR, audio_sources.probe_media, url, duration_ms),
            timeout)
    except asyncio.TimeoutError:
        return {"ok": False, "kind": "timeout", "message": "后端无响应（超时）"}


async def _unwrap_endpoint(url, timeout):
    """Client resolveAudioUrl: an /api/ or type=url answer may be an
    endpoint whose redirect/JSON carries the real address. Anything
    unrecognised returns the original; probe_media still decides."""
    if "/api/" not in url and not ("?" in url and "type=url" in url):
        return url
    loop = asyncio.get_running_loop()

    def fetch():
        try:
            result = audio_sources.fetch_public(
                url, method="HEAD", headers={"User-Agent": "Mozilla/5.0"},
                max_bytes=65536)
            # fetch_public follows redirects; a landed audio URL is the answer.
            if result["url"] != url and 200 <= result["status"] <= 299:
                return result["url"]
        except Exception:
            pass
        try:
            result = audio_sources.fetch_public(
                url, headers={"User-Agent": "Mozilla/5.0", "Range": "bytes=0-65535"},
                max_bytes=65536)
        except Exception:
            return url
        if not 200 <= result["status"] <= 299:
            return url
        content_type = (result["headers"].get("content-type") or "").lower()
        if "audio/" in content_type or "application/octet-stream" in content_type:
            return result["url"]
        if "json" in content_type:
            try:
                data = json.loads(result["body"].decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                return url
            for value in (data.get("url") if isinstance(data, dict) else None,
                          (data.get("data") or {}).get("url")
                          if isinstance(data, dict) and isinstance(data.get("data"), dict)
                          else None,
                          data.get("audio_url") if isinstance(data, dict) else None,
                          data.get("link") if isinstance(data, dict) else None,
                          data.get("src") if isinstance(data, dict) else None):
                if isinstance(value, str) and value.startswith(("http://", "https://")):
                    return value
        return url

    try:
        return await asyncio.wait_for(loop.run_in_executor(EXECUTOR, fetch), timeout)
    except asyncio.TimeoutError:
        return url


async def _run_candidate(candidate, req, deadline_at):
    """(kind, url, reason, duration_ms); kind live|unreachable|dead."""
    started = time.monotonic()
    try:
        if candidate.delay:
            await asyncio.sleep(candidate.delay)
        candidate.started = True
        remaining = max(0.1, deadline_at - time.monotonic())
        reply = await pool.call(
            candidate.source, candidate.platform, "musicUrl",
            {"type": candidate.token, "musicInfo": candidate.info},
            timeout=min(CANDIDATE_TIMEOUT, remaining))
        url = reply.get("url") or ""
        remaining = max(0.1, deadline_at - time.monotonic())
        url = await _unwrap_endpoint(url, min(1.0, remaining))
        remaining = max(0.1, deadline_at - time.monotonic())
        verdict = await _probe(url, req.duration_ms, min(PROBE_TIMEOUT, remaining))
        ms = int((time.monotonic() - started) * 1000)
        if verdict.get("ok"):
            return ("live", url, "", ms)
        if verdict.get("kind") in ("timeout", "network"):
            # Server could not confirm; the phone still might play it.
            # Kept only as a last-resort fallback, like the client.
            return ("unreachable", url, _clean_reason(verdict.get("message")), ms)
        return ("dead", "", _clean_reason(verdict.get("message")), ms)
    except asyncio.CancelledError:
        raise
    except LXTimeout:
        return ("dead", "", "音源请求超时",
                int((time.monotonic() - started) * 1000))
    except LXError as exc:
        return ("dead", "", _clean_reason(exc),
                int((time.monotonic() - started) * 1000))
    except Exception:
        return ("dead", "", "音源没有返回有效地址",
                int((time.monotonic() - started) * 1000))


async def _race_buckets(buckets, req, budget_end, attempts, wait_cap=None):
    """Race every tier concurrently; first verified address wins.

    Tiers only stagger their launch (250ms apart) so a slow flac
    upstream cannot hold 320k/128k hostage, and a live hit waits at
    most HIGHER_TIER_GRACE for a higher tier already in flight before
    winning. Cancelling the race (the sibling phase won) cancels all
    candidates without recording health or timeout attempts."""
    fallback = None
    failed_sources = set()
    if wait_cap is not None:
        budget_end = min(budget_end, time.monotonic() + wait_cap)
    pending = {}          # task -> candidate
    live = []             # (rank, finished_at, outcome)
    grace_end = None
    fallback_at = None
    for rank in sorted(buckets):
        for candidate in buckets[rank]:
            task = asyncio.create_task(
                _run_candidate(candidate, req, budget_end))
            pending[task] = candidate

    def best_live():
        return min(live, key=lambda item: (item[0], item[1]))[2] if live else None

    try:
        while pending:
            now = time.monotonic()
            if live:
                best_rank = min(item[0] for item in live)
                if not any(c.rank < best_rank for c in pending.values()):
                    break
                if grace_end is None:
                    grace_end = now + HIGHER_TIER_GRACE
                wait_until = min(budget_end, grace_end)
            elif fallback is not None:
                # An unconfirmed (probe-timeout) address is probably
                # playable on the phone; do not wait out every slow
                # candidate hoping for a confirmed one.
                wait_until = min(budget_end, fallback_at + FALLBACK_GRACE)
            else:
                wait_until = budget_end
            remaining = wait_until - now
            if remaining <= 0:
                break
            done, _ = await asyncio.wait(
                set(pending), timeout=remaining,
                return_when=asyncio.FIRST_COMPLETED)
            if not done:
                break
            for task in done:
                candidate = pending.pop(task)
                if task.cancelled():
                    continue
                kind, url, reason, ms = task.result()
                if kind == "live":
                    live.append((candidate.rank, time.monotonic(),
                                 (candidate, url, True, ms)))
                elif kind == "unreachable":
                    if fallback is None:
                        fallback = (candidate, url, False, ms)
                        fallback_at = time.monotonic()
                else:
                    attempts.append(candidate.attempt("fail", reason, ms))
                    failed_sources.add(candidate.source["id"])
    except asyncio.CancelledError:
        _cancel_background(pending)
        raise
    outcome = best_live()
    won = outcome is not None
    for task, candidate in list(pending.items()):
        if candidate.started and not won:
            attempts.append(candidate.attempt(
                "fail", "超时未响应",
                int(max(0.0, budget_end - time.monotonic()) * 1000)))
            failed_sources.add(candidate.source["id"])
    _cancel_background(pending)
    if outcome is not None:
        _record_health(outcome[0].source["id"], True)
        failed_sources.discard(outcome[0].source["id"])
        for source_id in failed_sources:
            _record_health(source_id, False)
        return outcome
    if fallback is not None:
        failed_sources.add(fallback[0].source["id"])
    for source_id in failed_sources:
        _record_health(source_id, False)
    return fallback


# --- identity fallback -------------------------------------------------------

def _identity_keywords(req):
    core = _title_core_raw(req.title)
    artist = ""
    if req.artists:
        artist = req.artists[0].split(" / ")[0].strip()
    keywords = []
    if artist:
        keywords.append(f"{core} {artist}")
    keywords.append(core)
    if core != req.title:
        keywords.append(req.title)
    return list(dict.fromkeys(k for k in keywords if k))


def _hit_id(platform, hit):
    meta = hit.get("meta") if isinstance(hit.get("meta"), dict) else {}
    nested = meta.get(platform) if isinstance(meta.get(platform), dict) else {}
    for value in (nested.get("id"), meta.get(f"{platform}.id"),
                  hit.get("songmid"), hit.get("id")):
        if isinstance(value, (str, int)) and str(value).strip():
            return str(value)
    return ""


def _hit_duration_ms(hit):
    interval = str(hit.get("interval") or "")
    parts = interval.split(":")
    if len(parts) == 2 and all(p.isdigit() for p in parts):
        return (int(parts[0]) * 60 + int(parts[1])) * 1000
    return 0


async def _search_identity(req, sources, capabilities, platforms, timeout):
    """Concurrent search across sources declaring search on tx/kg/kw
    (+wy when the track carries no ID at all). Exact title core plus
    artist first, exact title core second; never a fuzzy pick."""
    cache_key = (f"{_normalized(req.title)}‖"
                 f"{_normalized(req.artists[0]) if req.artists else ''}"
                 f"|{','.join(platforms)}")
    cached = _identity_cache.get(cache_key)
    if cached and cached[0] > time.monotonic():
        return cached[1]
    searchers = []
    for source in sources:
        caps = capabilities.get(source["id"]) or {}
        for platform in platforms:
            actions = (caps.get(platform) or {}).get("actions", [])
            if "search" in actions or "musicSearch" in actions:
                searchers.append((source, platform,
                                  "search" if "search" in actions else "musicSearch"))
    if not searchers:
        return None
    searchers.sort(key=lambda item: -_health_score(item[0]["id"]))
    # Cap searchers per platform: flooding every worker with search
    # calls starves the carried race sharing the same upstreams.
    capped = []
    per_platform = {}
    for item in searchers:
        count = per_platform.get(item[1], 0)
        if count >= 2:
            continue
        per_platform[item[1]] = count + 1
        capped.append(item)
    searchers = capped
    semaphore = asyncio.Semaphore(12)
    deadline_at = time.monotonic() + timeout

    async def one(source, platform, action, keyword):
        async with semaphore:
            remaining = deadline_at - time.monotonic()
            if remaining <= 0:
                return []
            try:
                reply = await pool.call(
                    source, platform, action,
                    {"keyword": keyword, "page": 1, "limit": 20},
                    timeout=remaining)
            except LXError as exc:
                # Some scripts declare search but only answer musicSearch.
                if action == "search" and re.search(
                        r"不支持|not support|unsupported", str(exc), re.I):
                    try:
                        reply = await pool.call(
                            source, platform, "musicSearch",
                            {"keyword": keyword, "page": 1, "limit": 20},
                            timeout=max(0.1, deadline_at - time.monotonic()))
                    except LXError:
                        return []
                else:
                    return []
            except asyncio.CancelledError:
                raise
            except Exception:
                return []
            hits = []
            for hit in reply.get("results") or []:
                if not isinstance(hit, dict):
                    continue
                song_id = _hit_id(platform, hit)
                if not song_id:
                    continue
                hits.append({
                    "platform": platform,
                    "id": song_id,
                    "name": str(hit.get("name") or ""),
                    "singer": str(hit.get("singer") or ""),
                    "duration_ms": _hit_duration_ms(hit),
                    "extra": {
                        "hash": str(hit.get("hash") or ""),
                        "albumAudioId": str(hit.get("albumAudioId") or ""),
                        "strMediaMid": str(hit.get("strMediaMid") or ""),
                    },
                })
            return hits

    want_title = _normalized(_title_core_raw(req.title))
    platform_pref = {p: i for i, p in enumerate(["tx", "kg", "kw", "wy", "mg", "qs"])}

    def sort_key(hit):
        artist_ok = _artist_matches(req.artists, hit["singer"])
        duration_gap = (abs(hit["duration_ms"] - req.duration_ms)
                        if hit["duration_ms"] and req.duration_ms else 10 ** 9)
        return (0 if artist_ok else 1, platform_pref.get(hit["platform"], 9),
                duration_gap)

    def confident(hit):
        """Exact title + artist, duration not wildly off: safe to stop
        searching instead of waiting for the slowest searcher."""
        if not _artist_matches(req.artists, hit["singer"]):
            return False
        if hit["duration_ms"] and req.duration_ms:
            return abs(hit["duration_ms"] - req.duration_ms) <= 15000
        return True

    for keyword in _identity_keywords(req):
        if time.monotonic() >= deadline_at:
            break
        tasks = {asyncio.create_task(one(s_, p_, a_, keyword))
                 for s_, p_, a_ in searchers}
        hits = []
        exact = []
        grace_end = None
        try:
            while tasks:
                wait_until = deadline_at
                if grace_end is not None:
                    wait_until = min(wait_until, grace_end)
                remaining = wait_until - time.monotonic()
                if remaining <= 0:
                    break
                done, tasks = await asyncio.wait(
                    tasks, timeout=remaining,
                    return_when=asyncio.FIRST_COMPLETED)
                if not done:
                    break
                for task in done:
                    if task.cancelled() or task.exception() is not None:
                        continue
                    hits.extend(task.result())
                exact = [h for h in hits
                         if _normalized(_title_core_raw(h["name"])) == want_title]
                if any(confident(h) for h in exact):
                    break
                if exact and grace_end is None:
                    # Exact title but unconfirmed artist/duration: give
                    # stragglers a short grace, not the full timeout.
                    grace_end = time.monotonic() + HIGHER_TIER_GRACE
        finally:
            _cancel_background(tasks)
        if not exact:
            continue
        exact.sort(key=sort_key)
        pick = exact[0]
        if len(_identity_cache) >= CACHE_LIMIT:
            _identity_cache.pop(next(iter(_identity_cache)), None)
        _identity_cache[cache_key] = (time.monotonic() + 24 * 3600, pick)
        return pick
    return None


async def warm_sources():
    """Pre-spawn enabled source workers at startup (best effort)."""
    try:
        sources = await asyncio.get_running_loop().run_in_executor(
            EXECUTOR, _load_sources)
    except Exception:
        return
    async def warm(source):
        try:
            await pool.worker_for(source)
        except Exception:
            pass
    await asyncio.gather(*(warm(s) for s in sources), return_exceptions=True)


# --- endpoint ------------------------------------------------------------------

def _load_sources():
    with SessionLocal() as db:
        rows = db.scalars(select(AudioSource)
                          .where(AudioSource.enabled.is_(True))
                          .order_by(AudioSource.id)).all()
        return [{
            "id": row.id, "name": row.name, "version": row.version or "",
            "script": row.script,
            "capabilities": audio_sources.decode_capabilities(row.capabilities),
        } for row in rows]


def _record_logs(user_id, req, attempts, winner_attempt, resolve_ms):
    entries = []
    if winner_attempt is not None:
        entries.append(winner_attempt)
    entries.extend(attempts[:19 if winner_attempt else 20])
    if not entries:
        entries = [{
            "source_name": "全部音源", "source_id": None, "platform": "",
            "quality": "", "result": "fail", "reason": "无可用结果",
            "duration_ms": None,
        }]
    batch = playback_logs.PlaybackLogBatch(items=[{
        "title": req.title,
        "artist": "、".join(req.artists),
        "platform": entry["platform"],
        "source_name": entry["source_name"],
        "source_managed_id": entry["source_id"],
        "result": "success" if entry["result"] == "success" else "fail",
        "reason": _clean_reason(entry["reason"]) if entry["reason"] else "",
        "quality": entry["quality"],
        "duration_ms": entry["duration_ms"],
        "resolve_ms": resolve_ms,
    } for entry in entries])
    with SessionLocal() as db:
        playback_logs.record(db, user_id, batch)


@router.post("/v1/me/resolve")
async def resolve_track(req: ResolveRequest, user=Depends(current_user)):
    global _last_winner
    if not runtime.allowed(("resolve", user.id), 60):
        raise HTTPException(429, "操作频繁，请稍后再试")
    started = time.monotonic()
    budget_end = started + TOTAL_BUDGET
    attempts = []

    def elapsed_ms():
        return int((time.monotonic() - started) * 1000)

    async def finish(outcome, cached=False):
        candidate, url, confirmed, ms = outcome
        if not cached:
            # Whole-song file cache in the background (local disk,
            # then NAS sync); this play keeps the upstream address.
            song_cache.schedule_download(
                url, _song_digest(req), candidate.platform,
                str(candidate.info.get("songmid") or
                    candidate.info.get("id") or "song"),
                candidate.token, req.title, "、".join(req.artists),
                req.duration_ms, candidate.source["name"])
        if confirmed and candidate.source["id"] is not None:
            _last_winner = candidate.source["id"]
            key = _cache_key(req)
            if len(_resolved_cache) >= CACHE_LIMIT:
                _resolved_cache.pop(next(iter(_resolved_cache)), None)
            _resolved_cache[key] = {
                "url": url, "source": candidate.source,
                "platform": candidate.platform, "quality": candidate.token,
                "expires": time.monotonic() + CACHE_TTL,
            }
        winner_attempt = candidate.attempt(
            "success", "缓存命中" if cached else ("" if confirmed else "验活未确认"), ms)
        resolve_ms = elapsed_ms()
        try:
            await asyncio.get_running_loop().run_in_executor(
                EXECUTOR, _record_logs, user.id, req, attempts,
                winner_attempt, resolve_ms)
        except Exception:
            pass  # logging never fails playback
        return {
            "url": url,
            "source_name": candidate.source["name"],
            "source_id": candidate.source["id"],
            "platform": candidate.platform,
            "quality": candidate.token,
            "resolve_ms": resolve_ms,
            "attempts": attempts + [winner_attempt],
        }

    # File cache first: a heard song streams from local disk (or the
    # NAS archive, pulled back to local in the background) with no
    # source race at all.
    hit = song_cache.lookup(_song_digest(req), req.quality)
    if hit is not None:
        info, _where = hit
        candidate = _Candidate(
            {"id": None, "name": "缓存"}, info["platform"],
            info["quality"], {"songmid": info["song_id"]})
        return await finish(
            (candidate, song_cache.stream_url(info["filename"]),
             True, elapsed_ms()), cached=True)

    # 30-minute resolved cache, re-probed before reuse (client parity).
    cached = _resolved_cache.get(_cache_key(req))
    if cached and cached["expires"] > time.monotonic():
        verdict = await _probe(cached["url"], req.duration_ms, PROBE_TIMEOUT)
        if verdict.get("ok"):
            candidate = _Candidate(cached["source"], cached["platform"],
                                   cached["quality"], {})
            return await finish((candidate, cached["url"], True, elapsed_ms()),
                                cached=True)
        _resolved_cache.pop(_cache_key(req), None)

    loop = asyncio.get_running_loop()
    sources = await loop.run_in_executor(EXECUTOR, _load_sources)
    if not sources:
        resolve_ms = elapsed_ms()
        try:
            await loop.run_in_executor(
                EXECUTOR, _record_logs, user.id, req, attempts, None, resolve_ms)
        except Exception:
            pass
        return JSONResponse(
            {"detail": "没有可用的音源", "attempts": attempts,
             "resolve_ms": resolve_ms}, status_code=404)

    # Warm every worker in parallel; race with the subset ready inside
    # the load deadline, stragglers keep loading for the next resolve.
    async def warm(source):
        try:
            await pool.worker_for(source)
        except Exception:
            pass  # load failure surfaces as that source's attempt

    warm_tasks = [asyncio.create_task(warm(s)) for s in sources]
    # Only sources with no declared capabilities need a loaded worker
    # before buckets can be built; the rest load on first call while
    # ready sources already race, so waiting would just add latency.
    unknown = [t for t, s_ in zip(warm_tasks, sources)
               if not s_["capabilities"] and pool.peek(s_["id"]) is None]
    if unknown:
        await asyncio.wait(unknown, timeout=min(
            LOAD_DEADLINE, max(0.0, budget_end - time.monotonic())))
    capabilities = {}
    for source in sources:
        worker = pool.peek(source["id"])
        if worker is not None and worker.script_hash == hashlib.sha256(
                source["script"].encode("utf-8")).hexdigest():
            capabilities[source["id"]] = worker.capabilities
        elif source["capabilities"]:
            # Declared at import; the worker loads on first call.
            capabilities[source["id"]] = source["capabilities"]
        else:
            capabilities[source["id"]] = {}

    carried = _carried_ids(req)
    if carried:
        search_platforms = [p for p in ("tx", "kg", "kw") if p not in carried]
        identity_timeout = IDENTITY_FALLBACK_TIMEOUT
    else:
        search_platforms = ["wy", "tx", "kg", "kw"]
        identity_timeout = IDENTITY_TIMEOUT

    async def carried_phase():
        if not carried:
            return None
        buckets = _build_buckets(req, sources, capabilities, carried)
        return await _race_buckets(buckets, req, budget_end, attempts)

    async def identity_phase():
        pick = await _search_identity(
            req, sources, capabilities, search_platforms, identity_timeout)
        if pick is None or time.monotonic() >= budget_end:
            return None
        buckets = _build_buckets(
            req, sources, capabilities, {pick["platform"]: pick["id"]},
            extra_by_platform={pick["platform"]: pick["extra"]})
        return await _race_buckets(buckets, req, budget_end, attempts)

    # Both phases race concurrently from t=0: a qs track with no
    # qs-capable source no longer waits out a carried phase before the
    # identity search even starts, and a slow carried race cannot
    # block a fast alternate. First confirmed outcome cancels the
    # sibling phase.
    phase_tasks = {asyncio.create_task(carried_phase()): "carried",
                   asyncio.create_task(identity_phase()): "identity"}
    outcomes = {}
    pending = set(phase_tasks)
    while pending:
        remaining = budget_end - time.monotonic()
        if remaining <= 0:
            break
        done, pending = await asyncio.wait(
            pending, timeout=remaining,
            return_when=asyncio.FIRST_COMPLETED)
        if not done:
            break
        for task in done:
            if task.cancelled() or task.exception() is not None:
                outcomes[phase_tasks[task]] = None
            else:
                outcomes[phase_tasks[task]] = task.result()
        confirmed = [o for o in outcomes.values() if o is not None and o[2]]
        if confirmed:
            break
    _cancel_background(pending)
    outcome = None
    for name in ("carried", "identity"):
        candidate_outcome = outcomes.get(name)
        if candidate_outcome is not None and candidate_outcome[2]:
            outcome = candidate_outcome
            break
    if outcome is None:
        outcome = outcomes.get("carried") or outcomes.get("identity")
    if outcome is not None:
        return await finish(outcome)

    resolve_ms = elapsed_ms()
    try:
        await loop.run_in_executor(
            EXECUTOR, _record_logs, user.id, req, attempts, None, resolve_ms)
    except Exception:
        pass
    return JSONResponse(
        {"detail": "全部音源都没有返回可播地址", "attempts": attempts,
         "resolve_ms": resolve_ms}, status_code=404)


def _cache_key(req):
    carried = _carried_ids(req)
    identity = ",".join(f"{p}:{i}" for p, i in sorted(carried.items()))
    return (f"{_normalized(req.title)}‖"
            f"{_normalized(req.artists[0]) if req.artists else ''}"
            f"|{identity}|{req.quality}")


def _song_digest(req):
    """File-cache identity: same song regardless of requested tier."""
    carried = _carried_ids(req)
    identity = ",".join(f"{p}:{i}" for p, i in sorted(carried.items()))
    return song_cache.request_digest(
        f"{_normalized(req.title)}‖"
        f"{_normalized(req.artists[0]) if req.artists else ''}|{identity}")
