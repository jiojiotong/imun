"""Deep audit round 4, passes 6-10 regressions.

6 feed state transitions, 7 radio cursor lifecycle, 8 shelf
refresh/TTL boundaries, 9 scene-mode key combinations, 10
daily/personalized fallback paths. Each test names the failure
it pins; all were reproduced against 1e06afc before fixing.
"""
import time
import unittest
from collections import OrderedDict
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException, Response

from app import account_netease, catalog as catalog_module
from app.ops import runtime
from app.provider_qishui import QishuiCatalog
from app.providers import PROVIDERS
from app.schemas import CatalogDetail, CatalogItem
from app.transport import UpstreamProviderError

FAMILIAR = {'id': 'familiar', 'title': 'familiar', 'scene': ''}


def song(i):
    return CatalogItem(id=str(i), provider='qishui', kind='song',
                       title='s%d' % i, duration_ms=200000)


class Pass6FeedStateTest(unittest.IsolatedAsyncioTestCase):
    def test_evict_oldest_half_size_one(self):
        seen = OrderedDict([('1', 1000)])
        QishuiCatalog._evict_oldest_half(seen)
        self.assertEqual(list(seen), [])

    def test_account_switch_clears_failure_cooldowns(self):
        catalog = QishuiCatalog()
        catalog._feed_account_flag = 'A'
        now = time.monotonic()
        catalog._account_page_failed_at = now
        catalog._radio_failed_at = now
        catalog._radio_meta_refill_at['123'] = now
        with patch('app.account_qishui.account_identity',
                   return_value='B'):
            catalog._check_account_flag()
        self.assertLess(catalog._account_page_failed_at, now - 3000)
        self.assertLess(catalog._radio_failed_at, now - 3000)
        self.assertEqual(catalog._radio_meta_refill_at, {})

    async def test_account_empty_fill_does_not_repeat(self):
        catalog = QishuiCatalog()
        catalog._feed_account_flag = 'A'
        catalog.account_feed_page = AsyncMock(return_value=[])
        catalog._feed_page = AsyncMock(
            return_value=[song(i) for i in range(40)])
        with patch('app.account_qishui.account_identity',
                   return_value='A'), \
                patch('app.account_qishui.note_degraded',
                      lambda: None):
            first, _ = await catalog._mode_feed(FAMILIAR)
            second, _ = await catalog._mode_feed(FAMILIAR)
        self.assertEqual([s.id for s in first],
                         [str(i) for i in range(30)])
        # Surplus, not the same opening batch again.
        self.assertEqual([s.id for s in second],
                         [str(i) for i in range(30, 40)])
        state = catalog._feed_sessions['familiar']
        self.assertEqual(len(state['seen']), 0)
        self.assertEqual(len(state['fill_seen']), 40)


class Pass7RadioCursorTest(unittest.IsolatedAsyncioTestCase):
    def _catalog(self):
        catalog = QishuiCatalog()
        catalog._feed_account_flag = 'A'
        catalog._radio_meta['123'] = {'flow_type': 2,
                                      'trigger_info': ''}
        return catalog

    def test_bare_duplicate_does_not_clobber_meta(self):
        catalog = QishuiCatalog()

        def block(link):
            return {'inner_block': [{'resources': [{
                'type': 'radio', 'resource_id': '123',
                'style': {'title': 't', 'link': link,
                          'cover_url_list': []}}]}]}

        catalog._parse_radios(
            block('x://r?flow_type=-3&trigger_info=abc'))
        self.assertEqual(catalog._radio_meta['123'],
                         {'flow_type': -3, 'trigger_info': 'abc'})
        catalog._parse_radios(block(''))
        self.assertEqual(catalog._radio_meta['123'],
                         {'flow_type': -3, 'trigger_info': 'abc'})

    async def test_cursor_not_sent_to_other_source(self):
        catalog = self._catalog()
        payloads = []
        pages = [([song(i) for i in range(30)], 'ACCT', True)]

        async def account(payload):
            payloads.append(('acct', payload['cursor']))
            return pages.pop(0) if pages else None

        async def anon(path, payload):
            payloads.append(('anon', payload['cursor']))
            return [song(i) for i in range(100, 130)], 'ANON', True

        catalog._feed_page_full = anon
        with patch('app.account_qishui.radio_feed_page_full',
                   account), \
                patch('app.account_qishui.account_identity',
                      return_value='A'), \
                patch('app.account_qishui.note_degraded',
                      lambda: None):
            await catalog._radio_feed('123')
            catalog._radio_failed_at = -3600.0
            await catalog._radio_feed('123')
            # Account resumes only its own cursor ('' here: the
            # stored cursor is the anonymous one), never 'ANON'.
            catalog._radio_failed_at = -3600.0
            pages.append(([song(i) for i in range(200, 230)],
                          'ACCT2', True))
            await catalog._radio_feed('123')
        self.assertEqual(payloads, [('acct', ''), ('acct', 'ACCT'),
                                    ('anon', ''), ('acct', '')])

    async def test_account_empty_surplus_advances(self):
        catalog = self._catalog()

        async def account(payload):
            return [], 'AC', True

        async def anon(path, payload):
            return [song(i) for i in range(40)], 'NC', True

        catalog._feed_page_full = anon
        with patch('app.account_qishui.radio_feed_page_full',
                   account), \
                patch('app.account_qishui.account_identity',
                      return_value='A'), \
                patch('app.account_qishui.note_degraded',
                      lambda: None):
            first, _ = await catalog._radio_feed('123')
            second, _ = await catalog._radio_feed('123')
        self.assertEqual([s.id for s in second],
                         [str(i) for i in range(30, 40)])
        self.assertEqual(
            len(catalog._radio_sessions['123']['seen']), 0)


class Pass8ShelfTtlTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        catalog_module._cache.clear()
        catalog_module._pending.clear()
        catalog_module._refresh_failed.clear()

    async def test_degraded_detail_not_stored_to_snapshot(self):
        stored = []
        detail = CatalogDetail(
            id='123', provider='qishui', kind='playlist', title='t',
            track_count=1, items=[song(1)])

        async def fetch():
            return detail, True

        with patch.object(catalog_module, '_store_later',
                          lambda *a: stored.append(a)):
            await catalog_module.indexed(
                PROVIDERS['qishui'], 'detail', fetch, '123',
                fresh_local=False)
        self.assertEqual(stored, [])

    async def test_refresh_failure_serves_valid_entry_once(self):
        key = ('qishui', 'list', 30)
        full = (runtime.version, *key)
        catalog_module._cache[full] = (
            time.monotonic() + 300, ([song(1)], False),
            time.monotonic() - 60)
        calls = 0

        async def boom():
            nonlocal calls
            calls += 1
            raise UpstreamProviderError('qishui', 'down',
                                        status_code=502)

        rows, degraded = await catalog_module._cached(
            key, 300, boom, refresh=True)
        self.assertEqual([s.id for s in rows], ['1'])
        self.assertTrue(degraded)
        # Second tap inside the negative cooldown: no new fetch.
        rows, _ = await catalog_module._cached(
            key, 300, boom, refresh=True)
        self.assertEqual(calls, 1)

    async def test_expired_radios_stale_if_error(self):
        key = ('qishui', 'radios', 100)
        full = (runtime.version, *key)
        catalog_module._cache[full] = (
            time.monotonic() - 10, ([song(1)], False),
            time.monotonic() - 400)

        async def boom():
            raise UpstreamProviderError('qishui', 'down',
                                        status_code=502)

        rows, degraded = await catalog_module._cached(key, 300, boom)
        self.assertEqual([s.id for s in rows], ['1'])
        self.assertTrue(degraded)

    async def test_refresh_failure_without_entry_fails_fast(self):
        calls = 0

        async def boom():
            nonlocal calls
            calls += 1
            raise UpstreamProviderError('qishui', 'down',
                                        status_code=502)

        for _ in range(3):
            with self.assertRaises(HTTPException):
                await catalog_module._cached(
                    ('qishui', 'list', 30), 300, boom, refresh=True)
        self.assertEqual(calls, 1)


class Pass9SceneKeyTest(unittest.IsolatedAsyncioTestCase):
    async def test_huge_scene_id_rejected_dup_first_wins(self):
        catalog = QishuiCatalog()

        def scene(key, sid, title):
            return {'entity': {'feed_scene_mode': {
                'sub_queue_type': key, 'scene_mode_id': sid}},
                'text': title}

        catalog._read = AsyncMock(return_value={'feed_mode_block': [
            {'feed_mode': [scene('sleep', '11', 'a'),
                           scene('sleep', '22', 'b'),
                           scene('huge', '9' * 500, 'c')]}]})
        rows, degraded = await catalog.modes_with_status()
        by_id = {r['id']: r for r in rows}
        self.assertEqual(by_id['sleep']['scene'], '11')
        self.assertNotIn('huge', by_id)
        # Dig round 7 partial-shell floor: one scene is degraded.
        self.assertTrue(degraded)

    async def test_scene_remap_resets_session(self):
        catalog = QishuiCatalog()
        catalog._feed_account_flag = 'A'
        catalog.account_feed_page = AsyncMock(
            side_effect=lambda mode, payload, **kw: [
                song(i) for i in range(30)])
        with patch('app.account_qishui.account_identity',
                   return_value='A'):
            await catalog._mode_feed(
                {'id': 'sleep', 'title': 's', 'scene': '11'})
            rows, _ = await catalog._mode_feed(
                {'id': 'sleep', 'title': 's', 'scene': '22'})
        # New scene: fresh session serves the batch, no repeat
        # paging against the old scene's seen ring.
        self.assertEqual(len(rows), 30)
        state = catalog._feed_sessions['sleep']
        self.assertEqual(state['scene'], '22')
        self.assertEqual(state['request_count'], 1)

    async def test_modes_builtin_fallback_when_list_down(self):
        catalog_module._cache.clear()
        catalog_module._pending.clear()
        response = Response()
        with patch.object(
                PROVIDERS['qishui'], 'modes_with_status',
                AsyncMock(side_effect=UpstreamProviderError(
                    'qishui', 'down', status_code=502))):
            rows = await catalog_module.modes(response)
        self.assertEqual([r['id'] for r in rows],
                         ['default', 'familiar', 'fresh'])
        self.assertEqual(
            response.headers.get('X-Imun-Platform-Degraded'),
            'qishui')


class Pass10DailyFallbackTest(unittest.IsolatedAsyncioTestCase):
    async def _with_post(self, data, coro):
        class FakeClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                pass

            async def aclose(self):
                pass

        with patch.object(account_netease, '_verified_client',
                          AsyncMock(return_value=FakeClient())), \
                patch.object(account_netease, '_post',
                             AsyncMock(return_value=data)), \
                patch.object(account_netease, '_extract_cookies',
                             lambda c: {}), \
                patch.object(account_netease, 'absorb_cookies',
                             lambda c, *a, **k: False):
            return await coro

    async def test_daily_malformed_data_is_none_not_crash(self):
        rows = await self._with_post(
            {'code': 200, 'data': [1, 2]},
            account_netease.recommendations(30))
        self.assertIsNone(rows)

    async def test_personalized_negative_count_clamped(self):
        rows = await self._with_post(
            {'code': 200, 'result': [
                {'id': str(i), 'name': 'p%d' % i}
                for i in range(1, 6)]},
            account_netease.personalized_playlists(-1))
        self.assertIsNone(rows)


if __name__ == '__main__':
    unittest.main()
