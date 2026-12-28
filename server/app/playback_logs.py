"""Client-reported playback attempts: validation, storage, pruning.

The phone resolves playback through LX source scripts on-device, so
this is the only place the server learns which source served or
failed a song. Reports carry names and verdicts only — the schema
forbids extra fields, so a playback URL, token, or script body can
never be stored here.
"""
import re
import threading
from datetime import datetime, timedelta, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import delete as sql_delete, func, select
from sqlalchemy.orm import Session

from .db import PlaybackLog

# Retention: whichever bites first. Pruned on every write, so the
# table stays bounded without a background job.
# 5000 rows: 1000 held only ~9 days at current volume,
# too short a window for source-health verdicts.
MAX_ROWS = 5000
MAX_AGE_DAYS = 30
MAX_BATCH = 20


class PlaybackLogEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    title: str = Field(min_length=1, max_length=512)
    artist: str = Field(default="", max_length=512)
    platform: str = Field(default="", max_length=32, pattern=r"^[A-Za-z0-9_-]*$")
    source_name: str = Field(min_length=1, max_length=200)
    # le caps at SQLite's int64: a bigger value used to reach the
    # driver and 500 instead of failing validation.
    source_managed_id: int | None = Field(default=None, ge=1, le=2**63 - 1)
    result: Literal["success", "fail"]
    reason: str = Field(default="", max_length=200)
    quality: str = Field(default="", max_length=32, pattern=r"^[A-Za-z0-9_-]*$")
    duration_ms: int | None = Field(default=None, ge=0, le=120000)
    resolve_ms: int | None = Field(default=None, ge=0, le=120000)

    @field_validator("title", "artist", "source_name", "reason")
    @classmethod
    def no_control_chars(cls, value: str, info) -> str:
        # Titles/reasons land in the admin console and server logs;
        # a newline/NUL from catalog metadata used to ride through
        # verbatim (log-line forgery, invisible console rows).
        cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", value).strip()
        if info.field_name in ("title", "source_name") and not cleaned:
            raise ValueError("不能为空")
        return cleaned

    @field_validator("reason")
    @classmethod
    def no_urls(cls, value: str) -> str:
        # A failure reason is a short category ("HTTP 410", "超时"),
        # never an address. Reject anything URL-shaped outright.
        if "://" in value or value.lower().startswith(("http:", "https:")):
            raise ValueError("reason must not contain a URL")
        return value


class PlaybackLogBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[PlaybackLogEntry] = Field(min_length=1, max_length=MAX_BATCH)


# record() runs on executor threads (one per play, fire-and-forget):
# insert+prune is check-then-write against the MAX_ROWS cap, and
# concurrent records could both prune against the same count and
# leave the table over cap (or contend the SQLite writer into the
# busy timeout). Serialize the write; it is one small batch.
_record_lock = threading.Lock()


def record(db: Session, user_id: int, batch: PlaybackLogBatch) -> int:
    with _record_lock:
        for entry in batch.items:
            db.add(PlaybackLog(user_id=user_id, **entry.model_dump()))
        db.flush()
        prune(db)
        db.commit()
    return len(batch.items)


def prune(db: Session, now: datetime | None = None) -> None:
    now = now or datetime.utcnow()
    db.execute(sql_delete(PlaybackLog).where(
        PlaybackLog.created_at < now - timedelta(days=MAX_AGE_DAYS)))
    total = db.scalar(select(func.count(PlaybackLog.id))) or 0
    if total > MAX_ROWS:
        keep_from = db.scalar(select(PlaybackLog.id)
                              .order_by(PlaybackLog.id.desc())
                              .offset(MAX_ROWS - 1).limit(1))
        if keep_from is not None:
            db.execute(sql_delete(PlaybackLog).where(PlaybackLog.id < keep_from))


def serialize(row: PlaybackLog) -> dict:
    return {
        "id": row.id,
        "title": row.title,
        "artist": row.artist,
        "platform": row.platform,
        "source_name": row.source_name,
        "source_managed_id": row.source_managed_id,
        "result": row.result,
        "reason": row.reason,
        "quality": row.quality,
        "duration_ms": row.duration_ms,
        "resolve_ms": row.resolve_ms,
        "at": int(row.created_at.replace(tzinfo=timezone.utc).timestamp())
        if row.created_at else 0,
    }


# A source is only called dead on a run of evidence, never on one bad
# song: at least this many attempts with no success at all, this many
# failures in a row most recently, or a near-zero success rate over a
# larger sample. Anything thinner is "insufficient", not a verdict.
DEAD_MIN_ATTEMPTS = 10
DEAD_CONSECUTIVE_FAILS = 10
DEAD_RATE_ATTEMPTS = 20
DEAD_RATE_MAX = 0.10
POOR_MIN_ATTEMPTS = 10
POOR_RATE_MAX = 0.50


# One resolve tries several quality tiers through the same source for
# the same song and logs every tier; counting tiers would let one song
# weigh as several attempts (flac+320k fail, 128k succeeds = 1/3 for a
# song the source did serve). Rows for the same source+song landing
# within this window are one attempt: success if any tier succeeded.
# A later replay of the same song is a fresh attempt and counts again.
DEDUPE_WINDOW_SECONDS = 120

# Rows that are not a verdict on the source and must not enter the
# health denominator: 音源繁忙 (worker busy, the source was never
# asked -- counting it could suggest disabling a healthy source
# after a busy spell), 缓存命中 (a cached address/file served the
# play; the source was not asked, and crediting it masked a source
# that had since died), 验活未确认 (probe timed out: playable or
# not is unknown, neither success nor failure). They stay in the
# raw log rows and the recent list; only source_health excludes
# them.
NON_VERDICT_REASONS = ("音源繁忙", "缓存命中", "验活未确认",
                       "高档等待超时")


def source_health(db: Session) -> list[dict]:
    """Per-source success/fail/average-latency over the retained logs.

    Grouped by managed id when the report carries one (a renamed
    source stays one entry, named by its most recent report), else by
    name. Counts are per song attempt, not per log row: same-source,
    same-song rows within DEDUPE_WINDOW_SECONDS (the quality tiers of
    one resolve) collapse into one attempt, successful if any tier
    succeeded, timed by its newest successful tier when there is one.
    The table is pruned to MAX_ROWS on write, so reading the
    newest MAX_ROWS rows is the whole retained window and stays
    bounded even on a legacy database that was never pruned.
    ``suggest_disable`` is only ever set for managed sources: an
    unmanaged name (cache hits, "全部音源") has nothing to disable.
    """
    # Same retained window recent() reports (newest MAX_ROWS rows
    # overall), then non-verdict rows excluded inside it. Filtering
    # non-verdict rows before the limit used to stretch this window
    # further back than recent()'s whenever busy/cache-hit rows
    # were common, so the two totals described different periods.
    window = (select(PlaybackLog.id).order_by(PlaybackLog.id.desc())
              .limit(MAX_ROWS).subquery())
    rows = db.execute(
        select(PlaybackLog.source_managed_id, PlaybackLog.source_name,
               PlaybackLog.result, PlaybackLog.duration_ms,
               PlaybackLog.created_at, PlaybackLog.user_id,
               PlaybackLog.title, PlaybackLog.artist,
               PlaybackLog.platform)
        .where(PlaybackLog.id.in_(select(window.c.id)),
               PlaybackLog.reason.notin_(NON_VERDICT_REASONS))
        .order_by(PlaybackLog.id.desc())).all()
    groups: dict = {}
    for (managed_id, name, result, duration_ms, created_at,
         user_id, title, artist, platform) in rows:
        key = ("id", managed_id) if managed_id is not None else ("name", name)
        group = groups.get(key)
        if group is None:
            # Rows arrive newest first: the first sighting is the
            # latest name and the latest attempt for this source.
            group = groups[key] = {
                "source_name": name,
                "source_managed_id": managed_id,
                "total": 0, "success": 0, "fail": 0,
                "_ms_total": 0, "_ms_count": 0,
                "_ok_ms_total": 0, "_ok_ms_count": 0,
                "consecutive_fails": 0, "_streak_open": True,
                "last_at": created_at, "last_success_at": None,
                "_attempts": [],
            }
        song = (user_id, title, artist, platform)
        attempt = None
        for candidate in group["_attempts"]:
            if candidate["song"] != song:
                continue
            # Attempts are newest first and a cluster's span is capped
            # by comparing against its newest row, so a chain of
            # replays cannot merge into one endless attempt.
            if (candidate["newest_at"] is None or created_at is None
                    or abs((candidate["newest_at"] - created_at)
                           .total_seconds()) <= DEDUPE_WINDOW_SECONDS):
                attempt = candidate
                break
        if attempt is None:
            attempt = {"song": song, "newest_at": created_at,
                       "ok": False, "duration_ms": duration_ms,
                       "ok_duration_ms": None, "last_success_at": None}
            group["_attempts"].append(attempt)
        if result == "success":
            attempt["ok"] = True
            if attempt["last_success_at"] is None:
                # Rows arrive newest first: first success seen in the
                # cluster is its newest successful tier.
                attempt["last_success_at"] = created_at
                attempt["ok_duration_ms"] = duration_ms
    for group in groups.values():
        for attempt in group.pop("_attempts"):
            group["total"] += 1
            ok = attempt["ok"]
            group["success" if ok else "fail"] += 1
            if group["_streak_open"]:
                if ok:
                    group["_streak_open"] = False
                else:
                    group["consecutive_fails"] += 1
            if ok and group["last_success_at"] is None:
                group["last_success_at"] = attempt["last_success_at"]
            duration_ms = attempt["ok_duration_ms"]
            if duration_ms is None:
                duration_ms = attempt["duration_ms"]
            if duration_ms is not None:
                group["_ms_total"] += duration_ms
                group["_ms_count"] += 1
                if ok:
                    group["_ok_ms_total"] += duration_ms
                    group["_ok_ms_count"] += 1

    def epoch(value):
        return int(value.replace(tzinfo=timezone.utc).timestamp()) if value else 0

    health = []
    for group in groups.values():
        total, success = group["total"], group["success"]
        rate = success / total if total else 0.0
        reason = ""
        if total >= DEAD_MIN_ATTEMPTS and success == 0:
            reason = f"近 {total} 次全部失败，从未成功"
        elif group["consecutive_fails"] >= DEAD_CONSECUTIVE_FAILS:
            reason = f"最近 {group['consecutive_fails']} 次连续失败"
        elif total >= DEAD_RATE_ATTEMPTS and rate < DEAD_RATE_MAX:
            reason = f"近 {total} 次成功率仅 {rate:.0%}"
        if reason:
            level = "dead"
        elif total >= POOR_MIN_ATTEMPTS and rate < POOR_RATE_MAX:
            level = "poor"
        elif total < POOR_MIN_ATTEMPTS:
            level = "insufficient"
        else:
            level = "ok"
        health.append({
            "source_name": group["source_name"],
            "source_managed_id": group["source_managed_id"],
            "total": total,
            "success": success,
            "fail": group["fail"],
            "success_rate": round(rate, 4),
            "avg_ms": round(group["_ms_total"] / group["_ms_count"])
                      if group["_ms_count"] else None,
            "success_avg_ms": round(group["_ok_ms_total"] / group["_ok_ms_count"])
                              if group["_ok_ms_count"] else None,
            "consecutive_fails": group["consecutive_fails"],
            "last_at": epoch(group["last_at"]),
            "last_success_at": epoch(group["last_success_at"]),
            "level": level,
            "suggest_disable": bool(reason)
                               and group["source_managed_id"] is not None,
            "suggest_reason": reason,
        })
    # Dead first (the ones needing a decision), then by sample size.
    health.sort(key=lambda h: (h["level"] != "dead", -h["total"],
                               h["source_name"]))
    return health


def recent(db: Session, page: int, size: int = 20) -> dict:
    # Every number in this payload describes the same retained
    # window (newest MAX_ROWS rows). total/by_source used to scan
    # the whole table while source_health read only the newest
    # MAX_ROWS, so on a legacy never-pruned database the raw and
    # attempt totals described different windows side by side.
    window = (select(PlaybackLog.id).order_by(PlaybackLog.id.desc())
              .limit(MAX_ROWS).subquery())
    in_window = PlaybackLog.id.in_(select(window.c.id))
    total = db.scalar(select(func.count(PlaybackLog.id))
                      .where(in_window)) or 0
    pages = max(1, (total + size - 1) // size)
    page = min(page, pages)
    rows = db.scalars(select(PlaybackLog).where(in_window)
                      .order_by(PlaybackLog.id.desc())
                      .offset((page - 1) * size).limit(size))
    success = db.scalar(select(func.count(PlaybackLog.id)).where(
        in_window, PlaybackLog.result == "success")) or 0
    # by_source groups exactly like source_health (managed id when
    # present, else name; a renamed source stays one entry named by
    # its newest row). Grouping by id+name used to split a renamed
    # source in two here while health showed one, and the p50
    # durations were keyed the same split way. Counts are raw rows;
    # the p50 is over successful verdict rows only (cache hits and
    # busy rows carry no source latency), which the counting label
    # now states. p50 is the true median: the old values[len//2]
    # was the upper middle element, biased high on even samples.
    grouped = {}
    for managed_id, name, result, duration_ms, reason in db.execute(
            select(PlaybackLog.source_managed_id, PlaybackLog.source_name,
                   PlaybackLog.result, PlaybackLog.duration_ms,
                   PlaybackLog.reason)
            .where(in_window).order_by(PlaybackLog.id.desc())):
        key = ("id", managed_id) if managed_id is not None else ("name", name)
        entry = grouped.get(key)
        if entry is None:
            entry = grouped[key] = {
                "source_name": name, "source_managed_id": managed_id,
                "success": 0, "fail": 0, "_durations": []}
        if result == "success":
            entry["success"] += 1
            if (duration_ms is not None
                    and reason not in NON_VERDICT_REASONS):
                entry["_durations"].append(duration_ms)
        else:
            entry["fail"] += 1

    def p50(values):
        if not values:
            return None
        values = sorted(values)
        middle = len(values) // 2
        if len(values) % 2:
            return values[middle]
        return round((values[middle - 1] + values[middle]) / 2)

    by_source = [
        {"source_name": entry["source_name"],
         "source_managed_id": entry["source_managed_id"],
         "success": entry["success"], "fail": entry["fail"],
         "success_p50_ms": p50(entry["_durations"])}
        for entry in sorted(
            grouped.values(),
            key=lambda e: (-(e["success"] + e["fail"]), e["source_name"]))
    ]
    health = source_health(db)
    return {
        "page": page,
        "pages": pages,
        # Two counting bases live in this payload and used to look
        # contradictory side by side: total/success/fail/by_source
        # count raw log rows (one row per quality-tier attempt),
        # while source_health and the attempt_* totals collapse each
        # song's tiers into one attempt. The labels say which is
        # which instead of silently mixing them.
        "counting": {
            "total": "最近保留的原始日志行数（每个音质档位一行，含繁忙/缓存命中/验活未确认）",
            "by_source": "按原始日志行数统计（同上窗口；成功耗时中位数只计验活有结论的成功行）",
            "source_health": "按歌曲尝试统计（同歌多档位合并为一次；繁忙/缓存命中/验活未确认不计）",
            "attempt_total": "按歌曲尝试统计（同歌多档位合并为一次；繁忙/缓存命中/验活未确认不计）",
        },
        "total": total,
        "success": success,
        "fail": total - success,
        "attempt_total": sum(h["total"] for h in health),
        "attempt_success": sum(h["success"] for h in health),
        "attempt_fail": sum(h["fail"] for h in health),
        "by_source": by_source,
        "source_health": health,
        "items": [serialize(row) for row in rows],
    }
