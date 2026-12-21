"""Bug hunt 路2 (next): catalog/mode/radio/playlist/account.

Probe evidence (改前): licensed export metadata=10**400 raised
OverflowError out of validation (reload_exports boot crash);
favorite payload with a 5000-digit int 500ed the list;
status_failed('9'*5000) raised ValueError; netease detail
15000 tracks served 10000 degraded=False (pinned full TTL);
shared-jar cookie rotation merged into a concurrent anonymous
request; music_index matches returned drifted-id/wrong-provider
payloads and one corrupt existing row poisoned a whole store
batch; licensed limit=nan raised; qishui artist_id='!! !!'
rode into metadata.
"""
import asyncio
import json
import time
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import account_netease, catalog, music_index
from app.licensed import Export, LicensedCatalog
from app.provider_base import bounded_int, string
from app.provider_netease import NeteaseCatalog
from app.provider_qishui import QishuiCatalog
from app.provider_qishui_data import cursor_text, qishui_song, status_failed
from app.schemas import CatalogItem, FavoriteResponse, clean_payload


class NumericOverflowTest(unittest.TestCase):
    def test_catalog_metadata_huge_int_dropped_not_raised(self):
        for value in (10 ** 400, 10 ** 5000):
            item = CatalogItem(id='1', provider='netease', kind='song',
                               title='x', metadata={'duration_ms': value})
            self.assertEqual(item.metadata, {})
        item = CatalogItem(id='1', provider='netease', kind='song',
                           title='x', metadata={'duration_ms': 213000})
        self.assertEqual(item.metadata, {'duration_ms': '213000'})

    def test_licensed_export_huge_metadata_validates(self):
        body = json.dumps({
            "provider": "netease",
            "expires": "2099-01-01T00:00:00+00:00", "reference": "x",
            "playlists": [{"id": "123", "provider": "netease",
                           "kind": "playlist", "title": "p",
                           "items": [{"id": "1", "provider": "netease",
                                      "kind": "song", "title": "s",
                                      "metadata": {
                                          "duration_ms": 10 ** 400}}]}]})
        Export.model_validate_json(body)  # must not raise OverflowError

    def test_clean_payload_huge_and_nonfinite(self):
        self.assertEqual(clean_payload({'a': 10 ** 5000}), {})
        self.assertEqual(clean_payload({'a': float('inf'),
                                        'b': float('nan')}), {})
        self.assertEqual(clean_payload({'a': 123}), {'a': '123'})

    def test_favorite_payload_digit_cap_reads_empty(self):
        row = FavoriteResponse(
            id=1, kind='song', provider='netease', remote_id='1',
            title='x', subtitle='', cover_url='',
            payload='{"duration_ms":' + '9' * 5000 + '}',
            created_at='2026-01-01T00:00:00')
        self.assertEqual(row.payload, {})

    def test_status_failed_huge_digit_string(self):
        self.assertTrue(status_failed({'status_code': '9' * 5000}))
        self.assertFalse(status_failed({'status_code': '0' * 5000}))
        self.assertFalse(status_failed({'status_code': '0.0'}))

    def test_string_and_cursor_huge_int(self):
        self.assertEqual(string(10 ** 5000), '')
        self.assertEqual(cursor_text(10 ** 5000), '')
        self.assertEqual(account_netease._uid_text(10 ** 5000), '')

    def test_bounded_int_display_overflow_caps(self):
        self.assertEqual(bounded_int('1e308万'), 10 ** 15)
        self.assertEqual(bounded_int('12.3万'), 123000)


class LicensedClampTest(unittest.TestCase):
    def _catalog(self):
        data = Export.model_validate({
            "provider": "netease",
            "expires": "2099-01-01T00:00:00+00:00", "reference": "x",
            "playlists": [{"id": "123", "provider": "netease",
                           "kind": "playlist", "title": "p",
                           "items": [{"id": "1", "provider": "netease",
                                      "kind": "song", "title": "晴天"}]}]})
        return LicensedCatalog('netease', data)

    def test_nan_and_str_limits_clamp(self):
        cat = self._catalog()
        rows = asyncio.run(cat.playlists(float('nan')))
        self.assertEqual(len(rows), 1)
        rows, degraded, more = asyncio.run(
            cat.search_page('晴天', float('nan'), 'x'))
        self.assertEqual(len(rows), 1)
        self.assertFalse(more)


class NeteaseDetailCapTest(unittest.TestCase):
    def _detail(self, total, track_ids):
        cat = NeteaseCatalog()

        async def fake_get(path, cookies=None, **params):
            if 'playlist/detail' in path:
                return {"code": 200, "playlist": {
                    "id": 123, "name": "big", "trackCount": total,
                    "tracks": [], "trackIds": track_ids}}
            ids = [x["id"] for x in json.loads(params["c"])]
            return {"code": 200, "songs": [
                {"id": i, "name": f"s{i}", "ar": [{"name": "a"}],
                 "al": {"name": "al"}, "dt": 1000} for i in ids]}

        async def go():
            with patch.object(cat, '_get', side_effect=fake_get), \
                    patch.object(account_netease, 'saved_cookies',
                                 return_value={}):
                return await cat.playlist_with_status('123')
        return asyncio.run(go())

    def test_membership_past_cap_is_degraded(self):
        detail, degraded = self._detail(
            15000, [{"id": i + 1} for i in range(15000)])
        self.assertEqual(len(detail.items), 10000)
        self.assertTrue(degraded)

    def test_dict_track_ids_complete_not_degraded(self):
        detail, degraded = self._detail(
            3, {str(i): {"id": i} for i in (1, 2, 3)})
        self.assertEqual(len(detail.items), 3)
        self.assertFalse(degraded)


class SharedJarCookieTest(unittest.TestCase):
    """A rotated account cookie landing in the shared jar between
    an anonymous request's acquire and send must not ride along."""

    def _run_poisoned(self, cat, call):
        seen = []

        async def go():
            client = cat.shared_client(5)

            def handler(req):
                seen.append(req.headers.get('cookie', ''))
                return httpx.Response(200, json={
                    'code': 200, 'playlists': [],
                    'result': {'songs': []},
                    'status_code': 0, 'inner_block': []})
            client._transport = httpx.MockTransport(handler)
            # Concurrent account response rotated a cookie into
            # the jar after this request acquired the client;
            # the acquire inside the call must not be what saves
            # it (patch it out), the explicit header must.
            client.cookies.set('MUSIC_U', 'secret-session',
                               domain='music.163.com')
            client.cookies.set('sessionid', 'secret-session',
                               domain='api.qishui.com')
            with patch.object(cat, 'shared_client',
                              return_value=client):
                await call(cat)
        asyncio.run(go())
        return seen

    def test_netease_anonymous_get_sends_no_jar_cookie(self):
        seen = self._run_poisoned(
            NeteaseCatalog(),
            lambda cat: cat._get('/playlist/list', limit=1))
        self.assertEqual(seen, [''])

    def test_qishui_anonymous_read_sends_no_jar_cookie(self):
        seen = self._run_poisoned(
            QishuiCatalog(),
            lambda cat: cat._read(
                'https://api.qishui.com/luna/pc/feed/mode', json={}))
        self.assertEqual(seen, [''])


class MusicIndexIdentityTest(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine('sqlite://')
        music_index.Base.metadata.create_all(
            self.engine, tables=[music_index.Entry.__table__,
                                 music_index.Snapshot.__table__])
        self.maker = sessionmaker(bind=self.engine)
        self.now = int(time.time())

    def _add(self, remote, payload, words='晴天 周杰伦'):
        with self.maker.begin() as db:
            db.add(music_index.Entry(
                provider='netease', kind='song', remote=remote,
                payload=payload, words=words, updated=self.now))

    def test_matches_drops_drifted_payloads(self):
        self._add('111', {'id': '999', 'provider': 'netease',
                          'kind': 'song', 'title': '晴天',
                          'subtitle': '周杰伦', 'cover_url': '',
                          'metadata': {}})
        self._add('222', {'id': '222', 'provider': 'qishui',
                          'kind': 'song', 'title': '晴天',
                          'subtitle': 'x', 'cover_url': '',
                          'metadata': {}})
        self._add('333', {'id': '333', 'provider': 'netease',
                          'kind': 'song', 'title': '晴天',
                          'subtitle': '周杰伦', 'cover_url': '',
                          'metadata': {}})
        with patch.object(music_index, 'SessionLocal', self.maker):
            rows = music_index.matches('netease', 'song', '晴天', 10, 0)
        self.assertEqual([r.id for r in rows], ['333'])

    def test_store_corrupt_existing_row_does_not_poison_batch(self):
        self._add('333', {'id': '333', 'provider': 'netease',
                          'kind': 'song', 'title': '旧', 'subtitle': '',
                          'cover_url': 123, 'metadata': ['corrupt']},
                  words='旧')
        with patch.object(music_index, 'SessionLocal', self.maker):
            music_index.store('netease', 'songs', [
                CatalogItem(id='333', provider='netease', kind='song',
                            title='新歌', subtitle='歌手'),
                CatalogItem(id='444', provider='netease', kind='song',
                            title='另一首', subtitle='歌手')])
            rows = music_index.matches('netease', 'song', '另一首', 10, 0)
        self.assertEqual([r.id for r in rows], ['444'])

    def test_matches_nan_limit_clamps(self):
        with patch.object(music_index, 'SessionLocal', self.maker):
            self.assertEqual(music_index.matches(
                'netease', 'song', '晴天', float('nan'), 'x'), [])


class QishuiArtistIdTest(unittest.TestCase):
    def test_garbage_artist_id_dropped(self):
        song = qishui_song({'id': '123', 'name': 'x',
                            'artists': [{'id': '!! !!', 'name': '歌手'}]})
        self.assertNotIn('artist_id', song.metadata)
        song = qishui_song({'id': '123', 'name': 'x',
                            'artists': [{'id': '456', 'name': '歌手'}]})
        self.assertEqual(song.metadata['artist_id'], '456')


class CatalogCacheRaceTest(unittest.TestCase):
    def test_hit_survives_concurrent_cache_clear(self):
        async def go():
            catalog._cache.clear()
            catalog._pending.clear()

            async def fetch():
                return (['row'], False)
            await catalog._cached(('netease', 'list', 1), 300, fetch)
            # Simulate the account-transition thread clearing the
            # cache between the hit get and the LRU touch.
            real_get = catalog._cache.get

            def clearing_get(key, default=None):
                hit = real_get(key, default)
                catalog._cache.clear()
                return hit
            with patch.object(catalog._cache, 'get', clearing_get):
                return await catalog._cached(
                    ('netease', 'list', 1), 300, fetch)
        self.assertEqual(asyncio.run(go()), (['row'], False))


if __name__ == '__main__':
    unittest.main()


class QishuiDetailOverlapTest(unittest.TestCase):
    def _detail(self, count_tracks, pages):
        cat = QishuiCatalog()
        playlist = {'id': '7397123456789100001',
                    'public_title': '电音',
                    'count_tracks': count_tracks}

        def row(i):
            return {'entity': {'track_wrapper': {'track': {
                'name': '春日', 'id': str(i), 'duration': 218133,
                'artists': [{'name': '某某'}]}}}}
        bodies = []
        for index, page in enumerate(pages):
            body = {'playlist': playlist,
                    'media_resources': [row(i) for i in page]}
            if index < len(pages) - 1:
                body.update(next_cursor=str(index + 1), has_more=True)
            bodies.append(body)

        async def go():
            with patch.object(cat, '_read',
                              AsyncMock(side_effect=bodies)), \
                    patch('app.account_qishui.playlist_detail',
                          AsyncMock(return_value=None)), \
                    patch('app.account_qishui.account_identity',
                          return_value=None), \
                    patch('app.account_qishui.STATE') as state:
                state.exists.return_value = False
                return await cat.playlist_with_status(
                    '7397123456789100001')
        return asyncio.run(go())

    def test_page_overlap_trimmed_to_track_count(self):
        detail, degraded = self._detail(2, [[1], [1, 2]])
        self.assertEqual([s.id for s in detail.items], ['1', '2'])
        self.assertEqual(detail.track_count, 2)
        self.assertFalse(degraded)

    def test_legit_duplicate_preserved_when_count_agrees(self):
        detail, degraded = self._detail(3, [[1, 1, 2]])
        self.assertEqual([s.id for s in detail.items],
                         ['1', '1', '2'])
        self.assertEqual(detail.track_count, 3)
        self.assertFalse(degraded)
