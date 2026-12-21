"""Mode-feed / playlist-interface latency: serial-round removal.

Measured live 2026-12-21 (anonymous upstream):
- qishui playlist detail honors count=200 (175-entry playlist:
  4 serial count=50 pages 4.43s -> 1 page 1.10s, same media set).
- netease /v3/song/detail honors 200 ids (50: 2.29s, 200: 2.68s).
- discover/mix shelf draws yield 8-10 with overlap: 3 draws =
  22-26 unique (< 30 shelf), 5 = 35-41, so 3+2 serial rounds
  paid the second RTT on essentially every shelf draw.
- netease shelf re-verified the profile (one serial RTT) on
  every draw despite the 30min freshness window search/detail
  already trust.
- qishui rotation persist (storage_state dump) and the cookie
  cache invalidation it performs sat in front of shelf/detail
  responses and the next signed feed page.
"""
import asyncio
import json
import time
import unittest
from collections import OrderedDict
from unittest.mock import AsyncMock, patch

from app import account_netease, account_qishui, catalog
from app.account_qishui import QishuiAccount
from app.provider_netease import NeteaseCatalog
from app.provider_qishui import QishuiCatalog
from app.schemas import CatalogItem

RTT = 0.15


def qtrack(i):
    return {"entity": {"track": {
        "id": str(7031080000000000000 + i), "name": f"歌{i}",
        "duration_ms": 200000, "artists": [{"name": "歌手"}]}}}


def shelf_page(ids):
    return {"status_info": {}, "has_more": True, "inner_block": [
        {"type": "discover_playlist", "resources": [
            {"type": "playlist", "entity": {"playlist": {
                "id": str(7031080000000000000 + i),
                "public_title": f"歌单{i}", "privacy": 0}}}
            for i in ids]}]}


class QishuiDetailPageSizeTest(unittest.IsolatedAsyncioTestCase):
    async def test_detail_uses_200_page(self):
        total = 175
        calls = []

        async def fake_detail(remote_id, cursor='', count=50):
            calls.append(count)
            start = int(cursor or 0)
            end = min(total, start + count)
            return {
                "playlist": {"id": remote_id, "public_title": "P",
                             "count_tracks": total},
                "media_resources": [qtrack(i)
                                    for i in range(start, end)],
                "has_more": end < total, "next_cursor": str(end)}

        cat = QishuiCatalog()
        with patch.object(account_qishui, 'playlist_detail',
                          fake_detail), \
                patch.object(account_qishui, 'account_identity',
                             lambda: 'u1'):
            detail, degraded = await cat.playlist_with_status(
                '7031081053599172639')
        self.assertEqual(calls, [200])
        self.assertEqual(len(detail.items), total)
        self.assertFalse(degraded)


class NeteaseBatchSizeTest(unittest.IsolatedAsyncioTestCase):
    async def test_detail_batches_200(self):
        ids = list(range(1, 1001))
        batch_sizes = []

        async def fake_get(path, cookies=None, **params):
            if path == '/v6/playlist/detail':
                return {'code': 200, 'playlist': {
                    'id': 123, 'name': 'P', 'trackCount': 1000,
                    'tracks': [{'id': i, 'name': f's{i}',
                                'ar': [{'name': 'a'}], 'dt': 1000}
                               for i in ids[:10]],
                    'trackIds': [{'id': i} for i in ids]}}
            batch = [r['id'] for r in json.loads(params['c'])]
            batch_sizes.append(len(batch))
            return {'code': 200, 'songs': [
                {'id': i, 'name': f's{i}', 'ar': [{'name': 'a'}],
                 'dt': 1000} for i in batch]}

        cat = NeteaseCatalog()
        cat._get = fake_get
        with patch.object(account_netease, 'saved_cookies',
                          lambda: {}), \
                patch.object(account_netease, 'session_fresh',
                             lambda: True), \
                patch.object(account_netease, 'session_stale',
                             lambda: False):
            detail, _ = await cat.playlist_with_status('123')
        self.assertEqual(len(detail.items), 1000)
        self.assertLessEqual(len(batch_sizes), 5)
        self.assertTrue(all(n <= 200 for n in batch_sizes))


class ShelfOneRoundTest(unittest.IsolatedAsyncioTestCase):
    async def test_account_shelf_one_parallel_round(self):
        calls = []
        inflight = peak = 0

        class Resp:
            status = 200

            def __init__(self, payload):
                self._p = payload

            async def json(self):
                return self._p

        class Request:
            async def post(self, url, params=None, headers=None,
                           data=None, **kw):
                nonlocal inflight, peak
                n = len(calls)
                calls.append(n)
                inflight += 1
                peak = max(peak, inflight)
                await asyncio.sleep(RTT)
                inflight -= 1
                base = [0, 7, 14, 21, 27][min(n, 4)]
                return Resp(shelf_page(range(base, base + 8)))

        class Context:
            request = Request()

        acct = QishuiAccount()
        acct._logged_in = True
        acct.context = Context()
        acct._persist_later = lambda: None
        started = time.monotonic()
        rows = await acct.recommendations(60)
        elapsed = time.monotonic() - started
        self.assertEqual(len(calls), 5)
        self.assertEqual(peak, 5)
        self.assertLess(elapsed, RTT * 1.8)
        self.assertGreaterEqual(len(rows), 30)

    async def test_anon_shelf_one_parallel_round(self):
        calls = []

        async def fake_read(url, **options):
            n = len(calls)
            calls.append(n)
            await asyncio.sleep(RTT)
            base = [0, 7, 14, 21, 27][min(n, 4)]
            return shelf_page(range(base, base + 8))

        cat = QishuiCatalog()
        cat._read = fake_read
        with patch.object(account_qishui, 'recommendations',
                          AsyncMock(return_value=None)), \
                patch.object(account_qishui, 'account_identity',
                             lambda: None), \
                patch.object(account_qishui, 'note_degraded',
                             lambda: None):
            started = time.monotonic()
            rows, degraded = await cat.playlists_with_status(30)
            elapsed = time.monotonic() - started
        self.assertEqual(len(calls), 5)
        self.assertEqual(len(rows), 30)
        self.assertLess(elapsed, RTT * 1.8)


class NeteaseFreshSkipProfileTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._saved = (account_netease._session_verified_at,
                       account_netease._session_verified_uid,
                       account_netease._session_stale,
                       account_netease._profile_failed)
        account_netease._profile_failed = (None, -3600.0)

    def tearDown(self):
        (account_netease._session_verified_at,
         account_netease._session_verified_uid,
         account_netease._session_stale,
         account_netease._profile_failed) = self._saved

    async def _shelf(self, cred_uid='42', force_reverify=False):
        profile_calls = []

        async def fake_profile(client):
            profile_calls.append(1)
            return {'userId': cred_uid, 'nickname': 'x'}

        async def fake_post(client, endpoint, payload):
            return {'code': 200, 'result': [
                {'id': 1000 + i, 'name': f'p{i}', 'trackCount': 10}
                for i in range(30)]}

        cred = {'cookies': {'MUSIC_U': 'x'}, 'user_id': cred_uid,
                'nickname': 'x'}
        with patch.object(account_netease, '_read',
                          lambda: dict(cred)), \
                patch.object(account_netease, '_profile',
                             fake_profile), \
                patch.object(account_netease, '_post', fake_post), \
                patch.object(account_netease, 'absorb_cookies',
                             lambda c, *a, **k: False):
            if force_reverify:
                client = await account_netease._verified_client(
                    force=True)
                await client.aclose()
                return profile_calls
            rows = await account_netease.personalized_playlists(30)
        self.assertEqual(len(rows), 30)
        return profile_calls

    async def test_fresh_same_account_skips_profile(self):
        account_netease._mark_verified('42')
        self.assertEqual(await self._shelf(), [])

    async def test_swapped_account_reverifies(self):
        account_netease._mark_verified('42')
        self.assertEqual(await self._shelf(cred_uid='99'), [1])

    async def test_stale_session_reverifies(self):
        account_netease._mark_verified('42')
        account_netease._mark_stale()
        self.assertEqual(await self._shelf(), [1])

    async def test_failed_profile_cools_down(self):
        calls = []

        async def bad_profile(client):
            calls.append(1)
            return None

        cred = {'cookies': {'MUSIC_U': 'x'}, 'user_id': '42',
                'nickname': 'x'}
        with patch.object(account_netease, '_read',
                          lambda: dict(cred)), \
                patch.object(account_netease, '_profile',
                             bad_profile):
            self.assertIsNone(
                await account_netease.personalized_playlists(30))
            self.assertIsNone(
                await account_netease.personalized_playlists(30))
        self.assertEqual(calls, [1])

    async def test_force_reverify_checks(self):
        account_netease._mark_verified('42')
        self.assertEqual(
            await self._shelf(force_reverify=True), [1])


class PersistLaterTest(unittest.IsolatedAsyncioTestCase):
    async def test_returns_before_dump_and_refills_cache(self):
        acct = QishuiAccount()
        acct._logged_in = True
        dumps = []

        class Context:
            async def cookies(self):
                return [{'name': 'sessionid', 'value': 'rotated',
                         'domain': '.qishui.com'}]

            async def storage_state(self, path=None):
                dumps.append(1)
                await asyncio.sleep(RTT)
                with open(path, 'w') as f:
                    f.write('{}')

        acct.context = Context()
        acct._last_persist_at = -3600
        acct._cookie_pairs = {'sessionid': 'old'}
        acct._cookie_cache_context = acct.context
        import tempfile, pathlib
        from app import account_qishui as aq
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(aq, 'STATE',
                              pathlib.Path(tmp) / 'state.json'):
                started = time.monotonic()
                acct._persist_later()
                self.assertLess(time.monotonic() - started, RTT / 2)
                self.assertEqual(dumps, [])
                await asyncio.gather(*acct._persist_tasks)
        self.assertEqual(dumps, [1])
        self.assertEqual(acct._cookie_pairs,
                         {'sessionid': 'rotated'})


class SeenPersistDebounceTest(unittest.IsolatedAsyncioTestCase):
    async def test_schedule_does_not_snapshot_inline(self):
        cat = QishuiCatalog()
        ring = OrderedDict(
            (str(7031080000000000000 + i), 200000)
            for i in range(300))
        for m in range(512):
            cat._feed_seen_archive[(f'mode{m}', 'u1', '')] = {
                'seen': OrderedDict(ring),
                'fill_seen': OrderedDict(ring)}
        snapshots = []
        real = cat._seen_snapshot
        cat._seen_snapshot = lambda: snapshots.append(1) or real()
        started = time.monotonic()
        cat._schedule_seen_persist()
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 0.05)
        self.assertEqual(snapshots, [])
        self.assertTrue(cat._seen_dirty)
        cat._seen_task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await cat._seen_task


class FeedPermitPriorityTest(unittest.IsolatedAsyncioTestCase):
    async def test_feed_proceeds_when_permits_saturated(self):
        held = []
        for _ in range(8):
            await catalog._permits.acquire()
            held.append(1)
        try:
            started = time.monotonic()
            permit_held = await asyncio.wait_for(
                catalog._acquire_feed_permit(), 1)
            self.assertFalse(permit_held)
            self.assertLess(time.monotonic() - started, 0.5)
        finally:
            for _ in held:
                catalog._permits.release()

    async def test_radio_warms_resolves(self):
        rows = [CatalogItem(id='1', provider='qishui', kind='song',
                            title='歌', duration_ms=1000)]

        class Feeds:
            async def feed_with_status(self, radio=None, mode=None):
                return rows, False

        warmed = []
        from fastapi import Response
        with patch.object(catalog, 'public_feeds',
                          lambda: Feeds()), \
                patch('app.resolve.warm_catalog_songs',
                      lambda items: warmed.extend(items)):
            detail = await catalog.radio(Response(), '123')
        self.assertEqual(detail.items, rows)
        self.assertEqual(warmed, rows)


if __name__ == '__main__':
    unittest.main()
