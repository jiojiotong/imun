"""50-pass deep audit, route B regressions.

Mode/radio seen exhaustion returning [] forever, A->B account
switch keeping the old seen ring, silently expired sessions,
degraded-flag races, nested search timeouts, and the rest of the
route-B list. Each test names the failure it pins.
"""
import asyncio
import time
import unittest
from collections import OrderedDict
from unittest.mock import AsyncMock, patch

from fastapi import Response

from app import account_netease, account_qishui
from app import catalog as catalog_module
from app.provider_netease import NeteaseCatalog
from app.provider_qishui import QishuiCatalog
from app.schemas import CatalogDetail, CatalogItem
from app.transport import UpstreamProviderError

FAMILIAR = {'id': 'familiar', 'title': '熟悉模式', 'scene': ''}


def song(i, provider='qishui', title=None):
    return CatalogItem(id=str(i), provider=provider, kind='song',
                       title=title or f'歌{i}', subtitle='歌手',
                       duration_ms=200000)


def page(ids):
    return {'items': [
        {'entity': {'track_wrapper': {'track': {
            'id': str(i), 'name': f'歌{i}', 'duration': 200000,
            'artists': [{'id': '9', 'name': '歌手'}],
            'album': {'id': '8', 'name': '专辑'}}}}}
        for i in ids]}


class ModeExhaustionTest(unittest.IsolatedAsyncioTestCase):
    async def test_account_empty_anon_fill_not_marked_seen(self):
        catalog = QishuiCatalog()

        async def account_page(mode, payload, **_kw):
            return []  # account succeeds but empty

        async def fake_read(url, **options):
            return page(range(1, 31))

        catalog.account_feed_page = account_page
        catalog._read = fake_read
        rows, degraded = await catalog.feed_with_status(mode=FAMILIAR)
        self.assertEqual(len(rows), 30)
        self.assertTrue(degraded)
        # Generic fill must not pollute the account seen ring.
        self.assertEqual(
            len(catalog._feed_sessions['familiar']['seen']), 0)

    async def test_double_failure_does_not_burn_request_count(self):
        catalog = QishuiCatalog()

        async def account_page(mode, payload, **_kw):
            return None

        async def failing_read(url, **options):
            raise UpstreamProviderError('qishui', 'down')

        catalog.account_feed_page = account_page
        catalog._read = failing_read
        with self.assertRaises(UpstreamProviderError):
            await catalog.feed(mode=FAMILIAR)
        state = catalog._feed_sessions['familiar']
        self.assertEqual(state['request_count'], 0)
        # Retry is still the first request.
        payloads = []

        async def ok_read(url, **options):
            payloads.append(options['json'])
            return page(range(1, 31))

        catalog._read = ok_read
        rows = await catalog.feed(mode=FAMILIAR)
        self.assertEqual(len(rows), 30)
        self.assertTrue(payloads[0]['is_first_request'])
        self.assertEqual(payloads[0]['feed_counts'],
                         {'mix_session_count': 1})

    async def test_session_max_age_resets(self):
        catalog = QishuiCatalog()
        now = time.monotonic()
        catalog._feed_sessions['familiar'] = {
            'request_count': 9, 'started_at': 1,
            'seen': OrderedDict({'1': 1000}),
            'created_at': now - QishuiCatalog._SESSION_MAX_AGE - 1,
            'last_used': now}
        payloads = []

        async def account_page(mode, payload, **_kw):
            return None

        async def fake_read(url, **options):
            payloads.append(options['json'])
            return page(range(1, 31))

        catalog.account_feed_page = account_page
        catalog._read = fake_read
        await catalog.feed(mode=FAMILIAR)
        self.assertTrue(payloads[0]['is_first_request'])
        # Session count resets at max age, but the seen ring
        # carries across expiry (same account): wiping it
        # replayed the opening batch every listening session.
        self.assertEqual(
            [p['media_id'] for p in payloads[0]['played_media']],
            ['1'])


class RadioExhaustionTest(unittest.IsolatedAsyncioTestCase):
    async def test_radio_seen_exhaustion_recycles(self):
        catalog = QishuiCatalog()
        catalog._radio_meta['123'] = {'flow_type': 2,
                                      'trigger_info': ''}
        pages = [([song(i) for i in range(1, 31)], '', False)]

        async def account_page(payload):
            return pages[0]

        with patch.object(account_qishui, 'radio_feed_page_full',
                          new=account_page):
            first = await catalog.feed(radio='123')
            second = await catalog.feed(radio='123')
        self.assertEqual(len(first), 30)
        # Not [] forever: oldest half recycled and served again.
        self.assertEqual([x.id for x in second],
                         [str(i) for i in range(1, 16)])

    async def test_radio_account_empty_anon_not_marked_seen(self):
        catalog = QishuiCatalog()
        catalog._radio_meta['123'] = {'flow_type': 2,
                                      'trigger_info': ''}

        async def account_page(payload):
            return [], 'c2', True

        async def fake_read(url, **options):
            return page(range(1, 31))

        catalog._read = fake_read
        with patch.object(account_qishui, 'radio_feed_page_full',
                          new=account_page):
            rows, degraded = await catalog.feed_with_status(radio='123')
        self.assertEqual(len(rows), 30)
        self.assertTrue(degraded)
        self.assertEqual(
            len(catalog._radio_sessions['123']['seen']), 0)

    async def test_radio_session_lru_and_idle_sweep(self):
        catalog = QishuiCatalog()
        now = time.monotonic()
        for i in range(80):
            catalog._radio_sessions[str(i)] = {
                'cursor': '', 'seen': OrderedDict(),
                'created_at': now, 'last_used': now}
            catalog._radio_locks[str(i)] = asyncio.Lock()
        catalog._sweep_sessions(catalog._radio_sessions,
                                catalog._radio_locks, now)
        self.assertLessEqual(len(catalog._radio_sessions), 64)
        self.assertLessEqual(len(catalog._radio_locks), 64)
        # Idle entries are swept even under the cap.
        catalog._radio_sessions['old'] = {
            'cursor': '', 'seen': OrderedDict(),
            'created_at': now - 9000, 'last_used': now - 9000}
        catalog._radio_locks['old'] = asyncio.Lock()
        catalog._sweep_sessions(catalog._radio_sessions,
                                catalog._radio_locks, now)
        self.assertNotIn('old', catalog._radio_sessions)
        self.assertNotIn('old', catalog._radio_locks)

    async def test_radio_meta_refill_before_feed(self):
        catalog = QishuiCatalog()
        payloads = []

        async def fake_radios(limit=100):
            catalog._radio_meta['123'] = {'flow_type': 7,
                                          'trigger_info': 'abc'}
            return []

        async def account_page(payload):
            payloads.append(payload)
            return [song(1)], '', False

        catalog.radios = fake_radios
        with patch.object(account_qishui, 'radio_feed_page_full',
                          new=account_page):
            await catalog.feed(radio='123')
        self.assertEqual(payloads[0]['flow_type'], 7)
        self.assertEqual(payloads[0]['trigger_info'], 'abc')

    async def test_radios_limit_and_dedupe(self):
        catalog = QishuiCatalog()
        body = {'inner_block': [{'resources': [
            {'type': 'radio', 'resource_id': str(i),
             'style': {'title': f'台{i}', 'cover_url_list': [],
                       'link': ''}}
            for i in (1, 2, 2, 3, 4)]}]}
        with patch.object(account_qishui, 'discover_mix',
                          new=AsyncMock(return_value=body)):
            rows, degraded = await catalog.radios_with_status(limit=2)
        self.assertEqual([r.id for r in rows], ['1', '2'])
        self.assertFalse(degraded)


class AccountSwitchTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_to_b_clears_seen_shelf_and_meta(self):
        catalog = QishuiCatalog()
        catalog._feed_sessions['familiar'] = {
            'seen': OrderedDict({'1': 1}), 'last_used': 0}
        catalog._radio_sessions['123'] = {
            'seen': OrderedDict({'2': 1}), 'last_used': 0}
        catalog._last_shelf_ids = {'9'}
        catalog._radio_meta['123'] = {'flow_type': 2}
        identities = iter(['user-a', 'user-b'])
        with patch.object(account_qishui, 'account_identity',
                          side_effect=lambda: next(identities)):
            catalog._check_account_flag()   # adopts A (clears anon)
            catalog._feed_sessions['familiar'] = {
                'seen': OrderedDict({'1': 1}), 'last_used': 0}
            catalog._last_shelf_ids = {'9'}
            catalog._radio_meta['123'] = {'flow_type': 2}
            catalog._check_account_flag()   # A -> B
        self.assertEqual(catalog._feed_sessions, {})
        self.assertEqual(catalog._last_shelf_ids, set())
        self.assertEqual(catalog._radio_meta, {})


class DegradedStreakTest(unittest.IsolatedAsyncioTestCase):
    async def test_qishui_streak_triggers_reverify(self):
        old = (account_qishui._degraded_streak,
               account_qishui._last_reverify_at)
        account_qishui._degraded_streak = 0
        account_qishui._last_reverify_at = -3600.0
        try:
            class FakeState:
                @staticmethod
                def exists():
                    return True

            with patch.object(account_qishui, '_reverify_session',
                              new=AsyncMock()) as reverify, \
                 patch.object(account_qishui, 'STATE', FakeState()):
                for _ in range(3):
                    account_qishui.note_degraded()
                await asyncio.sleep(0)
                reverify.assert_awaited_once()
        finally:
            (account_qishui._degraded_streak,
             account_qishui._last_reverify_at) = old

    async def test_netease_streak_triggers_reverify(self):
        old = (account_netease._degraded_streak,
               account_netease._last_reverify_at)
        account_netease._degraded_streak = 0
        account_netease._last_reverify_at = -3600.0
        try:
            with patch.object(account_netease, '_read',
                              return_value={'user_id': 42}), \
                 patch.object(account_netease, '_reverify_session',
                              new=AsyncMock()) as reverify:
                for _ in range(3):
                    account_netease.note_degraded()
                await asyncio.sleep(0)
                reverify.assert_awaited_once()
        finally:
            (account_netease._degraded_streak,
             account_netease._last_reverify_at) = old


class CookieRotationTest(unittest.TestCase):
    def test_netease_absorb_rotated_cookies(self):
        cred = {'cookies': {'MUSIC_U': 'old', 'keep': 'x'},
                'user_id': 42, 'nickname': 'n'}
        saved = {}
        with patch.object(account_netease, '_read',
                          return_value=dict(cred)), \
             patch.object(account_netease, '_save',
                          side_effect=saved.update):
            changed = account_netease.absorb_cookies(
                {'MUSIC_R_T': 'rotated', 'evil': 'no'})
        self.assertTrue(changed)
        self.assertEqual(saved['cookies']['MUSIC_R_T'], 'rotated')
        self.assertEqual(saved['cookies']['MUSIC_U'], 'old')
        self.assertNotIn('evil', saved['cookies'])
        self.assertEqual(saved['user_id'], 42)


class QishuiRestorePersistTest(unittest.IsolatedAsyncioTestCase):
    async def test_restore_saves_rotated_state(self):
        account = account_qishui.QishuiAccount()
        account.has_session_cookie = True

        class Response:
            status = 200

            async def json(self):
                return {'my_info': {'id': 777, 'nickname': 'n'},
                        'status_code': 0}

        class Request:
            async def get(self, url, **_kw):
                return Response()

        class Context:
            request = Request()

            async def cookies(self):
                return [{'name': 'sessionid', 'value': 'x'}]

        account.context = Context()
        saves = []

        async def fake_save():
            saves.append(1)

        account._save = fake_save
        result = await account._verify(restoring=True)
        self.assertTrue(result['connected'])
        self.assertEqual(saves, [1])
        self.assertEqual(account._account_id, '777')


class NeteasePartialPlaylistTest(unittest.IsolatedAsyncioTestCase):
    async def test_one_failed_batch_serves_partial(self):
        catalog = NeteaseCatalog()
        # 520 ids = batches of 200/200/120; the middle one fails.
        ids = list(range(1, 521))
        row = {'id': 7, 'name': 'P', 'trackCount': len(ids),
               'trackIds': [{'id': i} for i in ids], 'tracks': []}
        calls = {'n': 0}

        async def fake_get(path, cookies=None, **params):
            if path == '/v6/playlist/detail':
                return {'code': 200, 'playlist': row}
            calls['n'] += 1
            if calls['n'] == 2:
                raise UpstreamProviderError('netease', 'batch down')
            import json
            batch = [r['id'] for r in json.loads(params['c'])]
            return {'code': 200, 'songs': [
                {'id': i, 'name': f's{i}'} for i in batch]}

        catalog._get = fake_get
        with patch.object(account_netease, 'saved_cookies',
                          return_value={}):
            detail, degraded = await catalog.playlist_with_status('7')
        self.assertEqual(len(detail.items), 320)
        self.assertEqual(detail.track_count, 320)
        self.assertTrue(degraded)

    async def test_playlist_detail_sends_account_cookie(self):
        catalog = NeteaseCatalog()
        seen = {}

        async def fake_get(path, cookies=None, **params):
            seen[path] = cookies
            if path == '/v6/playlist/detail':
                return {'code': 200, 'playlist': {
                    'id': 7, 'name': 'P', 'trackCount': 1,
                    'trackIds': [{'id': 1}],
                    'tracks': [{'id': 1, 'name': 'A'}]}}
            return {'code': 200, 'songs': []}

        catalog._get = fake_get
        with patch.object(account_netease, 'saved_cookies',
                          return_value={'MUSIC_U': 'secret'}), \
             patch.object(account_netease, 'session_fresh',
                          return_value=True), \
             patch.object(account_netease, 'session_stale',
                          return_value=False):
            detail, degraded = await catalog.playlist_with_status('7')
        self.assertEqual(seen['/v6/playlist/detail'],
                         {'MUSIC_U': 'secret'})
        self.assertFalse(degraded)
        self.assertEqual([i.id for i in detail.items], ['1'])


class QishuiDetailAccountTest(unittest.IsolatedAsyncioTestCase):
    async def test_playlist_detail_prefers_account_page(self):
        catalog = QishuiCatalog()
        body = {'playlist': {'id': '123', 'public_title': '单',
                             'count_tracks': 1, 'privacy': 0},
                'media_resources': [{'entity': {'track_wrapper': {
                    'track': {'id': '1', 'name': '歌',
                              'duration': 1000,
                              'artists': [{'id': '9', 'name': '歌手'}],
                              'album': {'id': '8', 'name': '专'}}}}}],
                'has_more': False}

        async def account_detail(remote_id, cursor, count):
            return body

        async def anon_read(url, **options):
            raise AssertionError('anonymous page must not run')

        catalog._read = anon_read
        with patch.object(account_qishui, 'playlist_detail',
                          new=account_detail), \
             patch.object(account_qishui, 'account_identity',
                          return_value='user-a'):
            detail, degraded = await catalog.playlist_with_status('123')
        self.assertEqual([i.id for i in detail.items], ['1'])
        self.assertFalse(degraded)


class SharedClientHeadersTest(unittest.IsolatedAsyncioTestCase):
    async def test_browser_ua_and_referer(self):
        for provider, referer in (
                (NeteaseCatalog(), 'https://music.163.com/'),
                (QishuiCatalog(), 'https://api.qishui.com/')):
            client = provider.shared_client(6)
            self.assertIn('Mozilla/5.0', client.headers['user-agent'])
            self.assertEqual(client.headers['referer'], referer)
            await client.aclose()


class CatalogDegradedHeaderTest(unittest.IsolatedAsyncioTestCase):
    async def test_shelf_degraded_header_and_short_ttl(self):
        adapter = catalog_module.PROVIDERS['netease']
        catalog_module._cache.clear()
        rows = [CatalogItem(id='1', provider='netease',
                            kind='playlist', title='单')]
        with patch.object(
                adapter, 'playlists_with_status',
                new=AsyncMock(return_value=(rows, True))), \
             patch.object(catalog_module, '_store_later',
                          lambda *a: None):
            response = Response()
            got = await catalog_module.playlists(
                response, provider='netease', limit=30)
        self.assertEqual(got, rows)
        self.assertEqual(
            response.headers['x-imun-platform-degraded'], 'netease')
        # Cached pair carries the verdict: ~60s, not shelf_seconds.
        entry = next(iter(catalog_module._cache.values()))
        self.assertLess(entry[0] - time.monotonic(), 61)
        catalog_module._cache.clear()

    async def test_degraded_shelf_does_not_write_snapshot(self):
        adapter = catalog_module.PROVIDERS['netease']
        rows = [CatalogItem(id='1', provider='netease',
                            kind='playlist', title='单')]

        async def fetch():
            return rows, True

        with patch.object(catalog_module, '_store_later') as store:
            got, degraded = await catalog_module.indexed(
                adapter, 'list', fetch, limit=30, fresh_local=False)
        self.assertTrue(degraded)
        store.assert_not_called()

        async def healthy():
            return rows, False

        with patch.object(catalog_module, '_store_later') as store:
            await catalog_module.indexed(
                adapter, 'list', healthy, limit=30, fresh_local=False)
        store.assert_called_once()


class QishuiSearchCooldownTest(unittest.IsolatedAsyncioTestCase):
    async def test_none_result_sets_cooldown(self):
        catalog_module._cache.clear()
        catalog_module._qishui_search_failed_at = -3600.0
        adapter = catalog_module.PROVIDERS['qishui']
        account_search = AsyncMock(return_value=None)
        with patch.object(account_qishui, 'search_songs',
                          new=account_search), \
             patch.object(adapter, 'search_songs',
                          new=AsyncMock(return_value=[song(1)])), \
             patch.object(catalog_module.library, 'run',
                          new=AsyncMock(return_value=[])), \
             patch.object(catalog_module, '_store_later',
                          lambda *a: None):
            first = await catalog_module.search(
                Response(), q='晴天', provider='qishui', limit=3)
            second = await catalog_module.search(
                Response(), q='稻香', provider='qishui', limit=3)
        self.assertEqual([r.id for r in first], ['1'])
        self.assertEqual([r.id for r in second], ['1'])
        # Second search skipped the account leg entirely.
        account_search.assert_awaited_once()
        catalog_module._cache.clear()
        catalog_module._qishui_search_failed_at = -3600.0


class NeteaseSearchFreshnessTest(unittest.IsolatedAsyncioTestCase):
    async def _search(self, fresh, stale):
        catalog = NeteaseCatalog()
        calls = []

        async def fake_request(client, provider, method, url, **kw):
            calls.append(kw.get('headers', {}))
            return {'code': 200, 'result': {'songs': [
                {'id': 8, 'name': '晴天',
                 'al': {'id': 9, 'name': 'A',
                        'picUrl': 'https://p2.music.126.net/x.jpg'}}]}}

        with patch('app.provider_netease.request_json', fake_request), \
             patch.object(account_netease, 'saved_cookies',
                          return_value={'MUSIC_U': 'secret'}), \
             patch.object(account_netease, 'session_fresh',
                          return_value=fresh), \
             patch.object(account_netease, 'session_stale',
                          return_value=stale), \
             patch.object(account_netease, 'note_degraded'), \
             patch.object(account_netease, 'absorb_cookies'):
            rows, degraded = await catalog.search_songs_with_status(
                '晴天', 30, 0)
        return rows, degraded, calls

    async def test_unverified_cookie_is_degraded(self):
        _rows, degraded, calls = await self._search(False, False)
        self.assertTrue(degraded)
        self.assertIn('MUSIC_U=secret', calls[0].get('Cookie', ''))

    async def test_stale_cookie_withheld_and_degraded(self):
        _rows, degraded, calls = await self._search(False, True)
        self.assertTrue(degraded)
        self.assertNotIn('Cookie', calls[0])

    async def test_fresh_cookie_is_healthy(self):
        _rows, degraded, _calls = await self._search(True, False)
        self.assertFalse(degraded)


class StoreTasksTest(unittest.IsolatedAsyncioTestCase):
    async def test_store_task_cap_and_exception_log(self):
        catalog_module._store_tasks.clear()
        blockers = [asyncio.create_task(asyncio.sleep(10))
                    for _ in range(catalog_module._STORE_TASK_LIMIT)]
        catalog_module._store_tasks.update(blockers)
        try:
            self.assertFalse(
                catalog_module._store_later('netease', 'songs', []))
        finally:
            for task in blockers:
                task.cancel()
            catalog_module._store_tasks.clear()
        await asyncio.gather(*blockers, return_exceptions=True)

        async def boom(*args):
            raise RuntimeError('store exploded')

        with patch.object(catalog_module.library, 'run', boom):
            with self.assertLogs('imun.catalog', level='WARNING'):
                self.assertTrue(catalog_module._store_later(
                    'netease', 'songs', []))
                await asyncio.gather(
                    *catalog_module._store_tasks,
                    return_exceptions=True)
                await asyncio.sleep(0)


class MusicIndexOrderTest(unittest.TestCase):
    def test_exact_title_beyond_500_freshest(self):
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from app import music_index
        from app.db import Base
        engine = create_engine('sqlite://')
        Base.metadata.create_all(engine, tables=[
            music_index.Entry.__table__,
            music_index.Snapshot.__table__])
        maker = sessionmaker(bind=engine)
        now = int(time.time())
        with maker.begin() as db:
            # 600 fresh partial matches, one old exact title.
            for i in range(600):
                item = song(1000 + i, 'netease', title=f'晴天娃娃{i}')
                db.add(music_index.Entry(
                    provider='netease', kind='song',
                    remote=item.id, payload=item.model_dump(),
                    words=music_index._words(item.model_dump()),
                    updated=now))
            exact = song(1, 'netease', title='晴天')
            db.add(music_index.Entry(
                provider='netease', kind='song', remote='1',
                payload=exact.model_dump(),
                words=music_index._words(exact.model_dump()),
                updated=now - 86400))
        with patch.object(music_index, 'SessionLocal', maker):
            rows = music_index.matches('netease', 'song', '晴天', 5, 0)
        self.assertEqual(rows[0].id, '1')


class SearchBudgetTest(unittest.TestCase):
    def test_serial_legs_fit_budget(self):
        self.assertLess(
            catalog_module._SEARCH_ACCOUNT_TIMEOUT
            + catalog_module._SEARCH_UPSTREAM_TIMEOUT,
            catalog_module._SEARCH_BUDGET)


if __name__ == '__main__':
    unittest.main()
