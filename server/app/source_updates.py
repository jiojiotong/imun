"""Automatic audio-source update checks.

Every enabled source that carries a stored source_url is re-fetched
on a timer (and on demand from the admin console). A changed script
is only stored after it passes the same gates as a fresh import:
static validation plus a server-side LX liveness probe (init
declaration + preset tracks + Range verification of a real playback
address, the unified probe standard). Any failure -- fetch,
validation, probe -- keeps the stored script untouched: a working
source is never auto-updated into a broken one.
"""
import asyncio
import logging
import re
import threading
import time
from datetime import datetime

from sqlalchemy import select

from . import audio_sources
from .db import AudioSource, SessionLocal
from .ops import event

log = logging.getLogger("imun.source_updates")

CHECK_INTERVAL_SECONDS = 6 * 3600
# First round waits out the startup warm-up (source workers,
# qishui account restore) instead of competing with it.
FIRST_CHECK_DELAY_SECONDS = 300
PROBE_BUDGET_SECONDS = 60
PROBE_MAX_ATTEMPTS = 8
PROBE_CALL_TIMEOUT = 15

# Same preset tracks as the browser probe (web/probe.js): known
# ids per platform so a source without search can still be proven.
_PRESET_TRACKS = {
    "wy": [{"id": "186016", "name": "晴天", "singer": "周杰伦",
            "interval": "04:29"}],
    "tx": [{"id": "0039MnYb0qxYhV", "name": "晴天", "singer": "周杰伦",
            "interval": "04:29"},
           {"id": "004Z8Ihr0JIu5s", "name": "七里香", "singer": "周杰伦",
            "interval": "04:57"}],
    "kw": [{"id": "228908", "name": "晴天", "singer": "周杰伦",
            "interval": "04:29"},
           {"id": "69978943", "name": "在你的身边", "singer": "盛哲",
            "interval": ""}],
    "kg": [{"id": "6D6BC2D6AE2B21943F810A2CD23E2260", "name": "晴天",
            "singer": "周杰伦", "interval": "04:29"},
           {"id": "D89EFC4F198C5E5BAC6ED455EE4ABD0C", "name": "青花瓷",
            "singer": "周杰伦", "interval": ""}],
    "mg": [{"id": "60054701934", "name": "七里香", "singer": "周杰伦",
            "interval": "04:57"},
           {"id": "60054704382", "name": "东风破", "singer": "周杰伦",
            "interval": ""}],
}
# kg first: the Hei panel source proved itself there, and kg ids
# are hashes that need no search. Order only affects which
# platform proves the script first; any one ok wins.
_PLATFORM_ORDER = ("kg", "wy", "tx", "kw", "mg")
_TOKEN_ORDER = ("128k", "320k", "flac", "flac24bit")

# One check round at a time, process-wide: the timer and the admin
# button must not fetch/probe the same sources concurrently.
_check_lock = threading.Lock()


def _music_info(platform, hit):
    info = {
        "name": hit["name"], "singer": hit["singer"], "albumName": "",
        "interval": hit["interval"], "source": platform, "img": "",
        "albumId": "", "types": [], "_types": {}, "typeUrl": {},
        "songmid": hit["id"], "id": hit["id"],
    }
    if platform == "tx":
        info["strMediaMid"] = hit["id"]
        info["songId"] = hit["id"]
    if platform == "kg":
        info["hash"] = hit["id"].upper()
        info["songmid"] = hit["id"].upper()
        info["albumAudioId"] = ""
    return info


def _duration_ms(hit):
    parts = hit["interval"].split(":")
    try:
        numbers = [int(p) for p in parts]
    except ValueError:
        return 0
    if len(numbers) == 2:
        return (numbers[0] * 60 + numbers[1]) * 1000
    return 0


def _standard_token(declared):
    known = [t for t in _TOKEN_ORDER if t in (declared or [])]
    return known[0] if known else "128k"


async def probe_script(script, name, version, source_id):
    """Server-side liveness probe; (ok, capabilities_json, message).

    Runs the candidate script in a throwaway LX pool (negative id,
    so the live worker for this source is never disturbed), reads
    the inited capabilities, then proves one real playback address
    with probe_media (Range head, 6s, non-audio/placeholder dead).
    """
    from . import lx_runtime

    pool = lx_runtime.LXPool()
    deadline = time.monotonic() + PROBE_BUDGET_SECONDS
    try:
        source = {"id": -abs(source_id), "name": name,
                  "version": version or "", "script": script}
        try:
            worker = await asyncio.wait_for(
                pool.worker_for(source), PROBE_CALL_TIMEOUT + 12)
        except Exception as exc:
            return False, None, f"脚本初始化失败：{exc}"
        capabilities = audio_sources.sanitize_capabilities(
            worker.capabilities)
        if not capabilities:
            return False, None, "脚本未声明任何平台"
        encoded = audio_sources.encode_capabilities(capabilities)
        attempts = 0
        last = "探活没找到可测的歌"
        for platform in _PLATFORM_ORDER:
            entry = capabilities.get(platform)
            if not entry or "musicUrl" not in entry["actions"]:
                continue
            for hit in _PRESET_TRACKS.get(platform, []):
                if attempts >= PROBE_MAX_ATTEMPTS \
                        or time.monotonic() >= deadline:
                    return False, encoded, last
                attempts += 1
                remaining = deadline - time.monotonic()
                try:
                    reply = await pool.call(
                        source, platform, "musicUrl",
                        {"type": _standard_token(entry["qualitys"]),
                         "musicInfo": _music_info(platform, hit)},
                        timeout=min(PROBE_CALL_TIMEOUT, remaining),
                        background=True)
                except Exception as exc:
                    last = f"用《{hit['name']}》测：拿不到播放地址：{exc}"
                    continue
                url = reply.get("url") if isinstance(reply, dict) else ""
                if not url or not str(url).strip():
                    last = f"用《{hit['name']}》测：音源没有返回有效地址"
                    continue
                verdict = await asyncio.to_thread(
                    audio_sources.probe_media, str(url).strip(),
                    _duration_ms(hit))
                if verdict.get("ok"):
                    return True, encoded, (
                        f"{platform}《{hit['name']}》地址验活通过")
                last = (f"用《{hit['name']}》测："
                        f"{verdict.get('message') or '播放地址已失效'}")
        return False, encoded, last
    finally:
        await pool.shutdown()


def _parse_version(version):
    """(2, 4, 0) for 'v2.4.0'/'2.4'/'5'; None when not numeric.

    Sources version themselves freely ('春·清明', dates, words);
    an unparseable version must never block an update, so callers
    only act when BOTH sides parse. A '-beta'/'+build' suffix is
    ignored for ordering: 2.4.0-beta counts as 2.4.0, never older
    than a stored 2.3.x and never a downgrade of stored 2.4.0.
    """
    text = str(version or "").strip()
    match = re.fullmatch(r"[vV]?(\d+(?:\.\d+)*)(?:[-+].*)?", text)
    if not match:
        return None
    return tuple(int(part) for part in match.group(1).split("."))


def _is_downgrade(old_version, new_version):
    """True only when both parse and remote is strictly older.

    Equal versions with different bytes still update (same-version
    hotfix); unparseable on either side falls through to the
    sha/probe logic instead of guessing.
    """
    old = _parse_version(old_version)
    new = _parse_version(new_version)
    if old is None or new is None:
        return False
    width = max(len(old), len(new))
    old += (0,) * (width - len(old))
    new += (0,) * (width - len(new))
    return new < old


def _result(row, status, message, version=None):
    return {"id": row.id, "name": row.name, "status": status,
            "version": version if version is not None
            else (row.version or ""),
            "message": message}


async def check_one(row_id, fetch=None, probe=None):
    """Check one source by id; returns a result dict.

    fetch(url) -> (canonical, script) and probe(script, name,
    version, id) -> (ok, capabilities_json, message) are injectable
    for tests; production uses the SSRF-guarded fetch and the LX
    probe above. The row is re-read under the write path only when
    a verified update is stored, so a concurrent admin edit wins.
    """
    fetch = fetch or audio_sources.fetch_update_script
    probe = probe or probe_script
    with SessionLocal() as db:
        row = db.get(AudioSource, row_id)
        if row is None or not row.enabled or not (row.source_url or ""):
            return None
        snapshot = (row.name, row.version or "", row.script,
                    row.source_url)
    name, old_version, old_script, source_url = snapshot
    try:
        _canonical, script = await asyncio.to_thread(fetch, source_url)
    except Exception as exc:
        log.warning("source update fetch failed id=%s name=%s: %s",
                    row_id, name, exc)
        with SessionLocal() as db:
            row = db.get(AudioSource, row_id)
            return _result(row, "failed", f"拉取更新失败：{exc}") \
                if row else None
    if audio_sources.script_sha256(script) == \
            audio_sources.script_sha256(old_script):
        with SessionLocal() as db:
            row = db.get(AudioSource, row_id)
            return _result(row, "unchanged", "无更新") if row else None
    try:
        checked = audio_sources.validate_script(script)
    except audio_sources.ScriptError as exc:
        log.warning("source update invalid id=%s name=%s: %s",
                    row_id, name, exc)
        with SessionLocal() as db:
            row = db.get(AudioSource, row_id)
            return _result(row, "failed",
                           f"新脚本校验未通过，保留旧版：{exc}") \
                if row else None
    if checked["name"].casefold() != name.casefold():
        # The URL now serves a different source: never silently
        # rename/replace the row the admin configured.
        with SessionLocal() as db:
            row = db.get(AudioSource, row_id)
            return _result(row, "failed",
                           "新脚本名称与已导入音源不一致，保留旧版") \
                if row else None
    if _is_downgrade(old_version, checked["version"]):
        # The stored URL can lag the imported script (author repo
        # file older than a newer build imported from elsewhere):
        # never auto-downgrade a working newer source.
        log.info("source update downgrade skipped id=%s name=%s "
                 "stored=%s remote=%s",
                 row_id, name, old_version, checked["version"])
        with SessionLocal() as db:
            row = db.get(AudioSource, row_id)
            return _result(
                row, "unchanged",
                f"远端版本 {checked['version']} 比库中 "
                f"{old_version} 更旧，跳过") if row else None
    ok, capabilities, message = await probe(
        script, checked["name"], checked["version"], row_id)
    if not ok:
        log.warning("source update probe failed id=%s name=%s: %s",
                    row_id, name, message)
        with SessionLocal() as db:
            row = db.get(AudioSource, row_id)
            return _result(row, "failed",
                           f"新脚本探活未通过，保留旧版：{message}") \
                if row else None
    with SessionLocal() as db:
        row = db.get(AudioSource, row_id)
        if row is None:
            return None
        if row.script != old_script:
            # Admin edited/imported while we probed; their write
            # is newer than this check's snapshot.
            return _result(row, "unchanged", "音源已被修改，跳过本次更新")
        row.script = script
        row.version = checked["version"]
        row.capabilities = capabilities
        # source_url and enabled are the admin's standing config:
        # an update never moves or toggles them.
        row.updated_at = datetime.utcnow()
        event(db, "自动更新音源",
              f"音源 #{row.id} {row.name} "
              f"{old_version or '?'} -> {checked['version'] or '?'}")
        db.commit()
        result = _result(row, "updated",
                         f"已更新 {old_version or '?'} -> "
                         f"{checked['version'] or '?'}（{message}）",
                         version=checked["version"])
    # Retire resolved addresses minted by the old script.
    try:
        from . import resolve
        resolve.evict_resolved_for_source(
            row_id, audio_sources.script_sha256(old_script))
    except Exception:
        log.warning("source update evict failed id=%s", row_id,
                    exc_info=True)
    log.info("source auto-updated id=%s name=%s version %s -> %s",
             row_id, name, old_version, checked["version"])
    return result


async def check_all(fetch=None, probe=None):
    """One serial round over enabled sources with a source_url."""
    if not _check_lock.acquire(blocking=False):
        return {"running": True, "results": []}
    try:
        with SessionLocal() as db:
            ids = [row.id for row in db.scalars(
                select(AudioSource).order_by(AudioSource.id))
                if row.enabled and (row.source_url or "").strip()]
        results = []
        for row_id in ids:
            try:
                result = await check_one(row_id, fetch=fetch,
                                         probe=probe)
            except Exception as exc:  # one source never blocks others
                log.warning("source update check crashed id=%s",
                            row_id, exc_info=True)
                result = {"id": row_id, "name": "", "status": "failed",
                          "version": "", "message": f"检查失败：{exc}"}
            if result:
                results.append(result)
        return {"running": False, "results": results}
    finally:
        _check_lock.release()


async def update_loop():
    """Lifespan background task: first round after warm-up, then 6h."""
    await asyncio.sleep(FIRST_CHECK_DELAY_SECONDS)
    while True:
        try:
            outcome = await check_all()
            log.info("source update round done: %s",
                     [(r["name"], r["status"])
                      for r in outcome["results"]])
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning("source update round failed", exc_info=True)
        await asyncio.sleep(CHECK_INTERVAL_SECONDS)
