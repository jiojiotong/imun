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
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse

from . import audio_sources
from .config import secret_value, settings

router = APIRouter()

QUALITY_RANK = {"flac": 0, "flac24bit": 1, "320k": 2, "128k": 3}
AUDIO_EXTS = {"flac", "mp3", "m4a", "aac", "wav", "ape", "wma"}
EXT_MEDIA = {
    "flac": "audio/flac", "mp3": "audio/mpeg", "m4a": "audio/mp4",
    "aac": "audio/aac", "wav": "audio/wav", "ape": "audio/ape",
    "wma": "audio/x-ms-wma",
}
CTYPE_EXT = {v: k for k, v in EXT_MEDIA.items()}
CTYPE_EXT.update({"audio/x-flac": "flac", "audio/mp4a-latm": "m4a",
                  "audio/x-m4a": "m4a", "audio/wave": "wav"})
MAX_SONG_BYTES = 256 * 1024 * 1024
SIGN_SECONDS = 6 * 3600
_FILENAME = re.compile(
    r"^(wy|qs|tx|kg|kw|mg)_([A-Za-z0-9_-]{1,80})_"
    r"(flac24bit|flac|320k|128k)_([0-9a-f]{16})\.([a-z0-9]{2,5})$")

_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="song-cache")
_inflight = set()
_lock = threading.Lock()
# Directory index: digest -> [info]. lookup() used to listdir both
# the local dir and the NAS relay mount on every resolve; with a
# growing archive that scan sits on the playback path. The index is
# rebuilt at most every _INDEX_TTL seconds and invalidated by every
# local mutation (download/prune/pull-back/alias); a listed file is
# still stat-verified before it is served, so a stale entry degrades
# to a miss, never to a wrong hit.
_INDEX_TTL = 30.0
_index = {}                  # dir str -> (expires_monotonic, {digest: [info]})


def _local_dir():
    return Path(settings.song_cache_dir)


def _nas_dir():
    return Path(settings.song_cache_nas_dir) if settings.song_cache_nas_dir else None


log = logging.getLogger("imun.song_cache")
_ready_warned = {}           # dir str -> last warning monotonic
_READY_WARN_SECONDS = 300.0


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
                if path.is_file() and path.stat().st_size > 0:
                    found.append({**info, "path": path,
                                  "size": path.stat().st_size})
            except OSError:
                continue
    return found


def _pick(candidates, quality):
    if not candidates:
        return None
    candidates.sort(key=lambda c: QUALITY_RANK.get(c["quality"], 9))
    if quality == "auto":
        return candidates[0]
    want = QUALITY_RANK.get(quality, 0)
    for candidate in candidates:  # exact or better only
        if QUALITY_RANK.get(candidate["quality"], 9) <= want:
            return candidate
    return None


def _index_for(directory):
    key = str(directory)
    now = time.monotonic()
    with _lock:
        cached = _index.get(key)
        if cached and cached[0] > now:
            return cached[1]
    by_digest = {}
    try:
        names = os.listdir(directory)
    except OSError:
        names = []
    for name in names:
        info = _parse(name)
        if info:
            by_digest.setdefault(info["digest"], []).append(
                {**info, "path": directory / name})
    with _lock:
        _index[key] = (now + _INDEX_TTL, by_digest)
    return by_digest


def _invalidate_index(directory=None):
    with _lock:
        if directory is None:
            _index.clear()
        else:
            _index.pop(str(directory), None)


def _indexed_pick(directory, digest, quality):
    candidates = []
    for info in _index_for(directory).get(digest, []):
        try:
            size = info["path"].stat().st_size
        except OSError:
            _invalidate_index(directory)  # stale entry; rescan next time
            continue
        if size > 0:
            candidates.append({**info, "size": size})
    return _pick(candidates, quality)


def lookup(digest, quality):
    """(info, where) for a cached song, local before NAS, else None.

    A NAS-only hit schedules the pull-back to local disk; this play
    streams from the NAS path meanwhile."""
    local = _local_dir()
    if _ready(local):
        hit = _indexed_pick(local, digest, quality)
        if hit:
            try:
                os.utime(hit["path"])  # LRU touch
            except OSError:
                pass
            return hit, "local"
    nas = _nas_dir()
    if nas is not None and _nas_ready():
        hit = _indexed_pick(nas, digest, quality)
        if hit:
            _schedule(_pull_back, hit["filename"])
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
    if not _parse(filename) or exp < time.time() or not hmac.compare_digest(
            sig, _sign(filename, exp)):
        raise HTTPException(404, "缓存不存在")
    for directory in (_local_dir(), _nas_dir()):
        if directory is None:
            continue
        path = directory / filename
        try:
            if path.is_file() and path.stat().st_size > 0:
                if directory == _local_dir():
                    try:
                        os.utime(path)
                    except OSError:
                        pass
                else:
                    _schedule(_pull_back, filename)
                return FileResponse(
                    path, media_type=EXT_MEDIA.get(
                        _parse(filename)["ext"], "application/octet-stream"),
                    headers={"Accept-Ranges": "bytes"})
        except OSError:
            continue
    raise HTTPException(404, "缓存不存在")


# --- background download / sync ---------------------------------------------

def _schedule(fn, *args):
    first = args[0] if args else ""
    if isinstance(first, dict):
        first = first.get("digest", "")
    key = (fn.__name__, str(first))
    with _lock:
        if key in _inflight:
            return False
        _inflight.add(key)

    def run():
        try:
            fn(*args)
        except Exception:
            pass  # cache work never surfaces to playback
        finally:
            with _lock:
                _inflight.discard(key)

    _executor.submit(run)
    return True


def schedule_download(url, digest, platform, song_id, quality,
                      title, artist, duration_ms, source_name):
    """Queue a whole-song download into the local cache + NAS sync."""
    if not url or not url.startswith(("http://", "https://")):
        return False
    # Our own signed stream URL needs no re-download.
    if "/v1/me/cache/" in url:
        return False
    return _schedule(_download, {
        "url": url, "digest": digest, "platform": platform,
        "song_id": song_id, "quality": quality, "title": title,
        "artist": artist, "duration_ms": duration_ms,
        "source_name": source_name})


def _ext_for(url, content_type):
    suffix = urlsplit(url).path.rsplit(".", 1)[-1].lower() \
        if "." in urlsplit(url).path.rsplit("/", 1)[-1] else ""
    if suffix in AUDIO_EXTS:
        return suffix
    mime = (content_type or "").split(";")[0].strip().lower()
    return CTYPE_EXT.get(mime, "")


def _download(meta):
    local = _local_dir()
    if not _ready(local):
        return
    if _pick(_scan(local, meta["digest"]), meta["quality"]):
        return  # already cached at this quality or better
    safe_id = re.sub(r"[^A-Za-z0-9_-]", "_", str(meta["song_id"] or "song"))[:80]
    stem = f"{meta['platform']}_{safe_id}_{meta['quality']}_{meta['digest']}"
    part = local / f"{stem}.part"
    current = audio_sources.validate_public_url(meta["url"])
    digest = hashlib.sha256()
    total = 0
    ext = ""
    try:
        for _ in range(4):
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
                        return
                    current = audio_sources.validate_public_url(
                        urljoin(current, location))
                    continue
                if response.status_code != 200:
                    return
                ext = _ext_for(current, response.headers.get("content-type"))
                if not ext:
                    return  # not recognisable audio; do not cache
                declared = response.headers.get("content-length") or ""
                if declared.isdigit() and int(declared) > MAX_SONG_BYTES:
                    return
                head = bytearray()
                with open(part, "wb") as sink:
                    for chunk in response.iter_bytes(256 * 1024):
                        if len(head) < 16:
                            head.extend(chunk[:16 - len(head)])
                            if len(head) >= 16 and not \
                                    audio_sources._audio_magic(bytes(head)):
                                # A .flac URL serving an HTML/JSON
                                # error page must not enter the
                                # archive as a song.
                                return
                        total += len(chunk)
                        if total > MAX_SONG_BYTES:
                            return
                        digest.update(chunk)
                        sink.write(chunk)
                break
        else:
            return
        # Integrity: whole file, not a placeholder/试听 clip (same
        # floors as probe_media), size matches Content-Length when
        # the upstream declared one (iter_bytes raises on truncation
        # for length-framed bodies; this is the belt to that brace).
        if total < audio_sources.PROBE_PLACEHOLDER_FLOOR:
            return
        if meta["duration_ms"] and total * 8 / (meta["duration_ms"] / 1000) \
                < audio_sources.PROBE_MIN_BITRATE:
            return
        filename = f"{stem}.{ext}"
        os.replace(part, local / filename)
        sidecar = {**{k: meta[k] for k in
                      ("title", "artist", "platform", "song_id", "quality",
                       "duration_ms", "source_name")},
                   "filename": filename, "size": total,
                   "sha256": digest.hexdigest(),
                   "cached_at": int(time.time())}
        try:
            (local / f"{stem}.json").write_text(
                json.dumps(sidecar, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass
        _invalidate_index(local)
        _prune_local(keep=filename)
        _sync_to_nas(filename)
    finally:
        try:
            part.unlink(missing_ok=True)
        except OSError:
            pass


def _sync_to_nas(filename):
    nas = _nas_dir()
    if nas is None or not _nas_ready():
        return
    source = _local_dir() / filename
    target = nas / filename
    try:
        if target.is_file() and target.stat().st_size == source.stat().st_size:
            return
        part = nas / f"{filename}.part"
        shutil.copyfile(source, part)
        os.replace(part, target)
        _invalidate_index(nas)
        sidecar = source.with_suffix(".json")
        if sidecar.is_file():
            shutil.copyfile(sidecar, nas / sidecar.name)
    except OSError:
        pass


def _pull_back(filename):
    local, nas = _local_dir(), _nas_dir()
    if nas is None or not _ready(local) or not _nas_ready():
        return
    source, target = nas / filename, local / filename
    try:
        if target.is_file() and target.stat().st_size == source.stat().st_size:
            return
        part = local / f"{filename}.part"
        shutil.copyfile(source, part)
        if part.stat().st_size != source.stat().st_size:
            part.unlink(missing_ok=True)
            return
        os.replace(part, target)
        _invalidate_index(local)
        _prune_local(keep=filename)
    except OSError:
        pass


def _prune_local(keep=""):
    """LRU: oldest-touched first until under the local cap. NAS copy
    is the archive and is never pruned here."""
    local = _local_dir()
    cap = settings.song_cache_max_bytes
    try:
        entries = []
        total = 0
        for name in os.listdir(local):
            if not _parse(name):
                continue
            path = local / name
            try:
                stat = path.stat()
            except OSError:
                continue
            entries.append((stat.st_mtime, stat.st_size, name))
            total += stat.st_size
        entries.sort()
        for _, size, name in entries:
            if total <= cap:
                break
            if name == keep:
                continue
            try:
                (local / name).unlink()
                (local / f"{name.rsplit('.', 1)[0]}.json").unlink(
                    missing_ok=True)
                total -= size
            except OSError:
                continue
    except OSError:
        pass
    _invalidate_index(local)


def schedule_alias(info, new_digest):
    """Migrate a cached file to a new identity digest (hardlink
    where possible, copy otherwise) in both local and NAS dirs, so
    identity-key changes do not orphan the archive."""
    if not info or info.get("digest") == new_digest:
        return False
    return _schedule(_alias, {**info, "digest": new_digest,
                              "from_digest": info["digest"]})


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
            if target.is_file() and target.stat().st_size > 0:
                continue
            if not source.is_file() or source.stat().st_size == 0:
                continue
            try:
                os.link(source, target)
            except OSError:
                part = directory / f"{filename}.part"
                shutil.copyfile(source, part)
                os.replace(part, target)
            sidecar = source.with_suffix(".json")
            if sidecar.is_file():
                shutil.copyfile(
                    sidecar, target.with_suffix(".json"))
            _invalidate_index(directory)
        except OSError:
            continue
    _sync_to_nas(filename)


def sync_missing_to_nas():
    """Startup catch-up: push local files the NAS does not have yet
    (e.g. downloaded while the NAS mount was down)."""
    local, nas = _local_dir(), _nas_dir()
    if nas is None or not _ready(local) or not _nas_ready():
        return
    try:
        for name in os.listdir(local):
            if _parse(name):
                _sync_to_nas(name)
    except OSError:
        pass
