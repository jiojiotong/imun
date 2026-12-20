"""Public catalog metadata only. Private libraries and licensed exports stay separate."""
import time
import unicodedata
import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from sqlalchemy import String, Text, Integer, JSON, delete as sql_delete, select, func, case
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


def _norm_text(value):
    return ''.join(unicodedata.normalize(
        'NFKC', value or '').casefold().split())


def _words(data):
    spaced = unicodedata.normalize('NFKC', ' '.join([
        data['title'], data['subtitle'],
        data['metadata'].get('artist', ''),
        data['metadata'].get('artists', ''),
        data['metadata'].get('album', '')])).casefold()
    # Also the despaced form: a title stored as "晴 天" never
    # matched the token "晴天" (the qishui corpus, which strips
    # spaces, found it; the local index did not -- measured).
    return spaced + ' ' + ''.join(spaced.split())


def clean(item):
    data=item.model_dump(exclude={'items'}) if isinstance(item,CatalogDetail) else item.model_dump()
    data['metadata']={k:v for k,v in item.metadata.items() if k in {'album','artists','artist','album_id','artist_id'}}
    # Normalized title/subtitle for SQL relevance: lower() in
    # SQLite/Postgres does not fold fullwidth (ＡＢＣ != abc), so
    # an exact fullwidth title never ranked as exact (measured).
    # Extra payload keys are ignored by CatalogItem on read.
    data['_norm_title']=_norm_text(data['title'])
    data['_norm_subtitle']=_norm_text(data['subtitle'])
    return data


_last_prune = 0.0


def _prune(db, now):
    """Bound the index tables. Entries/snapshots were insert-only:
    every song/playlist ever sighted stayed forever (search already
    ignores entries older than 90 days, stale-if-error snapshots
    older than 30), so rows past those horizons are dead weight.
    Throttled to once a day per process; store() is the write path
    that already holds a transaction."""
    global _last_prune
    # Clock rollback: now < _last_prune made the throttle check
    # negative and prune skipped until wall time caught up --
    # potentially forever after a bad NTP step. Re-arm instead.
    if now < _last_prune:
        _last_prune = 0.0
    if now - _last_prune < 86400:
        return
    _last_prune = now
    db.execute(sql_delete(Entry).where(Entry.updated < now - 180 * 86400))
    db.execute(sql_delete(Snapshot).where(
        Snapshot.updated < now - 90 * 86400))
    # Future-dated rows (written while the clock was ahead) never
    # age out: their age stays negative and every freshness check
    # passes. A day of slack covers timezone-scale skew only.
    db.execute(sql_delete(Entry).where(Entry.updated > now + 86400))
    db.execute(sql_delete(Snapshot).where(
        Snapshot.updated > now + 86400))


def store(provider,kind,value,limit=0):
    detail=kind=='detail'
    rows=value.items if detail else value
    data={}
    for item in rows:
        if item.provider==provider and item.kind in ('song','playlist') and item.title.strip() and 0<len(item.id)<=256:
            # First sighting wins within one batch: a poorer
            # duplicate later in the same page overwrote the
            # richer first copy before the DB merge ever ran.
            data.setdefault((item.kind,item.id),clean(item))
    if not data:
        return
    now=int(time.time())
    with SessionLocal.begin() as db:
        _prune(db, now)
        if detail:
            if not value.title.strip() or value.provider!=provider or any(('song',i.id) not in data for i in rows):
                return
            summary=clean(value)
            data['playlist',value.id]=summary
            db.merge(Snapshot(provider=provider,remote=value.id,updated=now,
                              payload={'info':summary,'ids':[i.id for i in rows]}))
        elif kind=='list':
            old=db.get(Snapshot,(provider,'shelf'))
            if not old or (old.payload.get('limit') or 0)<=len([1 for k,rid in data if k=='playlist']) or old.updated+86400<now:
                db.merge(Snapshot(provider=provider,remote='shelf',updated=now,
                                  payload={'limit':len([1 for k,rid in data if k=='playlist']),'ids':[rid for k,rid in data if k=='playlist']}))
        # A poorer later sighting (search row whose cover fill failed,
        # summary without duration) must not overwrite a richer
        # indexed payload: keep existing cover/duration/subtitle/
        # counts when the new row lacks them.
        existing={}
        keys=list(data)
        for start in range(0,len(keys),500):
            chunk=keys[start:start+500]
            for entry in db.scalars(select(Entry).where(
                    Entry.provider==provider,
                    Entry.remote.in_([rid for _k,rid in chunk]))):
                existing[entry.kind,entry.remote]=entry.payload
        for key,old in existing.items():
            new=data.get(key)
            if not new or not isinstance(old,dict):
                continue
            for field in ('cover_url','subtitle'):
                if not new.get(field) and old.get(field):
                    new[field]=old[field]
            if not new.get('duration_ms') and old.get('duration_ms'):
                new['duration_ms']=old['duration_ms']
            for field in ('play_count','track_count'):
                if not new.get(field) and old.get(field):
                    new[field]=old[field]
            for field,value in (old.get('metadata') or {}).items():
                new['metadata'].setdefault(field,value)
            # Subtitle may have been restored from the old
            # payload above; the normalized relevance keys must
            # describe the payload actually stored.
            new['_norm_title']=_norm_text(new.get('title'))
            new['_norm_subtitle']=_norm_text(new.get('subtitle'))
        from sqlalchemy.dialects import postgresql,sqlite
        insert=sqlite.insert if db.bind.dialect.name=='sqlite' else postgresql.insert
        stmt=insert(Entry)
        stmt=stmt.on_conflict_do_update(index_elements=['provider','kind','remote'],
            set_={k:getattr(stmt.excluded,k) for k in ('payload','words','updated')})
        db.execute(stmt,[dict(provider=provider,kind=k,remote=rid,payload=d,updated=now,
            words=_words(d))
            for (k,rid),d in data.items()])


def read(provider,remote,limit,expired=False):
    shelf=remote=='shelf'
    with SessionLocal() as db:
        row=db.get(Snapshot,(provider,remote))
        if not row:
            return None
        age=time.time()-row.updated
        # Negative age = stamped in the future (clock rollback):
        # it would pass every freshness bound until wall time
        # caught up, serving the snapshot as fresh forever.
        if age < -300:
            return None
        if not expired and age>(86400 if shelf else 604800):
            return None
        # Stale-if-error is a bridge over an outage, not a permanent
        # archive: a months-old snapshot served on every upstream
        # 5xx hides a deleted/changed playlist forever.
        if expired and age>30*86400:
            return None
        ids=row.payload.get('ids') or []
        if shelf:
            if not expired and limit>(row.payload.get('limit') or 0):
                return None
            ids=ids[:limit]
        found={}
        for i in range(0,len(ids),500):
            query=select(Entry).where(Entry.provider==provider,Entry.kind==('playlist' if shelf else 'song'),Entry.remote.in_(ids[i:i+500]))
            found.update((x.remote,CatalogItem(**x.payload)) for x in db.scalars(query))
        if not ids or not all(key in found for key in ids):
            return None
        items=[found[key] for key in ids]
        if shelf:
            return items
        info=row.payload.get('info')
        return CatalogDetail(**info,items=items) if info else None


def delete_snapshot(provider,remote):
    """Drop one stored list snapshot (e.g. the shelf).

    The shelf snapshot is the logged-in account's personalized
    playlists; after a platform logout/account switch it must not
    resurface as the stale-if-error fallback. Song/playlist entries
    stay: they are public catalog metadata and search still uses
    them."""
    from sqlalchemy import delete as sql_delete
    with SessionLocal.begin() as db:
        db.execute(sql_delete(Snapshot).where(
            Snapshot.provider==provider,Snapshot.remote==remote))


def matches(provider,kind,text,limit,offset,admin=False):
    # Clamp like every provider search: SQLite LIMIT -1 is
    # "unlimited", so a negative limit returned the whole
    # matching index instead of a page (measured).
    limit=max(1,min(int(limit),100))
    offset=max(0,min(int(offset),100000))
    query=select(Entry).where(Entry.kind==kind)
    if provider:
        query=query.where(Entry.provider==provider)
    # Dedupe/cap tokens: "a a a ..." built one LIKE per repeat.
    tokens=list(dict.fromkeys(
        unicodedata.normalize('NFKC',text or '').casefold().split()))[:16]
    for token in tokens:
        # Token AND, not whole-string contains: "周杰伦 晴天" never
        # matched words stored as "晴天 周杰伦 ..." in title order.
        query=query.where(Entry.words.contains(token,autoescape=True))
    if not admin:
        # Pruning only drops entries past 180 days; without this
        # freshness bound, search fill/fallback resurrects songs
        # deleted upstream long ago.
        query=query.where(Entry.updated>int(time.time())-90*86400,
                          Entry.updated<=int(time.time())+300)
    with SessionLocal() as db:
        if admin:
            order=(Entry.updated.desc(),Entry.provider,Entry.remote)
            items=[CatalogItem(**e.payload) for e in db.scalars(query.order_by(*order).limit(limit).offset(offset))]
        else:
            # Relevance ordering pushed into SQL, pagination after
            # sorting: exact title, exact artist, title prefix, then
            # freshest. The old shape truncated to the 500 freshest
            # substring hits first and relevance-sorted only those,
            # so an exact-title song older than 500 fresher partial
            # matches never surfaced at all.
            needle=''.join(tokens)
            dialect=db.bind.dialect.name if db.bind else ''
            if dialect=='sqlite':
                # _norm_* (NFKC/casefold/despaced at store time)
                # first; lower() alone never folds fullwidth, so
                # an exact ＡＢＣ title ranked as a partial hit.
                # Coalesce keeps pre-norm rows ranking as before.
                title=func.coalesce(
                    func.json_extract(Entry.payload,'$._norm_title'),
                    func.lower(func.replace(
                        func.json_extract(Entry.payload,'$.title'),
                        ' ','')))
                subtitle=func.coalesce(
                    func.json_extract(
                        Entry.payload,'$._norm_subtitle'),
                    func.lower(func.replace(
                        func.json_extract(
                            Entry.payload,'$.subtitle'),' ','')))
            elif dialect=='postgresql':
                title=func.coalesce(
                    Entry.payload['_norm_title'].astext,
                    func.lower(func.replace(
                        Entry.payload['title'].astext,' ','')))
                subtitle=func.coalesce(
                    Entry.payload['_norm_subtitle'].astext,
                    func.lower(func.replace(
                        Entry.payload['subtitle'].astext,' ','')))
            else:
                title=subtitle=None
            if title is not None:
                prefix=needle.replace('\\','\\\\').replace(
                    '%','\\%').replace('_','\\_')+'%'
                order=(
                    case((title==needle,0),else_=1),
                    case((subtitle==needle,0),else_=1),
                    case((title.like(prefix,escape='\\'),0),else_=1),
                    Entry.updated.desc(),Entry.remote)
                rows=list(db.scalars(
                    query.order_by(*order).limit(limit).offset(offset)))
                items=[CatalogItem(**e.payload) for e in rows]
            else:
                rows=list(db.scalars(query))
                def rank(entry):
                    item=CatalogItem(**entry.payload)
                    title_text=''.join(unicodedata.normalize(
                        'NFKC',item.title).casefold().split())
                    artist=''.join(unicodedata.normalize(
                        'NFKC',item.subtitle).casefold().split())
                    return (title_text!=needle, artist!=needle,
                            not title_text.startswith(needle),
                            -entry.updated, entry.remote)
                rows.sort(key=rank)
                items=[CatalogItem(**e.payload)
                       for e in rows[offset:offset+limit]]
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
