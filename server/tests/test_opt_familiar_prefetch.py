"""Familiar refill prefetch (opt-familiar).

One signed familiar page is ~1.58s serial (signer + upstream);
the client refills at <=3 songs remaining, so every refill paid
that page in front of the queue. The next batch is now drawn in
the background after each serve. The load-bearing semantics:
the background draw commits NOTHING -- seen/fill_seen/
request_count/started_at move only when a request actually
takes the prefetched batch. A discarded prefetch (TTL, account
switch, failure, empty) must leave the session exactly as the
last served batch left it, or songs burn unseen and the next
live draw presents a count/played_media for a batch nobody got.
"""
import asyncio
import time
import unittest
from unittest.mock import patch

from app import account_qishui
from app.provider_qishui import QishuiCatalog
from app.schemas import CatalogItem

FAMILIAR = {'id': 'familiar', 'title': '熟悉模式', 'scene': ''}
FRESH = {'id': 'fresh', 'title': '新鲜模式', 'scene': ''}


def songs(ids):
    return [CatalogItem(id=str(i), provider='qishui', kind='song',
                        title=f'歌{i}', duration_ms=200000)
            for i in ids]


class FakePages:
    """Queued account pages; each entry is an id list, an
    Exception to raise, or None (account unavailable)."""

    def __init__(self, catalog, pages, delay=0.0):
        self.pages = list(pages)
        self.delay = delay
        self.payloads = []

        async def account_page(mode, payload, **_kw):
            self.payloads.append(payload)
            if self.delay:
                await asyncio.sleep(self.delay)
            page = self.pages.pop(0) if self.pages else []
            if isinstance(page, Exception):
                raise page
            return None if page is None else songs(page)

        catalog.account_feed_page = account_page

        async def anon_page(path, payload):
            # Hermetic default: a background prefetch drawing
            # past the queued pages must not reach the network.
            return []

        catalog._feed_page = anon_page

    @property
    def counts(self):
        return [p['feed_counts']['mix_session_count']
                for p in self.payloads]


async def wait_ready(catalog, mode_id='familiar'):
    for _ in range(200):
        slot = catalog._feed_prefetch.get(mode_id)
        if slot is not None and slot['ready'] is not None:
            return slot
        await asyncio.sleep(0.01)
    raise AssertionError('prefetch never became ready')


async def wait_no_slot(catalog, mode_id='familiar'):
    for _ in range(200):
        if mode_id not in catalog._feed_prefetch:
            return
        await asyncio.sleep(0.01)
    raise AssertionError('prefetch slot never cleared')


def backdate(catalog, seconds, mode_id='familiar'):
    slot = catalog._feed_prefetch[mode_id]
    collected, degraded, anon, work, ready_at = slot['ready']
    slot['ready'] = (collected, degraded, anon, work,
                     ready_at - seconds)


class PrefetchTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # note_degraded feeds a module-global reverify streak
        # that can spawn a browser task; keep tests hermetic.
        patcher = patch.object(account_qishui, 'note_degraded',
                               lambda: None)
        patcher.start()
        self.addCleanup(patcher.stop)


class PrefetchDeliveryTests(PrefetchTestCase):
    async def test_refill_served_from_prefetch_unmarked_until_taken(self):
        catalog = QishuiCatalog()
        upstream = FakePages(
            catalog, [range(1, 7), range(7, 13), range(13, 19)],
            delay=0.2)
        first, degraded = await catalog._mode_feed(FAMILIAR)
        self.assertEqual([s.id for s in first],
                         [str(i) for i in range(1, 7)])
        self.assertFalse(degraded)
        await wait_ready(catalog)
        state = catalog._feed_sessions['familiar']
        # Drawn but not taken: nothing committed yet.
        self.assertEqual(list(state['seen']),
                         [str(i) for i in range(1, 7)])
        self.assertEqual(state['request_count'], 1)
        started = time.monotonic()
        second, degraded = await catalog._mode_feed(FAMILIAR)
        elapsed = time.monotonic() - started
        self.assertEqual([s.id for s in second],
                         [str(i) for i in range(7, 13)])
        self.assertFalse(degraded)
        # Refill does not pay the page again (0.2s mock page).
        self.assertLess(elapsed, 0.1)
        # Commit on delivery, in serve order.
        self.assertEqual(list(state['seen']),
                         [str(i) for i in range(1, 13)])
        self.assertEqual(state['request_count'], 2)
        # The prefetch payload already carried batch 1 as played.
        self.assertEqual(
            [p['media_id']
             for p in upstream.payloads[1]['played_media']],
            [str(i) for i in range(6, 0, -1)])
        self.assertEqual(upstream.counts[:2], [1, 2])

    async def test_fast_refill_joins_inflight_draw_no_duplicate(self):
        catalog = QishuiCatalog()
        upstream = FakePages(
            catalog, [range(1, 7), range(7, 13), range(13, 19)],
            delay=0.3)
        await catalog._mode_feed(FAMILIAR)
        await asyncio.sleep(0.1)  # prefetch mid-page
        started = time.monotonic()
        second, _ = await catalog._mode_feed(FAMILIAR)
        elapsed = time.monotonic() - started
        self.assertEqual([s.id for s in second],
                         [str(i) for i in range(7, 13)])
        # Waited only the remainder of the in-flight page, and
        # the session count advanced once for batch 2.
        self.assertLess(elapsed, 0.3)
        self.assertEqual(upstream.counts[:2], [1, 2])
        state = catalog._feed_sessions['familiar']
        self.assertEqual(state['request_count'], 2)
        self.assertEqual(len(state['seen']), 12)

    async def test_repeat_songs_filtered_in_prefetch_not_remarked(self):
        catalog = QishuiCatalog()
        FakePages(catalog, [range(1, 7),
                            [1, 2, 3, 7, 8, 9, 10, 11, 12]])
        await catalog._mode_feed(FAMILIAR)
        await wait_ready(catalog)
        second, _ = await catalog._mode_feed(FAMILIAR)
        self.assertEqual([s.id for s in second],
                         [str(i) for i in range(7, 13)])
        state = catalog._feed_sessions['familiar']
        # Repeats keep their original ring position.
        self.assertEqual(list(state['seen']),
                         [str(i) for i in range(1, 13)])


class PrefetchDiscardTests(PrefetchTestCase):
    async def test_ttl_discard_burns_nothing(self):
        catalog = QishuiCatalog()
        upstream = FakePages(
            catalog, [range(1, 7), range(7, 13), range(7, 13)])
        await catalog._mode_feed(FAMILIAR)
        await wait_ready(catalog)
        backdate(catalog, QishuiCatalog._PREFETCH_TTL + 1)
        second, _ = await catalog._mode_feed(FAMILIAR)
        # Live redraw from the same session position: same count
        # and played_media as the discarded draw, and its songs
        # were still eligible (served now, marked only now).
        self.assertEqual([s.id for s in second],
                         [str(i) for i in range(7, 13)])
        self.assertEqual(upstream.counts, [1, 2, 2])
        self.assertEqual(upstream.payloads[2]['played_media'],
                         upstream.payloads[1]['played_media'])
        state = catalog._feed_sessions['familiar']
        self.assertEqual(state['request_count'], 2)
        self.assertEqual(list(state['seen']),
                         [str(i) for i in range(1, 13)])

    async def test_account_switch_discards_prefetch(self):
        catalog = QishuiCatalog()
        upstream = FakePages(
            catalog, [range(1, 7), range(7, 13), range(101, 107)])
        with patch.object(account_qishui, 'account_identity',
                          return_value='account-a'):
            await catalog._mode_feed(FAMILIAR)
            await wait_ready(catalog)
        with patch.object(account_qishui, 'account_identity',
                          return_value='account-b'):
            second, _ = await catalog._mode_feed(FAMILIAR)
        # New account opens its own session; account A's
        # prefetched batch is neither served nor marked.
        self.assertEqual([s.id for s in second],
                         [str(i) for i in range(101, 107)])
        self.assertTrue(upstream.payloads[2]['is_first_request'])
        self.assertEqual(upstream.payloads[2]['played_media'], [])
        state = catalog._feed_sessions['familiar']
        self.assertEqual(list(state['seen']),
                         [str(i) for i in range(101, 107)])
        self.assertEqual(state['request_count'], 1)

    async def test_prefetch_failure_leaves_session_untouched(self):
        catalog = QishuiCatalog()
        upstream = FakePages(
            catalog, [range(1, 7), RuntimeError('signer down'),
                      range(7, 13)])
        await catalog._mode_feed(FAMILIAR)
        await wait_no_slot(catalog)
        state = catalog._feed_sessions['familiar']
        self.assertEqual(list(state['seen']),
                         [str(i) for i in range(1, 7)])
        self.assertEqual(state['request_count'], 1)
        second, _ = await catalog._mode_feed(FAMILIAR)
        self.assertEqual([s.id for s in second],
                         [str(i) for i in range(7, 13)])
        self.assertEqual(upstream.counts, [1, 2, 2])

    async def test_recycle_eviction_deferred_until_delivery(self):
        catalog = QishuiCatalog()
        # Batch 1, then the prefetch draws 4 repeat pages,
        # recycles (evicting 1/2/3), and draws a wider pool.
        FakePages(catalog, [range(1, 7)] * 5 + [range(1, 13)])
        await catalog._mode_feed(FAMILIAR)
        await wait_ready(catalog)
        state = catalog._feed_sessions['familiar']
        # Eviction/count-restart exist only in the work copy.
        self.assertEqual(list(state['seen']),
                         [str(i) for i in range(1, 7)])
        self.assertEqual(state['request_count'], 1)
        second, _ = await catalog._mode_feed(FAMILIAR)
        # Evicted 1/2/3 eligible again; survivors 4/5/6 still
        # filtered; 7-12 fresh.
        self.assertEqual([s.id for s in second],
                         ['1', '2', '3']
                         + [str(i) for i in range(7, 13)])
        # Oldest half evicted, batch re-marked behind survivors,
        # count restarted then advanced by the recycle page.
        self.assertEqual(list(state['seen']),
                         ['4', '5', '6', '1', '2', '3']
                         + [str(i) for i in range(7, 13)])
        self.assertEqual(state['request_count'], 1)

    async def test_degraded_prefetch_expires_fast(self):
        catalog = QishuiCatalog()
        # Account empty -> anonymous fill for batch 1 and the
        # prefetched batch 2; then the account recovers.
        pages = [[], [], range(101, 107)]
        upstream = FakePages(catalog, pages)
        anon = [range(1, 7), range(7, 13)]

        async def anon_page(path, payload):
            return songs(anon.pop(0)) if anon else []

        catalog._feed_page = anon_page
        first, degraded = await catalog._mode_feed(FAMILIAR)
        self.assertTrue(degraded)
        self.assertEqual([s.id for s in first],
                         [str(i) for i in range(1, 7)])
        await wait_ready(catalog)
        # Older than the degraded TTL, younger than the normal
        # one: redraw live and get the recovered account stream.
        backdate(catalog,
                 QishuiCatalog._PREFETCH_DEGRADED_TTL + 1)
        second, degraded = await catalog._mode_feed(FAMILIAR)
        self.assertFalse(degraded)
        self.assertEqual([s.id for s in second],
                         [str(i) for i in range(101, 107)])
        state = catalog._feed_sessions['familiar']
        # Discarded fill batch never entered fill_seen; fill
        # songs stay out of the account seen ring.
        self.assertEqual(list(state['fill_seen']),
                         [str(i) for i in range(1, 7)])
        self.assertEqual(list(state['seen']),
                         [str(i) for i in range(101, 107)])
        self.assertEqual(upstream.counts, [1, 2, 2])


    async def test_degraded_note_counts_served_batches_only(self):
        catalog = QishuiCatalog()
        FakePages(catalog, [[], []])
        anon = [range(1, 7), range(7, 13)]

        async def anon_page(path, payload):
            return songs(anon.pop(0)) if anon else []

        catalog._feed_page = anon_page
        notes = []
        with patch.object(account_qishui, 'note_degraded',
                          lambda: notes.append(1)):
            first, degraded = await catalog._mode_feed(FAMILIAR)
            self.assertTrue(degraded)
            self.assertEqual(len(notes), 1)
            await wait_ready(catalog)
            # Prefetched degraded batch drawn, not yet served:
            # no second note for the same outage.
            self.assertEqual(len(notes), 1)
            second, degraded = await catalog._mode_feed(FAMILIAR)
            self.assertTrue(degraded)
            self.assertEqual([s.id for s in second],
                             [str(i) for i in range(7, 13)])
            self.assertEqual(len(notes), 2)


class PrefetchScopeTests(PrefetchTestCase):
    async def test_scene_modes_do_not_prefetch(self):
        # Built-in modes (familiar/fresh/default) prefetch;
        # scene browsing would waste a draw per tap-through.
        catalog = QishuiCatalog()
        upstream = FakePages(catalog, [range(1, 7), range(7, 13)])
        scene = {'id': 'scene_x', 'title': '场景', 'scene': '123'}
        await catalog._mode_feed(scene)
        await asyncio.sleep(0.05)
        self.assertEqual(len(upstream.payloads), 1)
        self.assertNotIn('scene_x', catalog._feed_prefetch)

    async def test_empty_live_batch_schedules_no_prefetch(self):
        catalog = QishuiCatalog()
        # Account unavailable and anonymous page empty against a
        # fresh session raises; nothing served, nothing drawn
        # in the background either.
        FakePages(catalog, [None])

        async def anon_page(path, payload):
            return []

        catalog._feed_page = anon_page
        with self.assertRaises(Exception):
            await catalog._mode_feed(FAMILIAR)
        await asyncio.sleep(0.05)
        self.assertNotIn('familiar', catalog._feed_prefetch)


if __name__ == '__main__':
    unittest.main()
