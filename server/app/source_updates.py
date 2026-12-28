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
import hashlib
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timezone

from sqlalchemy import select

from . import audio_sources
from .db import AudioSource, SessionLocal
from .ops import event

log = logging.getLogger("imun.source_updates")

CHECK_INTERVAL_SECONDS = 6 * 3600
# First round waits out the startup warm-up (source workers,
# qishui account restore) instead of competing with it. It also
# respects the persisted per-source due time, so a restart 300s
# after a check (or during a failure backoff) does not re-hammer
# a panel that just answered 503.
FIRST_CHECK_DELAY_SECONDS = 300
# Failure backoff per source: 1h, doubling per consecutive
# failure, capped at 24h. A manual admin check ignores the
# backoff (the admin may have just fixed the panel) but keeps a
# 60s cooldown so button-mashing cannot连打 the upstream.
BACKOFF_BASE_SECONDS = 3600
BACKOFF_MAX_SECONDS = 24 * 3600
MANUAL_COOLDOWN_SECONDS = 60
# Accepted-script sha history kept per source for flip-flop
# hysteresis (remote alternating between two same-version
# builds must not churn the stored script every round).
_SHA_HISTORY_MAX = 8
_STATE_MAX_SOURCES = 512
PROBE_BUDGET_SECONDS = 60
# 12 = every declared platform's first AND second preset
# track (6 platforms x 2): at 8 the last platforms' second
# tracks were never reached, so one dead preset song could
# fail a healthy wide source (dig round 8).
PROBE_MAX_ATTEMPTS = 12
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
    # qs-only sources used to fail every probe (no preset track)
    # and could never auto-update. Id proven in production
    # cache (Molan qs flac win, 2026-12-27).
    "qs": [{"id": "6726058369783711745", "name": "Always Online",
            "singer": "林俊杰", "interval": "03:45"},
           # Second qs preset (dig round 4), id/title proven in
           # production cache (Molan qs flac win).
           {"id": "6775814283264526337", "name": "病态",
            "singer": "薛之谦", "interval": "04:40"}],
}
# kg first: the Hei panel source proved itself there, and kg ids
# are hashes that need no search. Order only affects which
# platform proves the script first; any one ok wins.
_PLATFORM_ORDER = ("kg", "wy", "tx", "kw", "mg", "qs")
_TOKEN_ORDER = ("128k", "320k", "flac", "flac24bit")

# One check round at a time, process-wide: the timer and the admin
# button must not fetch/probe the same sources concurrently.
_check_lock = threading.Lock()
_last_round = {"at": None, "counts": {}}
# Which kind of round holds _check_lock right now ("manual" /
# "timer" / None): the manual status used to present the last
# manual round's results while a TIMER round was running, and
# the console summarised that old ledger as the round the
# admin had just asked for (dig round 6).
_active_round_kind = None
_round_started_at = None    # monotonic, when the round began
# Live round progress (dig round 8): done/total/current
# plus results so far, so the console polls a moving
# ledger instead of a bare "checking" for the whole
# serial round. current is a source NAME (admin-only
# status endpoint; healthz never reads this).
_round_progress = {"done": 0, "total": 0, "current": "",
                   "results": []}
_loop_heartbeat_at = None   # monotonic, update_loop liveness
_loop_restarts = 0
# A round running past this is hung, not thorough: serial
# per-source checks are individually time-bounded, and the
# heartbeat does not beat during a round, so running used to
# mask a stall forever in loop_stale (dig round 7).
ROUND_STALE_SECONDS = 1800


def _set_active_round(kind):
    global _active_round_kind, _round_started_at
    _active_round_kind = kind
    _round_started_at = time.monotonic() if kind else None

# --- Persisted per-source check state --------------------------------------
# Last-check time/status/message, consecutive failures, next due
# time and accepted-sha history, in a JSON file under /data (the
# container's persistent volume; path shared with
# audio_sources.last_update_check, which feeds the admin list).
# Without it every restart forgot the failures and the first
# round re-hit a dead panel 300s after boot, and the admin
# console could not show why a source had not updated.
_state_lock = threading.Lock()
_state_cache = None       # {"sources": {str(id): entry}}
_state_cache_path = None
_state_cache_stamp = None  # (mtime_ns, size) of the file as loaded


def _state_stamp(path):
    try:
        info = os.stat(path)
    except OSError:
        return None
    return (info.st_mtime_ns, info.st_size)


def _load_state_locked():
    global _state_cache, _state_cache_path, _state_cache_stamp
    path = audio_sources.update_state_path()
    stamp = _state_stamp(path)
    if _state_cache is not None and _state_cache_path == path \
            and _state_cache_stamp == stamp:
        return _state_cache
    # Cross-process invalidation (dig round 6): a deploy overlap
    # (old+new container sharing /data) or any external writer
    # used to be invisible to this process forever -- it kept
    # honouring its stale next_due_at (re-hitting Hei/杰翔
    # panels early) and its next save rolled the other
    # process's newer state back. A changed mtime/size reloads.
    data = {"sources": {}}
    try:
        with open(path, "r", encoding="utf-8") as handle:
            raw = json.load(handle)
        if isinstance(raw, dict) \
                and isinstance(raw.get("sources"), dict):
            data = {"sources": {
                str(key): value for key, value
                in raw["sources"].items()
                if isinstance(value, dict)}}
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        # Corrupt/unreadable state must not block update checks;
        # worst case one round runs without backoff memory.
        log.warning("source update state unreadable at %s; "
                    "starting fresh", path)
    _state_cache, _state_cache_path = data, path
    _state_cache_stamp = _state_stamp(path)
    return data


def _merge_external_state_locked(path):
    """Fold another writer's newer state in before saving.

    The load-side stamp check only reloads on the NEXT load:
    load (stamp A) -> mutate -> overlapping process writes B
    -> our save used to roll B back wholesale (dig round 7).
    Re-stat at save time; on a changed stamp, merge per source
    keeping the entry with the later last_check_at (ties keep
    ours, the mutation being saved), union of keys."""
    global _state_cache
    if _state_stamp(path) == _state_cache_stamp:
        return
    try:
        with open(path, "r", encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, ValueError):
        return
    if not isinstance(raw, dict) \
            or not isinstance(raw.get("sources"), dict):
        return
    ours = (_state_cache or {}).get("sources") or {}
    merged = {}
    for key in set(ours) | set(raw["sources"]):
        mine = ours.get(key)
        theirs = raw["sources"].get(key)
        if not isinstance(theirs, dict):
            if isinstance(mine, dict):
                merged[key] = mine
            continue
        if not isinstance(mine, dict):
            merged[key] = theirs
            continue
        try:
            mine_at = float(mine.get("last_check_at") or 0)
        except (TypeError, ValueError):
            mine_at = 0
        try:
            theirs_at = float(theirs.get("last_check_at") or 0)
        except (TypeError, ValueError):
            theirs_at = 0
        merged[key] = theirs if theirs_at > mine_at else mine
    _state_cache = {"sources": merged}
    log.info("source update state merged external writer "
             "entries=%d", len(merged))


def _save_state_locked():
    global _state_cache_stamp
    path = audio_sources.update_state_path()
    _merge_external_state_locked(path)
    try:
        directory = os.path.dirname(path) or "."
        os.makedirs(directory, exist_ok=True)
        tmp = os.path.join(
            directory,
            f".{os.path.basename(path)}.{os.getpid()}."
            f"{threading.get_ident()}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                     0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(_state_cache, handle,
                          ensure_ascii=False, separators=(",", ":"))
                handle.flush()
                os.fsync(handle.fileno())
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        os.replace(tmp, path)
        # Our own write is the new cache truth: refresh the
        # stamp so the next load does not re-read (and lose
        # in-memory entries not yet flushed) on our own mtime.
        _state_cache_stamp = _state_stamp(path)
    except OSError:
        # In-memory state still governs this process; a read-only
        # /data must not fail the check round itself.
        log.warning("source update state not persisted to %s",
                    path, exc_info=True)


def _state_entry(row_id):
    with _state_lock:
        entry = _load_state_locked()["sources"].get(str(row_id))
        return dict(entry) if isinstance(entry, dict) else {}


def _url_fingerprint(source_url):
    # The stored URL can carry a panel key; only its hash is
    # persisted, enough to notice an admin URL change.
    return hashlib.sha256(
        (source_url or "").encode("utf-8")).hexdigest()


def _sanitize_message(message):
    # Shared with the read side (audio_sources.last_update_check
    # re-sanitizes state written by older builds).
    return audio_sources.sanitize_update_message(message)


_TRANSIENT_RE = re.compile(
    r"维护|繁忙|超时|timeout|timed out|网络|network|连接|"
    r"connect|dns|解析失败|temporarily|"
    r"\b(429|500|502|503|504)\b|HTTP (429|5\d\d)",
    re.IGNORECASE)


def failure_backoff_kind(exc_or_message):
    """'transient' (503/maintenance/network: retry within
    the hour, however often it repeats) or 'deterministic'
    (validation/name/shrink/dead address: the doubling
    backoff to 24h). One ladder for both meant a panel in
    announced maintenance earned a 24h exile, and a
    deterministically broken candidate was re-probed hourly
    (dig round 8)."""
    status = getattr(exc_or_message, "status", None)
    kind = getattr(exc_or_message, "kind", None)
    if status in (429, 500, 502, 503, 504) \
            or kind in ("timeout", "network"):
        return "transient"
    if _TRANSIENT_RE.search(str(exc_or_message or "")):
        return "transient"
    return "deterministic"


def _record(row_id, *, status, message, now, version="",
            url_fingerprint="", script_sha="", sha_history=None,
            failed=False, neutral=False,
            failed_candidate_sha=None,
            failed_candidate_reason=None, hotfix_sha=None,
            backoff=None):
    """Persist one check outcome; returns the stored entry."""
    with _state_lock:
        state = _load_state_locked()
        previous = state["sources"].get(str(row_id)) or {}
        try:
            failures = int(previous.get("consecutive_failures")
                           or 0)
        except (TypeError, ValueError):
            failures = 0
        if failed:
            failures += 1
            if backoff == "transient":
                # 503/maintenance/network: capped at the 1h
                # base however long the outage runs, so the
                # source recovers within the hour it ends.
                delay = BACKOFF_BASE_SECONDS
            else:
                delay = min(BACKOFF_BASE_SECONDS
                            * (2 ** min(failures - 1, 10)),
                            BACKOFF_MAX_SECONDS)
            next_due = now + delay
        elif neutral:
            # Hysteresis skip: neither success nor failure; keep
            # the failure count, retry on the normal cadence.
            next_due = now + CHECK_INTERVAL_SECONDS
        else:
            failures = 0
            next_due = now + CHECK_INTERVAL_SECONDS
        entry = {
            "last_check_at": now,
            "last_status": status,
            "message": _sanitize_message(message),
            "consecutive_failures": failures,
            "next_due_at": next_due,
            "version": str(version or "")[:64],
            "source_url_sha256": url_fingerprint
                or previous.get("source_url_sha256", ""),
            "script_sha256": script_sha
                or previous.get("script_sha256", ""),
            "sha_history": list(sha_history)[-_SHA_HISTORY_MAX:]
                if sha_history is not None
                else list(previous.get("sha_history") or []),
            # Deterministic verdicts (capability shrink /
            # downgrade) on a candidate sha: re-fetching the
            # identical bytes next round must not re-pay the
            # probe to re-learn the same verdict. None keeps
            # the previous verdict; the entry is invalidated
            # wholesale when the stored script/URL changes.
            "failed_candidate_sha256":
                previous.get("failed_candidate_sha256", "")
                if failed_candidate_sha is None
                else failed_candidate_sha,
            "failed_candidate_reason":
                previous.get("failed_candidate_reason", "")
                if failed_candidate_reason is None
                else failed_candidate_reason,
            # Sha of a hand-pasted hotfix the admin stored over
            # the auto-updated script (dig round 4): while the
            # stored script is that hotfix, a same-version remote
            # build must not auto-overwrite it.
            "admin_hotfix_sha256":
                previous.get("admin_hotfix_sha256", "")
                if hotfix_sha is None else hotfix_sha,
        }
        state["sources"][str(row_id)] = entry
        if len(state["sources"]) > _STATE_MAX_SOURCES:
            oldest = sorted(
                state["sources"].items(),
                key=lambda item: item[1].get("last_check_at") or 0)
            for key, _value in oldest[:len(state["sources"])
                                       - _STATE_MAX_SOURCES]:
                if key != str(row_id):
                    del state["sources"][key]
        _save_state_locked()
        return dict(entry)


def _iso(epoch):
    try:
        stamp = float(epoch)
    except (TypeError, ValueError):
        return None
    if stamp <= 0:
        return None
    return datetime.fromtimestamp(stamp, timezone.utc) \
        .isoformat().replace("+00:00", "Z")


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


def _old_top_token(old_capabilities):
    """Highest tier the stored build declared, or None."""
    best = None
    for entry in (old_capabilities or {}).values():
        for quality in entry.get("qualitys", []):
            if quality in _TOKEN_ORDER and (
                    best is None or _TOKEN_ORDER.index(quality)
                    > _TOKEN_ORDER.index(best)):
                best = quality
    return best


async def probe_script(script, name, version, source_id,
                       old_top_token=None):
    """Server-side liveness probe; (ok, capabilities_json, message).

    Runs the candidate script in a throwaway LX pool (negative id,
    so the live worker for this source is never disturbed), reads
    the inited capabilities, then proves one real playback address
    with probe_media (Range head, 6s, non-audio/placeholder dead).
    The standard (lowest) tier proves liveness; when the stored
    build declared a higher top tier, that tier is spot-checked
    too before the update may land (dig round 8): a new build
    whose flac silently broke passed on its 128k alone.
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
        # Round-robin by preset index (dig round 4): platform-major
        # order spent the 8-attempt budget on kg/wy/tx/kw/mg first
        # and second tracks, so qs -- 10th in line -- was never
        # probed at all on a wide source and a qs-only breakage in
        # the new build passed the gate. Every declared platform
        # gets one attempt before any platform's second track.
        rounds = []
        for platform in _PLATFORM_ORDER:
            entry = capabilities.get(platform)
            if not entry or "musicUrl" not in entry["actions"]:
                continue
            for index, hit in enumerate(
                    _PRESET_TRACKS.get(platform, [])):
                rounds.append((index, platform, entry, hit))
        rounds.sort(key=lambda item: item[0])

        async def attempt(platform, hit, token):
            """(ok, message) for one musicUrl + probe_media."""
            remaining = deadline - time.monotonic()
            if remaining < 0.25:
                return False, "探活预算已用完（超时）"
            try:
                reply = await pool.call(
                    source, platform, "musicUrl",
                    {"type": token,
                     "musicInfo": _music_info(platform, hit)},
                    timeout=min(PROBE_CALL_TIMEOUT, remaining),
                    background=True)
            except Exception as exc:
                return False, (
                    f"用《{hit['name']}》测：拿不到播放地址：{exc}")
            url = reply.get("url") if isinstance(reply, dict) else ""
            if not url or not str(url).strip():
                return False, (
                    f"用《{hit['name']}》测：音源没有返回有效地址")
            # probe_media rides the REMAINING probe budget
            # (dig round 8): it used to take its full 6s
            # past the deadline, holding the round (and the
            # manual-check lock) beyond its own budget.
            remaining = deadline - time.monotonic()
            if remaining < 0.25:
                return False, "探活预算已用完（超时）"
            verdict = await asyncio.to_thread(
                audio_sources.probe_media, str(url).strip(),
                _duration_ms(hit), min(6.0, remaining))
            if not verdict.get("ok"):
                return False, (
                    f"用《{hit['name']}》测："
                    f"{verdict.get('message') or '播放地址已失效'}")
            actual = verdict.get("actual_quality")
            if actual in _TOKEN_ORDER and \
                    _TOKEN_ORDER.index(actual) \
                    < _TOKEN_ORDER.index(token):
                return False, (
                    f"用《{hit['name']}》测：{token} 地址实际"
                    f"只有 {actual}，高档已证伪")
            return True, f"{platform}《{hit['name']}》地址验活通过"

        for _index, platform, entry, hit in rounds:
            if attempts >= PROBE_MAX_ATTEMPTS \
                    or time.monotonic() >= deadline:
                return False, encoded, last
            attempts += 1
            token = _standard_token(entry["qualitys"])
            ok, message = await attempt(platform, hit, token)
            if not ok:
                last = message
                continue
            if old_top_token and old_top_token != token:
                # High-tier spot check on the platform that
                # just proved itself, else any platform the
                # new build declares the old top tier on.
                spot = None
                if old_top_token in entry["qualitys"]:
                    spot = (platform, hit)
                else:
                    for other in _PLATFORM_ORDER:
                        other_entry = capabilities.get(other)
                        if other_entry and "musicUrl" in \
                                other_entry["actions"] and \
                                old_top_token in \
                                other_entry["qualitys"] and \
                                _PRESET_TRACKS.get(other):
                            spot = (other,
                                    _PRESET_TRACKS[other][0])
                            break
                if spot is None:
                    return False, encoded, (
                        f"高档抽验未通过：新版未声明旧最高档 "
                        f"{old_top_token}，保留旧版")
                spot_ok, spot_message = await attempt(
                    spot[0], spot[1], old_top_token)
                if not spot_ok:
                    return False, encoded, (
                        f"高档抽验未通过（{old_top_token}）："
                        f"{spot_message}，保留旧版")
                return True, encoded, (
                    f"{message}；{old_top_token} 高档抽验通过")
            return True, encoded, message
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


def _capability_shrink(old, new):
    """Reason string when new capabilities are clearly poorer.

    The probe proves one platform plays; it does not notice a
    new build silently dropping the other platforms or the
    lossless tiers the stored build had. Auto-update must not
    trade a working wide source for a narrower one -- the admin
    can still import it manually. Unknown old capabilities
    (never probed) never block: there is nothing to shrink
    from. Minor trims (one quality tier on one platform, one
    action) pass; losing a musicUrl platform, the top quality
    tier, two tiers on a platform, or half the actions does
    not."""
    if not old:
        return None
    if not new:
        return "新版未声明任何平台能力"
    lost = [platform for platform, entry in old.items()
            if "musicUrl" in entry.get("actions", [])
            and "musicUrl" not in
            (new.get(platform) or {}).get("actions", [])]
    if lost:
        return "丢失平台 " + "、".join(sorted(lost))
    if len(old) - len(new) >= 2:
        return f"平台数 {len(old)} -> {len(new)}"
    tiers = audio_sources.CAPABILITY_QUALITYS

    def top(caps):
        best = -1
        for entry in caps.values():
            for quality in entry.get("qualitys", []):
                if quality in tiers:
                    best = max(best, tiers.index(quality))
        return best

    if top(new) < top(old):
        return (f"最高音质 {tiers[top(old)]} -> "
                f"{tiers[top(new)] if top(new) >= 0 else '无'}")
    for platform, entry in old.items():
        kept = (new.get(platform) or {}).get("qualitys", [])
        dropped = [q for q in entry.get("qualitys", [])
                   if q not in kept]
        if len(dropped) >= 2:
            return f"{platform} 音质档位减少（{'、'.join(dropped)}）"
    old_pairs = sum(len(e.get("actions", [])) for e in old.values())
    new_pairs = sum(len(e.get("actions", [])) for e in new.values())
    if old_pairs >= 4 and new_pairs * 2 < old_pairs:
        return f"可用动作 {old_pairs} -> {new_pairs}"
    return None


def _result(row, status, message, version=None, entry=None):
    result = {"id": row.id, "name": row.name, "status": status,
              "version": version if version is not None
              else (row.version or ""),
              "message": _sanitize_message(message)}
    if entry:
        # Same fields the admin list shows from the state file,
        # so the check-updates response is self-explanatory.
        result["checked_at"] = _iso(entry.get("last_check_at"))
        result["next_due_at"] = _iso(entry.get("next_due_at"))
        result["consecutive_failures"] = \
            entry.get("consecutive_failures", 0)
    return result


async def check_one(row_id, fetch=None, probe=None, manual=False,
                    now=None):
    """Check one source by id; returns a result dict.

    fetch(url) -> (canonical, script) and probe(script, name,
    version, id) -> (ok, capabilities_json, message) are injectable
    for tests; production uses the SSRF-guarded fetch and the LX
    probe above. The row is re-read under the write path only when
    a verified update is stored, so a concurrent admin edit wins.

    Backoff: an automatic check is skipped until the persisted
    next_due_at (failure backoff 1h doubling to 24h, success
    cadence 6h, so a restart's first round <1h after the last
    check touches nothing). A manual check ignores backoff but
    keeps a 60s cooldown. Every real check outcome is persisted
    for the admin list; a skip records nothing, so it cannot
    perpetuate its own cooldown."""
    fetch = fetch or audio_sources.fetch_update_script
    probe = probe or probe_script
    now = time.time() if now is None else now
    with SessionLocal() as db:
        row = db.get(AudioSource, row_id)
        if row is None or not row.enabled or not (row.source_url or ""):
            return None
        snapshot = (row.name, row.version or "", row.script,
                    row.source_url, row.capabilities)
    name, old_version, old_script, source_url, old_caps = snapshot
    old_sha = audio_sources.script_sha256(old_script)
    url_fp = _url_fingerprint(source_url)
    entry = _state_entry(row_id)
    history = [sha for sha in entry.get("sha_history") or []
               if isinstance(sha, str)]
    # Hand-pasted hotfix detection (dig round 4): the stored
    # script differs from the sha the last check recorded, or a
    # previous round already flagged this stored sha as a hotfix.
    # Either way the admin's bytes win over a same-version remote
    # build; a genuinely newer version still updates.
    if entry.get("script_sha256") not in ("", old_sha):
        hotfix_sha = old_sha
    elif entry.get("admin_hotfix_sha256") == old_sha:
        hotfix_sha = old_sha
    else:
        hotfix_sha = ""
    if entry and (entry.get("source_url_sha256") not in ("", url_fp)
                  or entry.get("script_sha256")
                  not in ("", old_sha)):
        # The admin pointed the row at a new URL or imported a
        # script by hand since the last check: backoff/history
        # describe a different source than the one now stored.
        entry, history = {}, []
    if old_sha not in history:
        history = (history + [old_sha])[-_SHA_HISTORY_MAX:]

    def finish(status, message, failed=False, neutral=False,
               version=None, script_sha=None, sha_history=None,
               failed_candidate_sha=None,
               failed_candidate_reason=None, hotfix=None,
               backoff=None):
        recorded = _record(
            row_id, status=status, message=message, now=now,
            backoff=backoff or (
                failure_backoff_kind(message) if failed
                else None),
            version=version if version is not None else old_version,
            url_fingerprint=url_fp,
            script_sha=script_sha or old_sha,
            sha_history=history if sha_history is None
            else sha_history,
            failed=failed, neutral=neutral,
            failed_candidate_sha=failed_candidate_sha,
            failed_candidate_reason=failed_candidate_reason,
            hotfix_sha=hotfix_sha if hotfix is None else hotfix)
        with SessionLocal() as db:
            row = db.get(AudioSource, row_id)
            return _result(row, status, message, version=version,
                           entry=recorded) if row else None

    last_check = entry.get("last_check_at") or 0
    if last_check:
        if manual:
            wait = MANUAL_COOLDOWN_SECONDS - (now - last_check)
            if wait > 0:
                with SessionLocal() as db:
                    row = db.get(AudioSource, row_id)
                    return _result(
                        row, "skipped",
                        f"刚检查过，{int(wait) + 1} 秒后再试",
                        entry=entry) if row else None
        else:
            due = entry.get("next_due_at") \
                or last_check + BACKOFF_BASE_SECONDS
            if now < due:
                with SessionLocal() as db:
                    row = db.get(AudioSource, row_id)
                    return _result(
                        row, "skipped",
                        "未到下次检查时间（失败退避/检查间隔内）",
                        entry=entry) if row else None
    try:
        _canonical, script = await asyncio.to_thread(fetch, source_url)
    except Exception as exc:
        log.warning("source update fetch failed id=%s name=%s: %s",
                    row_id, name, _sanitize_message(exc))
        return finish("failed", f"拉取更新失败：{exc}", failed=True,
                      backoff=failure_backoff_kind(exc))
    candidate_sha = audio_sources.script_sha256(script)
    if candidate_sha == old_sha:
        return finish("unchanged", "无更新")
    if candidate_sha == entry.get("failed_candidate_sha256") \
            and entry.get("failed_candidate_reason") in (
                "shrink", "downgrade"):
        # Identical bytes already judged deterministically
        # (capability shrink after a full probe, or an older
        # version): re-probing them every round only re-pays
        # the probe budget. Neutral, not a fresh failure --
        # the failure count/backoff from the original verdict
        # stands, and a changed remote sha is judged afresh.
        reason = ("能力缩水" if entry["failed_candidate_reason"]
                  == "shrink" else "版本更旧")
        log.info("source update known-bad candidate skipped "
                 "id=%s name=%s reason=%s",
                 row_id, name, entry["failed_candidate_reason"])
        return finish(
            "skipped",
            f"远端脚本与上次判定{reason}的版本相同，"
            "跳过探活，保留现版",
            neutral=True)
    try:
        checked = audio_sources.validate_script(script)
    except audio_sources.ScriptError as exc:
        log.warning("source update invalid id=%s name=%s: %s",
                    row_id, name, exc)
        return finish("failed",
                      f"新脚本校验未通过，保留旧版：{exc}",
                      failed=True, backoff="deterministic")
    if checked["name"].casefold() != name.casefold() and not \
            audio_sources.names_match_modulo_version(
                checked["name"], name):
        # The URL now serves a different source: never silently
        # rename/replace the row the admin configured. A
        # version baked into @name changing with the release
        # （墨澜音乐源v2.4.0 -> v2.5.0, same stored URL) is
        # the same source and renames in place below (dig
        # round 8).
        return finish("failed",
                      "新脚本名称与已导入音源不一致，保留旧版",
                      failed=True, backoff="deterministic")
    if _is_downgrade(old_version, checked["version"]):
        # The stored URL can lag the imported script (author repo
        # file older than a newer build imported from elsewhere):
        # never auto-downgrade a working newer source.
        log.info("source update downgrade skipped id=%s name=%s "
                 "stored=%s remote=%s",
                 row_id, name, old_version, checked["version"])
        # Neutral, not success: a downgrade verdict must not
        # reset the consecutive-failure count other failures
        # earned (the remote serving an older build says
        # nothing about the panel being healthy again).
        return finish(
            "unchanged",
            f"远端版本 {checked['version']} 比库中 "
            f"{old_version} 更旧，跳过",
            neutral=True,
            failed_candidate_sha=candidate_sha,
            failed_candidate_reason="downgrade")
    same_version = (
        _parse_version(old_version) is not None
        and _parse_version(old_version)
        == _parse_version(checked["version"])) or (
        str(old_version).strip().lstrip("vV").casefold()
        == str(checked["version"]).strip().lstrip("vV").casefold()
        and str(old_version).strip() != "")
    if hotfix_sha == old_sha and same_version:
        # The admin hand-pasted this build over the auto-updated
        # one; the remote same-version bytes would silently undo
        # the hotfix (dig round 4). Skip + say so, and record the
        # candidate sha in history so later rounds keep skipping
        # even if the marker is lost. A newer remote version
        # supersedes the hotfix normally.
        log.info("source update hotfix preserved id=%s name=%s "
                 "version=%s", row_id, name, old_version)
        return finish(
            "skipped",
            f"库中是手动粘贴的同版本（{old_version}）修复版，"
            "远端同版本脚本未自动覆盖；如需用远端版请手动导入",
            neutral=True,
            sha_history=(history + [candidate_sha])
            [-_SHA_HISTORY_MAX:])
    if candidate_sha in history:
        # Flip-flop hysteresis: the remote is serving a build
        # this row already ran and moved away from, at no newer
        # version (a newer label on identical bytes is impossible
        # -- the version lives in the script header). Replacing
        # again would churn the script and evict resolved
        # addresses every round while the remote alternates.
        # An intentional rollback is a manual import.
        log.info("source update flip-flop skipped id=%s name=%s",
                 row_id, name)
        return finish(
            "skipped",
            "远端脚本与此前版本相同（疑似横跳），保留现版；"
            "如需回滚请手动导入",
            neutral=True)
    # High-tier spot check target: the stored build's top
    # declared tier. Injected test probes with the historical
    # 4-arg shape keep working.
    old_top = _old_top_token(
        audio_sources.decode_capabilities(old_caps))
    probe_kwargs = {}
    try:
        import inspect
        params = inspect.signature(probe).parameters
        if "old_top_token" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD
                for p in params.values()):
            probe_kwargs["old_top_token"] = old_top
    except (TypeError, ValueError):
        pass
    ok, capabilities, message = await probe(
        script, checked["name"], checked["version"], row_id,
        **probe_kwargs)
    if not ok:
        log.warning("source update probe failed id=%s name=%s: %s",
                    row_id, name, _sanitize_message(message))
        return finish("failed",
                      f"新脚本探活未通过，保留旧版：{message}",
                      failed=True)
    shrink = _capability_shrink(
        audio_sources.decode_capabilities(old_caps),
        audio_sources.decode_capabilities(capabilities))
    if shrink:
        log.warning("source update capability shrink id=%s "
                    "name=%s: %s", row_id, name, shrink)
        return finish(
            "failed",
            f"新脚本能力明显缩水（{shrink}），保留旧版；"
            "如确认接受请手动导入",
            failed=True, backoff="deterministic",
            failed_candidate_sha=candidate_sha,
            failed_candidate_reason="shrink")
    with SessionLocal() as db:
        row = db.get(AudioSource, row_id)
        if row is None:
            return None
        if row.script != old_script:
            # Admin edited/imported while we probed; their write
            # is newer than this check's snapshot.
            return finish(
                "unchanged", "音源已被修改，跳过本次更新",
                script_sha=audio_sources.script_sha256(row.script),
                sha_history=history)
        if checked["name"].casefold() != row.name.casefold():
            # Rename only when no other row wears the new
            # name; a clash keeps the old name (the script
            # still updates -- name is a label here).
            taken = any(
                other_name.casefold()
                == checked["name"].casefold()
                for (other_name,) in db.execute(
                    select(AudioSource.name).where(
                        AudioSource.id != row_id)))
            if not taken:
                row.name = checked["name"]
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
    recorded = _record(
        row_id, status="updated",
        message=f"已更新 {old_version or '?'} -> "
                f"{checked['version'] or '?'}（{message}）",
        now=now, version=checked["version"],
        url_fingerprint=url_fp, script_sha=candidate_sha,
        sha_history=(history + [candidate_sha])[-_SHA_HISTORY_MAX:],
        hotfix_sha="")
    with SessionLocal() as db:
        row = db.get(AudioSource, row_id)
        result = _result(row, "updated", recorded["message"],
                         version=checked["version"],
                         entry=recorded) if row else None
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


async def check_all(fetch=None, probe=None, manual=True, now=None):
    """One serial round over enabled sources with a source_url.

    manual=True is the admin button (60s per-source cooldown);
    the timer passes manual=False and honours failure backoff.
    Skipped sources are reported, not silently dropped, so the
    admin can see why a source was not re-fetched."""
    if not _check_lock.acquire(blocking=False):
        return {"running": True, "results": [],
                "round_kind": _active_round_kind,
                **{key: _round_progress[key]
                   for key in ("done", "total", "current")}}
    _set_active_round("manual" if manual else "timer")
    try:
        with SessionLocal() as db:
            # Columns only: selecting whole rows loaded every
            # stored script (up to 5MB each) just to list ids.
            rows = [(row_id, name) for row_id, name, url
                    in db.execute(
                        select(AudioSource.id, AudioSource.name,
                               AudioSource.source_url)
                        .where(AudioSource.enabled.is_(True))
                        .order_by(AudioSource.id))
                    if (url or "").strip()]
        results = []
        _round_progress.update(done=0, total=len(rows),
                               current="", results=[])
        for row_id, row_name in rows:
            _round_progress["current"] = row_name or "" 
            try:
                result = await check_one(row_id, fetch=fetch,
                                         probe=probe,
                                         manual=manual, now=now)
            except Exception as exc:  # one source never blocks others
                log.warning("source update check crashed id=%s",
                            row_id, exc_info=True)
                recorded = _record(
                    row_id, status="failed",
                    message=f"检查失败：{exc}",
                    now=time.time() if now is None else now,
                    failed=True)
                result = {"id": row_id, "name": "",
                          "status": "failed", "version": "",
                          "message": recorded["message"],
                          "checked_at": _iso(
                              recorded["last_check_at"]),
                          "next_due_at": _iso(
                              recorded["next_due_at"]),
                          "consecutive_failures":
                              recorded["consecutive_failures"]}
            if result:
                results.append(result)
            _round_progress.update(
                done=_round_progress["done"] + 1,
                results=list(results))
        _round_progress["current"] = ""
        counts = {}
        for result in results:
            counts[result["status"]] = \
                counts.get(result["status"], 0) + 1
        _last_round.update(at=time.time(), counts=counts)
        return {"running": False, "results": results,
                "round_kind": "manual" if manual else "timer",
                "done": _round_progress["done"],
                "total": _round_progress["total"],
                "current": ""}
    finally:
        _set_active_round(None)
        _check_lock.release()


# Manual round run as a background task (dig round 5): the
# synchronous admin call held the HTTP request for the whole
# serial round (measured 29s; past Cloudflare's 100s proxy
# cap it 524s mid-round and the admin sees failure while the
# round keeps applying updates). POST now starts the round
# and returns at once; the console polls manual_check_status
# (per-source update_check state in the list rides along).
_manual_run = {"running": False, "started_at": None,
               "finished_at": None, "results": [],
               "error": "", "round_kind": None}
_manual_task = None


def manual_check_status():
    manual_running = bool(_manual_run["running"])
    lock_held = _check_lock.locked()
    round_kind = ("manual" if manual_running
                  else _active_round_kind if lock_held
                  else _manual_run.get("round_kind"))
    # A timer round in flight is not the manual round: its
    # (not yet known) results must not be the previous manual
    # round's ledger. Present no results and mark them stale;
    # the console keys its summary off round_kind/started.
    timer_running = lock_held and not manual_running
    # Incremental results while the manual round runs (dig
    # round 8): the progress ledger, not the empty list
    # the console used to poll until the round settled.
    live_results = list(_round_progress["results"]) \
        if manual_running else list(_manual_run["results"])
    return {"running": bool(manual_running or lock_held),
            "round_kind": round_kind,
            "started_at": _iso(_manual_run["started_at"]),
            "finished_at": _iso(_manual_run["finished_at"]),
            "done": _round_progress["done"]
            if (manual_running or lock_held)
            else len(_manual_run["results"]),
            "total": _round_progress["total"]
            if (manual_running or lock_held)
            else len(_manual_run["results"]),
            "current": _round_progress["current"]
            if (manual_running or lock_held) else "",
            "results": [] if timer_running else live_results,
            "results_stale": bool(timer_running
                                  and _manual_run["results"]),
            "error": _manual_run["error"]}


def start_manual_check():
    """Start one manual round in the background; returns the
    status dict immediately. A round already running (manual
    or timer) is reported, never duplicated."""
    global _manual_task
    if _manual_run["running"] or _check_lock.locked():
        return {**manual_check_status(), "started": False}
    _manual_run.update(running=True, started_at=time.time(),
                       finished_at=None, results=[], error="",
                       round_kind="manual")

    async def run():
        try:
            outcome = await check_all(manual=True)
            _manual_run["results"] = outcome.get("results") or []
            if outcome.get("running"):
                _manual_run["error"] = "已有一轮更新检查在进行中"
        except Exception as exc:
            log.warning("manual source update check failed",
                        exc_info=True)
            _manual_run["error"] = f"检查失败：{exc}"
        finally:
            _manual_run["running"] = False
            _manual_run["finished_at"] = time.time()

    _manual_task = asyncio.create_task(run())
    return {**manual_check_status(), "started": True}


def _source_id_sets():
    """(existing_ids, live_ids) as str sets, or (None, None).

    Columns only (dig round 4): healthz calls this on every hit
    and selecting whole AudioSource rows loaded every stored
    script (up to 5MB each) into memory per health check.
    live = enabled with a source_url (the checkable set);
    existing = every row still in the DB (the prune set)."""
    try:
        with SessionLocal() as db:
            rows = db.execute(select(
                AudioSource.id, AudioSource.enabled,
                AudioSource.source_url)).all()
    except Exception:
        return None, None
    existing = {str(row_id) for row_id, _en, _url in rows}
    live = {str(row_id) for row_id, enabled, url in rows
            if enabled and (url or "").strip()}
    return existing, live


def _live_source_ids():
    return _source_id_sets()[1]


def _prune_ghost_entries(existing_ids):
    """Drop state only for sources deleted from the DB.

    A disabled (or URL-cleared) source KEEPS its update state
    (dig round 4): pruning it forgot the failure backoff and
    sha history, so disable->enable re-hit a dead panel at once
    and flip-flop hysteresis reset. healthz/loop counting
    filters to the live set instead of deleting."""
    if existing_ids is None:
        return
    with _state_lock:
        state = _load_state_locked()
        ghosts = [key for key in state["sources"]
                  if key not in existing_ids]
        if ghosts:
            for key in ghosts:
                del state["sources"][key]
            _save_state_locked()


def update_observability():
    """Update-round status for healthz: counts/times only,
    no source names, messages or URLs.

    Read-only (dig round 4): healthz used to prune ghost state
    (a file write on a GET, racing the check loop's own writes)
    and count disabled sources' retained state as tracked/
    backoff. Counting filters to the live set; pruning deleted
    rows is the loop's job (_next_sleep_seconds)."""
    _existing, live = _source_id_sets()
    with _state_lock:
        sources = _load_state_locked()["sources"]
        entries = [entry for key, entry in sources.items()
                   if live is None or key in live]
    dues = []
    failures = 0
    for entry in entries:
        try:
            due = float(entry.get("next_due_at") or 0)
        except (TypeError, ValueError):
            due = 0
        if due > 0:
            dues.append(due)
        try:
            if int(entry.get("consecutive_failures") or 0) > 0:
                failures += 1
        except (TypeError, ValueError):
            pass
    heartbeat_age = (None if _loop_heartbeat_at is None else
                     max(0.0, time.monotonic()
                         - _loop_heartbeat_at))
    running = _check_lock.locked()
    running_seconds = (
        max(0.0, time.monotonic() - _round_started_at)
        if running and _round_started_at is not None else None)
    return {
        "running": running,
        "round_kind": _active_round_kind,
        "running_seconds": (
            None if running_seconds is None
            else round(running_seconds, 1)),
        "loop_heartbeat_age_seconds": (
            None if heartbeat_age is None
            else round(heartbeat_age, 1)),
        # A live loop beats at least every sleep slice; >15min
        # without a beat and no round running is a stall. A
        # round running past ROUND_STALE_SECONDS is one too:
        # "running" used to suppress stale forever, so a hung
        # round read green (dig round 7).
        "loop_stale": bool(
            (heartbeat_age is not None
             and heartbeat_age > 900 and not running)
            or (running_seconds is not None
                and running_seconds > ROUND_STALE_SECONDS)),
        "loop_restarts": _loop_restarts,
        "last_round_at": _iso(_last_round.get("at")),
        "last_round_counts": dict(_last_round.get("counts")
                                  or {}),
        "sources_tracked": len(entries),
        "sources_in_backoff": failures,
        "next_due_at": _iso(min(dues)) if dues else None,
    }


def _next_sleep_seconds(now=None):
    """Sleep until the nearest persisted next_due_at.

    The fixed 6h sleep quantized every failure backoff to the
    loop's own grid: a source due again in 1h (first failure)
    was re-checked up to 6h late, and one due in 6h05 waited
    12h. Floor 5min (a due time already past after a round
    means the round skipped it for a reason a tight loop
    would only re-hit), cap one normal interval."""
    now = time.time() if now is None else now
    existing, live = _source_id_sets()
    _prune_ghost_entries(existing)
    with _state_lock:
        sources = _load_state_locked()["sources"]
        # Only live (enabled+URL) dues wake the loop: a disabled
        # source's retained expired due must not spin it.
        entries = [entry for key, entry in sources.items()
                   if live is None or key in live]
    dues = []
    for entry in entries:
        try:
            due = float(entry.get("next_due_at") or 0)
        except (TypeError, ValueError):
            continue
        if due > 0:
            dues.append(due)
    if not dues:
        return CHECK_INTERVAL_SECONDS
    return max(300.0, min(CHECK_INTERVAL_SECONDS,
                          min(dues) - now))


# Set by mark_due_now (admin enable) from a sync thread; the
# loop's sleep polls it in slices so a newly enabled source is
# checked now, not at the end of a 6h sleep.
_wake_event = threading.Event()


def mark_due_now(row_id):
    """Newly enabled source with a URL: due for its first check
    immediately (dig round 4), whatever backoff its retained
    state carried from before it was disabled. Creates a stub
    entry when none exists so the loop's sleep computation sees
    the due time at all."""
    now = time.time()
    with _state_lock:
        state = _load_state_locked()
        entry = state["sources"].get(str(row_id))
        if not isinstance(entry, dict):
            entry = {"last_check_at": 0, "last_status": "",
                     "message": "", "consecutive_failures": 0,
                     "version": "", "source_url_sha256": "",
                     "script_sha256": "", "sha_history": [],
                     "failed_candidate_sha256": "",
                     "failed_candidate_reason": ""}
            state["sources"][str(row_id)] = entry
        entry["next_due_at"] = now
        _save_state_locked()
    _wake_event.set()


def seed_imported(row_id, *, script, source_url, version="",
                  fetched_from_url=True, enabled=True):
    """Seed update state for a just-imported/edited source.

    Fetched from its URL just now: the stored bytes ARE the
    remote's, so record them (sha/url fingerprint/history)
    and due the next check one interval out -- a new row
    with no entry otherwise waited on other sources' dues,
    and its first check re-fetched identical bytes.
    Hand-pasted/edited over a retained URL: the bytes are a
    hotfix (same-version remote must not overwrite), due
    now when enabled so a newer remote is picked up
    promptly, with the old failure backoff cleared -- it
    described the previous script/URL (dig round 8).
    """
    if not (source_url or "").strip():
        return
    now = time.time()
    sha = audio_sources.script_sha256(script or "")
    with _state_lock:
        state = _load_state_locked()
        previous = state["sources"].get(str(row_id)) or {}
        history = [item for item in
                   previous.get("sha_history") or []
                   if isinstance(item, str)]
        if sha not in history:
            history = (history + [sha])[-_SHA_HISTORY_MAX:]
        state["sources"][str(row_id)] = {
            # No fake last_check: seeding is not a check,
            # and stamping one would manual-cooldown the
            # admin's immediate 立即检查更新 click.
            "last_check_at": previous.get("last_check_at") or 0,
            "last_status": previous.get("last_status") or "",
            "message": previous.get("message") or "",
            "consecutive_failures": 0,
            "next_due_at": now + CHECK_INTERVAL_SECONDS
            if fetched_from_url else now,
            "version": str(version or "")[:64],
            "source_url_sha256": _url_fingerprint(source_url),
            "script_sha256": sha,
            "sha_history": history,
            "failed_candidate_sha256": "",
            "failed_candidate_reason": "",
            "admin_hotfix_sha256": "" if fetched_from_url
            else sha,
        }
        _save_state_locked()
    if enabled and not fetched_from_url:
        _wake_event.set()


def _beat():
    global _loop_heartbeat_at
    _loop_heartbeat_at = time.monotonic()


async def _sleep_wakeable(seconds):
    deadline = time.monotonic() + max(0.0, seconds)
    while True:
        _beat()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        if _wake_event.is_set():
            _wake_event.clear()
            return
        await asyncio.sleep(min(2.0, remaining))


async def _update_loop_inner():
    await _sleep_wakeable(FIRST_CHECK_DELAY_SECONDS)
    while True:
        _beat()
        sleep_for = None
        try:
            outcome = await check_all(manual=False)
            if outcome.get("running"):
                # A manual round holds the lock: retry shortly
                # instead of sleeping a whole interval past
                # every due time that round does not cover.
                sleep_for = 60.0
            else:
                log.info("source update round done: %s",
                         [(r["name"], r["status"])
                          for r in outcome["results"]])
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning("source update round failed", exc_info=True)
            sleep_for = 300.0
        if sleep_for is None:
            try:
                sleep_for = _next_sleep_seconds()
            except Exception:
                # This used to sit outside the try: one bad
                # state read killed the loop for the process
                # lifetime and sources silently stopped
                # updating (dig round 6).
                log.warning("source update sleep computation "
                            "failed", exc_info=True)
                sleep_for = 300.0
        _beat()
        await _sleep_wakeable(sleep_for)


async def update_loop():
    """Lifespan background task: first round after warm-up.

    Rounds honour the persisted due times, so the first round
    after a restart skips sources checked <1h ago or sitting in
    failure backoff instead of re-hammering a dead panel. The
    sleep between rounds runs to the nearest next_due_at, so
    failure backoff (1h doubling) is honoured on its own
    schedule instead of the fixed 6h grid.

    Outer restart wrapper (dig round 6): any escape from the
    inner loop restarts it after a short backoff instead of
    stalling updates until the next deploy; healthz carries
    the heartbeat age + restart count so a stall is visible.
    Cancellation (shutdown) still propagates."""
    global _loop_restarts
    _beat()
    while True:
        try:
            await _update_loop_inner()
            # Inner loop only returns if it ever gains an exit;
            # treat that as a stall and restart it too.
            raise RuntimeError("update loop exited")
        except asyncio.CancelledError:
            raise
        except Exception:
            _loop_restarts += 1
            log.warning("source update loop restarting "
                        "(restart %d)", _loop_restarts,
                        exc_info=True)
            _beat()
            await _sleep_wakeable(60.0)
