"""Qishui playlist/radio stutter: assemblies budget themselves
below catalog's 16s/18s caps and serve partial results instead of
being cancelled into a 502 the client retries for a full 28s spin;
an empty (shell) account feed page is not re-asked per page."""
import asyncio
import time
import unittest
from unittest.mock import AsyncMock, patch

from app import account_qishui
from app.provider_qishui import QishuiCatalog
from app.schemas import CatalogItem


def track(i):
    return {"id": str(i), "entity": {"track": {
        "id": str(i), "name": f"歌{i}", "duration": 200000,
        "artists": [{"id": "9", "name": "歌手"}],
        "album": {"id": "8", "name": "专辑"}}}}


def song(i):
    return CatalogItem(id=str(i), provider='qishui', kind='song',
                       title=f'歌{i}', subtitle='歌手',
                       duration_ms=200000)


class DetailDeadlineTest(unittest.IsolatedAsyncioTestCase):
    async def test_slow_pagination_serves_partial_not_cancelled(self):
        catalog = QishuiCatalog()
        catalog._DETAIL_DEADLINE = 0.0
        calls = []

        async def fake_read(url, **options):
            calls.append(url)
            return {"playlist": {"id": "123", "public_title": "经典",
                                 "count_tracks": 500},
                    "media_resources": [track(1), track(2)],
                    "has_more": True, "next_cursor": "50"}

        catalog._read = fake_read
        with patch.object(account_qishui, 'playlist_detail',
                          new=AsyncMock(return_value=None)), \
                patch.object(account_qishui, 'account_identity',
                             return_value=None):
            detail, degraded = await catalog.playlist_with_status('123')
        self.assertEqual([x.title for x in detail.items],
                         ['歌1', '歌2'])
        self.assertTrue(degraded)
        self.assertEqual(len(calls), 1)

    async def test_later_page_failure_serves_partial(self):
        catalog = QishuiCatalog()
        calls = []

        async def fake_read(url, **options):
            calls.append(url)
            if len(calls) > 1:
                raise RuntimeError('upstream down')
            return {"playlist": {"id": "123", "public_title": "经典",
                                 "count_tracks": 500},
                    "media_resources": [track(1)],
                    "has_more": True, "next_cursor": "50"}

        catalog._read = fake_read
        with patch.object(account_qishui, 'playlist_detail',
                          new=AsyncMock(return_value=None)), \
                patch.object(account_qishui, 'account_identity',
                             return_value=None):
            detail, degraded = await catalog.playlist_with_status('123')
        self.assertEqual(len(detail.items), 1)
        self.assertTrue(degraded)


class AccountEmptySkipTest(unittest.IsolatedAsyncioTestCase):
    async def test_radio_empty_account_page_asked_once(self):
        catalog = QishuiCatalog()
        catalog._radio_meta['123'] = {'flow_type': 2,
                                      'trigger_info': ''}
        catalog._radio_meta_at['123'] = time.monotonic()
        anon_calls = []

        async def fake_anon(path, payload):
            anon_calls.append(payload)
            base = len(anon_calls) * 10
            return ([song(base + 1), song(base + 2)],
                    str(base), True)

        catalog._feed_page_full = fake_anon
        account = AsyncMock(return_value=([], 'c1', True))
        with patch.object(account_qishui, 'radio_feed_page_full',
                          new=account), \
                patch.object(account_qishui, 'account_identity',
                             return_value='acct'):
            rows, degraded = await catalog.feed_with_status(
                radio='123')
        self.assertEqual(account.await_count, 1)
        self.assertGreaterEqual(len(anon_calls), 2)
        self.assertTrue(rows)
        self.assertTrue(degraded)

    async def test_mode_empty_account_page_asked_once(self):
        catalog = QishuiCatalog()
        anon_calls = []

        async def fake_anon(path, payload):
            anon_calls.append(payload)
            base = len(anon_calls) * 10
            return [song(base + 1), song(base + 2)]

        catalog._feed_page = fake_anon
        account = AsyncMock(return_value=[])
        catalog.account_feed_page = account
        with patch.object(account_qishui, 'account_identity',
                          return_value='acct'):
            rows, degraded = await catalog.feed_with_status(
                mode={'id': 'familiar', 'title': '熟悉模式',
                      'scene': ''})
        self.assertEqual(account.await_count, 1)
        self.assertGreaterEqual(len(anon_calls), 2)
        self.assertTrue(rows)
        self.assertTrue(degraded)


if __name__ == '__main__':
    unittest.main()
