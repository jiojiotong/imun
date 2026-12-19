"""Qishui catalog: recommended playlists, radios and mode feeds
(熟悉/新鲜/默认推荐/场景) through the server's logged-in account when
one is connected, anonymous public pages as fallback — upstream only
personalizes a request it can attribute to the account (see
account_qishui). No audio links."""
import asyncio
from collections import OrderedDict
import logging
import re
import time
import unicodedata


from .config import settings
from .provider_base import CatalogProvider, as_dict, as_list, first_text, string
from .provider_qishui_data import discover_playlists, qishui_playlist, qishui_song, track_entity, unwrap
from .schemas import CatalogDetail, CatalogItem
from .transport import UpstreamProviderError, request_json

log = logging.getLogger('imun.qishui_feed')


def _term(s: str) -> str:
    return ''.join(unicodedata.normalize('NFKC', s).casefold().split())


class QishuiCatalog(CatalogProvider):
    name = 'qishui'

    # Mode feeds are stateful upstream sessions, not anonymous one-shot
    # requests: every page must carry the session's request count and the
    # media already served, or the upstream hands back the same opening
    # batch forever (熟悉模式重复, 2026-12-18). One session per mode id,
    # kept for the process lifetime; `seen` is a ring of served song ids
    # (id -> duration_ms) so repeats are filtered even when the upstream
    # ignores played_media.
    _FEED_TARGET = 30        # fresh songs to assemble per client request
    _FEED_MAX_PAGES = 4      # upstream pages per request while topping up
    _FEED_SEEN_LIMIT = 300   # seen-ring capacity per mode
    _FEED_PLAYED_LIMIT = 20  # played_media entries sent per page

    def __init__(self):
        self._songs: OrderedDict[str, tuple[float, CatalogItem, str]] = OrderedDict()
        self._seeded = 0.0
        self._lock = asyncio.Lock()
        self._feed_sessions: dict[str, dict] = {}
        self._feed_locks: dict[str, asyncio.Lock] = {}
        self._seed_task: asyncio.Task | None = None
        self._account_page_failed_at = -3600.0

    async def _read(self, url: str, **options) -> dict:
        root = await request_json(
            self.shared_client(settings.request_timeout_seconds),
            self.name, 'POST' if 'json' in options else 'GET', url, **options)
        data = unwrap(root)
        for part in (root, data):
            for key in ('status_code', 'error_code'):
                if part.get(key) not in (None, 0, '0'):
                    raise UpstreamProviderError(self.name, 'Catalogue unavailable')
        return data

    async def playlists(self, limit: int = 30) -> list[CatalogItem]:
        # 推荐歌单 shelf: logged-in account first. The anonymous
        # beta-luna page cannot attribute the request to anyone, and
        # sending the account cookie to that host is worse — upstream
        # answers status_code 1000006 with zero playlists (measured
        # 2026-12-19). account_qishui.recommendations uses the
        # api.qishui.com shape that carries the session.
        try:
            from . import account_qishui
            async with asyncio.timeout(10):
                rows = await account_qishui.recommendations(limit)
        except Exception:
            log.warning('qishui recommended playlists account page failed',
                        exc_info=True)
            rows = None
        if rows:
            log.info('qishui shelf via account playlists=%d', len(rows))
            return rows[:limit]
        log.warning('qishui shelf anonymous fallback')
        # One discover/mix call returns only ~8-10 playlists no matter the
        # count; reroll (each call is a fresh random page) and dedupe until
        # the shelf is full. Measured 2026-12-18: 5 rounds -> 41 unique.
        found: dict[str, CatalogItem] = {}
        # Rerolls are independent draws; three at a time instead of
        # six serial RTTs in front of the shelf.
        for _ in range(2):
            pages = await asyncio.gather(*(
                self._read('https://beta-luna.douyin.com/luna/discover/mix',
                           json={'count': min(50, max(1, limit))})
                for _ in range(3)), return_exceptions=True)
            before = len(found)
            errors = []
            for page in pages:
                if isinstance(page, Exception):
                    errors.append(page)
                    continue
                for item in discover_playlists(page):
                    found.setdefault(item.id, item)
            if not found and errors:
                raise errors[0]
            if len(found) >= limit or len(found) == before:
                break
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
                                            'cursor': cursor, 'count': 50,
                                            'app_name': 'luna_pc',
                                            'device_platform': 'windows',
                                            'version_code': '30030000'})
            if data.get('playlist'):
                item = qishui_playlist(as_dict(data['playlist']))
                if not item or item.id != remote_id:
                    raise UpstreamProviderError(self.name, 'Playlist unavailable')
                summary = item
            if not summary:
                raise UpstreamProviderError(self.name, 'Incomplete playlist')
            if not isinstance(data.get('media_resources'), list):
                # Upstream answers later pages with media_resources=null
                # (measured 2026-12-18: page 1 has 3 tracks + has_more,
                # page 2 null). The Swift client returns what it has;
                # raising here turned every such playlist into a 502.
                if songs or not summary.track_count:
                    break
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

    async def _seed_corpus(self) -> None:
        async with self._lock:
            if self._songs and time.monotonic() - self._seeded <= 1800:
                return
            try:
                # Seed wide: 3 playlists held only a handful of songs,
                # so almost every query missed Qishui entirely. The
                # official search endpoint needs a signature the
                # server cannot produce (empty body, measured
                # 2026-12-18); account search is tried first in
                # catalog.py and this corpus is the fallback.
                lists = await self.playlists(30)
                semaphore = asyncio.Semaphore(6)

                async def detail(pid):
                    async with semaphore:
                        return await self.playlist(pid)

                seeded = await asyncio.gather(
                    *(detail(p.id) for p in lists),
                    return_exceptions=True)
                failed = sum(isinstance(x, Exception) for x in seeded)
                if failed:
                    log.warning('qishui corpus seeding playlist detail '
                                'failed=%d/%d', failed, len(seeded))
                feeds = await asyncio.gather(
                    # Corpus seeding must not advance (or mark seen in)
                    # the listener's default-mode session.
                    self.feed(mode={'id': 'default', 'scene': ''}, session=False),
                    self.radios(), return_exceptions=True)
                for feed in feeds:
                    if isinstance(feed, Exception):
                        log.warning('qishui corpus seeding feed failed',
                                    exc_info=feed)
                now = time.monotonic()
                for feed in feeds:
                    if isinstance(feed, list):
                        for song in feed:
                            if song.kind == 'song':
                                key = _term(' '.join((song.title, song.subtitle,
                                                      song.metadata.get('album', ''))))
                                self._songs[song.id] = now, song, key
                self._seeded = time.monotonic()
            except UpstreamProviderError:
                if not self._songs:
                    raise
                log.warning('qishui corpus reseed failed; serving '
                            'stale corpus songs=%d', len(self._songs),
                            exc_info=True)
    async def search_songs(self, query: str, limit: int = 50, offset: int = 0) -> list[CatalogItem]:
        # Only the public playlist corpus. Never return user favorites as search results.
        if not self._songs:
            await self._seed_corpus()
        elif time.monotonic() - self._seeded > 1800:
            # Stale corpus still answers: seeding is playlists() plus
            # up to 30 playlist details, and holding every search
            # behind the seed lock for that (the old behaviour) made
            # the first search after each half hour eat seconds --
            # or the catalog timeout -- for a fallback index.
            if self._seed_task is None or self._seed_task.done():
                self._seed_task = asyncio.create_task(self._seed_corpus())
                self._seed_task.add_done_callback(
                    lambda task: task.exception()
                    if not task.cancelled() else None)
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
        # Logged-in discover/mix first: the anonymous radio shelf is a
        # generic draw (anon-vs-anon overlap 19/30 vs anon-vs-cookie
        # 9/30, 2026-12-19).
        result = None
        try:
            from . import account_qishui
            async with asyncio.timeout(8):
                result = await account_qishui.discover_mix(-2)
        except Exception:
            log.warning('qishui radios account page failed', exc_info=True)
        if result:
            log.info('qishui radios via account')
        else:
            log.warning('qishui radios anonymous fallback')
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

    async def _feed_page(self, path: str, payload: dict) -> list[CatalogItem]:
        data = await self._read('https://api.qishui.com/luna/pc/feed/' + path,
                                params=self._params, json=payload)
        songs = {}
        for row in as_list(data.get('items')):
            song = qishui_song(track_entity(as_dict(row)))
            if song:
                songs.setdefault(song.id, song)
        return list(songs.values())

    @staticmethod
    def _mode_preference(mode) -> dict:
        if mode['scene']:
            return {'feed_preference': {'scene_mode_id': int(mode['scene'])}}
        if mode['id'] in ('familiar', 'fresh'):
            return {'feed_preference': {'preference_mode': mode['id']}}
        return {}

    async def feed(self, *, radio=None, mode=None, session: bool = True) -> list[CatalogItem]:
        if radio:
            payload = {'radio_id': radio, 'cursor': '', 'flow_type': 2,
                       'trigger_info': '', 'played_media': []}
            # Signed+cookie like the Swift client; the anonymous page
            # draws generic songs (0/16 recently-played-artist songs
            # vs 3/18 with the account cookie, 2026-12-19).
            songs = None
            try:
                from . import account_qishui
                async with asyncio.timeout(8):
                    songs = await account_qishui.radio_feed_page(payload)
            except Exception:
                log.warning('qishui radio account page failed radio=%s',
                            radio, exc_info=True)
            if songs:
                log.info('qishui radio via account radio=%s songs=%d',
                         radio, len(songs))
                return songs
            log.warning('qishui radio anonymous fallback radio=%s', radio)
            songs = await self._feed_page('radio/tracks', payload)
            if not songs:
                raise UpstreamProviderError(self.name, 'Public feed unavailable')
            return songs
        if not session:
            # Anonymous one-shot page (search-corpus seeding only): never
            # touches the listener session below.
            songs = await self._feed_page('song-tab', {
                'is_first_request': True, 'played_media': [],
                **self._mode_preference(mode)})
            if not songs:
                raise UpstreamProviderError(self.name, 'Public feed unavailable')
            return songs
        return await self._mode_feed(mode)

    async def account_feed_page(self, mode, payload) -> list[CatalogItem] | None:
        """Logged-in page for a mode feed, or None to fall back to the
        anonymous public page. 熟悉模式 used to go out anonymous with
        only aid/app_name/region: upstream cannot attribute
        preference_mode=familiar to anyone, so it served generic
        mainstream songs (0/29 by recently-played artists, measured
        2026-12-19) instead of the account's familiar stream (9/29,
        3 exact recent tracks, signed+cookie). Bounded so a slow
        signer/restore cannot eat the whole catalog timeout."""
        if time.monotonic() - self._account_page_failed_at < 60:
            # The signer/restore just failed; _mode_feed pages up to
            # four times per request and every request retried the
            # same 8s-bounded failure before falling back. Cool down
            # and go anonymous immediately instead.
            return None
        try:
            from . import account_qishui
            async with asyncio.timeout(8):
                page = await account_qishui.mode_feed_page(payload)
        except Exception:
            self._account_page_failed_at = time.monotonic()
            log.warning('qishui mode feed account page failed mode=%s',
                        mode['id'], exc_info=True)
            return None
        if not page:
            self._account_page_failed_at = time.monotonic()
        if page:
            log.info('qishui mode feed via account mode=%s songs=%d',
                     mode['id'], len(page))
        return page

    async def _mode_feed(self, mode) -> list[CatalogItem]:
        # Serialize per mode: two overlapping requests filtering against
        # the same seen ring would both serve the same fresh batch.
        lock = self._feed_locks.setdefault(mode['id'], asyncio.Lock())
        async with lock:
            state = self._feed_sessions.get(mode['id'])
            if state is None:
                state = {'request_count': 0, 'started_at': int(time.time()),
                         'seen': OrderedDict()}
                self._feed_sessions[mode['id']] = state
            seen: OrderedDict[str, int] = state['seen']
            collected: list[CatalogItem] = []
            collected_ids: set[str] = set()
            for _ in range(self._FEED_MAX_PAGES):
                if len(collected) >= self._FEED_TARGET:
                    break
                first = state['request_count'] == 0
                state['request_count'] += 1
                # Most recently served first, like the client's own feed
                # history; served songs are reported fully played so the
                # upstream moves past them.
                played = [{'media_id': sid, 'type': 'track',
                           'duration': max(1, mills // 1000),
                           'played_mills': mills}
                          for sid, mills in list(seen.items())[-self._FEED_PLAYED_LIMIT:][::-1]]
                payload = {'is_first_request': first,
                           'is_did_first_request': first,
                           'did_first_use_time': state['started_at'],
                           'feed_counts': {'mix_session_count': state['request_count']},
                           'played_media': played,
                           **self._mode_preference(mode)}
                try:
                    page = await self.account_feed_page(mode, payload)
                    if not page:
                        # Not logged in / signer down: anonymous public
                        # page keeps the mode playable, just generic.
                        log.warning('qishui mode feed anonymous fallback '
                                    'mode=%s', mode['id'])
                        page = await self._feed_page('song-tab', payload)
                except UpstreamProviderError:
                    # A later page failing must not 502 away fresh songs
                    # already assembled (and already marked seen).
                    if collected:
                        break
                    raise
                if not page:
                    if collected:
                        break
                    raise UpstreamProviderError(self.name, 'Public feed unavailable')
                for song in page:
                    if len(collected) >= self._FEED_TARGET:
                        # Surplus fresh songs stay unseen on purpose: the
                        # next request can still serve them instead of
                        # burning them into the ring unheard.
                        break
                    if song.id in seen or song.id in collected_ids:
                        continue
                    collected.append(song)
                    collected_ids.add(song.id)
                    seen[song.id] = song.duration_ms or 30000
                    while len(seen) > self._FEED_SEEN_LIMIT:
                        seen.popitem(last=False)
                # A page of pure repeats is not the end: the session
                # count and played_media just advanced, so the next page
                # is a different draw. Keep paging until the target is
                # met or the page budget runs out; returning fewer (even
                # zero) fresh songs beats replaying the same batch.
            return collected
