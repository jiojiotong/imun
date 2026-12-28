"""Operator routes. The normal App access token never grants admin access."""
import hashlib
import logging
import os
import re
import threading
from typing import Annotated
from .ops import ProbeRecord
from pydantic import ValidationError
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import secrets
import sqlite3
import stat as _stat
import time
from urllib.parse import unquote, urlsplit
from fastapi import APIRouter, Body, Depends, HTTPException, Query
from fastapi import Path as PathParam
from sqlalchemy import select, func, delete, or_, update
from sqlalchemy.orm import Session
from pydantic import BaseModel, SecretStr, Field
from .admin_auth import admin_only
from .config import settings
from . import audio_sources, playback_logs
from .audio_sources import ScriptError
from .db import AudioSource, User, Favorite, db_session, engine
from .ops import AUTH_WRITE_LOCK, LOCAL, PROVIDERS, Controls, OptionStore, Traffic, Audit, event, runtime, Revocation, sanitize_controls, sanitize_failures
from .schemas import clean_display_name
from .security import hash_password, password_has_invisible_edge
from . import catalog

log = logging.getLogger('imun.admin')
router = APIRouter(prefix='/admin/api', dependencies=[Depends(admin_only)])

# Path ids bounded to SQLite int64: bigger values 422 in validation
# instead of overflowing the driver into a 500.
IdPath = Annotated[int, PathParam(ge=1, le=2**63 - 1)]


@router.post('/accounts/{provider}/{action}')
async def platform_account(provider:str,action:str,payload:dict|None=Body(None)):
    from .platform_login import account
    return await account(provider,action,payload)


@router.get('/accounts/{provider}/recommendations')
async def platform_recommendations(provider:str):
    from .platform_login import account
    return await account(provider, 'recommendations')


def controls():
    flags = runtime.controls.model_dump()
    flags['registration'] = flags['registration'] and settings.register_enabled
    return flags


def backups():
    if not settings.database_is_sqlite or not engine.url.database or engine.url.database == ':memory:':
        return None, []
    path = Path(engine.url.database).resolve().parent/'backups'
    # Newest first by mtime, not by filename: rotation deletes
    # everything past the first ten, and name order is only
    # chronological while every file was minted by this code with
    # a correct clock -- a restored/copied backup (old name, new
    # mtime) used to be rotated out as "oldest" while genuinely
    # older files survived. A file vanishing mid-scan (rotation in
    # another window) is skipped, not a 500.
    rows = []
    for entry in path.glob('imun-*.db'):
        try:
            if entry.is_symlink() or not entry.is_file():
                continue
            stat = entry.stat()
        except OSError:
            continue
        rows.append({'name': entry.name, 'bytes': stat.st_size,
                     'at': int(stat.st_mtime), '_mtime': stat.st_mtime})
    rows.sort(key=lambda r: (r['_mtime'], r['name']), reverse=True)
    for row in rows:
        del row['_mtime']
    return path, rows


@router.get('/overview')
def overview(db: Session=Depends(db_session)):
    runtime.flush()
    now = datetime.now(LOCAL)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc).replace(tzinfo=None)
    users = db.scalar(select(func.count(User.id)))
    disabled = db.scalar(select(func.count(User.id)).where(User.is_active.is_(False)))
    new = db.scalar(select(func.count(User.id)).where(User.created_at>=midnight))
    # Known kinds only: a legacy/hand-edited kind outside the
    # five the client can favorite inflated the console total
    # under its "5 类" label with a row no surface can open.
    favorites = dict(db.execute(select(Favorite.kind,func.count(Favorite.id)).where(Favorite.kind.in_(('song','playlist','album','artist','radio'))).group_by(Favorite.kind)).all())
    # Bounded above like the logs window: a future-dated row
    # (clock skew, restored backup) fed its failures into the
    # overview error list while the 7-day chart excluded it.
    traffic = {r.day:r for r in db.scalars(select(Traffic).where(Traffic.day>=(now.date()-timedelta(days=6)).isoformat(),Traffic.day<=now.date().isoformat()))}
    seven=[]
    errors=[]
    for n in reversed(range(7)):
        day = (now.date()-timedelta(days=n)).isoformat()
        row = traffic.get(day)
        seven.append({'day':day, 'requests':(row.total or 0) if row else 0,'errors':(row.errors or 0) if row else 0})
        if row:
            for key,(count,last) in sanitize_failures(row.failures).items():
                # 404/405 are no longer counted (scanner noise);
                # filter the stored history the same way so the
                # list does not keep showing them for 30 days.
                if key.split(' ', 1)[0] in ('404', '405'):
                    continue
                errors.append({'route':key,'count':count,'at':last})
    # One entry per route across the whole window: the same route
    # failing on three days used to appear three times with
    # per-day counts, crowding distinct failures out of the top 30.
    merged_errors = {}
    for entry in errors:
        current = merged_errors.get(entry['route'])
        if current is None:
            merged_errors[entry['route']] = dict(entry)
        else:
            current['count'] += entry['count']
            current['at'] = max(current['at'], entry['at'])
    errors = list(merged_errors.values())
    recent = db.scalars(select(Audit).order_by(Audit.id.desc()).limit(30))
    path, files = backups()
    # Today's failure composition (App /v1 routes only; admin console and
    # probe-proxy traffic are never counted in Traffic). Lets the overview
    # show whether failures are unauthenticated 401s, upstream 502s, etc.
    today_row = traffic.get(now.date().isoformat())
    today_breakdown = []
    if today_row:
        # Composition by status code, aggregated across routes:
        # per-route rows made the console read "401×5、401×3" and
        # crowded other codes out of its top-4 slice. The route
        # kept is the largest contributor for that code.
        by_code = {}
        for key,(count,last) in sanitize_failures(today_row.failures).items():
            if key.split(' ', 1)[0] in ('404', '405'):
                continue
            code, _, route = key.partition(' ')
            code = int(code) if code.isdigit() else 0
            entry = by_code.get(code)
            if entry is None:
                by_code[code] = {'code':code,'route':route,
                                 'count':count,'at':last,
                                 '_route_count':count}
            else:
                entry['count'] += count
                entry['at'] = max(entry['at'], last)
                if count > entry['_route_count']:
                    entry['route'] = route
                    entry['_route_count'] = count
        today_breakdown = list(by_code.values())
        for entry in today_breakdown:
            del entry['_route_count']
        today_breakdown.sort(key=lambda e:-e['count'])
    return {'users':users,'disabled':disabled,'new':new,'favorites':favorites,
            # Counting scope, stated where the numbers are: traffic
            # only ever counted App /v1 requests (admin console and
            # probe-proxy traffic are excluded by design), errors are
            # responses >= 400 within that same scope, and favorites
            # counts rows by kind across all users.
            'counting':{'traffic':'仅 App /v1 接口请求（不含后台与探活代理）',
                        'errors':'上述范围内状态码 ≥400 的响应（不含 404/405 扫描噪声）',
                        'favorites':'全部用户的收藏行数，按类型分组',
                        'new':'今日（北京时间）新注册用户'},
            'traffic':seven,'today_error_breakdown':today_breakdown,
            'errors':sorted(errors,key=lambda e:e['at'],reverse=True)[:30],
            'settings':controls(),'registration_locked':not settings.register_enabled,
            'backup_supported':path is not None,'backups':files[:10], 'started':runtime.started,
            'cache_size':len(catalog._cache),'cache_limit':128,
            'events':[{'at':r.at,'action':r.action,'target':r.target} for r in recent],
            'providers':{p:{'probe':runtime.checks.get(p),'enabled':getattr(runtime.controls,p),
                            **catalog.mode_info(p)} for p in PROVIDERS}}


@router.get('/logs')
def logs(kind:str,day:date|None=None,page:int=Query(1,ge=1,le=100000),db:Session=Depends(db_session)):
    size=15
    if kind=='events':
        query=select(Audit)
        if day:
            start=int(datetime.combine(day,datetime.min.time(),tzinfo=LOCAL).timestamp())
            query=query.where(Audit.at>=start,Audit.at<start+86400)
        total=db.scalar(select(func.count()).select_from(query.subquery()))
        pages=max(1,(total+size-1)//size)
        page=min(page,pages)
        records=db.scalars(query.order_by(Audit.id.desc()).offset((page-1)*size).limit(size))
        items=[dict(action=x.action,target=x.target,at=x.at) for x in records]
    elif kind=='errors':
        # Traffic rows are retained 30 days; an explicit day filter
        # must reach all of them, not just the default 7-day window
        # (picking a date 10 days ago returned an empty list while
        # the row was still stored).
        if day:
            query=select(Traffic).where(Traffic.day==day.isoformat())
        else:
            # Bounded above too: a future-dated row (clock skew, a
            # restored backup) is not part of the last 7 days, and
            # the overview chart already excludes it -- the two
            # windows must describe the same period.
            today=datetime.now(LOCAL).date()
            start=(today-timedelta(days=6)).isoformat()
            query=select(Traffic).where(
                Traffic.day>=start, Traffic.day<=today.isoformat())
        rows=[dict(route=k,count=v[0],at=v[1]) for r in db.scalars(query) for k,v in sanitize_failures(r.failures).items()
              if k.split(' ', 1)[0] not in ('404', '405')]
        if not day:
            # Same cross-day merge as the overview: one row per
            # route with the window total, not one row per day.
            merged={}
            for entry in rows:
                current=merged.get(entry['route'])
                if current is None:
                    merged[entry['route']]=dict(entry)
                else:
                    current['count']+=entry['count']
                    current['at']=max(current['at'],entry['at'])
            rows=list(merged.values())
        rows.sort(key=lambda x:(x['at'],x['route']),reverse=True)
        total=len(rows)
        pages=max(1,(total+size-1)//size)
        page=min(page,pages)
        items=rows[(page-1)*size:page*size]
    else:
        raise HTTPException(422,'未知记录类型')
    # total feeds the fold-card summary （共 N 条） in the console; without
    # it the 异常接口/操作日志 summaries stayed blank forever.
    return dict(page=page,pages=pages,total=total,items=items)


@router.get('/playback-logs')
def playback_log_list(page:int=Query(1,ge=1,le=100000),db:Session=Depends(db_session)):
    data = playback_logs.recent(db,page)
    # Annotate health rows with the source's current library state: a
    # dead verdict only becomes a "建议停用" action while the source
    # still exists and is enabled. Already-disabled/deleted sources
    # keep their level for display but suggest nothing.
    ids = {h['source_managed_id'] for h in data['source_health']
           if h['source_managed_id'] is not None}
    library = {row.id: row for row in db.scalars(
        select(AudioSource).where(AudioSource.id.in_(ids)))} if ids else {}
    for health in data['source_health']:
        row = library.get(health['source_managed_id'])
        health['in_library'] = row is not None
        health['enabled'] = bool(row.enabled) if row is not None else None
        health['current_name'] = row.name if row is not None else ''
        if not health['enabled']:
            health['suggest_disable'] = False
    return data


# --- song file cache usage (local disk + NAS archive) ---
# Read-only accounting for the maintenance card. The filename shape is
# song_cache's own (platform_id_quality_digest.ext); only those files
# count as cached songs, .part downloads are reported separately and
# sidecar .json files are not songs. Directories are never created
# here: mkdir on an unmounted NAS path would silently invent a local
# folder and report a healthy-looking empty archive.

_SONG_CACHE_FILE = re.compile(
    r'^(wy|qs|tx|kg|kw|mg)_[A-Za-z0-9_-]{1,80}_'
    r'(flac24bit|flac|320k|128k)_[0-9a-f]{16}\.'
    r'(flac|mp3|m4a|aac|wav|aiff|ape|wma)$')
# Maintenance-card numbers, not playback data: five minutes of
# staleness (the card shows its 统计于 timestamp, and 刷新 forces a
# rescan) in exchange for not re-walking the NAS relay mount every
# minute the console happens to re-render.
_SONG_CACHE_TTL = 300
_song_cache_usage_lock = threading.Lock()
_song_cache_usage_cache = {'key': None, 'at': 0.0, 'value': None,
                           'seq': 0, 'next_seq': 0, 'inflight': None,
                           'inflight_explicit': False}


def _scan_song_cache_dir(path):
    usage = {'configured': bool(path and path.strip()), 'available': False,
             'files': None, 'bytes': None,
             'partial_files': 0, 'partial_bytes': 0}
    if not usage['configured']:
        return usage
    files = total = partial_files = partial_bytes = 0
    seen_inodes = set()
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                # Name first, stat second: on the NAS CIFS relay
                # every stat is a round trip, and the directory
                # holds a sidecar .json per song plus unrelated
                # files that never count. Those used to pay
                # is_file()+stat() each before the name check
                # discarded them. A counted name pays one lstat,
                # whose mode also rejects symlinks/directories
                # exactly as is_file(follow_symlinks=False) did.
                song = _SONG_CACHE_FILE.match(entry.name)
                if not song and not entry.name.endswith('.part'):
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if not _stat.S_ISREG(info.st_mode):
                    continue
                if song and info.st_size > 0:
                    # Zero-byte names are torn leftovers lookup
                    # never serves; counting them as cached songs
                    # overstated the archive on the card.
                    # Alias hardlinks share one inode: counting
                    # every name overstated usage (and the cap
                    # percentage) against prune's own accounting,
                    # which counts each inode once.
                    inode = (getattr(info, 'st_dev', 0),
                             getattr(info, 'st_ino', None)
                             or entry.name)
                    if inode in seen_inodes:
                        continue
                    seen_inodes.add(inode)
                    files += 1
                    total += info.st_size
                else:
                    partial_files += 1
                    partial_bytes += info.st_size
    except OSError:
        # Missing/unmounted/unreadable: numbers unknown, not zero.
        return usage
    usage.update(available=True, files=files, bytes=total,
                 partial_files=partial_files, partial_bytes=partial_bytes)
    return usage


def _refresh_song_cache_usage_bg(done):
    try:
        song_cache_usage(refresh=True)
    except Exception:
        # The stale value stays on the card; the next mount past
        # the TTL retries. A background accounting scan must never
        # take a console request down with it.
        log.warning('song-cache usage background refresh failed',
                    exc_info=True)
    finally:
        with _song_cache_usage_lock:
            if _song_cache_usage_cache['inflight'] is done:
                _song_cache_usage_cache['inflight'] = None
                _song_cache_usage_cache['inflight_explicit'] = False
        done.set()


def song_cache_usage(refresh=False):
    key = (settings.song_cache_dir, settings.song_cache_nas_dir,
           settings.song_cache_max_bytes)
    waited_explicit = False
    wait_started = 0.0
    while True:
        spawn = wait_for = None
        with _song_cache_usage_lock:
            cached = _song_cache_usage_cache
            same_key = cached['key'] == key and cached['value'] is not None
            if waited_explicit and same_key \
                    and cached['at'] > wait_started:
                # The explicit scan we waited on just landed;
                # returning it is the coalescing, rescanning
                # here would defeat it. The timestamp check
                # matters when that scan FAILED: the stale value
                # is still there, and returning it presented
                # old numbers as the fresh explicit refresh.
                return cached['value']
            if (not refresh and same_key
                    and time.monotonic() - cached['at'] < _SONG_CACHE_TTL):
                return cached['value']
            if not refresh and same_key:
                # Stale-while-revalidate: every settings re-render
                # re-mounts this card (each source disable in the
                # playback-log card refreshes the whole tab), so an
                # expired TTL used to put a full NAS directory walk
                # -- stat per file over the CIFS relay, competing
                # with download/sync IO on the same mount -- on the
                # request path, and every mount during that walk
                # started ANOTHER walk (production 2026-12-20:
                # 9.9s request, 7 similar suppressed). Serve the
                # stale numbers (timestamp shown on the card) and
                # let one background thread rescan.
                stale = cached['value']
                if cached['inflight'] is None:
                    spawn = threading.Event()
                    cached['inflight'] = spawn
                if spawn is None:
                    return stale
            elif cached['inflight'] is not None and (
                    not refresh or cached['inflight_explicit']):
                # Cold cache, or a second explicit refresh while
                # one is already walking the NAS: share that
                # scan instead of stampeding the relay mount
                # with a parallel walk per click/window.
                wait_for = cached['inflight']
                waited_explicit = bool(
                    refresh and cached['inflight_explicit'])
                wait_started = time.monotonic()
            else:
                wait_for = None
                # Generation of this scan: a slow older scan
                # finishing after a newer one must not overwrite
                # its result with stale numbers stamped as fresh.
                # An explicit refresh always scans (the admin
                # clicked 刷新 and waits for fresh numbers); it
                # still registers as in-flight so plain mounts
                # share/stale-serve instead of piling on.
                cached['next_seq'] += 1
                seq = cached['next_seq']
                mine = threading.Event()
                cached['inflight'] = mine
                cached['inflight_explicit'] = bool(refresh)
        if spawn is not None:
            try:
                threading.Thread(
                    target=_refresh_song_cache_usage_bg, args=(spawn,),
                    name='song-cache-usage-refresh', daemon=True).start()
            except Exception:
                with _song_cache_usage_lock:
                    if _song_cache_usage_cache['inflight'] is spawn:
                        _song_cache_usage_cache['inflight'] = None
                        _song_cache_usage_cache['inflight_explicit'] = False
                spawn.set()
                log.warning('song-cache usage refresh thread failed',
                            exc_info=True)
            return stale
        if wait_for is not None:
            wait_for.wait()
            continue
        break
    # Scanning the NAS walks a slow relay; it runs outside the lock
    # (and, as a sync route, in the threadpool) so a hung mount can
    # never stall the rest of the console.
    try:
        local = _scan_song_cache_dir(settings.song_cache_dir)
        cap = settings.song_cache_max_bytes
        local['cap_bytes'] = cap
        local['used_percent'] = (round(100 * local['bytes'] / cap, 1)
                                 if cap > 0 and local['bytes'] is not None else None)
        # NAS dir aliasing the local dir (song_cache treats it
        # as unconfigured there): scanning it again reported the
        # same files as a healthy archive copy that does not
        # exist -- exactly the misconfiguration prune spares.
        nas_dir = settings.song_cache_nas_dir
        if nas_dir and nas_dir.strip():
            try:
                if os.path.realpath(nas_dir) == os.path.realpath(
                        settings.song_cache_dir):
                    nas_dir = ''
            except OSError:
                pass
        value = {'local': local,
                 'nas': _scan_song_cache_dir(nas_dir),
                 'at': int(time.time())}
        with _song_cache_usage_lock:
            if seq >= _song_cache_usage_cache['seq']:
                _song_cache_usage_cache.update(
                    key=key, at=time.monotonic(), value=value, seq=seq)
            elif _song_cache_usage_cache['value'] is not None:
                return _song_cache_usage_cache['value']
        return value
    finally:
        with _song_cache_usage_lock:
            if _song_cache_usage_cache['inflight'] is mine:
                _song_cache_usage_cache['inflight'] = None
                _song_cache_usage_cache['inflight_explicit'] = False
        mine.set()


@router.get('/song-cache')
def song_cache(refresh:bool=False):
    return song_cache_usage(refresh=refresh)


@router.get('/users')
def users(q:str=Query('',max_length=120),page:int=Query(1,ge=1,le=100000),db:Session=Depends(db_session)):
    # Search covers the display name as well as the email: users
    # register with a name and the console only ever showed the
    # email, so finding the person who says "我是小明" meant
    # paging the whole list. SQLite LIKE folds ASCII only, so a
    # non-ASCII query (a Chinese name, an accented email typed
    # lowercase against a legacy uppercase row) is matched in
    # Python over id/email/name; ASCII queries stay on the
    # indexed SQL path.
    needle=q.strip().lower()
    if needle and not needle.isascii():
        matched=[uid for uid,email,name in db.execute(
            select(User.id,User.email,User.display_name)
            .order_by(User.id.desc()))
            if needle in (email or '').lower()
            or needle in (name or '').lower()]
        total=len(matched)
        page=min(page,max(1,(total+19)//20))
        page_ids=matched[(page-1)*20:page*20]
        match=User.id.in_(page_ids)
    else:
        match=or_(User.email.contains(needle,autoescape=True),
                  User.display_name.contains(needle,autoescape=True))
        total=db.scalar(select(func.count(User.id)).where(match))
        page=min(page,max(1,(total+19)//20))
        page_ids=None
    counts=select(func.count(Favorite.id)).where(Favorite.user_id==User.id).scalar_subquery()
    query=select(User,counts).where(match).order_by(User.id.desc())
    if page_ids is None:
        query=query.limit(20).offset((page-1)*20)
    records=db.execute(query)
    return {'total':total,'page':page,'items':[{'id':u.id,'email':u.email,'active':u.is_active,
            'display_name':clean_display_name(u.display_name or ''),
            # A legacy row can carry a NULL created_at (the column
            # predates its NOT NULL): isoformat on None 500ed the
            # whole user list. Empty reads as unknown in the UI.
            'since':(u.created_at.isoformat()+'Z') if u.created_at else '',
            'favorites':count,
            # Optimistic-lock token for password reset: changes
            # whenever the password does, reveals nothing about it.
            'password_version':hashlib.sha256(
                u.password_hash.encode()).hexdigest()[:16]}
            for u,count in records]}


class UserState(BaseModel, extra='forbid'):
    active: bool = Field(strict=True)
    # What the console window saw when it rendered the toggle: a
    # stale window must not re-disable a user another window just
    # re-enabled (settings saves already carry this guard; the
    # user/source toggles did not).
    expected_active: bool | None = Field(default=None, strict=True)


class PasswordReset(BaseModel, extra='forbid'):
    password: SecretStr = Field(min_length=10, max_length=128)
    # password_version the console window saw: two windows
    # resetting the same user used to both return ok with only
    # the last password surviving, so the first admin handed out
    # a password that no longer worked.
    expected_password_version: str | None = Field(
        default=None, max_length=64)


def get_user(db,uid):
    u=db.get(User,uid)
    if not u:
        raise HTTPException(404,'找不到用户')
    return u


@router.post('/users/{uid}/state')
def user_state(uid:IdPath, value:UserState, db:Session=Depends(db_session)):
    with AUTH_WRITE_LOCK:
        return _user_state(uid, value, db)


def _user_state(uid, value, db):
    u=db.get(User,uid,populate_existing=True)
    if not u:
        raise HTTPException(404,'找不到用户')
    if (value.expected_active is not None
            and u.is_active != value.expected_active):
        raise HTTPException(409,'用户状态已被其他窗口修改，请刷新后重新确认')
    if u.is_active != value.active:
        u.is_active=value.active
        if not u.is_active:
            # Invalidate existing logins even after the user is re-enabled.
            db.merge(Revocation(user_id=uid, changed=secrets.token_hex(16)))
        event(db,'启用账号' if u.is_active else '禁用账号',f'用户 #{uid}')
        db.commit()
        log.info('admin set user %s active=%s', uid, u.is_active)
    elif not value.active and db.get(Revocation, uid) is None:
        # Already disabled without a revocation row (hand-edited
        # is_active, a restore that kept users but not login
        # versions): this disable was a no-op, so re-enabling
        # later revived every token issued before the disable.
        # Stamp the revocation the transition would have.
        db.merge(Revocation(user_id=uid, changed=secrets.token_hex(16)))
        event(db,'禁用账号',f'用户 #{uid}')
        db.commit()
        log.info('admin set user %s active=%s', uid, u.is_active)
    return {'ok':True}


@router.post('/users/{uid}/password')
def reset(uid:IdPath,value:PasswordReset,db:Session=Depends(db_session)):
    u=get_user(db,uid)
    if value.password.get_secret_value() != value.password.get_secret_value().strip() \
            or password_has_invisible_edge(value.password.get_secret_value()):
        # The hash keeps the spaces/invisible edge but the user
        # will type the password without them and never get in.
        raise HTTPException(422,'密码不要带首尾空格或不可见字符')
    if len(value.password.get_secret_value())<10:
        raise HTTPException(422,'密码至少 10 位')
    new_hash=hash_password(value.password.get_secret_value())
    with AUTH_WRITE_LOCK:
        # Serialized with the user's own password change / login
        # issuance: whichever commit lands last is the password,
        # and no token is minted against the overwritten hash.
        u=db.get(User,uid,populate_existing=True)
        if not u:
            raise HTTPException(404,'找不到用户')
        if (value.expected_password_version is not None
                and value.expected_password_version != hashlib.sha256(
                    u.password_hash.encode()).hexdigest()[:16]):
            raise HTTPException(
                409, '该用户密码已被其他窗口修改，请刷新后重新确认')
        u.password_hash=new_hash
        event(db,'重置密码',f'用户 #{uid}')
        db.commit()
    log.info('admin reset password for user %s', uid)
    return {'ok':True}


class SettingsPatch(BaseModel, extra='forbid'):
    changes: dict
    expected: dict


# Settings save is check-then-write against shared runtime state:
# two console windows (or a double-submit) racing it could both pass
# the optimistic-lock comparison against the same stale snapshot and
# the second silently overwrite the first. The whole read-compare-
# write-apply sequence runs under one lock, and the comparison base
# is re-read from the database inside it.
_settings_lock = threading.Lock()


@router.post('/settings')
def save(patch:SettingsPatch,db:Session=Depends(db_session)):
    with _settings_lock:
        return _save_settings(patch,db)


def _save_settings(patch,db):
    # Validate everything against the effective (stored) controls
    # BEFORE any side effect. Adoption of stored values that drifted
    # from runtime used to happen first -- bumping the catalog
    # version, clearing caches and dropping probe verdicts -- even
    # when the patch then failed validation or the optimistic-lock
    # comparison, so a rejected save still changed live state.
    row=db.get(OptionStore,1)
    # A deleted controls row is a lost stored row, not a
    # reason to fall back to runtime (dig round 8): runtime
    # may still carry registration=True from boot, and
    # saving any other setting then wrote it back,
    # resurrecting public registration. sanitize_controls
    # (None) fail-closes registration like every other
    # lost-row path.
    stored=sanitize_controls(
        row.value if row is not None else None,
        registration_default=settings.register_enabled)
    effective=stored
    current=effective.model_dump()
    current['registration']=current['registration'] and settings.register_enabled
    updates=patch.changes
    if row is None and updates.get('registration') is False \
            and patch.expected.get('registration') is True:
        # Explicitly closing registration against a lost row:
        # the page read runtime's True, the stored truth is
        # already fail-closed False. Accept the close (the
        # written value is False either way) instead of a
        # stale-page 409 for doing the safe thing.
        current['registration']=True
    if not updates or updates.keys()!=patch.expected.keys() or not updates.keys()<=current.keys():
        raise HTTPException(422,'请刷新页面后重新提交修改项')
    for key,old in patch.expected.items():
        # A wrong-typed expected value (300.0 for an int field,
        # true for a number) is a malformed submission, not proof
        # another window changed the setting: say which it is,
        # like the changes-side type check below.
        if type(old)!=type(current[key]):
            raise HTTPException(422,'设置类型不正确，请刷新页面后重新提交')
        if old!=current[key]:
            raise HTTPException(409,'其他窗口已修改这项设置，请刷新后重新确认')
    # A wrong-typed value is not "out of range": say which it is,
    # or the admin retypes the same string into a numeric field.
    for key,item in updates.items():
        if type(item)!=type(current[key]):
            raise HTTPException(422,'设置类型不正确，请刷新页面后重新提交')
    try:
        value=Controls.model_validate({**effective.model_dump(),**updates})
    except ValidationError as exc:
        if any(e.get('type','').endswith('_type')
               for e in exc.errors()):
            raise HTTPException(422,'设置类型不正确，请刷新页面后重新提交')
        raise HTTPException(422,'设置超出允许范围，请检查输入')
    if updates.get('registration') and not settings.register_enabled:
        raise HTTPException(409,'服务器配置已锁定注册开关')
    # Platform pair validation runs even for a no-op save: a
    # single-key submission equal to the current value used to
    # return ok through the no-op shortcut, bypassing the
    # submit-both-keys rule every real change must obey.
    invalidate=[]
    for name in PROVIDERS:
        keys={name,name+'_licensed'}
        if not keys.intersection(updates):
            continue
        if not keys<=updates.keys():
            raise HTTPException(422,'请同时提交平台状态和目录模式')
        # Availability only gates turning licensed mode on (or
        # re-enabling a provider already in licensed mode). It
        # used to gate every save carrying the flag, so once the
        # export expired the provider could not even be paused
        # without also unchecking licensed in the same save.
        turning_on=(updates[name+'_licensed']
                    and not current[name+'_licensed']) or (
                    updates[name] and not current[name]
                    and getattr(value,name+'_licensed'))
        if turning_on and not catalog.mode_info(name)['available']:
            raise HTTPException(409,'尚未配置有效的合作目录')
        if any(updates[k]!=current[k] for k in keys):
            invalidate.append(name)
    # Validation passed; now adopt drifted stored values. Adoption
    # is a settings change like any other: cached catalog answers
    # and probe verdicts from the old controls must not outlive it.
    adopted=False
    if stored!=runtime.controls:
        log.warning('stored controls differ from runtime; '
                    'adopting stored values on settings save')
        changed=[name for name in PROVIDERS if any(
            getattr(stored,k)!=getattr(runtime.controls,k)
            for k in (name,name+'_licensed'))]
        # Adoption is a provider-mode change like a real save:
        # the stored probe verdict described the old mode, and
        # popping only the in-memory copy let boot reload it
        # from the table after the next restart.
        for name in changed:
            db.execute(delete(ProbeRecord).where(ProbeRecord.name==name))
        if changed:
            db.commit()
        runtime.controls=stored
        runtime.version+=1
        catalog._cache.clear()
        catalog.reset_search_state()
        for name in changed:
            runtime.checks.pop(name,None)
        adopted=True
    # Compare against the effective stored values, not the
    # masked current view: with registration locked by server
    # config, current reads False while the stored flag is
    # still True, and saving registration=False compared equal
    # to current and persisted nothing -- unlocking the config
    # later sprang registration back open against the save.
    if all(updates[k]==getattr(effective,k) for k in updates):
        # Nothing actually changes beyond any adoption above: do
        # not bump the catalog version again, clear the cache or
        # write an audit event for a save that saved nothing.
        return controls() if adopted else current
    for name in invalidate:
        db.execute(delete(ProbeRecord).where(ProbeRecord.name==name))
    db.merge(OptionStore(id=1,value=value.model_dump()))
    event(db,'更新服务设置',', '.join(k for k,v in effective.model_dump().items() if v!=getattr(value,k))[:110])
    db.commit()
    for name in invalidate:
        runtime.checks.pop(name,None)
    runtime.controls=value
    runtime.version+=1
    catalog._cache.clear()
    catalog.reset_search_state()
    log.info('admin settings saved keys=%s', ','.join(sorted(updates)))
    return controls()


@router.post('/providers/{name}/check')
async def probe(name:str,db:Session=Depends(db_session)):
    if name not in PROVIDERS:
        raise HTTPException(404,'未知平台')
    import asyncio
    # No runtime.available() gate: the admin tests a provider
    # precisely while it is paused, before re-enabling it. The
    # check only reads the catalog backend; it does not serve it.
    version=runtime.version
    started=time.monotonic()
    result={'ok':False,'count':0,'licensed':getattr(runtime.controls,name+'_licensed')}
    rows=None
    samples=[]
    async def check(adapter,item):
        try:
            detail=await adapter.playlist(item.id)
            if detail.id==item.id and detail.provider==name:
                return sum(t.kind=='song' and bool(t.id) for t in detail.items)
        except Exception:
            # Counted as a failed sample for the admin; the reason
            # belongs in the log or a broken provider is undiagnosable.
            log.warning('provider check detail failed provider=%s id=%s',
                        name, item.id, exc_info=True)
        return -1
    try:
        async with asyncio.timeout(18):
            adapter=catalog.backend(name)
            rows=await adapter.playlists(5)
            result['count']=len(rows)
            samples=await asyncio.gather(*(check(adapter,item) for item in rows[:3]))
    except Exception:
        log.warning('provider check failed provider=%s', name,
                    exc_info=True)
    good=sum(n>0 for n in samples)
    status='failed'
    if good:
        status='ok' if good==len(samples) else 'partial'
    elif 0 in samples or rows==[]:
        status='empty'
    message=(f'抽查 {len(samples)} 张，{good} 张可读，{samples.count(0)} 张为空，{samples.count(-1)} 张失败'
             if samples else '歌单列表为空' if status=='empty' else '目录请求失败或超时，请重试')
    if version!=runtime.version:
        raise HTTPException(409,'检测期间设置或缓存发生变化，请重新检测')
    result.update(ok=status=='ok',status=status,detail=message,at=int(time.time()),
                  ms=round(1000*(time.monotonic()-started)))
    def persist():
        # Recheck the version under the settings lock at write
        # time: the check above races a settings save landing
        # between it and this thread's merge, which deleted the
        # probe record and dropped the verdict -- the stale
        # persist then resurrected both. Settings saves hold the
        # same lock for their whole read-compare-write-apply.
        from .db import SessionLocal
        with _settings_lock:
            if version!=runtime.version:
                return False
            with SessionLocal() as session:
                session.merge(ProbeRecord(name=name,result=result))
                event(session,{'ok':'目录测试通过','partial':'目录部分异常','empty':'目录数据为空','failed':'目录测试失败'}[status],name)
                session.commit()
            runtime.checks[name]=result
            return True
    if not await asyncio.to_thread(persist):
        raise HTTPException(409,'检测期间设置或缓存发生变化，请重新检测')
    return result


@router.post('/cache')
def clear_cache(db:Session=Depends(db_session)):
    # Same lock as settings save / probe persist: the version bump
    # must not slip between a probe's version recheck and its
    # write, or the stale verdict resurrects after the clear.
    with _settings_lock:
        n=len(catalog._cache)
        runtime.version+=1
        catalog._cache.clear()
        catalog.reset_search_state()
        event(db,'清空目录响应缓存',f'{n} 条')
        db.commit()
        return {'count':n}


_backup_lock=threading.Lock()


@router.post('/backup')
def backup(db:Session=Depends(db_session)):
    # The once-a-minute check reads the backup folder: concurrent
    # clicks all passed it and wrote three backups in one second,
    # rotating real history out.
    with _backup_lock:
        return _backup(db)


def _backup(db):
    folder, files=backups()
    if folder is None:
        raise HTTPException(409,'当前数据库请用托管服务备份')
    age = time.time() - files[0]['at'] if files else None
    if age is not None and 0 <= age < 60:
        # A future-dated newest backup (clock skew, restored
        # copy) used to satisfy age < 60 for as long as it was
        # ahead of the clock, blocking every backup meanwhile.
        raise HTTPException(429,'每分钟可执行一次备份',headers={
            'Retry-After':str(max(1,int(60-age)+1))})
    folder.mkdir(mode=0o700,exist_ok=True)
    # A crashed backup leaves its .tmp behind: a full database
    # copy from before the session scrub, invisible to the
    # backup list/rotation (which only glob imun-*.db) and
    # kept forever. Sweep stale ones; a fresh tmp may belong
    # to another process mid-backup and stays.
    for stale in folder.glob('imun-*.db.tmp'):
        try:
            if stale.is_symlink() or \
                    stale.stat().st_mtime < time.time() - 3600:
                stale.unlink(missing_ok=True)
        except OSError:
            continue
    for _ in range(5):
        label='imun-'+datetime.now(LOCAL).strftime('%Y%m%d-%H%M%S')+'-'+secrets.token_hex(3)+'.db'
        tmp=folder/(label+'.tmp')
        try:
            tmp.touch(mode=0o600,exist_ok=False)
            break
        except FileExistsError:
            continue
    else:
        raise HTTPException(409,'备份文件名冲突，请重试')
    try:
        with sqlite3.connect(engine.url.database) as source, sqlite3.connect(tmp) as dest:
            source.backup(dest)
            if dest.execute('pragma integrity_check').fetchone()!=('ok',):
                raise HTTPException(500,'备份完整性检查失败')
            tables={row[0] for row in dest.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            if 'imun_admin_sessions' in tables:
                dest.execute('DELETE FROM imun_admin_sessions')
            if 'imun_operator' in tables:
                dest.execute("UPDATE imun_operator SET activation_digest='',valid_until=0")
            dest.commit()
            # DELETE alone leaves the scrubbed session digests
            # readable in freelist pages of the backup file;
            # VACUUM rewrites it without them. (An older
            # database missing those tables also used to fail
            # the whole backup on the DELETE.)
            dest.execute('VACUUM')
            if dest.execute('pragma integrity_check').fetchone()!=('ok',):
                raise HTTPException(500,'备份完整性检查失败')
        dest.close()
        source.close()
        tmp.replace(folder/label)
        for old in files[9:]:
            # -wal/-shm siblings rotate with their backup
            # (dig round 8): left behind, they outlived the
            # rotation forever and a later same-name restore
            # could pair a stale WAL with a newer file.
            for suffix in ('','-wal','-shm'):
                (folder/(old['name']+suffix)).unlink(
                    missing_ok=True)
        event(db,'完成数据库备份',label)
        db.commit()
        return {'file':label}
    finally:
        for suffix in ('','-wal','-shm'):
            Path(str(tmp)+suffix).unlink(missing_ok=True)


@router.get('/library')
def browse_library(kind:str='song',provider:str='',q:str=Query('',max_length=100),page:int=Query(1,ge=1,le=100000)):
    if kind not in ('song','playlist') or (provider and provider not in PROVIDERS):
        raise HTTPException(422,'请选择歌曲或歌单及有效来源')
    return catalog.library.matches(provider,kind,q.strip(),15,(page-1)*15,True)


# --- LX audio sources (admin-managed, synced to logged-in clients) ---
# The server only stores scripts; it never executes them and never logs
# script content. Audit entries carry only the action and source id/name.

class AudioSourceCreate(BaseModel, extra='forbid'):
    name: str | None = Field(default=None, max_length=200)
    # 5MB of UTF-8 is at most 5M characters; the byte cap is
    # still enforced in validate_script. Without a schema cap
    # a 16MB envelope of script text was fully parsed first.
    script: str = Field(max_length=5 * 1024 * 1024)
    enabled: bool = Field(default=True, strict=True)


class AudioSourceUpdate(BaseModel, extra='forbid'):
    name: str | None = Field(default=None, max_length=200)
    script: str | None = Field(default=None,
                               max_length=5 * 1024 * 1024)
    enabled: bool | None = Field(default=None, strict=True)
    # updated_at the edit dialog was opened from: saving a stale
    # dialog must not silently overwrite a newer edit/toggle.
    expected_updated_at: str | None = Field(default=None, max_length=64)


class AudioSourceState(BaseModel, extra='forbid'):
    enabled: bool = Field(strict=True)
    expected_enabled: bool | None = Field(default=None, strict=True)


class AudioSourceImport(BaseModel, extra='forbid'):
    url: str = Field(max_length=2048)
    enabled: bool = Field(default=True, strict=True)


class AudioSourceTest(BaseModel, extra='forbid'):
    script: str = Field(max_length=5 * 1024 * 1024)


class AudioSourceRepoList(BaseModel, extra='forbid'):
    # A GitHub repository address, or an https script direct link.
    repo: str = Field(max_length=2048)


class AudioSourceProbePrepare(BaseModel, extra='forbid'):
    url: str | None = Field(default=None, max_length=2048)
    script: str | None = Field(default=None,
                               max_length=5 * 1024 * 1024)
    name: str | None = Field(default=None, max_length=200)


class AudioSourceProbeConfirm(BaseModel, extra='forbid'):
    token: str = Field(max_length=128)
    enabled: bool = Field(default=True, strict=True)
    status: str = Field(max_length=16)
    force: bool = Field(default=False, strict=True)
    # Declared capabilities observed by the probe sandbox; sanitized
    # server-side (whitelists in audio_sources). Typed as object so a
    # malformed/forged value is dropped to unknown, not a 422 that would
    # block an otherwise verified import.
    capabilities: object | None = None


class AudioSourceProbeRequest(BaseModel, extra='forbid'):
    url: str = Field(max_length=4096)
    method: str = Field(default='GET', max_length=16)
    headers: dict = Field(default_factory=dict)
    body: object | None = None
    # Binary lx.request bodies from the browser sandbox: a
    # Uint8Array JSON-serializes to {"0":...}, so the worker
    # sends base64 and the server decodes to real bytes.
    body_base64: str | None = Field(default=None, max_length=400_000)
    form: dict | None = None
    form_data: object | None = None
    binary: bool = Field(default=False, strict=True)
    timeout_ms: int = Field(default=0, ge=0, le=120_000, strict=True)


class AudioSourceProbeMedia(BaseModel, extra='forbid'):
    url: str = Field(max_length=4096)
    duration_ms: int = Field(default=0, ge=0, le=86_400_000,
                             strict=True)


class EmptyBody(BaseModel, extra='forbid'):
    pass


class AudioSourceDelete(EmptyBody):
    expected_updated_at: str | None = Field(default=None, max_length=64)


def get_source(db, source_id):
    source = db.get(AudioSource, source_id)
    if source is None:
        raise HTTPException(404, '音源不存在')
    return source


def _check_source_fresh(source, expected_updated_at):
    if (expected_updated_at is not None
            and expected_updated_at
            != source.updated_at.isoformat() + 'Z'):
        raise HTTPException(
            409, '音源已被其他窗口修改，请刷新后重新确认')


def _source_event(db, action, source):
    event(db, action, f'音源 #{source.id} {source.name}'[:120])
    log.info('admin audio-source write action=%s id=%s', action, source.id)


def _drop_resolved(source_id, script=None):
    """Drop this source's cached resolved addresses (30-min TTL).

    Disabling, replacing the script, or deleting a source used to
    leave its already-resolved addresses serving until expiry, so
    the admin action looked ineffective. Evicting here keeps the
    resolve hit path DB-free. Lazy import: resolve is the heavier
    module and admin loads first in main. ``script`` is the script
    being retired: its hash tombstones the resolved cache briefly,
    so a race that was already in flight when the admin acted
    cannot re-store the retired script's address afterwards."""
    from . import resolve
    digest = (audio_sources.script_sha256(script)
              if script is not None else None)
    resolve.evict_resolved_for_source(source_id, digest)


def _seed_source_update(source, fetched_from_url):
    """Seed/wake auto-update state after an import or edit.

    A brand-new row had no state entry, so its first check
    waited on other sources' due times; a same-name upgrade
    kept the old failure backoff (up to 24h) against a URL
    that may have just changed (dig round 8). Best-effort:
    seeding never fails the admin write."""
    if not (source.source_url or "").strip():
        return
    try:
        from . import source_updates
        source_updates.seed_imported(
            source.id, script=source.script,
            source_url=source.source_url,
            version=source.version or "",
            fetched_from_url=fetched_from_url,
            enabled=bool(source.enabled))
    except Exception:
        log.warning("seed source update failed id=%s",
                    source.id, exc_info=True)


def _mark_source_due(source):
    """Newly enabled source with a URL is due its first update
    check now (source_updates.mark_due_now wakes the loop)."""
    if source.enabled and (source.source_url or "").strip():
        try:
            from . import source_updates
            source_updates.mark_due_now(source.id)
        except Exception:
            log.warning("mark source due failed id=%s",
                        source.id, exc_info=True)


# Audio-source writes are check-then-write (duplicate name/script,
# same-name upgrade, edit-vs-toggle) from the sync threadpool with
# no unique constraint behind them: two concurrent imports of the
# same script both passed the duplicate check and stored two rows,
# and an edit dialog's stale enabled flag could overwrite a toggle
# that landed while it was open. Serialize the writes process-wide
# (single worker by design), like main._write_lock for playlists.
_source_write_lock = threading.RLock()


def _serialized_source_write(fn):
    import functools

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with _source_write_lock:
            return fn(*args, **kwargs)
    return wrapper


def _validated(script, name=None, fallback_name=None):
    try:
        return audio_sources.validate_script(script, name=name, fallback_name=fallback_name)
    except ScriptError as exc:
        raise exc.http()


def _reject_duplicate(db, script, name, version, exclude_id=None,
                      check_script=True):
    """Same script bytes, or same name+version, is already in the library.

    Importing it again would sync two copies to the App; updating an
    existing source goes through its edit action instead. The edit
    action passes exclude_id so a source never duplicates itself."""
    for row in db.scalars(select(AudioSource)):
        if row.id == exclude_id:
            continue
        # Byte equality, not a sha256 of every stored script
        # (up to 5MB each) on every create/edit/import. A
        # rename (or re-saving the identical script) introduces
        # no script, so a legacy duplicate pair must not block
        # renaming one of them out of the collision.
        if check_script and row.script == script:
            raise HTTPException(409, f'音源「{row.name}」已在库中（脚本相同），未重复导入')
        if row.name.casefold() == name.casefold():
            # Import upgrades a same-name source in place, so the
            # library holds one row per name. Create/edit used to
            # allow a second same-name row (different version),
            # after which an import upgrade silently picked the
            # first by id -- possibly the wrong copy.
            raise HTTPException(
                409, f'已有同名音源「{name}」{row.version or ""}，未重复导入；'
                     '要更新请编辑已有音源，或先改名/删除它')


def _version_tuple(version):
    # Leading dotted-numeric prefix only: "1.2.3+build99" used
    # to read as (1,2,3,99) and outrank 1.2.4, and a date or
    # hash elsewhere in the string invented version parts.
    match = re.match(r'\s*v?(\d+(?:\.\d+)*)', version or '')
    if not match:
        return None
    parts = match.group(1).split('.')
    # A repo filename like <5000 digits>.js reached int()
    # here and raised ValueError (digit cap) as a 500 on
    # repo-list; an unprovable version claims no downgrade.
    if len(parts) > 8 or any(len(part) > 9 for part in parts):
        return None
    return tuple(int(p) for p in parts)


def _downgrade_warning(previous_version, version):
    """(is_downgrade, warning) for a same-name upgrade import.

    Only numeric version shapes are compared (1.9.0 -> 1.10.0 is an
    upgrade, string compare would say otherwise); unparseable
    versions never claim a downgrade they cannot prove."""
    before, after = _version_tuple(previous_version), _version_tuple(version)
    if before is None or after is None:
        return False, ''
    width = max(len(before), len(after))
    before += (0,) * (width - len(before))
    after += (0,) * (width - len(after))
    if after < before:
        return True, (f'新版本 {version} 低于原版本 {previous_version}，'
                      '已按导入覆盖，请确认不是误导入旧版')
    return False, ''


def _store_imported(db, script, name, version, source_url, enabled,
                    capabilities=None):
    """Store an imported/probed script; returns (source, updated, info).

    info echoes what the admin needs to see after an in-place upgrade:
    the enabled state that was preserved (the import switch does not
    apply to an existing row) and a warning when the imported version
    is older than the one it replaced.

    The exact same script bytes anywhere in the library is a 409 (already
    imported). A same-name source with a different script is upgraded in
    place — same row id, so clients see an update, not a second copy —
    taking the new script/version/source_url. Its enabled state is the
    admin's standing decision and survives the upgrade (the import
    form's switch only applies to a brand-new row). Capabilities
    describe the old script's declaration, so an upgrade that
    observed none (a plain import never probes) clears the label
    back to unknown, exactly like editing the script; freshly
    observed capabilities replace it. Anything else creates a
    new row."""
    same_name = None
    for row in db.scalars(select(AudioSource).order_by(AudioSource.id)):
        if row.script == script:
            raise HTTPException(409, f'音源「{row.name}」已在库中（脚本相同），未重复导入')
        # Case-insensitive like the repo preview matching:
        # "Fish" in the library and an imported "fish" used to
        # become two rows the preview called an update. A
        # version baked into @name （墨澜音乐源v2.4.0 ->
        # v2.5.0) is the same source too when it arrives
        # from the same URL (dig round 8): upgrade + rename
        # in place instead of a second row.
        if same_name is None and (
                row.name.casefold() == name.casefold()
                or (source_url
                    and (row.source_url or "") == source_url
                    and audio_sources.names_match_modulo_version(
                        row.name, name))):
            same_name = row
    if same_name is not None:
        previous_version = same_name.version or ''
        previous_script = same_name.script
        downgrade, warning = _downgrade_warning(previous_version, version)
        same_name.script = script
        same_name.version = version
        # Version-in-name rename rides the upgrade (above).
        same_name.name = name
        # A paste import carries no source_url; overwriting
        # with "" silently killed auto-update for sources
        # whose URL cannot be re-entered in the UI (Hei's
        # http panel address). Keep the standing URL unless
        # the import actually brings a new one.
        if source_url:
            same_name.source_url = source_url
        # The script always differs here (identical bytes 409 above),
        # so unobserved capabilities clear to unknown: see docstring.
        same_name.capabilities = capabilities
        # enabled deliberately untouched: see docstring.
        same_name.updated_at = datetime.utcnow()
        _source_event(db, '更新音源', same_name)
        db.commit()
        db.refresh(same_name)
        _seed_source_update(same_name,
                            fetched_from_url=bool(source_url))
        _drop_resolved(same_name.id, previous_script)
        log.info('audio source upgraded in place id=%s name=%s '
                 'version %s -> %s enabled=%s downgrade=%s',
                 same_name.id, same_name.name, previous_version, version,
                 bool(same_name.enabled), downgrade)
        return same_name, True, {
            'enabled': bool(same_name.enabled),
            'previous_version': previous_version,
            'version_downgrade': downgrade,
            'warning': warning,
        }
    source = AudioSource(name=name, script=script, version=version,
                         enabled=enabled, source_url=source_url,
                         capabilities=capabilities)
    db.add(source)
    db.flush()
    _source_event(db, '导入音源' if source_url else '创建音源', source)
    db.commit()
    db.refresh(source)
    _seed_source_update(source,
                        fetched_from_url=bool(source_url))
    log.info('audio source imported id=%s name=%s version=%s enabled=%s',
             source.id, source.name, version, bool(source.enabled))
    return source, False, {
        'enabled': bool(source.enabled),
        'previous_version': '',
        'version_downgrade': False,
        'warning': '',
    }


@router.get('/audio-sources')
def list_audio_sources(db: Session = Depends(db_session)):
    # Lightweight rows (dig round 8): no script bodies, no
    # credential-bearing source_url; editing fetches the
    # detail row below on demand.
    rows = db.scalars(select(AudioSource).order_by(AudioSource.id))
    return [audio_sources.serialize(row, admin=True, detail=False)
            for row in rows]


@router.get('/audio-sources/{source_id}')
def get_audio_source(source_id: IdPath,
                     db: Session = Depends(db_session)):
    return audio_sources.serialize(
        get_source(db, source_id), admin=True)


@router.post('/audio-sources')
@_serialized_source_write
def create_audio_source(value: AudioSourceCreate, db: Session = Depends(db_session)):
    checked = _validated(value.script, name=value.name)
    _reject_duplicate(db, value.script, checked['name'], checked['version'])
    source = AudioSource(name=checked['name'], script=value.script,
                         version=checked['version'], enabled=value.enabled, source_url='')
    db.add(source)
    db.flush()
    _source_event(db, '创建音源', source)
    db.commit()
    db.refresh(source)
    return audio_sources.serialize(source, admin=True)


# import/test are declared before /{source_id} so they are not captured as ids.
@router.post('/audio-sources/import')
def import_audio_source(value: AudioSourceImport, db: Session = Depends(db_session)):
    # A GitHub Raw address or any https script direct link; a same-name
    # source with a different script is upgraded in place.
    try:
        url, script = audio_sources.fetch_script_url(value.url)
    except ScriptError as exc:
        raise exc.http()
    checked = _validated(script)
    with _source_write_lock:
        source, updated, info = _store_imported(
            db, script, checked['name'], checked['version'], url,
            value.enabled)
    return {**audio_sources.serialize(source, admin=True),
            'updated': updated, **info}


def _direct_link_item(value, repo_error, db):
    """One importable item for an https script direct link in the repo box.

    Anything that is not an http(s) URL keeps the repository-address error;
    a github.com address that is not a repository does too (fetching the
    web page would only fail script validation with a confusing message)."""
    text = value.strip() if isinstance(value, str) else ''
    lowered = text.lower()
    if not (lowered.startswith('https://') or lowered.startswith('http://')):
        raise repo_error.http()
    try:
        host = urlsplit(text).hostname
    except ValueError:
        host = None
    if host in ('github.com', 'www.github.com'):
        raise repo_error.http()
    try:
        url, script = audio_sources.fetch_script_url(text)
    except ScriptError as exc:
        raise exc.http()
    checked = _validated(script)
    rows = list(db.scalars(select(AudioSource).order_by(AudioSource.id)))
    sha = audio_sources.git_blob_sha(script)
    imported = any(audio_sources.git_blob_sha(row.script) == sha for row in rows)
    existing = next((row for row in rows
                     if row.name.casefold()
                     == checked['name'].casefold()), None)
    item = {
        'name': checked['name'],
        'version': checked['version'],
        'path': url,
        'url': url,
        'latest': False,
        'sha': sha,
        'direct': True,
        # Exact same script already stored: 已导入. Same name, different
        # script: the button offers 更新 (in-place upgrade on confirm).
        'imported': imported,
        'update': existing is not None and not imported,
        'existing_version': (existing.version or '') if existing else '',
        # Preview of the in-place upgrade: the enabled state that
        # would be preserved, and whether this is a version downgrade.
        'existing_enabled': bool(existing.enabled) if existing else None,
        'version_downgrade': _downgrade_warning(
            existing.version if existing else '', checked['version'])[0],
        'warning': _downgrade_warning(
            existing.version if existing else '', checked['version'])[1],
    }
    return {'repo': '', 'direct': True, 'items': [item]}


def _repo_match(rows, item):
    """(row, any_candidate) for a repo entry's upgrade preview.

    Signals are ranked, not first-match-wins: an exact name beats a
    source_url directory segment, which beats a separator-boundary
    prefix (repo dir "fish" vs header name "fish_music"). First
    match used to depend on row order, so with both "fish" and
    "fish_music" in the library the preview (existing version /
    enabled state / downgrade warning) flipped with scan order.
    The URL signal is only the directory holding the script:
    any-segment matching let a directory named
    like the branch ("main") or the owner match every row imported
    from that branch. When the best rank holds several rows the
    preview cannot name one honestly -- row is None, but
    any_candidate still tells the console an import may overwrite
    one of them (the confirm response then says which)."""
    # casefold, like _store_imported's same-name upgrade:
    # lower() previewed "straße" vs library "STRASSE" as a
    # new source while the import overwrote the row.
    name = (item.get('name') or '').casefold()
    if not name:
        return None, False
    ranked = {0: [], 1: [], 2: []}
    for row in rows:
        row_name = (row.name or '').casefold()
        if row_name == name:
            ranked[0].append(row)
            continue
        segments = [unquote(seg).casefold() for seg in
                    (row.source_url or '').split('/') if seg]
        # Directory entries only: the row's URL must end with the
        # same directory path (…/<dir>/<file>.js). A root-level
        # entry (path "fish.js") gets no URL signal -- its parent
        # segment is the branch name, shared by every root file.
        item_path = [unquote(seg).casefold() for seg in
                     (item.get('path') or '').split('/') if seg]
        dir_parts = item_path[:-1] if len(item_path) >= 2 else (
            [name] if not item_path else [])
        if (dir_parts and len(segments) > len(dir_parts)
                and segments[-1].endswith('.js')
                and segments[-len(dir_parts) - 1:-1] == dir_parts):
            ranked[1].append(row)
        elif (row_name.startswith(name)
                and len(row_name) > len(name)
                and row_name[len(name)] in '_- .'):
            ranked[2].append(row)
    for rank in (0, 1, 2):
        if len(ranked[rank]) == 1:
            return ranked[rank][0], True
        if len(ranked[rank]) > 1:
            return None, True
    return None, False


def _repo_existing_row(rows, item):
    return _repo_match(rows, item)[0]


@router.post('/audio-sources/repo-list')
def list_repo_audio_sources(value: AudioSourceRepoList, db: Session = Depends(db_session)):
    # Browse any public GitHub repository the admin names; picking an entry
    # imports through the probe flow with full URL/script validation. An
    # https script direct link (not a repository) lists as a single
    # importable item instead.
    try:
        repo = audio_sources.parse_repo_address(value.repo)
    except ScriptError as repo_error:
        return _direct_link_item(value.repo, repo_error, db)
    try:
        items = audio_sources.repo_source_list(repo)
    except ScriptError as exc:
        raise exc.http()
    rows = list(db.scalars(select(AudioSource).order_by(AudioSource.id)))
    imported_urls = {row.source_url for row in rows if row.source_url}
    imported_shas = {audio_sources.git_blob_sha(row.script) for row in rows}
    for item in items:
        # Imported means: same URL, same script bytes (git blob SHA), or
        # the same source at the same version already in the library —
        # e.g. fish/latest.js imported, fish/1.9.0 must not import again.
        existing, any_candidate = _repo_match(rows, item)
        item['imported'] = (
            item['url'] in imported_urls
            or bool(item.get('sha')) and item['sha'] in imported_shas
            or bool(item.get('version')) and existing is not None
            and existing.version == item['version'])
        # Same preview the direct-link item carries: a not-yet-imported
        # entry whose source is already in the library under another
        # version will upgrade that row in place (enabled state
        # preserved), not create a second copy. The button used to
        # say 导入 with no hint, and a downgrade warning computed at
        # confirm time never reached the console at all.
        item['update'] = any_candidate and not item['imported']
        # Several library rows match equally well: the preview
        # names none of them (existing_* stay blank) instead of
        # guessing one row's version/enabled state.
        item['ambiguous'] = any_candidate and existing is None
        item['existing_version'] = (existing.version or '') if existing else ''
        item['existing_enabled'] = bool(existing.enabled) if existing else None
        downgrade, warning = _downgrade_warning(
            existing.version if existing else '', item.get('version') or '')
        item['version_downgrade'] = downgrade
        item['warning'] = warning if item['update'] else ''
    return {'repo': repo, 'direct': False, 'items': items}


@router.post('/audio-sources/probe')
def prepare_audio_source_probe(value: AudioSourceProbePrepare):
    # Fetch + stash the exact script under a one-time token; the browser
    # sandbox probes it, confirm stores those same bytes. Nothing is
    # written to the database here.
    if bool(value.url) == bool(value.script):
        raise HTTPException(422, '请提供音源地址或脚本内容')
    source_url = ''
    try:
        if value.url:
            # GitHub Raw address or any https script direct link.
            source_url, script = audio_sources.fetch_script_url(value.url)
        else:
            script = value.script
    except ScriptError as exc:
        raise exc.http()
    checked = _validated(script, name=value.name)
    try:
        token = audio_sources.create_pending_probe(
            script, checked['name'], checked['version'], source_url)
    except ScriptError as exc:
        raise exc.http()
    header = audio_sources.parse_header(script)
    return {'token': token, 'name': checked['name'], 'version': checked['version'],
            'description': str(header.get('description', ''))[:200],
            'author': str(header.get('author', ''))[:48],
            'homepage': str(header.get('homepage', ''))[:200],
            'script': script, 'source_url': source_url}


@router.post('/audio-sources/{source_id}/reprobe')
@_serialized_source_write
def prepare_audio_source_reprobe(source_id: IdPath, value: EmptyBody,
                                 db: Session = Depends(db_session)):
    # Re-probe an imported source: stash its stored script under a one-time
    # token bound to the source id + script hash. The browser sandbox runs
    # the same probe as import; probe-confirm then refreshes only the
    # capabilities label — no new row, no script/enabled change.
    source = get_source(db, source_id)
    try:
        token = audio_sources.create_pending_probe(
            source.script, source.name, source.version or '',
            source.source_url or '', source_id=source.id)
    except ScriptError as exc:
        raise exc.http()
    header = audio_sources.parse_header(source.script)
    return {'token': token, 'source_id': source.id, 'name': source.name,
            'version': source.version or '',
            'description': str(header.get('description', ''))[:200],
            'author': str(header.get('author', ''))[:48],
            'homepage': str(header.get('homepage', ''))[:200],
            'script': source.script, 'source_url': source.source_url or ''}


@router.post('/audio-sources/probe-confirm')
@_serialized_source_write
def confirm_audio_source_probe(value: AudioSourceProbeConfirm,
                               db: Session = Depends(db_session)):
    if value.status not in ('ok', 'failed', 'skipped'):
        raise HTTPException(422, '探活结论无效')
    peeked = audio_sources.peek_pending_probe(value.token)
    reprobe = peeked is not None and peeked.get('source_id') is not None
    if value.status != 'ok' and not value.force and not reprobe:
        # Not stored; the token stays valid so the admin can still force.
        raise HTTPException(422, '探活未通过，未入库')
    if peeked is not None:
        # Pre-check the failures _store_imported / the re-probe
        # branch would raise after taking the token: a 409 used to
        # consume the one-time token, so deleting the duplicate
        # and confirming again answered 探活已过期 and the whole
        # probe had to be re-run. The token now survives a 409.
        if reprobe:
            source = db.get(AudioSource, peeked['source_id'])
            if source is None:
                raise HTTPException(404, '音源不存在')
            if audio_sources.script_sha256(source.script) != peeked['sha256']:
                raise HTTPException(409, '脚本已变更，探活结果作废，请重新探活')
        else:
            for row in db.scalars(select(AudioSource)):
                if row.script == peeked['script']:
                    raise HTTPException(
                        409, f'音源「{row.name}」已在库中（脚本相同），未重复导入')
    pending = audio_sources.take_pending_probe(value.token)
    if pending is None:
        raise HTTPException(404, '探活已过期，请重新导入')
    capabilities = audio_sources.encode_capabilities(value.capabilities)
    if pending.get('source_id') is not None:
        # Re-probe confirm: the token was bound to this source and the
        # exact script bytes at prepare time; if the script was edited in
        # between, the verdict describes a script that is no longer stored.
        source = db.get(AudioSource, pending['source_id'])
        if source is None:
            raise HTTPException(404, '音源不存在')
        if audio_sources.script_sha256(source.script) != pending['sha256']:
            raise HTTPException(409, '脚本已变更，探活结果作废，请重新探活')
        # Only a passed probe writes the label: a failed/skipped
        # re-probe used to overwrite capabilities with whatever the
        # broken run happened to declare (and bump updated_at,
        # invalidating open edit dialogs) even though the verdict
        # was "not verified". A probe that never reached inited
        # reports no capabilities; that unknown must not erase a
        # previously known label either.
        if value.status == 'ok':
            if capabilities is not None:
                source.capabilities = capabilities
            source.updated_at = datetime.utcnow()
            _source_event(db, '重新探活音源', source)
            db.commit()
            db.refresh(source)
        return audio_sources.serialize(source, admin=True)
    # Capabilities are stored whenever the sandbox observed the script's
    # declaration, including a forced import after a failed probe; a
    # forced import with no declaration observed stores NULL (unknown).
    # A same-name source with a different script is upgraded in place;
    # the exact same script is a 409.
    source, updated, info = _store_imported(
        db, pending['script'], pending['name'], pending['version'],
        pending['source_url'], value.enabled, capabilities=capabilities)
    return {**audio_sources.serialize(source, admin=True),
            'updated': updated, **info}


@router.post('/audio-sources/probe-request')
def proxy_audio_source_probe_request(value: AudioSourceProbeRequest):
    # lx.request from the browser sandbox, forwarded behind SSRF guards.
    body = value.body
    if value.body_base64 is not None:
        import base64 as _base64
        try:
            body = _base64.b64decode(value.body_base64, validate=True)
        except ValueError:
            raise HTTPException(422, '请求体无效')
        if len(body) > audio_sources.PROBE_BODY_MAX_BYTES:
            raise HTTPException(422, '请求体过大')
    try:
        return audio_sources.probe_request(
            value.url, value.method, value.headers, body, value.form,
            form_data=value.form_data, binary=value.binary,
            timeout_ms=value.timeout_ms)
    except ScriptError as exc:
        raise exc.http()


@router.post('/audio-sources/probe-media')
def probe_audio_source_media(value: AudioSourceProbeMedia):
    return audio_sources.probe_media(value.url, value.duration_ms)


@router.post('/audio-sources/check-updates')
async def check_audio_source_updates(value: EmptyBody):
    # Manual round of the 6h auto-update check, as a background
    # task: the synchronous round held the request ~29s and a
    # slow round past the proxy's 100s cap 524'd mid-flight.
    # Returns at once; the console polls the status endpoint
    # (and each source's update_check in the list) for results.
    from . import source_updates
    return source_updates.start_manual_check()


@router.get('/audio-sources/check-updates/status')
def audio_source_update_status():
    from . import source_updates
    return source_updates.manual_check_status()


@router.post('/audio-sources/test')
def test_audio_source(value: AudioSourceTest):
    # Static validation only; the script is never executed on the server.
    checked = _validated(value.script)
    return {'ok': True, 'name': checked['name'], 'version': checked['version'],
            'bytes': checked['bytes']}


@router.post('/audio-sources/{source_id}')
@_serialized_source_write
def update_audio_source(source_id: IdPath, value: AudioSourceUpdate, db: Session = Depends(db_session)):
    source = get_source(db, source_id)
    _check_source_fresh(source, value.expected_updated_at)
    fields = value.model_fields_set
    before = (source.name, source.script, source.version,
              bool(source.enabled), source.source_url or '',
              source.capabilities)
    # Addresses resolved by the old script (or while enabled) must
    # not outlive a script change / disable; a rename, an enable,
    # or re-saving identical bytes keeps the warm cache.
    drop_resolved = False
    retired_script = source.script
    if 'script' in fields:
        if value.script is None:
            raise HTTPException(422, '脚本为空')
        checked = _validated(value.script,
                              name=value.name if 'name' in fields else None,
                              fallback_name=source.name)
        # Editing into another source's script (or its name+version)
        # would leave two copies in the library, exactly what create /
        # import refuse; check before mutating anything.
        _reject_duplicate(db, value.script, checked['name'],
                          checked['version'], exclude_id=source.id,
                          check_script=value.script != source.script)
        if value.script != source.script:
            # Capabilities describe the old script's declaration; a changed
            # script is unknown again until re-probed. Re-saving the same
            # bytes (the edit dialog always sends the script) keeps them.
            source.capabilities = None
            drop_resolved = True
            # source_url is PRESERVED across a hand edit
            # (dig round 8): clearing it silently killed
            # auto-update for sources whose panel URL cannot
            # be re-entered in the UI. The edited bytes are
            # seeded as a hotfix below, so a same-version
            # remote build cannot overwrite the edit; a
            # genuinely newer version still updates. The
            # repo list may read the file as 已导入 by URL --
            # re-importing the identical script is a 409
            # either way, and a newer one upgrades in place.
        source.script = value.script
        source.name = checked['name']
        source.version = checked['version']
    elif 'name' in fields:
        name = audio_sources.clean_name(value.name or '')
        if not name:
            raise HTTPException(422, '请填写音源名称')
        _reject_duplicate(db, source.script, name, source.version,
                          exclude_id=source.id, check_script=False)
        source.name = name
    newly_enabled = False
    if 'enabled' in fields and value.enabled is not None:
        if source.enabled and not value.enabled:
            drop_resolved = True
        newly_enabled = bool(value.enabled) and not source.enabled
        source.enabled = value.enabled
    if before == (source.name, source.script, source.version,
                  bool(source.enabled), source.source_url or '',
                  source.capabilities):
        # Saving the edit dialog untouched used to bump
        # updated_at and write an audit event, invalidating
        # every other open dialog for a change that never was.
        return audio_sources.serialize(source, admin=True)
    script_changed = source.script != retired_script
    source.updated_at = datetime.utcnow()
    _source_event(db, '更新音源', source)
    db.commit()
    db.refresh(source)
    if script_changed:
        # Hotfix seed: same-version remote must not undo
        # the hand edit (see source_url note above).
        _seed_source_update(source, fetched_from_url=False)
    if drop_resolved:
        _drop_resolved(source.id, retired_script)
    if newly_enabled:
        _mark_source_due(source)
    return audio_sources.serialize(source, admin=True)


@router.post('/audio-sources/{source_id}/state')
@_serialized_source_write
def audio_source_state(source_id: IdPath, value: AudioSourceState, db: Session = Depends(db_session)):
    source = get_source(db, source_id)
    if (value.expected_enabled is not None
            and bool(source.enabled) != value.expected_enabled):
        raise HTTPException(
            409, '音源状态已被其他窗口修改，请刷新后重新确认')
    if source.enabled != value.enabled:
        source.enabled = value.enabled
        source.updated_at = datetime.utcnow()
        _source_event(db, '启用音源' if value.enabled else '禁用音源', source)
        db.commit()
        db.refresh(source)
        if not value.enabled:
            _drop_resolved(source.id, source.script)
        else:
            _mark_source_due(source)
    return audio_sources.serialize(source, admin=True)


@router.post('/audio-sources/{source_id}/delete')
@_serialized_source_write
def delete_audio_source(source_id: IdPath, value: AudioSourceDelete, db: Session = Depends(db_session)):
    source = get_source(db, source_id)
    _check_source_fresh(source, value.expected_updated_at)
    retired_script = source.script
    _source_event(db, '删除音源', source)
    db.delete(source)
    db.commit()
    _drop_resolved(source_id, retired_script)
    return {'ok': True}
