"""Optional signed-off partner catalog exports mounted read-only by the operator.
Only normalized public metadata is consumed. Platform login sessions are never accepted.
"""
from datetime import datetime, timezone
from pathlib import Path
import json
import logging
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from .provider_base import clamp_int, search_norm, search_tokens
from .schemas import CatalogDetail, CatalogItem
from .ops import runtime, PROVIDERS
from .providers import PROVIDERS as PUBLIC

log = logging.getLogger('imun.licensed')
ROOT = Path('/partners')
_PARTNERS = {}


class Export(BaseModel):
    model_config=ConfigDict(extra='forbid')
    provider:str
    expires:datetime
    reference:str=Field(min_length=1,max_length=96)
    playlists:list[CatalogDetail]=Field(min_length=1,max_length=2000)


class LicensedCatalog:
    def __init__(self, name, data):
        self.name=name
        self.expiry=data.expires.timestamp()
        self.reference=data.reference
        self.playlist_map={}
        self.songs={}
        allowed={'album','album_id','artist','artists','artist_id'}
        for row in data.playlists:
            if (row.provider!=name or row.kind!='playlist' or not row.id.isascii() or not row.id.isdecimal()
                or len(row.id)>20 or row.id.startswith('0') or not row.title or row.id in self.playlist_map):
                raise ValueError('invalid playlist')
            row.metadata={}
            # Same ceiling as the public providers: an export
            # playlist with unbounded items became an unbounded
            # detail response / search scan.
            if len(row.items)>10000:
                raise ValueError('playlist too large')
            row.track_count=len(row.items)
            if row.cover_url and not row.cover_url.startswith('https://'):
                row.cover_url=''
            self.playlist_map[row.id]=row
            for song in row.items:
                if song.kind!='song' or song.provider!=name or not song.id or not song.title:
                    raise ValueError('incorrect provider')
                # Numeric song ids canonicalize like every
                # other surface: "0" is a placeholder (catalog
                # cleaning dropped it downstream, search served
                # it first) and "0123" beside "123" was one
                # song under two identities (measured).
                if song.id.isascii() and song.id.isdigit():
                    song.id=song.id.lstrip('0')
                    if not song.id:
                        raise ValueError('invalid song id')
                song.metadata={k:v for k,v in song.metadata.items() if k in allowed}
                if song.cover_url and not song.cover_url.startswith('https://'):
                    song.cover_url=''
                # First sighting wins: a later playlist's poorer
                # copy of the same song overwrote the richer one
                # in search results.
                self.songs.setdefault(song.id,song)

        self._build_search_index()

    async def playlists(self,limit):
        # Clamp + copies + play_count: limit=-1 sliced from the
        # wrong end, the summary dropped play_count the detail
        # carried, and shared objects let a caller's mutation
        # rewrite the export for every later request.
        # clamp_int, not int(): a nan/str limit raised ValueError
        # out of the shelf (every public provider clamps).
        limit=clamp_int(limit,0,100,30)
        return [CatalogItem(id=r.id,provider=self.name,kind='playlist',title=r.title,subtitle=r.subtitle,
                            track_count=len(r.items),play_count=r.play_count,
                            cover_url=r.cover_url) for r in list(self.playlist_map.values())[:limit]]

    async def playlist(self,remote_id):
        if remote_id not in self.playlist_map:
            raise HTTPException(404,'授权目录中无此歌单')
        return self.playlist_map[remote_id].model_copy(deep=True)

    async def search_songs(self,query,limit,offset):
        rows,_degraded,_more=await self.search_page(query,limit,offset)
        return rows

    def _build_search_index(self):
        # Precompute the normalized haystack/title/segments
        # once per export: search used to re-norm every song
        # for every token (20k songs x 4 tokens measured
        # 0.84-1.43s for one miss, dig500-i), inside the
        # catalog search leg's 12s budget.
        self._search_index=[
            (song,
             search_norm(' '.join([
                 song.title,song.subtitle,
                 song.metadata.get('album',''),
                 song.metadata.get('artist',''),
                 song.metadata.get('artists','')])),
             search_norm(song.title),
             {search_norm(part)
              for part in song.subtitle.split('/')})
            for song in self.songs.values()]
        self._search_index_source=id(self.songs)
        self._search_index_size=len(self.songs)

    def _ensure_search_index(self):
        if getattr(self,'_search_index_source',None)!=id(self.songs) \
                or getattr(self,'_search_index_size',None)!=len(self.songs):
            self._build_search_index()
        return self._search_index

    async def search_page(self,query,limit,offset):
        """(rows, degraded, has_more) with relevance order:
        insertion order buried the exact title under earlier
        substring hits (measured 晴天娃娃 before 晴天), and
        page length alone claimed a next page on an exact-fill
        final page."""
        limit=clamp_int(limit,0,100,30); offset=clamp_int(offset,0,100000,0)
        # Token AND, order-free, punctuation/width-insensitive
        # like the other providers' corpus search: "周杰伦 晴天"
        # and "周杰伦-晴天" missed a song titled 晴天 by 周杰伦
        # under a single substring test, fullwidth queries
        # missed, and an empty term matched the whole export
        # (measured). Shared tokenization (provider_base) so
        # CJK punctuation separators and >16-token queries
        # behave the same on every search leg (dig500-i).
        tokens=search_tokens(query)
        if not tokens:
            return [],False,False
        needle=''.join(tokens)
        token_set=set(tokens)
        hits=[entry for entry in self._ensure_search_index()
              if all(token in entry[1] for token in tokens)]
        def rank(entry):
            song,_haystack,title,segments=entry
            return (title!=needle and title not in token_set,
                    needle not in segments
                    and not segments & token_set,
                    not title.startswith(needle)
                    and not any(title.startswith(t) for t in tokens),
                    song.id)
        hits.sort(key=rank)
        return ([entry[0].model_copy(deep=True)
                 for entry in hits[offset:offset+limit]],
                False, offset+limit < len(hits))


def reload_exports():
    _PARTNERS.clear()
    for name in PROVIDERS:
        file=ROOT/(name+'.json')
        try:
            if not file.is_file():
                continue
            if file.stat().st_size>16*1024*1024: raise ValueError('oversize')
            data=Export.model_validate_json(file.read_bytes())
            if data.provider!=name or not data.expires.tzinfo: raise ValueError('invalid manifest')
            _PARTNERS[name]=LicensedCatalog(name,data)
        except (OSError,ValueError,ValidationError,OverflowError) as exc:
            # OverflowError: a validator numeric overflow in the
            # export must refuse the export, not crash boot.
            # Invalid partner export reads as 'invalid' in the
            # console; why it was refused belongs in the log.
            log.warning('partner export refused provider=%s: %s',
                        name, type(exc).__name__)
            _PARTNERS[name]=None


def mode_info(name):
    partner=_PARTNERS.get(name)
    allowed=bool(partner and partner.expiry > datetime.now(timezone.utc).timestamp())
    return {'available':allowed, 'licensed':getattr(runtime.controls,name+'_licensed'),
            'expires':int(partner.expiry) if partner else None,
            'reference':partner.reference if partner else None,
            'status':'valid' if allowed else 'expired' if partner else 'invalid' if name in _PARTNERS else 'absent'}


def backend(name):
    if name not in PUBLIC: raise HTTPException(404,'未知目录来源')
    if not getattr(runtime.controls,name+'_licensed'):
        return PUBLIC[name]
    if not mode_info(name)['available']:
        raise HTTPException(503,'授权目录不可用，请管理员检查')
    return _PARTNERS[name]
