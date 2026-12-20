"""Qishui mode feed session: 熟悉模式重复 regression (2026-12-18).

Root cause was three layers handing back the same batch: the anonymous
first request carried no session (is_first_request always true, empty
played_media), catalog.py cached the mode feed for 120s shared by the
first tap and every refill, and the client replayed the known batch
shuffled when no fresh songs arrived. The provider now keeps a per-mode
session (request_count + seen ring), sends played_media/is_first_request
from it, pages upstream until the fresh target is met, and catalog.py
no longer caches mode feeds.
"""
import asyncio
import copy
import unittest

from app.provider_qishui import QishuiCatalog

FAMILIAR = {'id': 'familiar', 'title': '熟悉模式', 'scene': ''}
FRESH = {'id': 'fresh', 'title': '新鲜模式', 'scene': ''}
DEFAULT = {'id': 'default', 'title': '默认推荐', 'scene': ''}


def page(ids):
    return {'items': [
        {'entity': {'track_wrapper': {'track': {
            'id': str(i), 'name': f'歌{i}', 'duration': 200000,
            'artists': [{'id': '9', 'name': '歌手'}],
            'album': {'id': '8', 'name': '专辑'}}}}}
        for i in ids]}


class FakeUpstream:
    """Serves queued id-pages in order, recording every payload."""

    def __init__(self, catalog, pages):
        self.pages = list(pages)
        self.calls = []

        async def fake_read(url, **options):
            self.calls.append((url, copy.deepcopy(options.get('json'))))
            ids = self.pages.pop(0) if len(self.pages) > 1 else self.pages[0]
            return page(ids)

        catalog._read = fake_read

        async def no_account_page(mode, payload, **_kw):
            return None

        # Session tests exercise the anonymous fallback path; the
        # logged-in page has its own tests below and in
        # test_qishui_catalog.AccountModeFeedTest.
        catalog.account_feed_page = no_account_page

    @property
    def payloads(self):
        return [payload for _, payload in self.calls]


class ModeSessionTest(unittest.TestCase):
    def test_session_advances_and_filters_seen_across_requests(self):
        catalog = QishuiCatalog()
        upstream = FakeUpstream(catalog, [range(1, 31), range(1, 31),
                                          range(31, 61)])

        async def main():
            first = await catalog.feed(mode=FAMILIAR)
            second = await catalog.feed(mode=FAMILIAR)
            return first, second

        first, second = asyncio.run(main())
        self.assertEqual([x.id for x in first], [str(i) for i in range(1, 31)])
        # The repeat page is paged past, never replayed.
        self.assertEqual([x.id for x in second], [str(i) for i in range(31, 61)])
        # First three draws serve the two batches; later draws
        # are the background prefetch of the next batch
        # (test_opt_familiar_prefetch covers its semantics).
        payloads = upstream.payloads[:3]
        self.assertEqual(len(payloads), 3)
        self.assertTrue(payloads[0]['is_first_request'])
        self.assertEqual(payloads[0]['feed_counts'], {'mix_session_count': 1})
        self.assertEqual(payloads[0]['played_media'], [])
        self.assertEqual(payloads[0]['feed_preference'],
                         {'preference_mode': 'familiar'})
        for payload, count in zip(payloads[1:], (2, 3)):
            self.assertFalse(payload['is_first_request'])
            self.assertFalse(payload['is_did_first_request'])
            self.assertEqual(payload['feed_counts'],
                             {'mix_session_count': count})
            self.assertEqual(payload['did_first_use_time'],
                             payloads[0]['did_first_use_time'])
        # played_media: most recently served first, capped at 20.
        played = payloads[1]['played_media']
        self.assertEqual([p['media_id'] for p in played],
                         [str(i) for i in range(30, 10, -1)])
        self.assertTrue(all(p['type'] == 'track' and p['duration'] == 200
                            and p['played_mills'] == 200000 for p in played))

    def test_small_pages_top_up_and_surplus_stays_unseen(self):
        catalog = QishuiCatalog()
        FakeUpstream(catalog, [range(1, 11), range(11, 21),
                               range(21, 41), range(31, 61)])

        async def main():
            first = await catalog.feed(mode=FAMILIAR)
            second = await catalog.feed(mode=FAMILIAR)
            return first, second

        first, second = asyncio.run(main())
        # First usable page returns as-is (tap latency): no
        # topping up to 30 across serial pages. Songs past the
        # batch stay unseen, so the next request serves the
        # next page verbatim instead of repeats.
        self.assertEqual([x.id for x in first], [str(i) for i in range(1, 11)])
        self.assertEqual([x.id for x in second], [str(i) for i in range(11, 21)])

    def test_all_repeat_pages_recycle_oldest_half(self):
        # Seen exhaustion must not return [] forever: after a full
        # page budget of pure repeats the oldest half of the ring
        # is evicted and the session restarts, so those songs are
        # eligible again in the same request.
        catalog = QishuiCatalog()
        upstream = FakeUpstream(catalog, [range(1, 31)])

        async def main():
            await catalog.feed(mode=FAMILIAR)
            return await catalog.feed(mode=FAMILIAR)

        second = asyncio.run(main())
        self.assertEqual([x.id for x in second],
                         [str(i) for i in range(1, 16)])
        # 1 page first batch + 4 repeat pages + 1 recycle page
        # (the recycled page alone tops the batch past the
        # 6-song soft target, so no further pages are drawn for
        # it; draws past that are the next batch's prefetch).
        self.assertGreaterEqual(
            len(upstream.calls),
            2 + QishuiCatalog._FEED_MAX_PAGES)
        self.assertEqual(
            [p['feed_counts']['mix_session_count']
             for p in upstream.payloads
             [:2 + QishuiCatalog._FEED_MAX_PAGES]],
            [1, 2, 3, 4, 5, 1])
        state = catalog._feed_sessions['familiar']
        # Count restarted at the recycle, then advanced 1 page.
        self.assertEqual(state['request_count'], 1)
        self.assertEqual(len(state['seen']), 30)


    def test_later_page_error_returns_collected_fresh(self):
        from app.transport import UpstreamProviderError
        catalog = QishuiCatalog()
        pages = [range(1, 11)]
        calls = []

        async def fake_read(url, **options):
            calls.append(options.get('json'))
            if len(calls) > 1:
                raise UpstreamProviderError('qishui', 'down')
            return page(pages[0])

        catalog._read = fake_read

        async def no_account_page(mode, payload, **_kw):
            return None

        catalog.account_feed_page = no_account_page
        served = asyncio.run(catalog.feed(mode=FAMILIAR))
        self.assertEqual([x.id for x in served], [str(i) for i in range(1, 11)])

    def test_sessions_are_per_mode(self):
        catalog = QishuiCatalog()
        upstream = FakeUpstream(catalog, [range(1, 31), range(1, 31)])

        async def main():
            await catalog.feed(mode=FAMILIAR)
            return await catalog.feed(mode=FRESH)

        fresh = asyncio.run(main())
        self.assertEqual([x.id for x in fresh], [str(i) for i in range(1, 31)])
        payload = upstream.payloads[1]
        self.assertTrue(payload['is_first_request'])
        self.assertEqual(payload['feed_counts'], {'mix_session_count': 1})
        self.assertEqual(payload['feed_preference'],
                         {'preference_mode': 'fresh'})

    def test_anonymous_seeding_does_not_touch_session(self):
        catalog = QishuiCatalog()
        upstream = FakeUpstream(catalog, [range(1, 31), range(1, 31)])

        async def main():
            await catalog.feed(mode=DEFAULT, session=False)
            return await catalog.feed(mode=DEFAULT)

        served = asyncio.run(main())
        self.assertEqual([x.id for x in served], [str(i) for i in range(1, 31)])
        self.assertTrue(upstream.payloads[1]['is_first_request'])
        self.assertEqual(upstream.payloads[1]['feed_counts'],
                         {'mix_session_count': 1})
        self.assertNotIn('feed_preference', upstream.payloads[1])

    def test_seen_ring_is_capped(self):
        catalog = QishuiCatalog()
        pages = [range(start, start + 30) for start in range(1, 331, 30)]
        FakeUpstream(catalog, pages)

        async def main():
            for _ in pages:
                await catalog.feed(mode=FAMILIAR)

        asyncio.run(main())
        seen = catalog._feed_sessions['familiar']['seen']
        self.assertEqual(len(seen), QishuiCatalog._FEED_SEEN_LIMIT)
        self.assertNotIn('1', seen)
        self.assertIn('330', seen)


class AccountModeFeedTest(unittest.TestCase):
    """熟悉模式 must come from the logged-in account stream, not the
    anonymous public page (2026-12-19: anonymous familiar returned
    generic songs, 0/29 by recently-played artists)."""

    def test_account_page_preferred_over_anonymous(self):
        from app.schemas import CatalogItem
        catalog = QishuiCatalog()
        upstream = FakeUpstream(catalog, [range(1, 31)])
        seen_payloads = []

        async def account_page(mode, payload, **_kw):
            seen_payloads.append((mode['id'], payload))
            return [CatalogItem(id=str(i), provider='qishui', kind='song',
                                title=f'熟{i}', duration_ms=200000)
                    for i in range(101, 131)]

        catalog.account_feed_page = account_page
        served = asyncio.run(catalog.feed(mode=FAMILIAR))
        self.assertEqual([x.id for x in served],
                         [str(i) for i in range(101, 131)])
        # Anonymous upstream never touched.
        self.assertEqual(upstream.calls, [])
        self.assertEqual(seen_payloads[0][0], 'familiar')
        self.assertEqual(seen_payloads[0][1]['feed_preference'],
                         {'preference_mode': 'familiar'})
        self.assertTrue(seen_payloads[0][1]['is_first_request'])

    def test_anonymous_fallback_when_account_unavailable(self):
        catalog = QishuiCatalog()
        upstream = FakeUpstream(catalog, [range(1, 31)])
        # FakeUpstream stubs account_feed_page to None (not logged in).
        served = asyncio.run(catalog.feed(mode=FAMILIAR))
        self.assertEqual(len(served), 30)
        # One anonymous page served the batch; further calls
        # are the background prefetch of the next batch.
        self.assertGreaterEqual(len(upstream.calls), 1)
        self.assertEqual(
            upstream.payloads[0]['feed_counts'],
            {'mix_session_count': 1})


class ModeFeedCacheTest(unittest.TestCase):
    def test_mode_feed_is_not_shared_cached(self):
        from fastapi import Response
        from app import catalog as catalog_module
        from app.schemas import CatalogItem

        calls = []

        class FakeFeeds:
            async def feed(self, *, mode=None):
                calls.append(mode['id'])
                return [CatalogItem(id=str(len(calls)), provider='qishui',
                                    kind='song', title=f'歌{len(calls)}')]

        async def fake_modes():
            return [dict(FAMILIAR)]

        original_modes = catalog_module.modes
        original_feeds = catalog_module.public_feeds
        catalog_module.modes = fake_modes
        catalog_module.public_feeds = lambda: FakeFeeds()
        try:
            async def main():
                first = await catalog_module.mode_feed(
                    Response(), 'familiar')
                second = await catalog_module.mode_feed(
                    Response(), 'familiar')
                return first, second

            first, second = asyncio.run(main())
        finally:
            catalog_module.modes = original_modes
            catalog_module.public_feeds = original_feeds
        # Every request draws from the session; no 120s shared batch.
        self.assertEqual(calls, ['familiar', 'familiar'])
        self.assertNotEqual(first[0].id, second[0].id)


if __name__ == '__main__':
    unittest.main()
