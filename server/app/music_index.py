"""Public catalog metadata only. Private libraries and licensed exports stay separate."""
import time
import unicodedata
import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from sqlalchemy import String, Text, Integer, JSON, delete as sql_delete, select, func, case, or_
from sqlalchemy.orm import mapped_column, Mapped
from .db import Base, SessionLocal
from .provider_base import clamp_int, search_tokens
from .schemas import CatalogItem, CatalogDetail, prefer_cover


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
    # Punctuation/format stripped like query tokens: a title
    # "晴天 (Live)" normed with parentheses never equalled the
    # stripped needle "晴天live" for exact-title ranking.
    return ''.join(
        ch for ch in unicodedata.normalize(
            'NFKC', value or '').casefold()
        if not unicodedata.category(ch).startswith(('P', 'Z', 'C')))


def _words(data):
    spaced = unicodedata.normalize('NFKC', ' '.join([
        data['title'], data['subtitle'],
        data['metadata'].get('artist', ''),
        data['metadata'].get('artists', ''),
        data['metadata'].get('album', '')])).casefold()
    # Also the despaced form: a title stored as "晴 天" never
    # matched the token "晴天" (the qishui corpus, which strips
    # spaces, found it; the local index did not -- measured).
    # And the punctuation-stripped form: query tokens are
    # stripped the same way (see matches), so "dont" finds
    # "don't" and "晴天live" finds "晴天 (Live)".
    stripped = ''.join(
        ch for ch in spaced
        if not unicodedata.category(ch).startswith(('P', 'Z', 'C')))
    return spaced + ' ' + ''.join(spaced.split()) + ' ' + stripped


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
            # One wrong-provider/blank row used to poison the
            # whole store: no snapshot and none of the valid
            # songs indexed either (measured). Snapshot the
            # valid subset; entries below index regardless.
            # Per-row validity, not id presence in data: an
            # invalid twin (wrong provider, same id) counted
            # into the snapshot and read() served the valid
            # song twice (measured).
            valid_ids=[i.id for i in rows
                       if i.provider==provider and i.kind=='song'
                       and i.title.strip()
                       and 0<len(i.id)<=256
                       and ('song',i.id) in data]
            if value.title.strip() and value.provider==provider and valid_ids:
                summary=clean(value)
                data['playlist',value.id]=summary
                db.merge(Snapshot(provider=provider,remote=value.id,updated=now,
                                  payload={'info':summary,'ids':valid_ids}))
        elif kind=='list':
            old=db.get(Snapshot,(provider,'shelf'))
            old_limit=(old.payload.get('limit') or 0) if old and isinstance(old.payload,dict) else 0
            if not old or old_limit<=len([1 for k,rid in data if k=='playlist']) or old.updated+86400<now:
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
            # A corrupt existing payload (metadata as a list,
            # cover_url as a number) raised AttributeError here
            # and poisoned the whole store batch: every song in
            # it stayed unindexed on every later sighting too
            # (measured: the healthy second song never landed).
            # Only well-typed old fields merge back.
            # Cover merge: a poorer later sighting (plain-http
            # cover) must not overwrite a stored https one, not
            # only a missing one (dig round 4).
            if isinstance(old.get('cover_url'), str) and old['cover_url']:
                new['cover_url']=prefer_cover(
                    new.get('cover_url') or '', old['cover_url'])
            if not new.get('subtitle') and isinstance(
                    old.get('subtitle'), str) and old['subtitle']:
                new['subtitle']=old['subtitle']
            # Finite positive only: an inf/negative legacy
            # count merged back forever (JSON payload carried
            # Infinity, which strict parsers refuse).
            if not new.get('duration_ms') and isinstance(
                    old.get('duration_ms'), (int, float)) \
                    and not isinstance(old.get('duration_ms'), bool) \
                    and 0 < old['duration_ms'] <= 10**15:
                new['duration_ms']=old['duration_ms']
            for field in ('play_count','track_count'):
                if not new.get(field) and isinstance(
                        old.get(field), (int, float)) \
                        and not isinstance(old.get(field), bool) \
                        and 0 < old[field] <= 10**15:
                    new[field]=old[field]
            old_meta = old.get('metadata')
            if isinstance(old_meta, dict):
                # Same whitelist clean() applies on write: a
                # legacy payload's unknown keys (playback
                # handles) resurrected into every later store.
                for field,value in old_meta.items():
                    if isinstance(value, str) and field in {
                            'album','artists','artist',
                            'album_id','artist_id'}:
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


def _item(payload):
    """CatalogItem from a stored payload, or None if corrupt.

    A hand-edited / older-build row (payload as list/str)
    raised TypeError out of read/matches, which run() did not
    catch: one corrupt index row 502'd search/shelf/detail
    despite a healthy upstream (measured)."""
    if not isinstance(payload, dict):
        return None
    try:
        return CatalogItem(**payload)
    except Exception:
        return None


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
        if not isinstance(row.payload,dict):
            return None
        ids=row.payload.get('ids') or []
        if not isinstance(ids,list) or not all(
                isinstance(i,str) for i in ids):
            return None
        if shelf:
            if not expired and limit>(row.payload.get('limit') or 0):
                return None
            ids=ids[:limit]
        found={}
        for i in range(0,len(ids),500):
            query=select(Entry).where(Entry.provider==provider,Entry.kind==('playlist' if shelf else 'song'),Entry.remote.in_(ids[i:i+500]))
            for x in db.scalars(query):
                if (item:=_item(x.payload)) is not None:
                    # Payload identity must match its row: a
                    # drifted/hand-edited payload read back as a
                    # different song/playlist under this id.
                    if item.id==x.remote and item.provider==provider \
                            and item.kind==('playlist' if shelf else 'song'):
                        found[x.remote]=item
        if not ids or not all(key in found for key in ids):
            return None
        items=[found[key] for key in ids]
        if shelf:
            return items
        info=row.payload.get('info')
        if not isinstance(info,dict):
            return None
        # Snapshot identity must match the requested playlist:
        # a drifted info payload served playlist 999's detail
        # for playlist 123 as the stale-if-error fallback
        # (measured), and catalog's upstream identity check
        # never sees the snapshot path.
        if str(info.get('id') or '')!=str(remote) \
                or info.get('provider')!=provider \
                or info.get('kind')!='playlist':
            return None
        try:
            return CatalogDetail(**info,items=items)
        except Exception:
            return None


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
    # 101, not 100: catalog's local fallback asks count+1
    # (count max 100) for a has-more witness row.
    # clamp_int: int(nan)/int('x') raised out of matches()
    # instead of paging like every provider search does.
    limit=clamp_int(limit,1,101,30)
    offset=clamp_int(offset,0,100000,0)
    query=select(Entry).where(Entry.kind==kind)
    if provider:
        query=query.where(Entry.provider==provider)
    # Dedupe tokens: "a a a ..." built one LIKE per repeat.
    # Punctuation-insensitive like the qishui corpus/licensed
    # search: "周杰伦-晴天" and "晴天。" were single tokens that
    # never occur in words, so local fill/fallback missed songs
    # the other legs found (measured). Shared tokenization:
    # CJK punctuation separators and >16-token queries behaved
    # differently here than on the other legs (dig500-i).
    tokens=search_tokens(text)
    if not tokens and not admin:
        # A punctuation-only query matched the whole index
        # (no LIKE clauses) and filled search with freshest
        # unrelated songs.
        return []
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
        def _row_item(entry):
            # Payload identity must match its row, like read():
            # a drifted payload (remote=111, payload id=999, or
            # provider=qishui under a netease row) read back as
            # that other song/provider in search fill (measured).
            item=_item(entry.payload)
            if item is None or item.id!=entry.remote \
                    or item.kind!=entry.kind \
                    or item.provider!=entry.provider \
                    or (provider and item.provider!=provider):
                # entry.provider check is unconditional: the
                # admin library (provider='') served a qishui
                # payload filed under a netease row.
                return None
            return item
        if admin:
            order=(Entry.updated.desc(),Entry.provider,Entry.remote)
            items=[item for e in db.scalars(query.order_by(*order).limit(limit).offset(offset))
                   if (item:=_row_item(e)) is not None]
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
                def _prefix(term):
                    return term.replace('\\','\\\\').replace(
                        '%','\\%').replace('_','\\_')+'%'
                # Token-wise exactness too: "周杰伦 晴天" needle
                # is the joined string no title/subtitle equals,
                # so the exact song ranked behind fresher
                # partial hits (measured 晴天娃娃 before 晴天).
                # Token-wise prefix likewise: "周杰伦 晴" ranked
                # a fresher 夜曲晴 above 晴天 because only the
                # joined needle was prefix-tested (dig500-i).
                # Ranking only, so the prefix terms stay capped.
                prefix_terms=[needle]+tokens[:16]
                order=(
                    case((title==needle,0),
                         (title.in_(tokens),0),else_=1),
                    case((subtitle==needle,0),
                         (subtitle.in_(tokens),0),else_=1),
                    case((or_(*[title.like(_prefix(term),
                                            escape='\\')
                                for term in prefix_terms]),0),
                         else_=1),
                    Entry.updated.desc(),Entry.remote)
                rows=list(db.scalars(
                    query.order_by(*order).limit(limit).offset(offset)))
                items=[item for e in rows
                       if (item:=_row_item(e)) is not None]
            else:
                rows=[e for e in db.scalars(query)
                      if _row_item(e) is not None]
                def rank(entry):
                    item=_item(entry.payload)
                    title_text=_norm_text(item.title)
                    artist=_norm_text(item.subtitle)
                    return (title_text!=needle
                            and title_text not in tokens,
                            artist!=needle
                            and artist not in tokens,
                            not title_text.startswith(needle)
                            and not any(title_text.startswith(t)
                                        for t in tokens),
                            -entry.updated, entry.remote)
                rows.sort(key=rank)
                items=[_row_item(e)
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
    except Exception:
        # The index is a fallback cache, never the answer: any
        # failure shape (corrupt payload TypeError/AttributeError
        # escaped the old narrow tuple and 502'd search/shelf
        # despite a healthy upstream, measured) degrades to
        # "no local copy", logged with the traceback.
        logging.warning('Music index operation unavailable: %s',
                        fn.__name__, exc_info=True)
        return None
