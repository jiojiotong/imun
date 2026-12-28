"""Single-worker runtime controls and aggregate statistics. Never store request bodies or query strings."""
import asyncio
from collections import deque
from datetime import datetime, timedelta, timezone
import logging
import threading
import time
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Boolean, Integer, String, Text, JSON, delete, select
from sqlalchemy.orm import Mapped, mapped_column
from .db import Base, SessionLocal
from .config import settings

LOCAL = timezone(timedelta(hours=8))
PROVIDERS = ('netease', 'qishui')

# Serializes account-state transitions (token issuance/recording,
# logout revocation, password change, admin disable/reset) in the
# sync threadpool. Without it, concurrent password changes all
# returned 200 while only the last hash survived (the other fresh
# tokens were dead on arrival), and a refresh racing a logout could
# record a live token in the chain the logout had just revoked.
# Password verification/hashing stays outside the lock; only the
# recheck-and-commit step runs inside it.
AUTH_WRITE_LOCK = threading.RLock()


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
    # Only the 'api' bucket (/v1 minus auth/password) reads this;
    # auth/console/healthz buckets are fixed in main.controls. The
    # console label says so -- it used to read as a global per-IP
    # cap, so raising it looked like it loosened login throttling.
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

    Registration is the exception (dig round 7): a missing or
    corrupt stored row, a missing key, or an unusable value
    falls back to False, never to the env default -- public
    registration used to spring open on exactly the boot where
    the stored controls were lost. Only an explicitly stored
    true (still ANDed with settings.register_enabled at the
    call sites) opens it. registration_default is kept for
    signature compatibility and no longer opens anything.
    """
    log = logging.getLogger('imun.ops')
    defaults = Controls(registration=False)
    if not isinstance(value, dict):
        if value is not None:
            log.warning('stored controls are not an object (%s); '
                        'using defaults, registration closed',
                        type(value).__name__)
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
                log.warning('controls.%s=%s unusable; default %r',
                            key, repr(item)[:80],
                            getattr(defaults, key))
        elif key in _INT_RANGES:
            number = None
            if isinstance(item, bool):
                number = None
            elif isinstance(item, int):
                number = item
            elif isinstance(item, float) and item.is_integer():
                number = int(item)
            elif isinstance(item, str) and item.strip().lstrip('-').isdigit():
                # int() refuses strings past Python's digit limit
                # (4300): a hand-edited stored value crashed boot
                # in the function whose contract is never raising.
                digits = item.strip().lstrip('-')
                number = int(item.strip()) if len(digits) <= 18 else None
            low, high = _INT_RANGES[key]
            if number is None or not low <= number <= high:
                log.warning('controls.%s=%s unusable; default %r',
                            key, repr(item)[:80],
                            getattr(defaults, key))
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
    # Column widths: SQLite ignores them, Postgres errors --
    # a long target must not fail the write it audits.
    db.add(Audit(at=int(time.time()), action=str(action)[:100],
                 target=str(target)[:120]))
    db.execute(delete(Audit).where(Audit.at < int(time.time())-90*86400))


def today():
    return datetime.now(LOCAL).date().isoformat()


def sanitize_failures(value):
    """{route_key: [count, last_at]} from a stored Traffic row.

    The JSON column outlives code versions and hand edits: a
    failures value that is a list/string, or entries that are not
    [number, number], crashed overview/logs unpacking -- and
    _write_pending raised on every flush, requeueing the chunk
    forever so traffic counts also stopped landing. Malformed
    entries drop; usable ones coerce to bounded ints."""
    if not isinstance(value, dict):
        return {}
    cleaned = {}
    for key, item in value.items():
        if not isinstance(key, str) or not isinstance(
                item, (list, tuple)) or len(item) != 2:
            continue
        count, last = item
        if isinstance(count, bool) or isinstance(last, bool):
            continue
        try:
            count = int(count)
            last = int(last)
        except (TypeError, ValueError, OverflowError):
            continue
        if count <= 0 or last < 0:
            # Zero-count entries (hand edits, older writers) are
            # not failures: they surfaced in the console as
            # "500 /v1/x · 0 次", sorted ahead of real failures
            # by their timestamp.
            continue
        # Keys truncate to 200 chars; two stored keys sharing
        # that prefix used to overwrite instead of merging, so
        # failure counts silently vanished from the overview.
        short = key[:200]
        prev = cleaned.get(short)
        if prev is None:
            cleaned[short] = [min(count, 10 ** 9),
                              min(last, 253402300799)]
        else:
            prev[0] = min(prev[0] + count, 10 ** 9)
            prev[1] = max(prev[1], min(last, 253402300799))
    return cleaned


class ServiceState:
    def __init__(self):
        # Pre-boot placeholder only: lifespan runs boot()
        # (which fail-closes registration via sanitize_controls
        # when no explicit stored true exists) before serving.
        self.controls = Controls(registration=settings.register_enabled)
        self.pending = {}
        # count() runs on the event loop, flush() on executor
        # threads (persist timer + overview): without a lock a
        # count landing mid-flush was either lost by the clear()
        # or raised "dictionary changed size", and two flushes
        # racing double-counted the same chunk.
        self._pending_lock = threading.Lock()
        self._flush_lock = threading.Lock()
        self.hits = {}
        self.checks = {}
        self.started = int(time.time())
        self.version = 0
        # Digests of logged-out tokens still inside their JWT lifetime;
        # middleware checks this set, boot reloads it from the table.
        self.revoked_tokens = set()
        self._last_session_prune = 0.0
        self._last_persist_warn = 0.0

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

    def retry_after(self, key, limit):
        """Seconds until the oldest hit in a full bucket ages out.

        429s used to carry a flat Retry-After: 60 (or none at all
        on resolve/prefetch), so the client told the user to wait
        a minute for a bucket that freed in two seconds -- or gave
        no wait at all and the retry hammered the same bucket."""
        hits = self.hits.get(key)
        if not hits or len(hits) < limit:
            return 1
        wait = hits[0] + 60 - time.monotonic()
        return max(1, min(60, int(wait) + 1))

    def count(self, request, code):
        day = today()
        with self._pending_lock:
            row = self.pending.setdefault(
                day, {'total':0, 'errors':0, 'failures':{}})
            row['total'] += 1
            # 404/405 are scanner/probe noise on unmatched routes,
            # not service errors: counting them buried real failures
            # (401/502/500) in the overview error totals. They still
            # count toward total requests.
            if code >= 400 and code not in (404, 405):
                row['errors'] += 1
                template = getattr(request.scope.get('route'),
                                   'path', '/v1/*')
                key = f'{code} {template}'
                item = row['failures'].setdefault(key, [0,0])
                item[0] += 1
                item[1] = int(time.time())

    def flush(self):
        with self._flush_lock:
            self._flush_locked()

    def _flush_locked(self):
        # Swap the pending dict out first: counts landing during
        # the SQLite write go into the fresh dict, never into a
        # chunk that is about to be cleared (lost) or already
        # committed (double-counted on the next flush).
        with self._pending_lock:
            pending, self.pending = self.pending, {}
        if not pending:
            return
        try:
            self._write_pending(pending)
        except Exception:
            # Put the chunk back so a transient DB failure does
            # not silently drop the counts; merge, since new
            # counts may have landed meanwhile.
            with self._pending_lock:
                for day, chunk in pending.items():
                    row = self.pending.setdefault(
                        day, {'total':0, 'errors':0, 'failures':{}})
                    row['total'] += chunk['total']
                    row['errors'] += chunk['errors']
                    for key, (amount, last) in chunk['failures'].items():
                        item = row['failures'].setdefault(key, [0,0])
                        item[0] += amount
                        item[1] = max(item[1], last)
            raise

    def _write_pending(self, pending):
        with SessionLocal() as db:
            for day, chunk in pending.items():
                row = db.get(Traffic, day)
                if row is None:
                    row = Traffic(day=day,total=0,errors=0,failures={})
                    db.add(row)
                # NULL totals from a hand-edited row crashed every
                # flush the same way malformed failures did.
                row.total = (row.total or 0) + chunk['total']
                row.errors = (row.errors or 0) + chunk['errors']
                failures = sanitize_failures(row.failures)
                for key, (amount, last) in chunk['failures'].items():
                    failures[key] = [failures.get(key,[0])[0]+amount, last]
                row.failures = failures
            db.execute(delete(Traffic).where(Traffic.day < (datetime.now(LOCAL).date()-timedelta(days=30)).isoformat()))
            db.commit()

    def prune_sessions(self):
        """Drop expired token/admin sessions and rebuild the
        in-memory revoked set. Boot was the only prune point, so a
        long-running process accumulated every logout digest (and
        its row) for the token's whole 14-day life and beyond."""
        now = int(time.time())
        # Under the auth lock, the same lock logout/issuance hold
        # while mutating revoked_tokens: rebuilding the set from
        # the DB and assigning it wholesale used to resurrect a
        # token whose logout landed between the DB read and the
        # assignment (its digest was added to the old set, then
        # the assignment replaced that set without it).
        with AUTH_WRITE_LOCK:
            with SessionLocal() as db:
                db.execute(delete(AdminSession).where(
                    AdminSession.expires <= now))
                db.execute(delete(TokenSession).where(
                    TokenSession.expires <= now))
                revoked = {r.digest for r in db.scalars(
                    select(TokenSession).where(
                        TokenSession.revoked.is_(True)))}
                db.commit()
            self.revoked_tokens = revoked

    async def persist_metrics(self):
        while True:
            await asyncio.sleep(30)
            try:
                # flush() is sync SQLite; on the event loop a locked
                # database stalled every request for the busy timeout.
                await asyncio.to_thread(self.flush)
                if time.monotonic() - self._last_session_prune >= 3600:
                    self._last_session_prune = time.monotonic()
                    await asyncio.to_thread(self.prune_sessions)
            except Exception:
                # Throttled, with the traceback: the bare warning
                # every 30s said neither why nor how long, and
                # flooded docker logs during a DB outage.
                if time.monotonic() - self._last_persist_warn >= 3600:
                    self._last_persist_warn = time.monotonic()
                    logging.getLogger('imun.ops').warning(
                        'traffic/session persist failed', exc_info=True)


runtime = ServiceState()
