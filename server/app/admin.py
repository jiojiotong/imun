"""Operator routes. The normal App access token never grants admin access."""
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import secrets
import sqlite3
import time
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select, func, delete, update
from sqlalchemy.orm import Session
from pydantic import BaseModel, SecretStr, Field
from .admin_auth import admin_only
from .config import settings
from .db import User, Favorite, db_session, engine
from .ops import LOCAL, PROVIDERS, Controls, OptionStore, Traffic, Audit, event, runtime, Revocation
from .security import hash_password
from . import catalog

router = APIRouter(prefix='/admin/api', dependencies=[Depends(admin_only)])


def controls():
    flags = runtime.controls.model_dump()
    flags['registration'] = flags['registration'] and settings.register_enabled
    return flags


def backups():
    if not settings.database_is_sqlite or not engine.url.database or engine.url.database == ':memory:':
        return None, []
    path = Path(engine.url.database).resolve().parent/'backups'
    rows = sorted(path.glob('imun-*.db'),reverse=True)
    return path, [{'name':p.name, 'bytes':p.stat().st_size,'at':int(p.stat().st_mtime)} for p in rows if p.is_file() and not p.is_symlink()]


@router.get('/overview')
async def overview(db: Session=Depends(db_session)):
    runtime.flush()
    now = datetime.now(LOCAL)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc).replace(tzinfo=None)
    users = db.scalar(select(func.count(User.id)))
    disabled = db.scalar(select(func.count(User.id)).where(User.is_active.is_(False)))
    new = db.scalar(select(func.count(User.id)).where(User.created_at>=midnight))
    favorites = dict(db.execute(select(Favorite.kind,func.count(Favorite.id)).group_by(Favorite.kind)).all())
    traffic = {r.day:r for r in db.scalars(select(Traffic).where(Traffic.day>=(now.date()-timedelta(days=6)).isoformat()))}
    seven=[]
    errors=[]
    for n in reversed(range(7)):
        day = (now.date()-timedelta(days=n)).isoformat()
        row = traffic.get(day)
        seven.append({'day':day, 'requests':row.total if row else 0,'errors':row.errors if row else 0})
        if row:
            for key,(count,last) in row.failures.items():
                errors.append({'route':key,'count':count,'at':last})
    recent = db.scalars(select(Audit).order_by(Audit.id.desc()).limit(30))
    path, files = backups()
    return {'users':users,'disabled':disabled,'new':new,'favorites':favorites,
            'traffic':seven,'errors':sorted(errors,key=lambda e:e['at'],reverse=True)[:30],
            'settings':controls(),'registration_locked':not settings.register_enabled,
            'backup_supported':path is not None,'backups':files[:10], 'started':runtime.started,
            'cache_size':len(catalog._cache),'cache_limit':128,
            'events':[{'at':r.at,'action':r.action,'target':r.target} for r in recent],
            'providers':{p:{'probe':runtime.checks.get(p),'enabled':getattr(runtime.controls,p),
                            **catalog.mode_info(p)} for p in PROVIDERS}}


@router.get('/users')
def users(q:str=Query('',max_length=120),page:int=Query(1,ge=1,le=100000),db:Session=Depends(db_session)):
    match=User.email.contains(q.strip().lower(),autoescape=True)
    total=db.scalar(select(func.count(User.id)).where(match))
    counts=select(func.count(Favorite.id)).where(Favorite.user_id==User.id).scalar_subquery()
    records=db.execute(select(User,counts).where(match).order_by(User.id.desc()).limit(20).offset((page-1)*20))
    return {'total':total,'page':page,'items':[{'id':u.id,'email':u.email,'active':u.is_active,
            'since':u.created_at.isoformat()+'Z','favorites':count} for u,count in records]}


class UserState(BaseModel):
    active: bool = Field(strict=True)


class PasswordReset(BaseModel):
    password: SecretStr = Field(min_length=10, max_length=128)


def get_user(db,uid):
    u=db.get(User,uid)
    if not u:
        raise HTTPException(404,'找不到用户')
    return u


@router.post('/users/{uid}/state')
def user_state(uid:int, value:UserState, db:Session=Depends(db_session)):
    u=get_user(db,uid)
    if u.is_active != value.active:
        u.is_active=value.active
        if not u.is_active:
            # Invalidate existing logins even after the user is re-enabled.
            db.merge(Revocation(user_id=uid, changed=secrets.token_hex(16)))
        event(db,'启用账号' if u.is_active else '禁用账号',f'用户 #{uid}')
        db.commit()
    return {'ok':True}


@router.post('/users/{uid}/password')
def reset(uid:int,value:PasswordReset,db:Session=Depends(db_session)):
    u=get_user(db,uid)
    if len(value.password.get_secret_value().strip())<10:
        raise HTTPException(422,'密码至少 10 位')
    u.password_hash=hash_password(value.password.get_secret_value())
    event(db,'重置密码',f'用户 #{uid}')
    db.commit()
    return {'ok':True}


@router.post('/settings')
async def save(value:Controls,db:Session=Depends(db_session)):
    if value.registration and not settings.register_enabled:
        raise HTTPException(409,'服务器配置已锁定注册开关')
    for name in PROVIDERS:
        if getattr(value, name+'_licensed') and not catalog.mode_info(name)['available']:
            raise HTTPException(409,'尚未配置有效的合作目录')
    db.merge(OptionStore(id=1,value=value.model_dump()))
    event(db,'更新服务设置',', '.join(k for k,v in controls().items() if v!=getattr(value,k))[:110])
    db.commit()
    runtime.controls=value
    runtime.version+=1
    catalog._cache.clear()
    return controls()


@router.post('/providers/{name}/check')
async def probe(name:str,db:Session=Depends(db_session)):
    if name not in PROVIDERS:
        raise HTTPException(404,'未知平台')
    import asyncio
    started=time.monotonic()
    result={'ok':False,'count':0,'at':int(time.time()),'detail':'公开歌单暂不可用',
            'licensed':getattr(runtime.controls,name+'_licensed')}
    try:
        async with asyncio.timeout(18):
            adapter=catalog.backend(name)
            rows=await adapter.playlists(5)
            result['count']=len(rows)
            if rows:
                summary=min(rows,key=lambda x:x.track_count or 10000)
                detail=await adapter.playlist(summary.id)
                if detail.id==summary.id and detail.provider==name:
                    result.update(ok=True,detail=f'读取到 {len(rows)} 个歌单，抽查到 {len(detail.items)} 首可读歌曲')
    except Exception:
        result['detail']='目录请求失败，请稍后重试' if not result['count'] else '歌单列表可用，抽查详情失败'
    result['ms']=round(1000*(time.monotonic()-started))
    runtime.checks[name]=result
    event(db,'目录测试通过' if result['ok'] else '目录测试失败',name)
    db.commit()
    return result


@router.post('/cache')
async def clear_cache(db:Session=Depends(db_session)):
    n=len(catalog._cache)
    runtime.version+=1
    catalog._cache.clear()
    event(db,'清空目录响应缓存',f'{n} 条')
    db.commit()
    return {'count':n}


@router.post('/backup')
def backup(db:Session=Depends(db_session)):
    folder, files=backups()
    if folder is None:
        raise HTTPException(409,'当前数据库请用托管服务备份')
    if files and time.time()-files[0]['at'] < 60:
        raise HTTPException(429,'每分钟可执行一次备份')
    folder.mkdir(mode=0o700,exist_ok=True)
    label='imun-'+datetime.now(LOCAL).strftime('%Y%m%d-%H%M%S')+'-'+secrets.token_hex(3)+'.db'
    tmp=folder/(label+'.tmp')
    tmp.touch(mode=0o600,exist_ok=False)
    try:
        with sqlite3.connect(engine.url.database) as source, sqlite3.connect(tmp) as dest:
            source.backup(dest)
            if dest.execute('pragma integrity_check').fetchone()!=('ok',):
                raise HTTPException(500,'备份完整性检查失败')
            dest.execute('DELETE FROM imun_admin_sessions')
            dest.execute("UPDATE imun_operator SET activation_digest='',valid_until=0")
        dest.close()
        source.close()
        tmp.replace(folder/label)
        for old in files[9:]:
            (folder/old['name']).unlink(missing_ok=True)
        event(db,'完成数据库备份',label)
        db.commit()
        return {'file':label}
    finally:
        tmp.unlink(missing_ok=True)
