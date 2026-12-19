"""Song file cache: local disk first, NAS archive behind it.

A resolved song is downloaded whole in the background to the local
cache dir and then copied to the NAS dir (the NAS link is a slow
relay, so it never sits on the playback path). A later resolve of the
same song returns a signed stream URL served from local disk; a file
that only exists on the NAS is streamed from there while a copy is
pulled back to local disk. Local capacity is LRU-pruned; the NAS copy
is never pruned. Every failure here degrades to the plain resolve
race: caching must never break playback.
"""
import hashlib
import hmac
import json
import logging
import os
import re
import shutil
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse

from . import audio_sources
from .config import secret_value, settings

router = APIRouter()

QUALITY_RANK = {"flac": 0, "flac24bit": 1, "320k": 2, "128k": 3}
# Token rank (128k < 320k < flac < flac24bit): the explicit-tier
# ceiling. QUALITY_RANK is the AUTO preference (flac before
# flac24bit, smaller lossless first); using it for the explicit
# ceiling served a flac24bit file to an explicit flac request,
# while the race tokens and resolved-address cache both refuse
# above-tier -- three calibers for one rule.
TOKEN_RANK = {"128k": 0, "320k": 1, "flac": 2, "flac24bit": 3}
DOWNLOAD_DEADLINE_SECONDS = 300.0   # whole-song download cap: a
                              # drip-feeding CDN used to pin a
                              # download worker (read timeout only
                              # bounds silence between chunks)
DOWNLOAD_MIN_RATE_BYTES = 64 * 1024  # average floor after grace
DOWNLOAD_MIN_RATE_GRACE_SECONDS = 30.0
COPY_DEADLINE_SECONDS = 300.0  # NAS copy cap, checked per chunk:
                              # shutil.copyfile over a hung relay
                              # pinned a sync worker indefinitely
AUDIO_EXTS = {"flac", "mp3", "m4a", "aac", "wav", "ape", "wma"}
# Containers AVPlayer can actually play. An ape/wma winner used to
# land as a "flac"-tier file, win every auto pick over a playable
# 320k mp3, block the upgrade race (desired tier already on disk)
# and then fail on the phone -- a cache hit worse than a miss.
PLAYABLE_EXTS = {"flac", "mp3", "m4a", "aac", "wav"}
# LRU touch granularity, well under the 600s prune grace: at the
# old 3600s threshold a file 700s old started streaming untouched,
# so a prune triggered by downloads landing during playback could
# unlink the song being streamed (range requests reopen by path).
_LRU_TOUCH_SECONDS = 300
EXT_MEDIA = {
    "flac": "audio/flac", "mp3": "audio/mpeg", "m4a": "audio/mp4",
    "aac": "audio/aac", "wav": "audio/wav", "ape": "audio/ape",
    "wma": "audio/x-ms-wma",
}
CTYPE_EXT = {v: k for k, v in EXT_MEDIA.items()}
CTYPE_EXT.update({"audio/x-flac": "flac", "audio/mp4a-latm": "m4a",
                  "audio/x-m4a": "m4a", "audio/wave": "wav"})
MAX_SONG_BYTES = 256 * 1024 * 1024
# Signed stream URLs are bearer credentials (AVPlayer cannot
# send the auth header): 6 hours was far longer than a play
# session needs. An hour covers prefetch-to-play and a
# paused track; an expired URL re-resolves on the next tap.
SIGN_SECONDS = 60 * 60
_FILENAME = re.compile(
    r"^(wy|qs|tx|kg|kw|mg)_([A-Za-z0-9_-]{1,80})_"
    r"(flac24bit|flac|320k|128k)_([0-9a-f]{16})\.([a-z0-9]{2,5})$")

# Downloads and NAS sync get separate pools: a download used to
# hold one of only two workers through its whole NAS copy (a
# 51MB flac over the relay is seconds), so the third prefetched
# song's download queued behind syncs and landed up to a minute
# after its prefetch reported done (production 2026-12-19:
# ミスティノ done 12:05:03, file 12:06:03). Four download
# workers cover the next-three window plus the playing song;
# sync/pull-back/alias copies stay on their own two.
_download_executor = ThreadPoolExecutor(
    max_workers=4, thread_name_prefix="song-download")
_sync_executor = ThreadPoolExecutor(
    max_workers=2, thread_name_prefix="song-sync")
# Set by shutdown() from the lifespan handler. Pool threads are
# non-daemon and joined at interpreter exit: a NAS copy/download
# still running at SIGTERM used to hold the process until docker
# escalated to SIGKILL. Workers check this between chunks/files
# and queued work is cancelled outright.
_shutdown = threading.Event()


def shutdown():
    _shutdown.set()
    for executor in (_download_executor, _sync_executor):
        executor.shutdown(wait=False, cancel_futures=True)
_inflight = set()
_lock = threading.Lock()
# (digest, url) -> monotonic retry-after. A download that failed
# (CDN refuses the server, placeholder, bad magic) is not retried
# on every tap/prefetch re-ensure; a fresh race winning a
# different address retries at once.
_DOWNLOAD_BACKOFF_SECONDS = 600.0
_download_failed = {}
# (digest, url) -> (actual quality, retry-after monotonic). A
# claimed-flac address whose bytes land as 128k used to be
# re-downloaded whole on every play: finish() re-ensures the
# download at the claimed tier, the existing-file check wants
# claimed-or-better, the 128k file never satisfies it, so the
# same URL was fetched and re-landed forever. Remembering what
# the URL actually serves lets the re-ensure stop once a file
# at that actual tier is on disk (a different URL still tries).
_DOWNLOAD_ACTUAL_SECONDS = 6 * 3600.0
_download_actual = {}
# NAS sync / pull-back bookkeeping. A failed copy used to vanish
# into `except OSError: pass`: nothing logged it, nothing retried
# it, and the archive silently diverged from local disk until the
# next restart's sync_missing_to_nas (or forever, for a pull-back).
# Failures now back off per filename and are logged; a verified
# sync is remembered for a spell so lookup() can re-ensure sync on
# every local hit (healing a NAS that was down at download time)
# without a NAS stat per play. The executor queues are bounded
# too: ThreadPoolExecutor's queue is unbounded, so rapid skipping
# used to pile stale downloads/syncs up behind the workers with
# no drop and no trace.
_SYNC_BACKOFF_SECONDS = 300.0
_SYNC_OK_SECONDS = 3600.0
_sync_failed = {}            # (kind, filename) -> retry-after monotonic
_sync_ok = {}                # filename -> last verified-sync monotonic
_MAX_PENDING_DOWNLOADS = 12
_download_futures = {}       # schedule key -> Future (queued eviction)
_MAX_PENDING_SYNCS = 64
# Directory index: digest -> [info]. lookup() used to listdir both
# the local dir and the NAS relay mount on every resolve; with a
# growing archive that scan sits on the playback path. Production
# measurement (2026-12-19): listdir on the NAS CIFS relay mount
# takes ~2.0s for ~144 entries, every time. The old index rebuilt
# synchronously on TTL expiry with no single-flight, so the three
# sequential digest lookups of one resolve each started their own
# NAS listdir and each burned the full 0.8s lookup cap: a resolved-
# cache hit that should serve in ~1ms waited 2401ms behind file
# lookups (天地龙鳞), and every cold resolve paid up to 2.4s before
# the source race even started. Now an expired index is served
# stale while ONE background thread refreshes it, mutations add
# their file to the index incrementally instead of invalidating
# it, and the index is warmed at startup, so lookup never waits on
# a NAS listdir after boot. A listed file is still stat-verified
# before it is served, so a stale entry degrades to a miss, never
# to a wrong hit.
_INDEX_TTL = 30.0
_index = {}                  # dir str -> (expires_monotonic, {digest: [info]})
_index_locks = {}            # dir str -> threading.Lock (build single-flight)
_index_refreshing = set()    # dir strs with a refresh thread in flight
_index_pending = {}          # dir str -> {filename: (added_monotonic, info)}


def _local_dir():
    return Path(settings.song_cache_dir)


_nas_alias_checked = {}      # (local, nas) -> bool same directory
_nas_alias_warned = set()


def _nas_dir():
    """NAS archive dir, or None when unconfigured -- or when it
    IS the local dir. A config pointing both at one directory
    (or a symlink alias of it) made prune treat the local file
    as its own archive copy (_same_file_verified: same inode)
    and delete the only copy once over cap, while sync/pull-
    back copied files onto themselves. Checked here, on every
    path that asks (startup warm/sync included), so the
    misconfiguration degrades to local-only with one warning
    instead of data loss."""
    if not settings.song_cache_nas_dir:
        return None
    nas = Path(settings.song_cache_nas_dir)
    if _nas_is_local_alias():
        return None
    return nas


def _nas_is_local_alias():
    if not settings.song_cache_nas_dir:
        return False
    nas = Path(settings.song_cache_nas_dir)
    local = _local_dir()
    key = (str(local), str(nas))
    same = _nas_alias_checked.get(key)
    if same is None:
        try:
            same = os.path.realpath(local) == os.path.realpath(nas)
        except OSError:
            same = os.path.abspath(local) == os.path.abspath(nas)
        if len(_nas_alias_checked) >= 16:
            _nas_alias_checked.clear()
        _nas_alias_checked[key] = same
    if same and key not in _nas_alias_warned:
        _nas_alias_warned.add(key)
        log.warning("song cache NAS dir %s is the local dir; "
                    "treating NAS archive as unconfigured and "
                    "sparing prune until fixed", nas)
    return same


log = logging.getLogger("imun.song_cache")
_ready_warned = {}           # dir str -> last warning monotonic
_READY_WARN_SECONDS = 300.0
_ready_cache = {}            # dir str -> (expiry monotonic, usable)
_prune_last = 0.0


def _warn_not_ready(directory, label, why):
    # lookup() asks on every resolve; warn at most once per spell
    # per directory so a down NAS is visible in the logs without
    # flooding them.
    now = time.monotonic()
    key = str(directory)
    with _lock:
        if now - _ready_warned.get(key, 0.0) < _READY_WARN_SECONDS:
            return
        _ready_warned[key] = now
    log.warning("song cache %s dir %s not usable: %s", label, directory, why)


def _ready(directory, create=True, label="local"):
    """Usable cache dir? Only the local dir may be created: the NAS
    dir is a mount, and mkdir-ing it while the mount is down
    fabricates a look-alike directory on the server disk -- songs
    "synced" there vanish behind the real mount when it returns,
    splitting the archive. A missing/unwritable NAS dir is a
    logged degradation, never a silent fake."""
    # The NAS dir (create=False) is CIFS: is_dir+access on every
    # lookup -- up to three digests per resolve, hit or miss -- was
    # the same class of stall as the original listdir bug, just
    # smaller. Cache the verdict briefly; a mount dying inside the
    # positive window still degrades via stat-verified picks, and
    # recovery is noticed within the negative window. The local
    # dir stays uncached (mkdir must heal a deleted dir at once).
    cache_key = str(directory)
    if not create:
        with _lock:
            cached = _ready_cache.get(cache_key)
        if cached and cached[0] > time.monotonic():
            return cached[1]
    usable = _ready_uncached(directory, create, label)
    if not create:
        with _lock:
            _ready_cache[cache_key] = (
                time.monotonic() + (30.0 if usable else 5.0), usable)
    return usable


def _ready_uncached(directory, create, label):
    try:
        if create:
            directory.mkdir(parents=True, exist_ok=True)
        if not directory.is_dir():
            _warn_not_ready(directory, label, "missing (mount down?)"
                            if not create else "not a directory")
            return False
        if not os.access(directory, os.W_OK):
            _warn_not_ready(directory, label, "not writable")
            return False
        return True
    except OSError as exc:
        _warn_not_ready(directory, label, f"{type(exc).__name__}: {exc}")
        return False


def _nas_ready():
    nas = _nas_dir()
    return nas is not None and _ready(nas, create=False, label="NAS")


def request_digest(cache_key):
    """Stable per-song digest from resolve's request identity key
    (title/artist/carried IDs, quality stripped by the caller)."""
    return hashlib.sha256(cache_key.encode("utf-8")).hexdigest()[:16]


def _parse(filename):
    match = _FILENAME.match(filename)
    if not match or match.group(5) not in AUDIO_EXTS:
        return None
    return {"platform": match.group(1), "song_id": match.group(2),
            "quality": match.group(3), "digest": match.group(4),
            "ext": match.group(5), "filename": filename}


def _scan(directory, digest):
    found = []
    try:
        names = os.listdir(directory)
    except OSError:
        return found
    for name in names:
        info = _parse(name)
        if info and info["digest"] == digest:
            path = directory / name
            try:
                size = path.stat().st_size
                if size > 0:
                    found.append({**info, "path": path, "size": size})
            except OSError:
                continue
    return found


def _pick(candidates, quality, exact_or_better=False):
    """Best candidate for a request.

    Serving (default): auto takes the best tier on disk by auto
    preference (flac > flac24bit > 320k > 128k); an explicit
    tier takes its own tier or below, never above -- the same
    rule the resolved-address cache and the race tokens follow
    (an explicit flac request served a flac24bit file was the
    odd one out), closest to the requested tier first.
    exact_or_better is the download-existing check: a file at
    or above the tier about to be downloaded (token rank) makes
    the download redundant, a lower tier does not."""
    # Unplayable containers never serve and never satisfy the
    # download-existing check. Candidates without an ext (unit
    # fixtures) are treated as playable.
    candidates = [c for c in candidates
                  if c.get("ext", "mp3") in PLAYABLE_EXTS]
    if not candidates:
        return None
    if quality == "auto" and not exact_or_better:
        candidates.sort(key=lambda c: QUALITY_RANK.get(c["quality"], 9))
        return candidates[0]
    want = TOKEN_RANK.get(quality, 0)
    if exact_or_better:
        acceptable = [c for c in candidates
                      if TOKEN_RANK.get(c["quality"], -1) >= want]
        if not acceptable:
            return None
        acceptable.sort(key=lambda c: QUALITY_RANK.get(c["quality"], 9))
        return acceptable[0]
    acceptable = [c for c in candidates
                  if TOKEN_RANK.get(c["quality"], 9) <= want]
    if not acceptable:
        return None
    acceptable.sort(key=lambda c: -TOKEN_RANK.get(c["quality"], -1))
    return acceptable[0]


def _index_lock_for(key):
    with _lock:
        return _index_locks.setdefault(key, threading.Lock())


def _build_index(directory, key, started_at):
    """listdir one directory into a digest index. Files added
    incrementally while the (slow NAS) listdir was in flight are
    merged back in, so a refresh cannot drop a just-synced song
    whose name the snapshot happened to miss."""
    by_digest = {}
    try:
        names = os.listdir(directory)
    except OSError as exc:
        # A transient listdir failure (NAS relay hiccup) used to
        # replace the index with an EMPTY one for a full TTL: every
        # NAS hit missed for 30s and the pending adds were dropped,
        # with no log line. Keep serving the stale index (entries
        # are stat-verified before use) and retry soon; a cold
        # failure indexes empty only until the short retry.
        log.warning("song cache index listdir failed dir=%s: %s",
                    directory, exc)
        with _lock:
            cached = _index.get(key)
            kept = cached[1] if cached is not None else {}
            _index[key] = (time.monotonic() + 5.0, kept)
        return kept
    for name in names:
        info = _parse(name)
        if info:
            by_digest.setdefault(info["digest"], []).append(
                {**info, "path": directory / name})
    with _lock:
        pending = _index_pending.get(key) or {}
        for filename, (added_at, info) in list(pending.items()):
            if added_at < started_at:
                pending.pop(filename, None)  # snapshot is authoritative
            elif not any(entry["filename"] == filename
                         for entry in by_digest.get(info["digest"], [])):
                by_digest.setdefault(info["digest"], []).append(info)
        _index[key] = (time.monotonic() + _INDEX_TTL, by_digest)
    return by_digest


def _refresh_index(directory, key):
    """Background TTL refresh; the per-directory lock makes it
    single-flight and the double-check drops redundant refreshes."""
    try:
        with _index_lock_for(key):
            with _lock:
                cached = _index.get(key)
                if cached and cached[0] > time.monotonic():
                    return
            _build_index(directory, key, time.monotonic())
    finally:
        with _lock:
            _index_refreshing.discard(key)


def _index_for(directory):
    key = str(directory)
    with _lock:
        cached = _index.get(key)
    if cached is not None:
        if cached[0] <= time.monotonic():
            # Expired: serve stale, refresh off the playback path.
            # One refresh thread per directory per expiry spell;
            # lookup itself never listdirs.
            with _lock:
                spawn = key not in _index_refreshing
                if spawn:
                    _index_refreshing.add(key)
            if spawn:
                try:
                    threading.Thread(
                        target=_refresh_index, args=(directory, key),
                        name="song-cache-index", daemon=True).start()
                except RuntimeError:
                    # A failed spawn must not leave the directory
                    # marked refreshing forever (index never
                    # refreshes again, silently).
                    with _lock:
                        _index_refreshing.discard(key)
                    log.warning("song cache index refresh spawn "
                                "failed dir=%s", directory)
        return cached[1]
    # Cold (boot, before warm_index lands): build synchronously but
    # single-flight, so concurrent lookups share one listdir
    # instead of each starting their own.
    with _index_lock_for(key):
        with _lock:
            cached = _index.get(key)
        if cached is not None:
            return cached[1]
        return _build_index(directory, key, time.monotonic())


def _index_add(directory, filename):
    """Record one just-written file in the index (download, NAS
    sync, pull-back, alias) instead of invalidating the whole
    index and forcing the next resolve to re-listdir the NAS."""
    info = _parse(filename)
    if not info:
        return
    key = str(directory)
    entry = {**info, "path": directory / filename}
    with _lock:
        pending = _index_pending.setdefault(key, {})
        if len(pending) >= 512:
            pending.clear()  # refresh snapshots bound the growth
        pending[filename] = (time.monotonic(), entry)
        cached = _index.get(key)
        if cached is not None:
            entries = cached[1].setdefault(info["digest"], [])
            if not any(item["filename"] == filename for item in entries):
                entries.append(entry)


def _index_drop(directory, filename, digest):
    """Forget one stale entry (stat failed) without invalidating
    the whole index into a NAS re-listdir."""
    key = str(directory)
    with _lock:
        (_index_pending.get(key) or {}).pop(filename, None)
        cached = _index.get(key)
        if cached is not None:
            entries = cached[1].get(digest) or []
            entries[:] = [item for item in entries
                          if item["filename"] != filename]


def warm_index():
    """Build both directory indexes off the playback path at
    startup, so the first tap after a deploy does not pay the
    cold NAS listdir either."""
    def run():
        for directory in (_local_dir(), _nas_dir()):
            if directory is not None:
                try:
                    _index_for(directory)
                except Exception:
                    log.warning("song cache index warm failed dir=%s",
                                directory, exc_info=True)
    threading.Thread(target=run, name="song-cache-warm",
                     daemon=True).start()


def _invalidate_index(directory=None):
    # Full drop: restart/test semantics and local-dir mutations
    # whose rebuild is a ~2ms local listdir. NAS mutations use
    # _index_add instead; dropping the NAS index here would put a
    # ~2s listdir back on the next resolve.
    with _lock:
        if directory is None:
            _index.clear()
            _index_pending.clear()
        else:
            _index.pop(str(directory), None)
            _index_pending.pop(str(directory), None)


def _indexed_pick(directory, digest, quality, exact_or_better=False):
    candidates = []
    for info in list(_index_for(directory).get(digest, [])):
        try:
            stat = info["path"].stat()
        except OSError:
            _index_drop(directory, info["filename"], digest)
            continue
        if stat.st_size > 0:
            candidates.append({**info, "size": stat.st_size,
                               "mtime": stat.st_mtime})
    return _pick(candidates, quality, exact_or_better=exact_or_better)


def _nas_better_pick(digest, quality, local_hit):
    """NAS candidate strictly better than the local hit, or None.

    Local-first used to return a local 128k without ever asking
    the archive, so an auto request re-raced an upgrade (or
    streamed 128k) while a flac copy sat on the NAS. Only the
    already-built NAS index is consulted (a cold index build is
    a ~2s listdir and must not land on a local hit), and the
    candidate is stat-verified before it is served."""
    nas = _nas_dir()
    if nas is None or not _nas_ready():
        return None
    with _lock:
        cached = _index.get(str(nas))
    if cached is None:
        return None
    local_rank = QUALITY_RANK.get(local_hit["quality"], 9)
    better = [info for info in list(cached[1].get(digest, []))
              if QUALITY_RANK.get(info["quality"], 9) < local_rank]
    if not better:
        return None
    # _pick applies the explicit-tier ceiling; a better-than-
    # local tier that is above an explicit request is refused
    # there, but then a lower NAS tier might still beat local:
    # filter to acceptable tiers first.
    if quality != "auto":
        want = TOKEN_RANK.get(quality, 0)
        better = [info for info in better
                  if TOKEN_RANK.get(info["quality"], 9) <= want]
        if not better:
            return None
    candidates = []
    for info in better:
        try:
            stat = info["path"].stat()
        except OSError:
            _index_drop(nas, info["filename"], digest)
            continue
        if stat.st_size > 0:
            candidates.append({**info, "size": stat.st_size,
                               "mtime": stat.st_mtime})
    return _pick(candidates, quality)


def lookup(digest, quality):
    """(info, where) for a cached song, local before NAS, else None.

    A NAS-only hit schedules the pull-back to local disk; this play
    streams from the NAS path meanwhile."""
    local = _local_dir()
    if _ready(local):
        hit = _indexed_pick(local, digest, quality)
        if hit:
            nas_better = _nas_better_pick(digest, quality, hit)
            if nas_better is not None:
                schedule_pull_back(nas_better["filename"])
                return nas_better, "nas"
            # LRU touch, hour granularity: a metadata write on
            # every lookup bought nothing.
            if time.time() - hit.get("mtime", 0) > _LRU_TOUCH_SECONDS:
                try:
                    os.utime(hit["path"])
                except OSError:
                    pass
            # Heal a sync that failed/was skipped when the file
            # landed (NAS down then, up now): without this the
            # archive only caught up at the next restart. The
            # ok-throttle in schedule_sync keeps this off the NAS
            # on the common path.
            schedule_sync(hit["filename"])
            return hit, "local"
    nas = _nas_dir()
    if nas is not None and _nas_ready():
        hit = _indexed_pick(nas, digest, quality)
        if hit:
            schedule_pull_back(hit["filename"])
            return hit, "nas"
    return None


def _sign(filename, expires):
    secret = secret_value(settings.jwt_secret).encode()
    mac = hmac.new(secret, f"{filename}:{expires}".encode(),
                   hashlib.sha256).hexdigest()
    return mac


def stream_url(filename):
    expires = int(time.time()) + SIGN_SECONDS
    base = settings.public_base_url.rstrip("/")
    return (f"{base}/v1/me/cache/{filename}"
            f"?exp={expires}&sig={_sign(filename, expires)}")


@router.get("/v1/me/cache/{filename}")
@router.head("/v1/me/cache/{filename}")
def stream_cached(filename: str, exp: int = Query(0), sig: str = Query("")):
    # AVPlayer cannot send the bearer token, so the URL itself is
    # HMAC-signed and short-lived. Filename shape is strict: no
    # traversal, no arbitrary file read.
    # compare_digest on str raises TypeError for non-ASCII input:
    # an anonymous sig=éé used to 500 this endpoint instead of
    # 404ing like every other bad signature. Compare bytes.
    if (not _parse(filename) or exp < time.time()
            or not hmac.compare_digest(
                sig.encode('utf-8', 'surrogatepass'),
                _sign(filename, exp).encode())):
        raise HTTPException(404, "缓存不存在")
    for directory in (_local_dir(), _nas_dir()):
        if directory is None:
            continue
        path = directory / filename
        try:
            # One stat per directory per Range request (is_file +
            # stat + utime used to be three metadata ops, the utime
            # a write, on every chunk AVPlayer asked for).
            stat = path.stat()
            if stat.st_size > 0:
                if directory == _local_dir():
                    if time.time() - stat.st_mtime > _LRU_TOUCH_SECONDS:
                        try:
                            os.utime(path)
                        except OSError:
                            pass
                else:
                    # Range requests hit this per chunk: only
                    # schedule the pull-back while local really
                    # lacks the file, not on every chunk after it
                    # landed (sync-pool churn + NAS stats).
                    local_path = _local_dir() / filename
                    try:
                        have_local = local_path.stat().st_size > 0
                    except OSError:
                        have_local = False
                    if not have_local:
                        schedule_pull_back(filename)
                return FileResponse(
                    path, media_type=EXT_MEDIA.get(
                        _parse(filename)["ext"], "application/octet-stream"),
                    headers={"Accept-Ranges": "bytes"})
        except OSError:
            continue
    raise HTTPException(404, "缓存不存在")


# --- background download / sync ---------------------------------------------

def _schedule(fn, *args, executor=None, max_pending=None):
    if _shutdown.is_set():
        return False
    first = args[0] if args else ""
    if isinstance(first, dict):
        # Downloads dedupe per digest+quality: a 128k download
        # in flight used to swallow the flac upgrade download
        # for the same song (reported scheduled, never ran).
        first = first.get("digest", "")
        if fn.__name__ in ("_download", "_alias") \
                and args[0].get("quality"):
            # Alias dedupe per quality too: a queued 128k alias
            # used to swallow the flac alias for the same digest
            # (reported scheduled, never ran), shadowing the
            # high-tier fallback behind the low one.
            first = f"{first}|{args[0]['quality']}"
    key = (fn.__name__, str(first))
    with _lock:
        if key in _inflight:
            return False
        if fn.__name__ == "_download":
            # Lazily drop finished futures (a done-callback would
            # run in the cancelling thread and re-take _lock).
            for done_key in [k for k, f in _download_futures.items()
                             if f.done()]:
                _download_futures.pop(done_key, None)
        if max_pending is not None and sum(
                1 for name, _ in _inflight
                if name == fn.__name__) >= max_pending:
            # Checked under the lock: the callers' pre-checks
            # raced each other and the bound was advisory.
            # Downloads evict the OLDEST QUEUED entry instead of
            # dropping the newest: rapid skipping filled the
            # queue with stale songs and the actual next track
            # was the one dropped, while stale downloads landed
            # minutes later. Running downloads never cancel.
            evicted = False
            if fn.__name__ == "_download":
                for old_key, future in list(
                        _download_futures.items()):
                    if future.cancel():
                        _download_futures.pop(old_key, None)
                        _inflight.discard(old_key)
                        log.info("song download queue full, "
                                 "evicted stale queued key=%s",
                                 old_key[1])
                        evicted = True
                        break
            if not evicted:
                return False
        _inflight.add(key)

    def run():
        try:
            fn(*args)
        except Exception:
            # Cache work never surfaces to playback, but it is no
            # longer silent: a download that died here used to be
            # indistinguishable from one that landed.
            log.warning("song cache %s failed", fn.__name__,
                        exc_info=True)
        finally:
            with _lock:
                _inflight.discard(key)

    try:
        future = (executor or _sync_executor).submit(run)
        if fn.__name__ == "_download":
            with _lock:
                _download_futures[key] = future
    except RuntimeError:
        # Executor shut down (process exiting): the inflight key
        # must not stay claimed, or this digest/filename could
        # never be scheduled again in this process.
        with _lock:
            _inflight.discard(key)
        log.warning("song cache %s submit failed key=%s",
                    fn.__name__, key[1])
        return False
    return True


def _pending_count(fn_name):
    with _lock:
        return sum(1 for name, _ in _inflight if name == fn_name)


def _sync_backed_off(kind, filename):
    with _lock:
        return _sync_failed.get((kind, filename), 0.0) \
            > time.monotonic()


def _mark_sync_failed(kind, filename, reason):
    with _lock:
        if len(_sync_failed) >= 500:
            _sync_failed.pop(next(iter(_sync_failed)), None)
        _sync_failed[(kind, filename)] = (
            time.monotonic() + _SYNC_BACKOFF_SECONDS)
    log.warning("song cache %s failed file=%s reason=%s",
                kind, filename, reason)


def schedule_sync(filename):
    """Queue a NAS sync unless one is in flight, recently
    verified, recently failed, or the sync queue is full."""
    if _nas_dir() is None:
        return False
    with _lock:
        ok_at = _sync_ok.get(filename)
        if ok_at is not None \
                and time.monotonic() - ok_at < _SYNC_OK_SECONDS:
            return False
    if _sync_backed_off("sync", filename):
        return False
    if _pending_count("_sync_to_nas") >= _MAX_PENDING_SYNCS:
        log.info("song cache sync queue full, dropped file=%s",
                 filename)
        return False
    return _schedule(_sync_to_nas, filename,
                     executor=_sync_executor,
                     max_pending=_MAX_PENDING_SYNCS)


def schedule_pull_back(filename):
    if _nas_dir() is None:
        return False
    if _sync_backed_off("pull", filename):
        return False
    if _pending_count("_pull_back") >= _MAX_PENDING_SYNCS:
        log.info("song cache pull queue full, dropped file=%s",
                 filename)
        return False
    return _schedule(_pull_back, filename,
                     executor=_sync_executor,
                     max_pending=_MAX_PENDING_SYNCS)


def _download_actual_quality(digest, url):
    """Tier this URL was last measured serving, or None."""
    with _lock:
        record = _download_actual.get((digest, url))
        if record is None:
            return None
        quality, retry_after = record
        if retry_after <= time.monotonic():
            _download_actual.pop((digest, url), None)
            return None
        return quality


def _actual_already_on_disk(digest, url):
    """The URL's measured tier is already cached: re-downloading
    it can only land the same bytes again."""
    actual = _download_actual_quality(digest, url)
    if actual is None:
        return False
    local = _local_dir()
    if not _ready(local):
        return False
    try:
        return _indexed_pick(local, digest, actual,
                             exact_or_better=True) is not None
    except Exception:
        return False


def schedule_download(url, digest, platform, song_id, quality,
                      title, artist, duration_ms, source_name):
    """Queue a whole-song download into the local cache + NAS sync."""
    if not url or not url.startswith(("http://", "https://")):
        return False
    # Our own signed stream URL needs no re-download.
    if "/v1/me/cache/" in url:
        return False
    with _lock:
        retry_after = _download_failed.get((digest, url), 0.0)
        if retry_after > time.monotonic():
            return False
    if _actual_already_on_disk(digest, url):
        return False
    # No queue-full pre-check: _schedule evicts the oldest queued
    # download to admit this newer one, dropping only when every
    # pending download is already running.
    return _schedule(_download, {
        "url": url, "digest": digest, "platform": platform,
        "song_id": song_id, "quality": quality, "title": title,
        "artist": artist, "duration_ms": duration_ms,
        "source_name": source_name}, executor=_download_executor,
        max_pending=_MAX_PENDING_DOWNLOADS)


def _ext_for(url, content_type):
    suffix = urlsplit(url).path.rsplit(".", 1)[-1].lower() \
        if "." in urlsplit(url).path.rsplit("/", 1)[-1] else ""
    if suffix in AUDIO_EXTS:
        return suffix
    mime = (content_type or "").split(";")[0].strip().lower()
    return CTYPE_EXT.get(mime, "")


def _magic_ext(head):
    """Extension the file's own head bytes claim, or "". The URL
    suffix/content-type used to name the file unchecked: a .flac
    URL serving MP3 bytes landed as .flac and was then streamed
    as audio/flac, which the phone may refuse -- a cache hit
    worse than a miss. Content wins over the label."""
    head = bytes(head[:16])
    if head.startswith(b"fLaC"):
        return "flac"
    if head.startswith(b"ID3"):
        return "mp3"
    if len(head) >= 2 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0:
        # Frame sync: layer bits 00 is ADTS AAC, else MP3.
        return "aac" if (head[1] >> 1) & 0x03 == 0 else "mp3"
    if len(head) >= 8 and head[4:8] in (
            b"ftyp", b"free", b"skip", b"wide", b"mdat", b"moov"):
        return "m4a"
    if head[:4] in (b"RIFF", b"RF64", b"BW64") \
            and head[8:12] == b"WAVE":
        return "wav"
    if head.startswith((b"MAC ", b"APETAGEX")):
        return "ape"
    if head.startswith(b"ADIF"):
        return "aac"
    if head.startswith(bytes.fromhex(
            "3026b2758e66cf11a6d900aa0062ce6c")):
        return "wma"
    return ""


def _flac_bits_per_sample(head):
    """Bits per sample from a FLAC STREAMINFO block, or 0.
    Layout: fLaC + block header (4) + STREAMINFO: block sizes
    (4) + frame sizes (6), then 20 bits sample rate, 3 bits
    channels, 5 bits bps-1."""
    if len(head) < 20 or not head.startswith(b"fLaC"):
        return 0
    if head[4] & 0x7F != 0:  # first block is not STREAMINFO
        return 0
    return (((head[18] & 0x01) << 4) | (head[19] >> 4)) + 1


def _actual_quality(claimed, ext, head, total, duration_ms):
    """Tier the landed bytes actually are, not the tier the
    source claimed. A "flac" address serving 128k MP3 bytes
    used to land as a flac file: auto then served it as the
    best tier forever and no upgrade ever re-raced. Container
    decides lossless vs lossy; measured bitrate (size/duration)
    decides the lossy tier; FLAC STREAMINFO decides 24-bit.
    Unknown duration keeps the claimed lossy tier but still
    caps a lossy container below lossless."""
    if ext in ("flac", "wav", "ape"):
        if ext == "flac" and _flac_bits_per_sample(head) > 16:
            return "flac24bit"
        return "flac"
    # Lossy container (mp3/aac/m4a/wma).
    if duration_ms:
        bitrate = total * 8 / (duration_ms / 1000)
        # Thresholds sit between tiers with room for VBR and
        # duration-metadata jitter: a true 320k file measures
        # ~310-330k, a 192k file must not pass as 320k.
        return "320k" if bitrate >= 240_000 else "128k"
    if claimed in ("flac", "flac24bit"):
        return "320k"
    return claimed if claimed in TOKEN_RANK else "128k"


def _download(meta):
    """Download one song into the local cache. Every exit is
    logged: landed (title/bytes/ms) or failed (title/reason), so
    prefetch-done -> file-landed is traceable in production logs.
    Failures back off per (digest, url) in schedule_download."""
    started = time.monotonic()
    title = str(meta.get("title") or "")[:64]

    def fail(reason):
        with _lock:
            if len(_download_failed) >= 500:
                _download_failed.pop(next(iter(_download_failed)), None)
            _download_failed[(meta["digest"], meta["url"])] = (
                time.monotonic() + _DOWNLOAD_BACKOFF_SECONDS)
        log.warning("song download failed title=%s reason=%s ms=%d",
                    title, reason,
                    int((time.monotonic() - started) * 1000))
        return False

    local = _local_dir()
    if not _ready(local):
        return fail("local-dir-not-ready")
    # Index pick, not a listdir scan per download.
    existing = _indexed_pick(local, meta["digest"], meta["quality"],
                             exact_or_better=True)
    if existing:
        # Already cached at this quality or better. Still ensure
        # the NAS copy: the sync that should have followed the
        # original download may have failed silently, and this
        # re-ensure was the one path that could heal it.
        schedule_sync(existing["filename"])
        return True
    actual = _download_actual_quality(meta["digest"], meta["url"])
    if actual is not None:
        landed = _indexed_pick(local, meta["digest"], actual,
                               exact_or_better=True)
        if landed:
            # This URL already landed at its measured tier;
            # fetching it again lands the same bytes.
            schedule_sync(landed["filename"])
            return True
    safe_id = re.sub(r"[^A-Za-z0-9_-]", "_", str(meta["song_id"] or "song"))[:80]
    stem = f"{meta['platform']}_{safe_id}_{meta['quality']}_{meta['digest']}"
    # Unique part name: a fixed one let a concurrent copy of the
    # same filename (alias vs pull-back, startup sync vs scheduled
    # sync) write into the same part file and replace a torn mix.
    part = local / f"{stem}.{uuid.uuid4().hex[:8]}.part"
    digest = hashlib.sha256()
    total = 0
    ext = ""
    declared = ""
    content_encoding = ""
    try:
        current = audio_sources.validate_public_url(meta["url"])
        for _ in range(4):
            if time.monotonic() - started \
                    > DOWNLOAD_DEADLINE_SECONDS:
                # Deadline was checked only per body chunk: a
                # redirect chain could pin a worker well past it
                # before any body arrived.
                return fail("download-deadline")
            client = audio_sources._probe_http_client()
            with client.stream(
                    "GET", current,
                    headers=audio_sources._probe_headers(
                        {"User-Agent": "Mozilla/5.0"}),
                    timeout=audio_sources.httpx.Timeout(
                        120.0, connect=5.0, read=30.0)) as response:
                if 300 <= response.status_code < 400:
                    location = response.headers.get("location")
                    if not location:
                        return fail("redirect-without-location")
                    current = audio_sources.validate_public_url(
                        urljoin(current, location))
                    continue
                if response.status_code != 200:
                    return fail(f"http-{response.status_code}")
                ext = _ext_for(current, response.headers.get("content-type"))
                # No ext yet is not fatal: the head bytes decide
                # below (_magic_ext). Failing here discarded
                # playable addresses whose URL/mime named no type.
                declared = response.headers.get("content-length") or ""
                content_encoding = (
                    response.headers.get("content-encoding") or ""
                ).strip().lower()
                if declared.isdigit() and int(declared) > MAX_SONG_BYTES:
                    return fail("too-large")
                head = bytearray()
                with open(part, "wb") as sink:
                    for chunk in response.iter_bytes(256 * 1024):
                        if _shutdown.is_set():
                            return fail("shutdown")
                        if len(head) < 64:
                            head.extend(chunk[:64 - len(head)])
                            if len(head) >= 16 and not \
                                    audio_sources._audio_magic(
                                        bytes(head[:16])):
                                # A .flac URL serving an HTML/JSON
                                # error page must not enter the
                                # archive as a song.
                                return fail("not-audio-magic")
                        total += len(chunk)
                        if total > MAX_SONG_BYTES:
                            return fail("too-large")
                        elapsed = time.monotonic() - started
                        if elapsed > DOWNLOAD_DEADLINE_SECONDS:
                            return fail("download-deadline")
                        if elapsed > DOWNLOAD_MIN_RATE_GRACE_SECONDS \
                                and total / elapsed \
                                < DOWNLOAD_MIN_RATE_BYTES:
                            # Drip-feed: at this rate the song
                            # lands long after anyone wants it,
                            # pinning a download worker meanwhile.
                            return fail("download-too-slow")
                        digest.update(chunk)
                        sink.write(chunk)
                break
        else:
            return fail("too-many-redirects")
        # Integrity: whole file, not a placeholder/试听 clip (same
        # floors as probe_media), size matches Content-Length when
        # the upstream declared one (iter_bytes raises on truncation
        # for length-framed bodies; this is the belt to that brace).
        # A content-encoded body (gzip/br) declares the COMPRESSED
        # length while iter_bytes yields decompressed bytes, so
        # the comparison could never match and every such
        # download failed size-mismatch deterministically; the
        # decoder's own truncation error plus the floors below
        # are the integrity check there.
        if content_encoding in ("", "identity") \
                and declared.isdigit() and total != int(declared):
            return fail("size-mismatch")
        magic_ext = _magic_ext(head)
        if magic_ext and magic_ext != ext:
            log.info("song download ext corrected title=%s "
                     "labelled=%s actual=%s", title, ext or "-",
                     magic_ext)
            ext = magic_ext
        if not ext:
            return fail("unknown-audio-type")
        if ext not in PLAYABLE_EXTS:
            # ape/wma bytes poison the tier (see PLAYABLE_EXTS);
            # fail with backoff so a later race can win a
            # playable address instead.
            return fail("unplayable-container")
        if total < audio_sources.PROBE_PLACEHOLDER_FLOOR:
            return fail("placeholder-floor")
        if meta["duration_ms"] and total * 8 / (meta["duration_ms"] / 1000) \
                < audio_sources.PROBE_MIN_BITRATE:
            return fail("bitrate-floor")
        # Land under the tier the bytes actually are (see
        # _actual_quality): filename, sidecar and log all carry
        # the corrected tier, so auto/upgrade logic sees truth.
        quality = _actual_quality(meta["quality"], ext, bytes(head),
                                  total, meta["duration_ms"])
        if quality != meta["quality"]:
            log.info("song download quality corrected title=%s "
                     "claimed=%s actual=%s ext=%s bytes=%d",
                     title, meta["quality"], quality, ext, total)
            stem = (f"{meta['platform']}_{safe_id}_{quality}_"
                    f"{meta['digest']}")
        with _lock:
            if TOKEN_RANK.get(quality, 0) \
                    < TOKEN_RANK.get(meta["quality"], 0):
                if len(_download_actual) >= 500:
                    _download_actual.pop(
                        next(iter(_download_actual)), None)
                _download_actual[(meta["digest"], meta["url"])] = (
                    quality,
                    time.monotonic() + _DOWNLOAD_ACTUAL_SECONDS)
            else:
                _download_actual.pop(
                    (meta["digest"], meta["url"]), None)
        filename = f"{stem}.{ext}"
        os.replace(part, local / filename)
        sidecar = {**{k: meta[k] for k in
                      ("title", "artist", "platform", "song_id",
                       "duration_ms", "source_name")},
                   "quality": quality,
                   "filename": filename, "size": total,
                   "sha256": digest.hexdigest(),
                   "cached_at": int(time.time())}
        try:
            (local / f"{stem}.json").write_text(
                json.dumps(sidecar, ensure_ascii=False), encoding="utf-8")
        except OSError as exc:
            # No sidecar: fallback-digest duration checks degrade
            # to "unknown, accept". Visible, not silent.
            log.warning("song download sidecar failed title=%s: %s",
                        title, exc)
        _index_add(local, filename)
        _prune_local(keep=filename, force=False)
        log.info("song download landed title=%s quality=%s bytes=%d ms=%d",
                 title, quality, total,
                 int((time.monotonic() - started) * 1000))
        # NAS sync on its own pool: the download worker is free
        # for the next prefetched song as soon as the file lands.
        schedule_sync(filename)
        return True
    except Exception as exc:
        # Name alone ("ScriptError") hid why every download of a
        # dead-host address failed instantly (2026-12-19).
        return fail(f"{type(exc).__name__}:{exc}"[:96])
    finally:
        try:
            part.unlink(missing_ok=True)
        except OSError:
            pass


def _copy_verified(source, target, deadline_seconds=None):
    """Copy via a unique part file, in chunks with a total
    deadline; replace only a size-exact copy. Raises OSError
    on any failure (callers log + back off); the part file
    never survives a failure. Chunked because shutil.copyfile
    over a hung NAS relay pinned a sync worker with no way to
    give up."""
    size = source.stat().st_size
    part = target.parent / f"{target.name}.{uuid.uuid4().hex[:8]}.part"
    deadline = time.monotonic() + (
        COPY_DEADLINE_SECONDS if deadline_seconds is None
        else deadline_seconds)
    try:
        copied = 0
        with open(source, "rb") as reader, open(part, "wb") as writer:
            while True:
                chunk = reader.read(1024 * 1024)
                if not chunk:
                    break
                writer.write(chunk)
                copied += len(chunk)
                if _shutdown.is_set():
                    raise OSError("copy aborted at shutdown")
                if time.monotonic() > deadline:
                    raise OSError(
                        f"copy deadline exceeded {copied}/{size} bytes")
        if copied != size or part.stat().st_size != size:
            raise OSError(
                f"copy size mismatch {part.stat().st_size} != {size}")
        os.replace(part, target)
    finally:
        try:
            part.unlink(missing_ok=True)
        except OSError:
            pass
    return size


def _sidecar_sha(path):
    """sha256 recorded in the file's .json sidecar, or ""."""
    try:
        data = json.loads(path.with_suffix(".json").read_text(
            encoding="utf-8"))
        return str(data.get("sha256") or "")
    except Exception:
        return ""


def _same_file_verified(source, target):
    """Target already holds source's bytes? Same size alone is
    not proof: a torn/replaced same-size file (different take
    landed under the same name) used to be treated as synced
    forever. When both sidecars carry a sha256 they must
    agree; a one-sided sidecar recopies (see below); only when
    neither side has a sidecar does size alone decide (legacy
    files with nothing to check against)."""
    try:
        source_stat = source.stat()
        target_stat = target.stat()
        if not target.is_file() \
                or target_stat.st_size != source_stat.st_size:
            return False
    except OSError:
        return False
    if (source_stat.st_dev, source_stat.st_ino) \
            == (target_stat.st_dev, target_stat.st_ino):
        return True  # hardlink alias: same inode, same bytes
    source_sha = _sidecar_sha(source)
    target_sha = _sidecar_sha(target)
    if source_sha and target_sha:
        if source_sha != target_sha:
            log.warning("song cache same-size sha mismatch file=%s "
                        "recopying", target.name)
            return False
        return True
    if source_sha or target_sha:
        # One-sided sha proves nothing about the other file, and
        # the caller then copies the sidecar over -- stamping
        # the source sha onto different same-size bytes, after
        # which both sidecars agree and the wrong copy verifies
        # forever. Recopy instead.
        log.warning("song cache one-sided sha file=%s recopying",
                    target.name)
        return False
    return True  # neither sidecar: legacy size-only fallback


def _ensure_sidecar(source, target, force=False):
    """Copy the .json sidecar next to a synced/pulled/aliased
    audio file when the target lacks one (or force, after a
    sha-mismatch recopy replaced the audio). Pull-back never
    copied it at all, and the same-size sync shortcut skipped
    it, so fallback-digest duration checks degraded to
    "unknown, accept" for exactly the files that came back
    from the archive. Best effort: audio is the archive."""
    try:
        sidecar = source.with_suffix(".json")
        target_sidecar = target.with_suffix(".json")
        if sidecar.is_file() and (force
                                  or not target_sidecar.is_file()):
            shutil.copyfile(sidecar, target_sidecar)
    except OSError as exc:
        log.warning("song cache sidecar copy failed file=%s: %s",
                    target.name, exc)


def _sync_to_nas(filename):
    nas = _nas_dir()
    if nas is None:
        return
    if not _nas_ready():
        _mark_sync_failed("sync", filename, "nas-not-ready")
        return
    source = _local_dir() / filename
    target = nas / filename
    try:
        if _same_file_verified(source, target):
            _index_add(nas, filename)
            _ensure_sidecar(source, target)
        else:
            _copy_verified(source, target)
            _index_add(nas, filename)
            _ensure_sidecar(source, target, force=True)
    except OSError as exc:
        _mark_sync_failed("sync", filename,
                          f"{type(exc).__name__}: {exc}")
        return
    with _lock:
        if len(_sync_ok) >= 1000:
            _sync_ok.pop(next(iter(_sync_ok)), None)
        _sync_ok[filename] = time.monotonic()
        _sync_failed.pop(("sync", filename), None)


def _pull_back(filename):
    local, nas = _local_dir(), _nas_dir()
    if nas is None:
        return
    if not _ready(local) or not _nas_ready():
        _mark_sync_failed("pull", filename, "dir-not-ready")
        return
    source, target = nas / filename, local / filename
    try:
        if _same_file_verified(source, target):
            _index_add(local, filename)
            _ensure_sidecar(source, target)
            with _lock:
                _sync_failed.pop(("pull", filename), None)
            return
        _copy_verified(source, target)
        _index_add(local, filename)
        _ensure_sidecar(source, target, force=True)
        _prune_local(keep=filename, force=False)
    except OSError as exc:
        _mark_sync_failed("pull", filename,
                          f"{type(exc).__name__}: {exc}")
        return
    with _lock:
        _sync_failed.pop(("pull", filename), None)


def _prune_local(keep="", force=True):
    """LRU: oldest-touched first until under the local cap. NAS copy
    is the archive and is never pruned here. Files touched in the
    last spell are spared: a just-landed download whose NAS sync
    has not run yet must not be pruned into oblivion (local was
    its only copy), and a file being streamed was just touched.
    Stale .part files from a crashed process are swept: they were
    invisible to the cap accounting and leaked forever."""
    # Internal callers (every download/pull-back landing) throttle:
    # the scan stats every local song, and landing three prefetched
    # songs paid it three times to learn the same total. Direct
    # calls (tests, maintenance) force.
    global _prune_last
    if not force:
        with _lock:
            if time.monotonic() - _prune_last < 30:
                return
            _prune_last = time.monotonic()
    if _nas_is_local_alias():
        # Every local file is its own "archive copy" under this
        # misconfiguration; pruning to cap would delete the
        # only copy of songs the operator believes archived.
        # Spare everything until the dirs are separated.
        return
    local = _local_dir()
    cap = settings.song_cache_max_bytes
    now = time.time()
    if cap <= 0:
        # 0 means "no local cap" (admin card shows no percentage
        # for it), not "prune everything": as a cap it deleted
        # every synced local file on the next download landing.
        # The stale-.part sweep in the scan still runs.
        cap = float("inf")
    try:
        entries = []
        total = 0
        for name in os.listdir(local):
            path = local / name
            if name.endswith(".part"):
                try:
                    if now - path.stat().st_mtime > 3600:
                        path.unlink()
                        log.info("song cache swept stale part "
                                 "file=%s", name)
                except OSError:
                    pass
                continue
            info = _parse(name)
            if not info:
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            entries.append((stat.st_mtime, stat.st_size, name,
                            info["digest"], stat.st_dev, stat.st_ino))
        # Alias hardlinks share one inode: production counted
        # 41 names / 1346MB for 27 inodes / 820MB of real disk,
        # so the cap pruned songs long before the disk was
        # actually at the cap. Count each inode once, and only
        # credit freed bytes when its last local name goes.
        links = {}
        for _mtime, size, _name, _digest, dev, ino in entries:
            links.setdefault((dev, ino), [0, size])
            links[(dev, ino)][0] += 1
        total = sum(size for _count, size in links.values())
        entries.sort()
        pruned = set()
        nas = _nas_dir()
        for mtime, size, name, digest, dev, ino in entries:
            if total <= cap:
                break
            if name == keep or now - mtime < 600:
                continue
            if links[(dev, ino)][0] == 1 and nas is not None:
                # Last local copy: never prune a song the NAS
                # archive does not verifiably hold. The 600s
                # grace only covered a sync that had not run
                # yet; a sync failing for longer (NAS down,
                # backoff) left local as the only copy and
                # prune deleted it anyway. Re-ensure the sync
                # and spare the file this round.
                with _lock:
                    ok_at = _sync_ok.get(name)
                    # Freshness matters: ok stamps never expire,
                    # so a days-old stamp let prune delete the
                    # last local copy on the strength of a NAS
                    # file since removed from the archive.
                    synced = ok_at is not None and \
                        time.monotonic() - ok_at \
                        < _SYNC_OK_SECONDS
                if not synced:
                    # Same size is not proof the archive holds
                    # these bytes (sidecar sha must agree too),
                    # or prune could delete the only good copy.
                    synced = _same_file_verified(local / name,
                                                 nas / name)
                if not synced:
                    schedule_sync(name)
                    log.info("song cache prune spared unsynced "
                             "file=%s", name)
                    continue
            try:
                (local / name).unlink()
                # Same-stem files in another container share one
                # sidecar name; only drop it with the last stem.
                stem = name.rsplit(".", 1)[0]
                if not any(other != name and other not in pruned
                           and other.rsplit(".", 1)[0] == stem
                           for _m, _s, other, _d, _v, _i in entries):
                    (local / f"{stem}.json").unlink(missing_ok=True)
                pruned.add(name)
                links[(dev, ino)][0] -= 1
                if links[(dev, ino)][0] == 0:
                    total -= size
                # Drop just this entry: invalidating the whole
                # local index after every download forced a
                # re-listdir on the next lookup for nothing.
                _index_drop(local, name, digest)
                with _lock:
                    _sync_ok.pop(name, None)
            except OSError as exc:
                log.warning("song cache prune failed file=%s: %s",
                            name, exc)
                continue
    except OSError as exc:
        log.warning("song cache prune scan failed: %s", exc)


def schedule_alias(info, new_digest):
    """Migrate a cached file to a new identity digest (hardlink
    where possible, copy otherwise) in both local and NAS dirs, so
    identity-key changes do not orphan the archive."""
    if not info or info.get("digest") == new_digest:
        return False
    if _pending_count("_alias") >= _MAX_PENDING_SYNCS:
        log.info("song cache alias queue full, dropped digest=%s",
                 new_digest)
        return False
    return _schedule(_alias, {**info, "digest": new_digest,
                              "from_digest": info["digest"]},
                     max_pending=_MAX_PENDING_SYNCS)


def _alias(meta):
    filename = (f"{meta['platform']}_{meta['song_id']}_{meta['quality']}_"
                f"{meta['digest']}.{meta['ext']}")
    for directory, create in ((_local_dir(), True), (_nas_dir(), False)):
        if directory is None or not _ready(
                directory, create=create,
                label="local" if create else "NAS"):
            continue
        source, target = directory / meta["filename"], directory / filename
        try:
            if not source.is_file() or source.stat().st_size == 0:
                continue
            if _same_file_verified(source, target):
                _index_add(directory, filename)
                _ensure_sidecar(source, target)
                continue
            # Target missing, wrong size, or same size with a
            # different sidecar sha: replace it. A stale alias
            # file used to shadow the real one forever.
            try:
                os.link(source, target)
            except OSError:
                _copy_verified(source, target)
            _ensure_sidecar(source, target, force=True)
            _index_add(directory, filename)
        except OSError as exc:
            log.warning("song cache alias failed file=%s dir=%s: %s",
                        filename, directory, exc)
            continue
    # Through the deduped scheduler, not a direct call: a direct
    # sync here could copy the same filename concurrently with a
    # scheduled sync on the other sync worker. A NAS-only alias
    # (source file only in the archive) needs the opposite
    # direction: syncing it tried to stat a local file that
    # does not exist, marked the sync failed, and the alias
    # never landed locally.
    local_file = _local_dir() / filename
    nas = _nas_dir()
    if nas is not None and not local_file.is_file() \
            and (nas / filename).is_file():
        schedule_pull_back(filename)
    else:
        schedule_sync(filename)


_startup_sync_running = False
_STARTUP_SYNC_POLL_SECONDS = 2.0


def _sync_missing_worker(names):
    """Feed startup syncs in batches under the pending cap.

    schedule_sync drops past _MAX_PENDING_SYNCS, so a backlog
    over 64 files used to lose the tail at startup with no
    retry until the next restart (or a lucky lookup). This
    worker holds the tail and queues the next batch as slots
    free; a name schedule_sync refuses for a real reason
    (already verified, backed off, in flight) is done, not
    retried."""
    global _startup_sync_running
    remaining = list(names)
    queued = 0
    try:
        while remaining and not _shutdown.is_set():
            if _nas_dir() is None or not _nas_ready():
                log.warning("song cache startup sync stopped: NAS "
                            "not ready, %d files left "
                            "(lookup-triggered sync will heal)",
                            len(remaining))
                break
            if _pending_count("_sync_to_nas") >= _MAX_PENDING_SYNCS:
                time.sleep(_STARTUP_SYNC_POLL_SECONDS)
                continue
            name = remaining[0]
            if schedule_sync(name):
                queued += 1
                remaining.pop(0)
            elif _pending_count("_sync_to_nas") \
                    >= _MAX_PENDING_SYNCS - 8:
                # Possibly lost the race for the last slot
                # (queue drained a little since the refusal);
                # keep the name and wait for the next batch.
                # A refusal for a real reason pops once the
                # queue is comfortably below the cap.
                time.sleep(_STARTUP_SYNC_POLL_SECONDS)
            else:
                remaining.pop(0)
    finally:
        with _lock:
            _startup_sync_running = False
        log.info("song cache startup sync queued=%d of %d local "
                 "files, %d left", queued, len(names),
                 len(remaining))


def sync_missing_to_nas():
    """Startup catch-up: push local files the NAS does not have yet
    (e.g. downloaded while the NAS mount was down). Scheduled on
    the sync pool (deduped, bounded, logged) instead of copying
    serially on the caller's thread, where a big backlog blocked
    a default-executor thread for the whole relay copy and raced
    scheduled syncs into the same part files."""
    global _startup_sync_running
    if _shutdown.is_set():
        return
    local, nas = _local_dir(), _nas_dir()
    if nas is None or not _ready(local):
        return
    if not _nas_ready():
        log.warning("song cache startup sync skipped: NAS not "
                    "ready (lookup-triggered sync will heal)")
        return
    try:
        names = [name for name in os.listdir(local) if _parse(name)]
    except OSError as exc:
        log.warning("song cache startup sync scan failed: %s", exc)
        return
    with _lock:
        if _startup_sync_running:
            log.info("song cache startup sync already running, "
                     "skipping %d files", len(names))
            return
        _startup_sync_running = True
    try:
        threading.Thread(
            target=_sync_missing_worker, args=(names,),
            name="song-cache-startup-sync", daemon=True).start()
    except RuntimeError:
        with _lock:
            _startup_sync_running = False
        log.warning("song cache startup sync spawn failed")
