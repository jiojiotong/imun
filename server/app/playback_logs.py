"""Client-reported playback attempts: validation, storage, pruning.

The phone resolves playback through LX source scripts on-device, so
this is the only place the server learns which source served or
failed a song. Reports carry names and verdicts only — the schema
forbids extra fields, so a playback URL, token, or script body can
never be stored here.
"""
from datetime import datetime, timedelta, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import case, delete as sql_delete, func, select
from sqlalchemy.orm import Session

from .db import PlaybackLog

# Retention: whichever bites first. Pruned on every write, so the
# table stays bounded without a background job.
MAX_ROWS = 1000
MAX_AGE_DAYS = 30
MAX_BATCH = 20


class PlaybackLogEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    title: str = Field(min_length=1, max_length=512)
    artist: str = Field(default="", max_length=512)
    platform: str = Field(default="", max_length=32, pattern=r"^[A-Za-z0-9_-]*$")
    source_name: str = Field(min_length=1, max_length=200)
    source_managed_id: int | None = Field(default=None, ge=1)
    result: Literal["success", "fail"]
    reason: str = Field(default="", max_length=200)
    quality: str = Field(default="", max_length=32, pattern=r"^[A-Za-z0-9_-]*$")
    duration_ms: int | None = Field(default=None, ge=0, le=120000)
    resolve_ms: int | None = Field(default=None, ge=0, le=120000)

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


def record(db: Session, user_id: int, batch: PlaybackLogBatch) -> int:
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


def recent(db: Session, page: int, size: int = 20) -> dict:
    total = db.scalar(select(func.count(PlaybackLog.id))) or 0
    pages = max(1, (total + size - 1) // size)
    page = min(page, pages)
    rows = db.scalars(select(PlaybackLog).order_by(PlaybackLog.id.desc())
                      .offset((page - 1) * size).limit(size))
    success = db.scalar(select(func.count(PlaybackLog.id)).where(
        PlaybackLog.result == "success")) or 0
    durations = {}
    for name, ms in db.execute(select(PlaybackLog.source_name, PlaybackLog.duration_ms)
            .where(PlaybackLog.result == "success", PlaybackLog.duration_ms.is_not(None))):
        durations.setdefault(name, []).append(ms)
    def p50(values):
        if not values: return None
        values = sorted(values); return values[len(values) // 2]
    by_source = [
        {"source_name": name, "success": ok, "fail": total_for_source - ok,
         "success_p50_ms": p50(durations.get(name, []))}
        for name, total_for_source, ok in db.execute(
            select(PlaybackLog.source_name,
                   func.count(PlaybackLog.id),
                   func.sum(case((PlaybackLog.result == "success", 1), else_=0)))
            .group_by(PlaybackLog.source_name)
            .order_by(func.count(PlaybackLog.id).desc(), PlaybackLog.source_name))
    ]
    return {
        "page": page,
        "pages": pages,
        "total": total,
        "success": success,
        "fail": total - success,
        "by_source": by_source,
        "items": [serialize(row) for row in rows],
    }
