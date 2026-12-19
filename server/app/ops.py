"""Single-worker runtime controls and aggregate statistics. Never store request bodies or query strings."""
import asyncio
from collections import deque
from datetime import datetime, timedelta, timezone
import logging
import time
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Boolean, Integer, String, Text, JSON, delete, select
from sqlalchemy.orm import Mapped, mapped_column
from .db import Base, SessionLocal
from .config import settings

LOCAL = timezone(timedelta(hours=8))
PROVIDERS = ('netease', 'qishui')


class Operator(Base):
    __tablename__ = 'imun_operator'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    password_hash: Mapped[str] = mapped_column(Text, default='')
    activation_digest: Mapped[str] = mapped_column(String(64), default='')
    valid_until: Mapped[int] = mapped_column(Integer, default=0)


class Revocation(Base):
    __tablename__ = 'imun_login_versions'
    user_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    changed: Mapped[str] = mapped_column(String(48))


class AdminSession(Base):
    __tablename__ = 'imun_admin_sessions'
    digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    expires: Mapped[int] = mapped_column(Integer, index=True)


class OptionStore(Base):
    __tablename__ = 'imun_options'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    value: Mapped[dict] = mapped_column(JSON)


class ProbeRecord(Base):
    __tablename__ = 'imun_probe_records'
    name: Mapped[str] = mapped_column(String(32), primary_key=True)
    result: Mapped[dict] = mapped_column(JSON)


class Audit(Base):
    __tablename__ = 'imun_events'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    at: Mapped[int] = mapped_column(Integer, index=True)
    action: Mapped[str] = mapped_column(String(100))
    target: Mapped[str] = mapped_column(String(120))


class Traffic(Base):
    __tablename__ = 'imun_traffic'
    day: Mapped[str] = mapped_column(String(10), primary_key=True)
    total: Mapped[int] = mapped_column(Integer, default=0)
    errors: Mapped[int] = mapped_column(Integer, default=0)
    failures: Mapped[dict] = mapped_column(JSON, default=dict)


class TokenSession(Base):
    """One issued access token, keyed by its SHA-256 digest.

    Tokens are stateless JWTs, so two things need server state: the
    absolute refresh cap (``origin`` = when the login chain started,
    carried across refreshes via ``chain``) and server-side logout
    (``revoked`` rows are loaded into memory at boot and checked by
    middleware, so a logged-out token dies immediately instead of at
    its 14-day expiry). Rows are pruned once the token itself expires.
    """
    __tablename__ = 'imun_token_sessions'
    digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    chain: Mapped[str] = mapped_column(String(64), index=True)
    user_id: Mapped[int] = mapped_column(Integer, index=True)
    origin: Mapped[int] = mapped_column(Integer)
    expires: Mapped[int] = mapped_column(Integer, index=True)
    revoked: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


class Controls(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    registration: bool = True
    netease: bool = True
    qishui: bool = True
    netease_licensed: bool = False
    qishui_licensed: bool = False
    shelf_seconds: int = Field(default=300, ge=30, le=3600)
    detail_seconds: int = Field(default=600, ge=30, le=7200)
    per_minute: int = Field(default=240, ge=30, le=600)


_BOOL_FIELDS = ('registration', 'netease', 'qishui',
                'netease_licensed', 'qishui_licensed')
_INT_RANGES = {'shelf_seconds': (30, 3600), 'detail_seconds': (30, 7200),
               'per_minute': (30, 600)}


def sanitize_controls(value, registration_default=True):
    """Best-effort Controls from a stored row, never raising.

    The stored JSON outlives code versions: unknown keys from a newer
    build, numbers saved as strings by an older one, a hand-edited
    value out of range -- any of those used to crash boot with a
    strict-validation error and take the whole service down. Unknown
    keys are dropped, values are coerced where the intent is clear,
    and anything else falls back to that field's default. Every
    repair is logged so the drift is visible, not silent.
    """
    log = logging.getLogger('imun.ops')
    defaults = Controls(registration=registration_default)
    if not isinstance(value, dict):
        if value is not None:
            log.warning('stored controls are not an object (%s); '
                        'using defaults', type(value).__name__)
        return defaults
    cleaned = {}
    for key, item in value.items():
        if key in _BOOL_FIELDS:
            if isinstance(item, bool):
                cleaned[key] = item
            elif item in (0, 1):
                cleaned[key] = bool(item)
                log.warning('controls.%s coerced from %r', key, item)
            elif isinstance(item, str) and item.strip().lower() in (
                    'true', 'false', '1', '0', 'yes', 'no'):
                cleaned[key] = item.strip().lower() in ('true', '1', 'yes')
                log.warning('controls.%s coerced from %r', key, item)
            else:
                log.warning('controls.%s=%r unusable; default %r',
                            key, item, getattr(defaults, key))
        elif key in _INT_RANGES:
            number = None
            if isinstance(item, bool):
                number = None
            elif isinstance(item, int):
                number = item
            elif isinstance(item, float) and item.is_integer():
                number = int(item)
            elif isinstance(item, str) and item.strip().lstrip('-').isdigit():
                number = int(item.strip())
            low, high = _INT_RANGES[key]
            if number is None or not low <= number <= high:
                log.warning('controls.%s=%r unusable; default %r',
                            key, item, getattr(defaults, key))
            else:
                if number is not item:
                    log.warning('controls.%s coerced from %r', key, item)
                cleaned[key] = number
        else:
            log.warning('controls.%s unknown; dropped', key)
    try:
        return Controls.model_validate(
            {**defaults.model_dump(), **cleaned})
    except Exception:
        log.warning('stored controls failed validation after cleanup; '
                    'using defaults', exc_info=True)
        return defaults


def event(db, action, target=''):
    db.add(Audit(at=int(time.time()), action=action, target=target))
    db.execute(delete(Audit).where(Audit.at < int(time.time())-90*86400))


def today():
    return datetime.now(LOCAL).date().isoformat()


class ServiceState:
    def __init__(self):
        self.controls = Controls(registration=settings.register_enabled)
        self.pending = {}
        self.hits = {}
        self.checks = {}
        self.started = int(time.time())
        self.version = 0
        # Digests of logged-out tokens still inside their JWT lifetime;
        # middleware checks this set, boot reloads it from the table.
        self.revoked_tokens = set()

    def boot(self):
        now = int(time.time())
        with SessionLocal() as db:
            self.checks = {r.name: r.result for r in db.scalars(select(ProbeRecord))
                           if isinstance(r.result, dict)}
            row = db.get(OptionStore, 1)
            self.controls = sanitize_controls(
                row.value if row else None,
                registration_default=settings.register_enabled)
            db.execute(delete(AdminSession).where(AdminSession.expires <= now))
            db.execute(delete(TokenSession).where(TokenSession.expires <= now))
            self.revoked_tokens = {r.digest for r in db.scalars(
                select(TokenSession).where(TokenSession.revoked.is_(True)))}
            db.commit()
        self.started = int(time.time())
        self.hits.clear()

    def available(self, provider):
        if provider not in PROVIDERS:
            raise HTTPException(404, '不支持的目录平台')
        if not getattr(self.controls, provider):
            raise HTTPException(503, '该目录已由管理员暂停')

    def allowed(self, key, limit):
        now = time.monotonic()
        if key not in self.hits and len(self.hits) >= 8192:
            self.hits = {k:q for k,q in self.hits.items() if q and q[-1] > now-60}
            if len(self.hits) >= 8192:
                return False
        hits = self.hits.setdefault(key, deque())
        while hits and hits[0] <= now-60:
            hits.popleft()
        if len(hits) >= limit:
            return False
        hits.append(now)
        return True

    def count(self, request, code):
        day = today()
        row = self.pending.setdefault(day, {'total':0, 'errors':0, 'failures':{}})
        row['total'] += 1
        if code >= 400:
            row['errors'] += 1
            template = getattr(request.scope.get('route'), 'path', '/v1/*')
            key = f'{code} {template}'
            item = row['failures'].setdefault(key, [0,0])
            item[0] += 1
            item[1] = int(time.time())

    def flush(self):
        if not self.pending:
            return
        with SessionLocal() as db:
            for day, chunk in self.pending.items():
                row = db.get(Traffic, day)
                if row is None:
                    row = Traffic(day=day,total=0,errors=0,failures={})
                    db.add(row)
                row.total += chunk['total']
                row.errors += chunk['errors']
                failures = dict(row.failures)
                for key, (amount, last) in chunk['failures'].items():
                    failures[key] = [failures.get(key,[0])[0]+amount, last]
                row.failures = failures
            db.execute(delete(Traffic).where(Traffic.day < (datetime.now(LOCAL).date()-timedelta(days=30)).isoformat()))
            db.commit()
        self.pending.clear()

    async def persist_metrics(self):
        while True:
            await asyncio.sleep(30)
            try:
                # flush() is sync SQLite; on the event loop a locked
                # database stalled every request for the busy timeout.
                await asyncio.to_thread(self.flush)
            except Exception:
                logging.warning('Traffic summary not saved yet')


runtime = ServiceState()
