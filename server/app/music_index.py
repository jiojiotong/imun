"""Public catalog metadata only. Private libraries and licensed exports stay separate."""
import time
import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from sqlalchemy import String, Text, Integer, JSON, select, func
from sqlalchemy.orm import mapped_column, Mapped
from sqlalchemy.exc import SQLAlchemyError
from .db import Base, SessionLocal
from .schemas import CatalogItem, CatalogDetail


class Entry(Base):
    __tablename__ = 'public_music_index'
    provider: Mapped[str] = mapped_column(String(16), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), primary_key=True)
    remote: Mapped[str] = mapped_column(String(256), primary_key=True)
    payload: Mapped[dict] = mapped_column(JSON)
    words: Mapped[str] = mapped_column(Text)
    updated: Mapped[int] = mapped_column(Integer, index=True)


class Snapshot(Base):
    __tablename__ = 'public_music_lists'
    provider: Mapped[str] = mapped_column(String(16), primary_key=True)
    remote: Mapped[str] = mapped_column(String(256), primary_key=True)
    payload: Mapped[dict] = mapped_column(JSON)
    updated: Mapped[int] = mapped_column(Integer)


def clean(item):
    data=item.model_dump(exclude={'items'}) if isinstance(item,CatalogDetail) else item.model_dump()
    data['metadata']={k:v for k,v in item.metadata.items() if k in {'album','artists','artist','album_id','artist_id'}}
    return data


def store(provider,kind,value,limit=0):
    detail=kind=='detail'
    rows=value.items if detail else value
    data={}
    for item in rows:
        if item.provider==provider and item.kind in ('song','playlist') and item.title.strip() and 0<len(item.id)<=256:
            data[item.kind,item.id]=clean(item)
    if not data:
        return
    now=int(time.time())
    with SessionLocal.begin() as db:
        if detail:
            if not value.title.strip() or value.provider!=provider or any(('song',i.id) not in data for i in rows):
                return
            summary=clean(value)
            data['playlist',value.id]=summary
            db.merge(Snapshot(provider=provider,remote=value.id,updated=now,
                              payload={'info':summary,'ids':[i.id for i in rows]}))
        elif kind=='list':
            old=db.get(Snapshot,(provider,'shelf'))
            if not old or old.payload['limit']<=len([1 for k,rid in data if k=='playlist']) or old.updated+86400<now:
                db.merge(Snapshot(provider=provider,remote='shelf',updated=now,
                                  payload={'limit':len([1 for k,rid in data if k=='playlist']),'ids':[rid for k,rid in data if k=='playlist']}))
        from sqlalchemy.dialects import postgresql,sqlite
        insert=sqlite.insert if db.bind.dialect.name=='sqlite' else postgresql.insert
        stmt=insert(Entry)
        stmt=stmt.on_conflict_do_update(index_elements=['provider','kind','remote'],
            set_={k:getattr(stmt.excluded,k) for k in ('payload','words','updated')})
        db.execute(stmt,[dict(provider=provider,kind=k,remote=rid,payload=d,updated=now,
            words=' '.join([d['title'],d['subtitle'],d['metadata'].get('artist',''),d['metadata'].get('album','')]).casefold())
            for (k,rid),d in data.items()])


def read(provider,remote,limit,expired=False):
    shelf=remote=='shelf'
    with SessionLocal() as db:
        row=db.get(Snapshot,(provider,remote))
        if not row or (not expired and time.time()-row.updated>(86400 if shelf else 604800)):
            return None
        ids=row.payload['ids']
        if shelf:
            if not expired and limit>row.payload['limit']:
                return None
            ids=ids[:limit]
        found={}
        for i in range(0,len(ids),500):
            query=select(Entry).where(Entry.provider==provider,Entry.kind==('playlist' if shelf else 'song'),Entry.remote.in_(ids[i:i+500]))
            found.update((x.remote,CatalogItem(**x.payload)) for x in db.scalars(query))
        if not ids or not all(key in found for key in ids):
            return None
        items=[found[key] for key in ids]
        return items if shelf else CatalogDetail(**row.payload['info'],items=items)


def matches(provider,kind,text,limit,offset,admin=False):
    query=select(Entry).where(Entry.kind==kind)
    if provider:
        query=query.where(Entry.provider==provider)
    if text:
        query=query.where(Entry.words.contains(text.casefold(),autoescape=True))
    with SessionLocal() as db:
        order=(Entry.updated.desc(),Entry.provider,Entry.remote) if admin else (Entry.remote,)
        items=[CatalogItem(**e.payload) for e in db.scalars(query.order_by(*order).limit(limit).offset(offset))]
        if not admin:
            return items
        totals={k:n for k,n in db.execute(select(Entry.kind,func.count()).group_by(Entry.kind))}
        return dict(totals=totals,items=items,total=db.scalar(select(func.count()).select_from(query.subquery())))


# Dedicated pool: index reads/writes used the default executor,
# where a long startup NAS sync or other to_thread work could queue
# a catalog lookup behind it.
_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="music-index")


async def run(fn,*args):
    try:
        return await asyncio.get_running_loop().run_in_executor(
            _executor, fn, *args)
    except (SQLAlchemyError,ValueError,KeyError):
        logging.warning('Music index operation unavailable: %s',fn.__name__)
        return None
