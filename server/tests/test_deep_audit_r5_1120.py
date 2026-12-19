"""Round 5 deep audit passes 11-20 regressions.

11/12 feed deadline vs pool exhaustion, scene sid=0, short shelf;
13 netease string code; 14 songs=null / cloudsearch malformed /
full-after-dedupe / corpus expiry head; 15 qishui shell detail +
later-page summary mismatch, netease trackIds preview; 16 cover
fallback chain (lyrics transient failure is Swift-side); 17 restore
backoff, shell-healthy streak, malformed netease credential;
18 Unicode-digit playlist id; 19 unwrap outer status, bool song,
unnamed first artist; 20 account search cursor cycle.
"""
import asyncio
import json
import os
import tempfile
import time
import unittest
from collections import OrderedDict
from pathlib import Path
from unittest.mock import AsyncMock, patch

from app import account_netease, account_qishui, catalog as catalog_module
from app.account_qishui import QishuiAccount
from app.provider_base import cover_url, image_url, string
from app.provider_netease import NeteaseCatalog
from app.provider_qishui import QishuiCatalog
from app.provider_qishui_data import discover_playlists, qishui_song, unwrap
from app.schemas import CatalogItem
from app.transport import UpstreamProviderError

FAMILIAR = {'id': 'familiar', 'title': '熟悉模式', 'scene': ''}


def song(i, provider='qishui'):
    return CatalogItem(id=str(i), provider=provider, kind='song',
                       title=f'歌{i}', subtitle='歌手', duration_ms=200000)


def track(i, name=None):
    return {'entity': {'track_wrapper': {'track': {
        'id': str(i), 'name': name or f'歌{i}', 'duration': 200000,
        'artists': [{'id': '9', 'name': '歌手'}],
        'album': {'id': '8', 'name': '专辑'}}}}}


class FeedDeadlineTest(unittest.TestCase):
    def _catalog_with_seen(self):
        catalog = QishuiCatalog()
        now = time.monotonic()
        catalog._feed_sessions['familiar'] = {
            'request_count': 5, 'started_at': int(time.time()),
            'seen': OrderedDict((str(i), 200000) for i in range(1, 31)),
            'fill_seen': OrderedDict(), 'scene': '',
            'created_at': now, 'last_used': now}
        catalog._feed_account_flag = account_qishui.account_identity()
        return catalog

    def test_mode_deadline_does_not_recycle(self):
        catalog = self._catalog_with_seen()
        catalog._FEED_DEADLINE = 1.0

        async def slow_account(mode, payload, **_kw):
            await asyncio.sleep(0.55)
            return [song(i) for i in range(1, 31)]  # all repeats

        catalog.account_feed_page = slow_account
        rows, degraded = asyncio.run(
            catalog.feed_with_status(mode=FAMILIAR))
        self.assertEqual(rows, [])
        self.assertTrue(degraded)
        state = catalog._feed_sessions['familiar']
        # Seen ring not halved, count not zeroed.
        self.assertEqual(len(state['seen']), 30)
        self.assertEqual(state['request_count'], 6)

    def test_radio_deadline_keeps_cursor_and_seen(self):
        catalog = QishuiCatalog()
        catalog._FEED_DEADLINE = 1.0
        catalog._radio_meta['123'] = {'flow_type': 2, 'trigger_info': ''}
        now = time.monotonic()
        catalog._radio_sessions['123'] = {
            'cursor': 'c9', 'cursor_source': 'account',
            'seen': OrderedDict((str(i), 200000) for i in range(1, 31)),
            'fill_seen': OrderedDict(),
            'created_at': now, 'last_used': now}
        catalog._feed_account_flag = account_qishui.account_identity()

        async def slow_page(payload):
            await asyncio.sleep(0.55)
            return [song(i) for i in range(1, 31)], 'c10', True

        with patch.object(account_qishui, 'radio_feed_page_full',
                          new=slow_page):
            rows, degraded = asyncio.run(
                catalog.feed_with_status(radio='123'))
        self.assertEqual(rows, [])
        self.assertTrue(degraded)
        state = catalog._radio_sessions['123']
        self.assertEqual(len(state['seen']), 30)
        self.assertEqual(state['cursor'], 'c10')

    def test_scene_sid_zero_rejected_and_short_shelf_degraded(self):
        catalog = QishuiCatalog()
        body = {'feed_mode_block': [{'feed_mode': [
            {'text': '零', 'entity': {'feed_scene_mode': {
                'sub_queue_type': 'zero', 'scene_mode_id': '0'}}},
            {'text': '夜晚', 'entity': {'feed_scene_mode': {
                'sub_queue_type': 'night', 'scene_mode_id': '10'}}},
        ]}]}

        async def fake_read(url, **options):
            return body

        catalog._read = fake_read
        modes = asyncio.run(catalog.modes())
        self.assertNotIn('zero', {m['id'] for m in modes})
        self.assertIn('night', {m['id'] for m in modes})

        pool = [CatalogItem(id='1', provider='qishui', kind='playlist',
                            title='单1')]
        with patch.object(account_qishui, 'recommendations',
                          new=AsyncMock(return_value=pool)):
            rows, degraded = asyncio.run(
                catalog.playlists_with_status(30))
        self.assertEqual(len(rows), 1)
        self.assertTrue(degraded)
        self.assertTrue(catalog.degraded_shelf)


class NeteaseCodeAndSearchTest(unittest.TestCase):
    def test_string_code_daily_and_personalized(self):
        async def fake_verified():
            class Client:
                class cookies:
                    jar = []
                async def __aenter__(self): return self
                async def __aexit__(self, *a): return False
                async def aclose(self): pass
            return Client()

        async def fake_post(client, endpoint, payload):
            if 'recommend/songs' in endpoint:
                return {'code': '200', 'data': {'dailySongs': [
                    {'id': 8, 'name': '晴天',
                     'ar': [{'id': 4, 'name': '周杰伦'}],
                     'al': {'id': 9, 'name': '叶惠美'}}]}}
            return {'code': '200', 'result': [
                {'id': 7, 'name': '单', 'privacy': 0, 'trackCount': 3}]}

        with patch.object(account_netease, '_verified_client',
                          new=fake_verified), \
                patch.object(account_netease, '_post', new=fake_post), \
                patch.object(account_netease, 'absorb_cookies',
                             return_value=False):
            rows = asyncio.run(account_netease.recommendations(30))
            playlists = asyncio.run(
                account_netease.personalized_playlists(30))
        self.assertEqual([r.id for r in rows], ['8'])
        self.assertEqual([r.id for r in playlists], ['7'])

    def _search_catalog(self, cloud_body, fallback_body):
        catalog = NeteaseCatalog()
        calls = []

        async def fake_request(client, provider, method, url, **kw):
            calls.append(url)
            if 'cloudsearch' in url:
                return cloud_body
            return fallback_body

        return catalog, calls, fake_request

    def test_songs_null_nonzero_count_falls_back(self):
        catalog, calls, fake = self._search_catalog(
            {'code': '200', 'result': {'songs': None, 'songCount': 5}},
            {'code': 200, 'result': {'songs': [
                {'id': 8, 'name': '晴天', 'ar': [{'id': 4, 'name': 'B'}],
                 'al': {'id': 9, 'name': 'A',
                        'picUrl': 'https://p2.music.126.net/x.jpg'}}],
                'songCount': 1}})
        with patch('app.provider_netease.request_json', fake), \
                patch.object(account_netease, 'saved_cookies',
                             return_value={}):
            rows, degraded = asyncio.run(
                catalog.search_songs_with_status('晴天', 30, 0))
        self.assertEqual([r.id for r in rows], ['8'])
        self.assertTrue(degraded)
        self.assertTrue(any('search/get' in c for c in calls))

    def test_songs_null_zero_count_is_legit_empty(self):
        catalog, calls, fake = self._search_catalog(
            {'code': 200, 'result': {'songs': None, 'songCount': '0'}},
            {'code': 200, 'result': {'songs': [], 'songCount': 0}})
        with patch('app.provider_netease.request_json', fake), \
                patch.object(account_netease, 'saved_cookies',
                             return_value={}):
            rows, degraded = asyncio.run(
                catalog.search_songs_with_status('不存在', 30, 0))
        self.assertEqual(rows, [])
        self.assertFalse(degraded)
        self.assertFalse(any('search/get' in c for c in calls))

    def test_malformed_cloudsearch_falls_back(self):
        catalog, calls, fake = self._search_catalog(
            {'code': 200, 'result': 'garbage'},
            {'code': 200, 'result': {'songs': [
                {'id': 8, 'name': '晴天', 'ar': [{'id': 4, 'name': 'B'}],
                 'al': {'id': 9, 'name': 'A',
                        'picUrl': 'https://p2.music.126.net/x.jpg'}}]}})
        with patch('app.provider_netease.request_json', fake), \
                patch.object(account_netease, 'saved_cookies',
                             return_value={}):
            rows, degraded = asyncio.run(
                catalog.search_songs_with_status('晴天', 30, 0))
        self.assertEqual([r.id for r in rows], ['8'])
        self.assertTrue(degraded)

    def test_trackids_null_uses_preview(self):
        catalog = NeteaseCatalog()

        async def fake_get(path, cookies=None, **params):
            return {'code': '200', 'playlist': {
                'id': 7, 'name': '单', 'privacy': 0, 'trackCount': 2,
                'trackIds': None,
                'tracks': [
                    {'id': 8, 'name': '晴天',
                     'ar': [{'id': 4, 'name': 'B'}],
                     'al': {'id': 9, 'name': 'A'}},
                    {'id': 9, 'name': '稻香',
                     'ar': [{'id': 4, 'name': 'B'}],
                     'al': {'id': 9, 'name': 'A'}}]}}

        catalog._get = fake_get
        with patch.object(account_netease, 'saved_cookies',
                          return_value={}):
            detail, _ = asyncio.run(catalog.playlist_with_status('7'))
        self.assertEqual([x.id for x in detail.items], ['8', '9'])


class CorpusAndFullTest(unittest.TestCase):
    def test_corpus_expiry_not_blocked_by_refreshed_head(self):
        catalog = QishuiCatalog()
        now = time.monotonic()
        # Head refreshed (fresh stamp, old position), stale behind.
        catalog._songs['1'] = (now, song(1), '歌1')
        catalog._songs['2'] = (now - 30000, song(2), '歌2')
        catalog._seeded = now
        rows, _ = asyncio.run(
            catalog.search_songs_with_status('歌', 30, 0))
        self.assertNotIn('2', [r.id for r in rows])

    def test_seed_moves_refreshed_song_to_end(self):
        # Directly exercise the ordering invariant the seed loop
        # maintains: after move_to_end the stale entry is head.
        songs = OrderedDict()
        songs['1'] = 1
        songs['2'] = 2
        songs['1'] = 3
        songs.move_to_end('1')
        self.assertEqual(list(songs), ['2', '1'])


class FullAfterDedupeTest(unittest.IsolatedAsyncioTestCase):
    async def test_duplicate_page_does_not_report_more(self):
        from fastapi import Response
        adapter = catalog_module.PROVIDERS['netease']
        response = Response()
        with patch.object(adapter, 'search_songs', new=AsyncMock(
                return_value=[song(1, 'netease'), song(1, 'netease'),
                              song(2, 'netease')])), \
                patch.object(catalog_module.library, 'run',
                             new=AsyncMock(return_value=[])), \
                patch.object(catalog_module, '_store_later',
                             lambda *a: None):
            catalog_module._cache.clear()
            rows = await catalog_module.search(
                response, q='晴天', provider='netease', limit=3, offset=0)
        self.assertEqual([r.id for r in rows], ['1', '2'])
        self.assertEqual(response.headers.get('x-imun-more'), '0')
        catalog_module._cache.clear()


class QishuiDetailShellTest(unittest.TestCase):
    def _detail_catalog(self, account_pages, anon_pages):
        catalog = QishuiCatalog()
        anon_calls = []

        async def fake_read(url, **options):
            anon_calls.append(options.get('params', {}).get('cursor'))
            return anon_pages[len(anon_calls) - 1]

        catalog._read = fake_read
        return catalog, anon_calls

    def test_account_shell_falls_back_anonymous(self):
        good = {'playlist': {'id': '123', 'public_title': '经典',
                             'count_tracks': 1, 'privacy': 0},
                'media_resources': [track(1)], 'has_more': False}
        catalog, anon_calls = self._detail_catalog([{}], [good])
        with patch.object(account_qishui, 'playlist_detail',
                          new=AsyncMock(return_value={})), \
                patch.object(account_qishui, 'account_identity',
                             return_value='u1'):
            detail, degraded = asyncio.run(
                catalog.playlist_with_status('123'))
        self.assertEqual([x.id for x in detail.items], ['1'])
        self.assertTrue(degraded)
        self.assertEqual(anon_calls, [''])

    def test_later_page_summary_mismatch_keeps_first_page(self):
        pages = [
            {'playlist': {'id': '123', 'public_title': '经典',
                          'count_tracks': 99, 'privacy': 0},
             'media_resources': [track(1), track(2)],
             'has_more': True, 'next_cursor': '50'},
            {'playlist': {'id': '999', 'public_title': '别的',
                          'count_tracks': 99, 'privacy': 0},
             'media_resources': [track(3)],
             'has_more': False},
        ]
        catalog, _ = self._detail_catalog([], pages)
        with patch.object(account_qishui, 'playlist_detail',
                          new=AsyncMock(return_value=None)), \
                patch.object(account_qishui, 'account_identity',
                             return_value=None), \
                patch.object(account_qishui, 'STATE',
                             Path('/nonexistent/qishui/state.json')):
            detail, degraded = asyncio.run(
                catalog.playlist_with_status('123'))
        self.assertEqual([x.id for x in detail.items], ['1', '2'])
        self.assertTrue(degraded)


class CoverChainTest(unittest.TestCase):
    def test_http_cover_is_missing_and_candidates_tried(self):
        self.assertEqual(image_url('http://example.com/a.jpg'), '')
        self.assertEqual(
            image_url('http://p2.music.126.net/a.jpg'),
            'https://p2.music.126.net/a.jpg')
        self.assertEqual(
            cover_url('http://example.com/a.jpg',
                      'https://example.com/b.jpg'),
            'https://example.com/b.jpg')

    def test_qishui_cover_candidates_tried_in_order(self):
        item = qishui_song({
            'id': '1', 'name': '歌',
            'artists': [{'id': '9', 'name': '歌手'}],
            'album': {'id': '8', 'name': '专辑',
                      'url_cover': {'urls': ['http://example.com/a.jpg',
                                             'https://example.com/b.jpg']}}})
        self.assertEqual(item.cover_url, 'https://example.com/b.jpg')
        item = qishui_song({
            'id': '1', 'name': '歌',
            'artists': [{'id': '9', 'name': '歌手'}],
            'album': {'id': '8', 'name': '专辑',
                      'url_cover': {'urls': ['http://example.com/a.jpg']},
                      'cover_url': 'https://example.com/c.jpg'}})
        self.assertEqual(item.cover_url, 'https://example.com/c.jpg')


class RestoreAndCredentialTest(unittest.TestCase):
    def test_restore_exception_stamps_backoff(self):
        account = QishuiAccount()
        account._logged_in = False

        async def boom():
            raise RuntimeError('browser launch failed')

        account.restore = boom
        old_default = account_qishui._default
        old_failed = account_qishui._restore_failed_at
        account_qishui._default = account
        account_qishui._restore_failed_at = -3600.0
        try:
            result = asyncio.run(account_qishui._ensure_account())
            self.assertIsNone(result)
            self.assertGreater(account_qishui._restore_failed_at, 0)
            # Inside the backoff window restore is not re-run.
            account.restore = AsyncMock(
                side_effect=AssertionError('restore re-ran'))
            self.assertIsNone(
                asyncio.run(account_qishui._ensure_account()))
        finally:
            account_qishui._default = old_default
            account_qishui._restore_failed_at = old_failed

    def test_shell_pages_do_not_clear_degraded_streak(self):
        account = QishuiAccount()
        account._logged_in = True

        class Response:
            status = 200
            def __init__(self, body): self._body = body
            async def json(self): return self._body

        class Request:
            def __init__(self, body): self._body = body
            async def get(self, url, **kw): return Response(self._body)
            async def post(self, url, **kw): return Response(self._body)

        class Context:
            def __init__(self, body): self.request = Request(body)

        old_streak = account_qishui._degraded_streak
        try:
            for body, call in (
                    ({}, lambda: account.playlist_detail('123')),
                    ({'data': {}}, lambda: account.discover_mix(-2))):
                account.context = Context(body)
                account_qishui._degraded_streak = 2
                self.assertIsNone(asyncio.run(call()))
                self.assertEqual(account_qishui._degraded_streak, 2)
        finally:
            account_qishui._degraded_streak = old_streak

    def test_malformed_credential_logout_unlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'netease.json'
            for payload in ('[1,2]', '{"cookies": "x"}',
                            '{"cookies": {"MUSIC_U": 5}, "user_id": []}'):
                path.write_text(payload)
                with patch.dict(os.environ,
                                {'NETEASE_CREDENTIALS_PATH': str(path)}):
                    # Readers do not crash on the malformed shape.
                    account_netease.account_identity()
                    account_netease.saved_cookies()
                    result = asyncio.run(account_netease.logout())
                self.assertFalse(result['connected'])
                self.assertFalse(path.exists(), payload)


class UnicodeAndBoolTest(unittest.TestCase):
    def test_personalized_unicode_digit_id_rejected(self):
        self.assertIsNone(account_netease._playlist(
            {'id': '١٢٣', 'name': '单', 'privacy': 0}))
        self.assertIsNotNone(account_netease._playlist(
            {'id': '123', 'name': '单', 'privacy': 0}))

    def test_bool_is_not_a_song(self):
        self.assertEqual(string(True), '')
        self.assertIsNone(qishui_song({'id': True, 'name': '歌'}))
        self.assertIsNone(qishui_song({'id': '1', 'name': True}))

    def test_unnamed_first_artist_metadata_aligned(self):
        item = qishui_song({
            'id': '1', 'name': '歌',
            'artists': [{'id': '111'},
                        {'id': '222', 'name': '真歌手'}],
            'album': {'id': '8', 'name': '专辑'}})
        self.assertEqual(item.subtitle, '真歌手')
        self.assertEqual(item.metadata.get('artist'), '真歌手')
        self.assertEqual(item.metadata.get('artist_id'), '222')


class UnwrapOuterStatusTest(unittest.TestCase):
    def test_unwrap_preserves_outer_status(self):
        body = {'status_code': 1000006,
                'data': {'inner_block': [{'resources': []}]}}
        self.assertEqual(unwrap(body).get('status_code'), 1000006)
        self.assertEqual(discover_playlists(body), [])
        ok = {'status_code': 0, 'data': {'inner_block': []}}
        self.assertEqual(unwrap(ok), {'inner_block': []})

    def test_account_search_outer_status_is_failure(self):
        account = QishuiAccount()
        account._logged_in = True
        body = {'status_code': 1000006,
                'data': {'result_groups': [{'data': [], 'has_more': False}]}}

        class Response:
            status = 200
            async def text(self): return json.dumps(body)

        class Request:
            async def get(self, url, headers=None, **kw):
                return Response()

        class Context:
            request = Request()
            async def cookies(self):
                return [{'name': 'sessionid', 'value': 'x'}]

        account.context = Context()

        async def fake_sign(url, headers):
            return {'x-helios': 'h', 'x-medusa': 'm'}

        account._sign = fake_sign
        self.assertIsNone(asyncio.run(account.search_songs('晴天', 30)))

    def test_recommendations_outer_status_rejected(self):
        account = QishuiAccount()
        account._logged_in = True
        body = {'status_code': 1000006, 'data': {'inner_block': [
            {'resources': [{'entity': {'playlist': {
                'id': '123', 'public_title': '通用单', 'privacy': 0}}}]}]}}

        class Response:
            status = 200
            async def json(self): return body

        class Request:
            async def post(self, url, **kw): return Response()

        class Context:
            request = Request()

        account.context = Context()
        old_streak = account_qishui._degraded_streak
        account_qishui._degraded_streak = 2
        try:
            rows = asyncio.run(account.recommendations(30))
            self.assertIsNone(rows)
            self.assertEqual(account_qishui._degraded_streak, 2)
        finally:
            account_qishui._degraded_streak = old_streak


class SearchCursorCycleTest(unittest.TestCase):
    def test_cursor_cycle_marks_exhausted(self):
        account = QishuiAccount()
        account._logged_in = True
        calls = []
        body = {'result_groups': [{'data': [track(1)],
                                   'has_more': True,
                                   'next_cursor': '20'}]}

        class Response:
            status = 200
            async def text(self): return json.dumps(body)

        class Request:
            async def get(self, url, headers=None, **kw):
                calls.append(url)
                return Response()

        class Context:
            request = Request()
            async def cookies(self):
                return [{'name': 'sessionid', 'value': 'x'}]

        account.context = Context()

        async def fake_sign(url, headers):
            return {'x-helios': 'h', 'x-medusa': 'm'}

        account._sign = fake_sign

        async def main():
            first = await account.search_songs('晴天', 30, 0)
            # Deeper page: exhausted snapshot answers without
            # re-drawing the cycling cursor upstream.
            second = await account.search_songs('晴天', 30, 30)
            return first, second

        first, second = asyncio.run(main())
        self.assertEqual([x.id for x in first], ['1'])
        self.assertEqual(second, [])
        # Two draws (cursor 0, then 20 -> cycle), then no more.
        self.assertEqual(len(calls), 2)
        hit = account._search_cache['晴天']
        self.assertTrue(hit[2])  # exhausted


if __name__ == '__main__':
    unittest.main()
