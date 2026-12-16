"""Public, anonymous playlist metadata. No user sessions or audio links."""
import asyncio
from collections import OrderedDict
import re
import time
import unicodedata

import httpx

from .config import settings
from .provider_base import CatalogProvider, as_dict, as_list, first_text, string
from .provider_qishui_data import qishui_playlist, qishui_song, track_entity, unwrap
from .schemas import CatalogDetail, CatalogItem
from .transport import UpstreamProviderError, request_json


def _term(s: str) -> str:
    return ''.join(unicodedata.normalize('NFKC', s).casefold().split())


class QishuiCatalog(CatalogProvider):
    name = 'qishui'

    def __init__(self):
        self._songs: OrderedDict[str, tuple[float, CatalogItem, str]] = OrderedDict()
        self._seeded = 0.0
        self._lock = asyncio.Lock()

    async def _read(self, url: str, **options) -> dict:
        async with httpx.AsyncClient(timeout=settings.request_timeout_seconds, trust_env=False,
                                     follow_redirects=False) as client:
            root = await request_json(client, self.name, 'POST' if 'json' in options else 'GET', url, **options)
        data = unwrap(root)
        for part in (root, data):
            for key in ('status_code', 'error_code'):
                if part.get(key) not in (None, 0, '0'):
                    raise UpstreamProviderError(self.name, 'Catalogue unavailable')
        return data

    async def playlists(self, limit: int = 30) -> list[CatalogItem]:
        page = await self._read('https://beta-luna.douyin.com/luna/discover/mix',
                                json={'count': min(50, max(1, limit))})
        found = {}
        for block in as_list(page.get('inner_block')):
            for resource in as_list(as_dict(block).get('resources')):
                entity = as_dict(as_dict(resource).get('entity'))
                item = qishui_playlist(as_dict(entity.get('playlist')))
                if item:
                    found.setdefault(item.id, item)
        if not found:
            raise UpstreamProviderError(self.name, 'Public playlists unavailable')
        return list(found.values())[:limit]

    async def playlist(self, remote_id: str) -> CatalogDetail:
        if not re.fullmatch('[1-9][0-9]{0,19}', remote_id):
            raise ValueError('Invalid playlist ID')
        cursor = ''
        visited, songs = set(), {}
        summary = None
        for _ in range(40):
            data = await self._read('https://api.qishui.com/luna/pc/playlist/detail',
                                    params={'aid': '386088', 'playlist_id': remote_id,
                                            'cursor': cursor, 'count': 50})
            if data.get('playlist'):
                item = qishui_playlist(as_dict(data['playlist']))
                if not item or item.id != remote_id:
                    raise UpstreamProviderError(self.name, 'Playlist unavailable')
                summary = item
            if not summary or (summary.track_count and not isinstance(data.get('media_resources'), list)):
                raise UpstreamProviderError(self.name, 'Incomplete playlist')
            for resource in as_list(data.get('media_resources')):
                entity = as_dict(as_dict(resource).get('entity')) or as_dict(resource)
                if not ('track_wrapper' in entity or 'track' in entity):
                    continue
                song = qishui_song(track_entity(entity))
                if song:
                    songs.setdefault(song.id, song)
            if string(data.get('has_more')).lower() not in ('true', '1'):
                break
            cursor = first_text(data.get('next_cursor'))
            if not cursor or cursor in visited:
                raise UpstreamProviderError(self.name, 'Invalid playlist cursor')
            visited.add(cursor)
        else:
            raise UpstreamProviderError(self.name, 'Playlist exceeds page limit')
        if summary.track_count and not songs:
            raise UpstreamProviderError(self.name, 'No available public tracks')
        now = time.monotonic()
        for song in songs.values():
            key = _term(' '.join((song.title, song.subtitle, song.metadata.get('album', ''))))
            self._songs[song.id] = now, song, key
            self._songs.move_to_end(song.id)
        while len(self._songs) > 12000:
            self._songs.popitem(last=False)
        return CatalogDetail(id=remote_id, provider=self.name, title=summary.title,
                             subtitle=summary.subtitle, cover_url=summary.cover_url,
                             track_count=summary.track_count or len(songs), items=list(songs.values()))

    async def search_songs(self, query: str, limit: int = 50, offset: int = 0) -> list[CatalogItem]:
        # Only the public playlist corpus. Never return user favorites as search results.
        async with self._lock:
            if not self._songs or time.monotonic() - self._seeded > 1800:
                try:
                    lists = await self.playlists(3)
                    await asyncio.gather(*(self.playlist(p.id) for p in lists[:3]), return_exceptions=True)
                    self._seeded = time.monotonic()
                except UpstreamProviderError:
                    if not self._songs:
                        raise
        cutoff = time.monotonic() - 21600
        while self._songs and next(iter(self._songs.values()))[0] < cutoff:
            self._songs.popitem(last=False)
        if not self._songs:
            raise UpstreamProviderError(self.name, 'Playlist index not ready')
        needle = _term(query)
        hits = [s for _, s, index in self._songs.values() if needle in index]
        hits.sort(key=lambda song: (_term(song.title) != needle, song.id))
        return hits[offset:offset + limit]

    _params = {'aid': 386088, 'app_name': 'luna_pc', 'region': 'cn'}

    async def radios(self) -> list[CatalogItem]:
        from .provider_qishui_data import _cover
        result = await self._read('https://api.qishui.com/luna/pc/discover/mix', params=self._params,
                                  json={'block_type': 'discover_playlist_mix', 'sub_channel_id': -2,
                                        'exposure_radio_list': []})
        stations = {}
        for block in as_list(result.get('inner_block')):
            for res in as_list(as_dict(block).get('resources')):
                if as_dict(res).get('type') != 'radio':
                    continue
                rid = string(res.get('resource_id'))
                style = as_dict(res.get('style'))
                title = string(style.get('title'))
                if not re.fullmatch('[1-9][0-9]{0,19}', rid) or not title:
                    continue
                covers = as_list(style.get('cover_url_list'))
                stations[rid] = CatalogItem(id=rid, provider=self.name, kind='radio', title=title,
                                             cover_url=_cover(covers[0]) if covers else '')
        if not stations:
            raise UpstreamProviderError(self.name, 'Radio metadata unavailable')
        return list(stations.values())

    async def modes(self) -> list[dict[str, str]]:
        data = await self._read('https://api.qishui.com/luna/pc/feed/mode', params=self._params, json={})
        result = {'default':{'id':'default','title':'默认推荐','scene':''},
                  'familiar':{'id':'familiar','title':'熟悉模式','scene':''},
                  'fresh':{'id':'fresh','title':'新鲜模式','scene':''}}
        for block in as_list(data.get('feed_mode_block')):
            for raw in as_list(as_dict(block).get('feed_mode')):
                entry = as_dict(raw)
                obj = as_dict(as_dict(entry.get('entity')).get('feed_scene_mode'))
                key = string(obj.get('sub_queue_type'))
                title = string(entry.get('text'))
                sid = string(obj.get('scene_mode_id'))
                if re.fullmatch('[a-zA-Z0-9_]{1,64}',key) and title and sid.isdecimal():
                    result[key] = {'id':key,'title':title,'scene':sid}
        return list(result.values())

    async def feed(self, *, radio=None, mode=None) -> list[CatalogItem]:
        params = self._params
        if radio:
            path = 'radio/tracks'
            payload = {'radio_id':radio, 'cursor':'', 'flow_type':2, 'trigger_info':'', 'played_media':[]}
        else:
            path = 'song-tab'
            payload = {'is_first_request':True, 'played_media':[]}
            if mode['scene']:
                payload['feed_preference'] = {'scene_mode_id':int(mode['scene'])}
            elif mode['id'] in ('familiar','fresh'):
                payload['feed_preference'] = {'preference_mode':mode['id']}
        data = await self._read('https://api.qishui.com/luna/pc/feed/'+path, params=params, json=payload)
        songs = {}
        for row in as_list(data.get('items')):
            song = qishui_song(track_entity(as_dict(row)))
            if song:
                songs.setdefault(song.id, song)
        if not songs:
            raise UpstreamProviderError(self.name, 'Public feed unavailable')
        return list(songs.values())
