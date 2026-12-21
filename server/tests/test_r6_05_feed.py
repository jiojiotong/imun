"""Round 6 deep audit passes 21-25 regressions.

21 feed paging combos: fill->account recovery repeat, account
switch mid-assembly, cancel burning seen/count, recycle with no
time left. 22 radio cursor combos: oversized/float cursor,
radio_meta expiry. 23 search paging: aggregate partial failure
then load-more walks the missing page; corpus clamp/blank/copy.
24 shelf combos: duplicate ids counting as a full healthy shelf,
truncated playlist detail pinned at full TTL. 25 upstream
malformed responses at the provider layer (local mocks only):
nested nulls, float/huge ids, string/negative durations,
protocol-relative covers.
"""
import asyncio
import time
import unittest
from collections import OrderedDict
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import Response

from app import account_netease, account_qishui
from app import catalog as catalog_module
from app.provider_netease import NeteaseCatalog, _song as netease_song
from app.provider_netease import _summary as netease_summary
from app.provider_qishui import QishuiCatalog
from app.provider_qishui_data import qishui_playlist, qishui_song
from app.provider_qishui_data import track_entity
from app.schemas import CatalogItem
from app.transport import UpstreamProviderError

FAMILIAR = {'id': 'familiar', 'title': '熟悉模式', 'scene': ''}
FRESH = {'id': 'fresh', 'title': '新鲜模式', 'scene': ''}


def song(i, provider='qishui'):
    return CatalogItem(id=str(i), provider=provider, kind='song',
                       title=f'歌{i}', subtitle='歌手',
                       duration_ms=200000)


def page(ids, **extra):
    data = {'items': [
        {'entity': {'track': {'id': str(i), 'name': f'歌{i}',
                              'duration': 200000}}}
        for i in ids]}
    data.update(extra)
    return data


class FakeClock:
    """provider_qishui.time stand-in: monotonic only moves when a
    mock page advances it, so deadline/recycle timing is exact."""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def time(self):
        return 1700000000.0


class Pass21FeedComboTest(unittest.IsolatedAsyncioTestCase):
    async def test_fill_batch_not_reserved_verbatim_on_recovery(self):
        catalog = QishuiCatalog()
        state = {'account': []}

        async def account_page(mode, payload, **_kw):
            return state['account']

        async def fake_read(url, **_options):
            return page(range(1, 31))

        catalog.account_feed_page = account_page
        catalog._read = fake_read
        first, degraded = await catalog.feed_with_status(mode=FAMILIAR)
        self.assertEqual(len(first), 30)
        self.assertTrue(degraded)
        # Account recovers serving exactly the fill batch: it must
        # page past the repeats (recycle oldest half at worst),
        # not hand back the same 30 verbatim as a healthy draw.
        state['account'] = [song(i) for i in range(1, 31)]
        second, _ = await catalog.feed_with_status(mode=FAMILIAR)
        self.assertEqual([x.id for x in second],
                         [str(i) for i in range(1, 16)])

    async def test_account_switch_mid_assembly_keeps_inflight(self):
        catalog = QishuiCatalog()
        ident = {'value': 'a1'}

        async def account_page(mode, payload, **_kw):
            if mode['id'] == 'familiar':
                await asyncio.sleep(0.2)
            return [song(i) for i in range(1, 31)]

        catalog.account_feed_page = account_page
        with patch.object(account_qishui, 'account_identity',
                          lambda: ident['value']):
            task = asyncio.create_task(
                catalog.feed_with_status(mode=FAMILIAR))
            await asyncio.sleep(0.05)
            ident['value'] = 'a2'
            fresh, _ = await catalog.feed_with_status(mode=FRESH)
            familiar, _ = await task
            self.assertEqual(len(fresh), 30)
            self.assertEqual(len(familiar), 30)
            # In-flight session was not cleared under its owner...
            self.assertIn('familiar', catalog._feed_sessions)
            self.assertEqual(
                len(catalog._feed_sessions['familiar']['seen']), 30)
            # ...but it belongs to a1: the next a2 request resets
            # it instead of filtering with a1's seen ring.
            again, _ = await catalog.feed_with_status(mode=FAMILIAR)
            self.assertEqual(len(again), 30)
            self.assertEqual(
                catalog._feed_sessions['familiar']['account_flag'],
                'a2')

    async def test_cancel_rolls_back_seen_and_count(self):
        catalog = QishuiCatalog()
        calls = {'n': 0}

        async def account_page(mode, payload, **_kw):
            calls['n'] += 1
            if calls['n'] == 2:
                await asyncio.sleep(10)
            # Below the soft target, so the live assembly pages
            # again (call 2) instead of serving + prefetching.
            return [song(i) for i in range(1, 4)]

        catalog.account_feed_page = account_page
        task = asyncio.create_task(
            catalog.feed_with_status(mode=FAMILIAR))
        await asyncio.sleep(0.05)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        state = catalog._feed_sessions['familiar']
        self.assertEqual(list(state['seen']), [])
        self.assertEqual(state['request_count'], 0)

    async def test_recycle_skipped_when_no_time_left(self):
        catalog = QishuiCatalog()
        clock = FakeClock()
        now = clock.now
        catalog._feed_sessions['familiar'] = {
            'request_count': 1, 'started_at': int(clock.time()),
            'seen': OrderedDict((str(i), 200000)
                                for i in range(1, 31)),
            'fill_seen': OrderedDict(), 'scene': '',
            'created_at': now, 'last_used': now}
        catalog._feed_account_flag = \
            account_qishui.account_identity()

        async def slow_repeats(mode, payload, **_kw):
            clock.now += 5.0  # 4 pages eat the whole 20s budget
            return [song(i) for i in range(1, 31)]

        catalog.account_feed_page = slow_repeats
        with patch('app.provider_qishui.time', clock):
            rows, degraded = await catalog.feed_with_status(
                mode=FAMILIAR)
        self.assertEqual(rows, [])
        self.assertTrue(degraded)
        state = catalog._feed_sessions['familiar']
        self.assertEqual(len(state['seen']), 30)
        self.assertEqual(state['request_count'], 5)


class Pass22RadioComboTest(unittest.IsolatedAsyncioTestCase):
    def _catalog(self):
        catalog = QishuiCatalog()
        catalog._feed_account_flag = 'a1'
        catalog._radio_meta['123'] = {'flow_type': 2,
                                      'trigger_info': ''}
        return catalog

    async def test_oversized_and_float_cursor_not_sent_back(self):
        catalog = self._catalog()
        catalog._radio_failed_at = time.monotonic()
        payloads = []
        # First page below the soft target so assembly pages on.
        pages = [page(range(1, 4), next_cursor='x' * 5000,
                      has_more=True),
                 page(range(4, 31), next_cursor=123.0,
                      has_more=True)]

        async def fake_read(url, **options):
            payloads.append(options['json'])
            return pages.pop(0) if len(pages) > 1 else pages[0]

        catalog._read = fake_read
        with patch.object(account_qishui, 'account_identity',
                          lambda: 'a1'), \
                patch.object(account_qishui, 'note_degraded',
                             lambda: None):
            rows, _ = await catalog.feed_with_status(radio='123')
        self.assertEqual(len(rows), 30)
        self.assertEqual(payloads[1]['cursor'], '')
        # The float cursor stored for the next refill is the
        # integral form, never "123.0".
        self.assertEqual(catalog._radio_sessions['123']['cursor'],
                         '123')

    async def test_stale_radio_meta_refilled(self):
        catalog = self._catalog()
        catalog._radio_meta['123'] = {'flow_type': 7,
                                      'trigger_info': 'old'}
        catalog._radio_meta_at['123'] = \
            time.monotonic() - catalog._SESSION_IDLE - 10
        payloads = []

        async def fake_radios(limit=100):
            catalog._radio_meta['123'] = {'flow_type': 9,
                                          'trigger_info': 'new'}
            catalog._radio_meta_at['123'] = time.monotonic()
            return []

        async def account_page(payload):
            payloads.append(payload)
            return [song(i) for i in range(1, 31)], 'c2', True

        catalog.radios = fake_radios
        with patch.object(account_qishui, 'account_identity',
                          lambda: 'a1'), \
                patch.object(account_qishui, 'radio_feed_page_full',
                             new=account_page):
            rows, degraded = await catalog.feed_with_status(
                radio='123')
        self.assertEqual(len(rows), 30)
        self.assertFalse(degraded)
        self.assertEqual(payloads[0]['flow_type'], 9)
        self.assertEqual(payloads[0]['trigger_info'], 'new')

    async def test_radio_recycle_skipped_when_no_time_left(self):
        catalog = self._catalog()
        clock = FakeClock()
        now = clock.now
        catalog._radio_sessions['123'] = {
            'cursor': 'keep', 'cursor_source': 'account',
            'seen': OrderedDict((str(i), 200000)
                                for i in range(1, 31)),
            'fill_seen': OrderedDict(),
            'created_at': now, 'last_used': now}

        calls = {'n': 0}

        async def slow_repeats(payload):
            clock.now += 5.0
            calls['n'] += 1
            return ([song(i) for i in range(1, 31)],
                    f"c{calls['n']}", True)

        with patch('app.provider_qishui.time', clock), \
                patch.object(account_qishui, 'account_identity',
                             lambda: 'a1'), \
                patch.object(account_qishui, 'radio_feed_page_full',
                             new=slow_repeats):
            rows, degraded = await catalog.feed_with_status(
                radio='123')
        self.assertEqual(rows, [])
        self.assertTrue(degraded)
        state = catalog._radio_sessions['123']
        self.assertEqual(len(state['seen']), 30)
        self.assertEqual(state['cursor'], 'c4')


class Pass23SearchComboTest(unittest.IsolatedAsyncioTestCase):
    async def test_aggregate_partial_failure_load_more_walks_gap(self):
        class FakeAdapter:
            def __init__(self, name, pages, fail_first=False):
                self.name = name
                self.pages = pages
                self.calls = []
                self.fail_first = fail_first

            async def search_songs(self, text, count, offset):
                self.calls.append(offset)
                if self.fail_first:
                    self.fail_first = False
                    raise UpstreamProviderError(self.name, 'down')
                return self.pages.get(offset, [])

        netease = FakeAdapter('netease', {
            0: [song(1, 'netease'), song(2, 'netease')],
            2: [song(3, 'netease'), song(4, 'netease')],
        }, fail_first=True)
        qishui = FakeAdapter('qishui', {
            0: [song(11), song(12)],
            2: [song(13), song(14)],
            4: [song(15)],
        })
        adapters = {'netease': netease, 'qishui': qishui}
        catalog_module._cache.clear()
        catalog_module._search_missing.clear()
        old_failed = catalog_module._qishui_search_failed_at
        catalog_module._qishui_search_failed_at = time.monotonic()
        try:
            with patch.object(catalog_module, '_adapter',
                              lambda name: adapters[name]):
                response = Response()
                rows = await catalog_module.search(
                    response, q='歌', provider=None, limit=2,
                    offset=0)
                self.assertEqual([r.id for r in rows], ['11', '12'])
                self.assertEqual(
                    response.headers['x-imun-unavailable'], 'netease')
                self.assertEqual(response.headers['x-imun-more'], '1')

                response = Response()
                rows = await catalog_module.search(
                    response, q='歌', provider=None, limit=2,
                    offset=2)
                # Netease's missing page 0 is served before its
                # page 1 is skipped; qishui advances normally.
                self.assertIn('1', [r.id for r in rows])
                self.assertIn('13', [r.id for r in rows])

                response = Response()
                rows = await catalog_module.search(
                    response, q='歌', provider=None, limit=2,
                    offset=4)
                self.assertIn('3', [r.id for r in rows])
                self.assertIn('15', [r.id for r in rows])
        finally:
            catalog_module._qishui_search_failed_at = old_failed
            catalog_module._cache.clear()
            catalog_module._search_missing.clear()
        self.assertEqual(netease.calls, [0, 0, 2])
        self.assertEqual(qishui.calls, [0, 2, 4])

    async def test_corpus_search_clamp_blank_and_copy(self):
        catalog = QishuiCatalog()
        now = time.monotonic()
        for i in range(1, 11):
            item = song(i)
            catalog._songs[item.id] = (now, item, f'歌{i}歌手')
        catalog._seeded = now
        rows, _ = await catalog.search_songs_with_status('   ', 5, 0)
        self.assertEqual(rows, [])
        rows, _ = await catalog.search_songs_with_status('歌', -1, -3)
        self.assertEqual(len(rows), 1)
        rows[0].title = '被改了'
        self.assertNotEqual(
            catalog._songs[rows[0].id][1].title, '被改了')


class Pass24ShelfComboTest(unittest.IsolatedAsyncioTestCase):
    async def test_duplicate_shelf_ids_not_full_healthy(self):
        def playlist(i, provider):
            return CatalogItem(id=str(i), provider=provider,
                               kind='playlist', title=f'单{i}')

        qishui = QishuiCatalog()
        with patch.object(
                account_qishui, 'recommendations',
                new=AsyncMock(return_value=[
                    playlist(i, 'qishui')
                    for i in (1, 1, 2, 2, 3)])):
            rows, degraded = await qishui.playlists_with_status(5)
        self.assertEqual([r.id for r in rows], ['1', '2', '3'])
        self.assertTrue(degraded)

        netease = NeteaseCatalog()
        with patch.object(
                account_netease, 'personalized_playlists',
                new=AsyncMock(return_value=[
                    playlist(i, 'netease')
                    for i in (1, 1, 2, 2, 3)])):
            rows, degraded = await netease.playlists_with_status(5)
        self.assertEqual([r.id for r in rows], ['1', '2', '3'])
        self.assertTrue(degraded)

    async def test_truncated_playlist_detail_degraded(self):
        catalog = QishuiCatalog()
        pages = {
            '': {'playlist': {'id': '7', 'title': '单',
                              'count_tracks': 10},
                 'media_resources': [
                     {'entity': {'track': {'id': str(i),
                                           'name': f'歌{i}'}}}
                     for i in (1, 2, 3)],
                 'has_more': True, 'next_cursor': 'c1'},
            'c1': {'playlist': {'id': '7', 'title': '单',
                                'count_tracks': 10},
                   'media_resources': [
                       {'entity': {'other': 1},
                        'track': {'id': '4', 'name': '歌4'}}],
                   'has_more': True, 'next_cursor': 'c1'},
        }

        async def fake_read(url, **options):
            return pages[options['params']['cursor']]

        catalog._read = fake_read
        with patch.object(account_qishui, 'playlist_detail',
                          new=AsyncMock(return_value=None)), \
                patch.object(account_qishui, 'account_identity',
                             lambda: None), \
                patch.object(account_qishui, 'note_degraded',
                             lambda: None), \
                patch.object(account_qishui, 'STATE',
                             SimpleNamespace(exists=lambda: False)):
            detail, degraded = await catalog.playlist_with_status('7')
        self.assertEqual([x.id for x in detail.items],
                         ['1', '2', '3', '4'])
        self.assertTrue(degraded)


class Pass25MalformedTest(unittest.TestCase):
    def test_qishui_malformed_matrix(self):
        item = qishui_song({'id': 123456.0, 'name': 'A',
                            'duration': '-5', 'duration_ms': 200000,
                            'artists': [{'id': 999.0, 'name': 'S'}],
                            'album': {'id': 888.0, 'name': 'al',
                                      'url_cover': {'urls': [
                                          '//p3.douyinpic.com/a.jpg']}}})
        self.assertEqual(item.id, '123456')
        self.assertEqual(item.duration_ms, 200000)
        self.assertEqual(item.metadata['artist_id'], '999')
        self.assertEqual(item.metadata['album_id'], '888')
        self.assertEqual(item.cover_url,
                         'https://p3.douyinpic.com/a.jpg')
        self.assertIsNone(qishui_song({'id': 10 ** 29, 'name': 'A'}))
        self.assertIsNone(qishui_song({'id': True, 'name': True}))
        self.assertIsNone(qishui_song({'id': '1', 'name': None}))
        garbage = qishui_song({'id': '1', 'name': 'A',
                               'duration': 'abc',
                               'duration_ms': '200000.0',
                               'artists': {'id': '9', 'name': 'S'},
                               'album': [{'name': 'al'}],
                               'cover_url': 'HTTPS://cdn.example/a.jpg'})
        self.assertEqual(garbage.duration_ms, 200000)
        self.assertEqual(garbage.subtitle, 'S')
        self.assertEqual(garbage.cover_url,
                         'https://cdn.example/a.jpg')
        playlist = qishui_playlist({'id': 7.0, 'title': 'P',
                                    'count_tracks': 'abc',
                                    'track_count': 42})
        self.assertEqual((playlist.id, playlist.track_count),
                         ('7', 42))
        # Nested null / shell variants keep the full track.
        self.assertEqual(
            track_entity({'entity': {'other': 1},
                          'track': {'id': '1', 'name': 'A'}})['id'],
            '1')
        self.assertEqual(
            track_entity({'entity': {
                'track_wrapper': {'track': {'id': '1'}},
                'track': {'id': '2', 'name': 'B'}}})['id'],
            '2')
        self.assertEqual(
            track_entity({'entity': None,
                          'track': {'id': '3', 'name': 'C'}})['id'],
            '3')

    def test_netease_malformed_matrix(self):
        item = netease_song({
            'id': 123456.0, 'name': 'A', 'dt': '-5',
            'duration': 200000,
            'ar': [None, {'name': None}],
            'artists': [{'id': 9.0, 'name': 'S'}],
            'al': {'picUrl': None},
            'album': {'id': 8.0, 'name': 'al',
                      'picUrl': '//p1.music.126.net/x.jpg'}})
        self.assertEqual(item.id, '123456')
        self.assertEqual(item.duration_ms, 200000)
        self.assertEqual(item.subtitle, 'S')
        self.assertEqual(item.metadata['album_id'], '8')
        self.assertEqual(item.cover_url,
                         'https://p1.music.126.net/x.jpg')
        self.assertIsNone(netease_song({'id': 10 ** 25, 'name': 'A'}))
        self.assertIsNone(netease_song({'id': 1.5, 'name': 'A'}))
        nested = netease_song({'song': {'id': '2', 'name': 'B',
                                        'dt': '200000.0'}})
        self.assertEqual((nested.id, nested.duration_ms),
                         ('2', 200000))
        summary = netease_summary({
            'id': '3.0', 'name': 'P', 'trackCount': 'abc',
            'track_count': 42,
            'coverImgUrl': 'HTTPS://p1.music.126.net/x.jpg'})
        self.assertEqual((summary.id, summary.track_count),
                         ('3', 42))
        self.assertEqual(summary.cover_url,
                         'https://p1.music.126.net/x.jpg')

    def test_netease_track_ids_variants(self):
        async def main():
            catalog = NeteaseCatalog()

            async def fake_get(path, cookies=None, **params):
                if 'playlist' in path:
                    return {'code': 200, 'playlist': {
                        'id': 99, 'name': 'P', 'trackCount': 6,
                        'tracks': [{'id': 1, 'name': '歌1'}],
                        'trackIds': [1, '2', 3.0, {'id': 4},
                                     {'track': {'id': 5}}, None,
                                     {'id': None}, {'id': [6]}]}}
                import json
                ids = [x['id'] for x in json.loads(params['c'])]
                return {'code': 200, 'songs': {
                    str(i): {'id': i, 'name': f'歌{i}'}
                    for i in ids}}

            catalog._get = fake_get
            with patch.object(account_netease, 'saved_cookies',
                              lambda: {}), \
                    patch.object(account_netease, 'session_fresh',
                                 lambda: True), \
                    patch.object(account_netease, 'session_stale',
                                 lambda: False):
                return await catalog.playlist_with_status('99')

        detail, degraded = asyncio.run(main())
        self.assertEqual([x.id for x in detail.items],
                         ['1', '2', '3', '4', '5'])
        self.assertFalse(degraded)


if __name__ == '__main__':
    unittest.main()
