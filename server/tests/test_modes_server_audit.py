"""Modes/radio server audit fixes.

P1 anonymous fill polluting the account seen ring (mode+radio),
prefetch orphans/cooldown poisoning on account switch, empty
pages triggering seen recycle, empty batches reported healthy,
seen loss on LRU/radio-expiry/logout, prefetch deadline,
account-empty negative cache, radio-meta shelf redraws, and
default/fresh/radio prefetch.
"""
import asyncio
import time
import unittest
from collections import OrderedDict
from unittest.mock import patch

from app import account_qishui, provider_qishui
from app.provider_qishui import QishuiCatalog
from app.schemas import CatalogItem

FAMILIAR = {'id': 'familiar', 'title': '熟悉模式', 'scene': ''}
FRESH = {'id': 'fresh', 'title': '新鲜模式', 'scene': ''}
DEFAULT = {'id': 'default', 'title': '默认推荐', 'scene': ''}


def songs(ids):
    return [CatalogItem(id=str(i), provider='qishui', kind='song',
                        title=f'歌{i}', duration_ms=200000)
            for i in ids]


class AuditCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.identity = {'value': 'acct-a'}
        for target, repl in (
                ('note_degraded', lambda: None),
                ('account_identity',
                 lambda: self.identity['value'])):
            patcher = patch.object(account_qishui, target, repl)
            patcher.start()
            self.addCleanup(patcher.stop)

    def mode_pages(self, catalog, pages, anon=None, delay=0.0):
        queue = list(pages)
        payloads = []

        async def account_page(mode, payload, **_kw):
            payloads.append(payload)
            page = queue.pop(0) if queue else []
            if delay:
                await asyncio.sleep(delay)
            if isinstance(page, Exception):
                raise page
            return None if page is None else songs(page)

        catalog.account_feed_page = account_page
        anon_queue = list(anon or [])

        async def anon_page(path, payload):
            return songs(anon_queue.pop(0)) if anon_queue else []

        catalog._feed_page = anon_page
        return payloads

    def radio_catalog(self, account_pages, anon_pages=None):
        catalog = QishuiCatalog()
        catalog._radio_meta['123'] = {'flow_type': 2,
                                      'trigger_info': ''}
        catalog._radio_meta_at['123'] = time.monotonic()
        queue = list(account_pages)
        payloads = []

        async def account_page(payload):
            payloads.append(payload)
            page = queue.pop(0) if queue else ([], '', False)
            if isinstance(page, Exception):
                raise page
            if page is None:
                return None
            ids, cursor, has_more = page
            return songs(ids), cursor, has_more

        patcher = patch.object(account_qishui,
                               'radio_feed_page_full',
                               new=account_page)
        patcher.start()
        self.addCleanup(patcher.stop)
        anon_queue = list(anon_pages or [])

        async def anon_page(path, payload):
            if anon_queue:
                ids, cursor, has_more = anon_queue.pop(0)
                return songs(ids), cursor, has_more
            return [], '', False

        catalog._feed_page_full = anon_page
        return catalog, payloads

    async def wait_slot(self, slots, key, ready=True):
        for _ in range(300):
            slot = slots.get(key)
            if ready and slot is not None \
                    and slot['ready'] is not None:
                return slot
            if not ready and key not in slots:
                return None
            await asyncio.sleep(0.01)
        raise AssertionError('prefetch slot state never reached')


class AnonFillPollutionTest(AuditCase):
    async def test_mode_account_down_fill_not_in_seen(self):
        catalog = QishuiCatalog()
        # Logged in, account page unavailable (None): the
        # anonymous fill must go to fill_seen, not seen.
        self.mode_pages(catalog, [None], anon=[range(1, 7)])
        rows, degraded = await catalog._mode_feed(FAMILIAR)
        self.assertTrue(degraded)
        self.assertEqual(len(rows), 6)
        state = catalog._feed_sessions['familiar']
        self.assertEqual(list(state['seen']), [])
        self.assertEqual(list(state['fill_seen']),
                         [str(i) for i in range(1, 7)])

    async def test_mode_no_account_anon_is_seen(self):
        self.identity['value'] = None
        catalog = QishuiCatalog()
        self.mode_pages(catalog, [None], anon=[range(1, 7)])
        await catalog._mode_feed(FAMILIAR)
        state = catalog._feed_sessions['familiar']
        self.assertEqual(len(state['seen']), 6)
        self.assertEqual(list(state['fill_seen']), [])

    async def test_radio_account_down_fill_not_in_seen(self):
        catalog, _ = self.radio_catalog(
            [None], anon_pages=[(range(1, 7), 'a1', True)])
        rows, degraded = await catalog._radio_feed('123')
        self.assertTrue(degraded)
        self.assertEqual(len(rows), 6)
        state = catalog._radio_sessions['123']
        self.assertEqual(list(state['seen']), [])
        self.assertEqual(len(state['fill_seen']), 6)


class EmptyPageTest(AuditCase):
    async def test_mode_empty_page_no_recycle(self):
        catalog = QishuiCatalog()
        now = time.monotonic()
        catalog._feed_account_flag = 'acct-a'
        catalog._feed_sessions['familiar'] = {
            'request_count': 5, 'started_at': 1,
            'seen': OrderedDict((str(i), 1000)
                                for i in range(1, 31)),
            'fill_seen': OrderedDict(), 'scene': '',
            'account_flag': 'acct-a',
            'created_at': now, 'last_used': now}
        self.mode_pages(catalog, [[]], anon=[[]])
        rows, degraded = await catalog._mode_feed(FAMILIAR)
        self.assertEqual(rows, [])
        self.assertTrue(degraded)
        state = catalog._feed_sessions['familiar']
        self.assertEqual(len(state['seen']), 30)
        self.assertEqual(state['request_count'], 5)

    async def test_radio_empty_page_no_recycle_keeps_cursor(self):
        catalog, _ = self.radio_catalog(
            [([], 'c2', True)], anon_pages=[([], '', False)])
        now = time.monotonic()
        catalog._feed_account_flag = 'acct-a'
        catalog._radio_sessions['123'] = {
            'cursor': 'c1', 'cursor_source': 'account',
            'seen': OrderedDict((str(i), 1000)
                                for i in range(1, 31)),
            'fill_seen': OrderedDict(), 'account_flag': 'acct-a',
            'created_at': now, 'last_used': now}
        rows, degraded = await catalog._radio_feed('123')
        self.assertEqual(rows, [])
        self.assertTrue(degraded)
        state = catalog._radio_sessions['123']
        self.assertEqual(len(state['seen']), 30)
        self.assertEqual(state['cursor'], 'c2')

    async def test_mode_empty_after_recycle_is_degraded(self):
        catalog = QishuiCatalog()
        now = time.monotonic()
        catalog._feed_account_flag = 'acct-a'
        catalog._feed_sessions['familiar'] = {
            'request_count': 5, 'started_at': 1,
            'seen': OrderedDict((str(i), 1000)
                                for i in range(1, 31)),
            'fill_seen': OrderedDict(), 'scene': '',
            'account_flag': 'acct-a',
            'created_at': now, 'last_used': now}
        # Survivors of the recycle (16-30) repeat forever.
        self.mode_pages(catalog, [range(16, 31)] * 10)
        rows, degraded = await catalog._mode_feed(FAMILIAR)
        self.assertEqual(rows, [])
        self.assertTrue(degraded)

    async def test_radio_empty_after_recycle_is_degraded(self):
        catalog, _ = self.radio_catalog(
            [(range(16, 31), '', False)] * 10)
        now = time.monotonic()
        catalog._feed_account_flag = 'acct-a'
        catalog._radio_sessions['123'] = {
            'cursor': '', 'cursor_source': None,
            'seen': OrderedDict((str(i), 1000)
                                for i in range(1, 31)),
            'fill_seen': OrderedDict(), 'account_flag': 'acct-a',
            'created_at': now, 'last_used': now}
        rows, degraded = await catalog._radio_feed('123')
        self.assertEqual(rows, [])
        self.assertTrue(degraded)


class SeenArchiveTest(AuditCase):
    async def test_lru_eviction_archives_feed_and_radio(self):
        catalog = QishuiCatalog()
        now = time.monotonic()
        for i in range(70):
            catalog._feed_sessions[str(i)] = {
                'seen': OrderedDict({str(i): 1}),
                'fill_seen': OrderedDict(), 'scene': '',
                'account_flag': 'acct-a',
                'created_at': now, 'last_used': now}
            catalog._radio_sessions[str(i)] = {
                'seen': OrderedDict({str(i): 1}),
                'fill_seen': OrderedDict(),
                'account_flag': 'acct-a',
                'created_at': now, 'last_used': now}
        catalog._sweep_sessions(catalog._feed_sessions,
                                catalog._feed_locks, now)
        catalog._sweep_sessions(catalog._radio_sessions,
                                catalog._radio_locks, now)
        self.assertIn(('0', 'acct-a', ''),
                      catalog._feed_seen_archive)
        self.assertIn(('0', 'acct-a'),
                      catalog._radio_seen_archive)

    async def test_radio_expiry_carries_seen(self):
        catalog, _ = self.radio_catalog(
            [(range(1, 13), 'c9', True)])
        now = time.monotonic()
        catalog._feed_account_flag = 'acct-a'
        catalog._radio_sessions['123'] = {
            'cursor': 'old', 'cursor_source': 'account',
            'seen': OrderedDict((str(i), 1000)
                                for i in range(1, 7)),
            'fill_seen': OrderedDict(), 'account_flag': 'acct-a',
            'created_at': now - QishuiCatalog._SESSION_IDLE - 1,
            'last_used': now - QishuiCatalog._SESSION_IDLE - 1}
        rows, degraded = await catalog._radio_feed('123')
        self.assertEqual([s.id for s in rows],
                         [str(i) for i in range(7, 13)])
        self.assertFalse(degraded)

    async def test_logout_and_return_restores_seen(self):
        catalog = QishuiCatalog()
        self.mode_pages(
            catalog,
            [range(1, 7), range(7, 13), range(1, 13),
             range(13, 19)])
        await catalog._mode_feed(FAMILIAR)
        await self.wait_slot(catalog._feed_prefetch, 'familiar')
        # Logout archives acct-a's ring and cancels prefetch;
        # logging back in as acct-a restores it, so 1-6 are
        # filtered instead of replayed as the opening batch.
        self.identity['value'] = None
        catalog._check_account_flag()
        self.assertNotIn('familiar', catalog._feed_prefetch)
        self.identity['value'] = 'acct-a'
        rows, _ = await catalog._mode_feed(FAMILIAR)
        self.assertEqual([s.id for s in rows],
                         [str(i) for i in range(7, 13)])


class PrefetchAuditTest(AuditCase):
    async def test_account_switch_cancels_orphan_no_cooldown(self):
        catalog = QishuiCatalog()
        self.mode_pages(
            catalog,
            [range(1, 7), range(7, 13), range(101, 107)],
            delay=0.3)
        await catalog._mode_feed(FAMILIAR)
        await asyncio.sleep(0.05)  # prefetch mid-draw
        slot = catalog._feed_prefetch['familiar']
        self.identity['value'] = 'acct-b'
        catalog._check_account_flag()
        self.assertNotIn('familiar', catalog._feed_prefetch)
        await asyncio.sleep(0.05)
        self.assertTrue(slot['task'].cancelled()
                        or slot['task'].done())
        # The orphan's failure must not poison acct-b's reset
        # cooldowns.
        self.assertEqual(catalog._account_page_failed_at, -3600.0)
        rows, _ = await catalog._mode_feed(FAMILIAR)
        self.assertEqual([s.id for s in rows],
                         [str(i) for i in range(101, 107)])

    async def test_background_failure_writes_no_cooldown(self):
        catalog = QishuiCatalog()

        async def boom(payload):
            raise RuntimeError('signer down')

        with patch.object(account_qishui, 'mode_feed_page',
                          new=boom):
            token = provider_qishui._background_draw.set(True)
            try:
                page = await catalog.account_feed_page(
                    FAMILIAR, {})
            finally:
                provider_qishui._background_draw.reset(token)
            self.assertIsNone(page)
            self.assertEqual(catalog._account_page_failed_at,
                             -3600.0)
            page = await catalog.account_feed_page(FAMILIAR, {})
            self.assertIsNone(page)
            self.assertGreater(catalog._account_page_failed_at, 0)

    async def test_prefetch_deadline_discards_slow_draw(self):
        catalog = QishuiCatalog()
        catalog._PREFETCH_DEADLINE = 0.25
        self.mode_pages(
            catalog, [range(1, 7)] + [range(1, 7)] * 10,
            delay=0.2)
        started = time.monotonic()
        await catalog._mode_feed(FAMILIAR)
        await self.wait_slot(catalog._feed_prefetch, 'familiar',
                             ready=False)
        self.assertLess(time.monotonic() - started, 2.0)
        state = catalog._feed_sessions['familiar']
        self.assertEqual(len(state['seen']), 6)
        self.assertEqual(state['request_count'], 1)

    async def test_fresh_and_default_prefetch(self):
        for mode in (FRESH, DEFAULT):
            catalog = QishuiCatalog()
            self.mode_pages(
                catalog,
                [range(1, 7), range(7, 13), range(13, 19)])
            await catalog._mode_feed(mode)
            await self.wait_slot(catalog._feed_prefetch,
                                 mode['id'])
            rows, _ = await catalog._mode_feed(mode)
            self.assertEqual([s.id for s in rows],
                             [str(i) for i in range(7, 13)])

    async def test_radio_prefetch_unmarked_until_taken(self):
        catalog, payloads = self.radio_catalog([
            (range(1, 7), 'c1', True),
            (range(7, 13), 'c2', True),
            (range(13, 19), 'c3', True)])
        first, _ = await catalog._radio_feed('123')
        self.assertEqual([s.id for s in first],
                         [str(i) for i in range(1, 7)])
        await self.wait_slot(catalog._radio_prefetch, '123')
        state = catalog._radio_sessions['123']
        # Drawn but not taken: nothing committed.
        self.assertEqual(list(state['seen']),
                         [str(i) for i in range(1, 7)])
        self.assertEqual(state['cursor'], 'c1')
        second, _ = await catalog._radio_feed('123')
        self.assertEqual([s.id for s in second],
                         [str(i) for i in range(7, 13)])
        self.assertEqual(list(state['seen']),
                         [str(i) for i in range(1, 13)])
        self.assertEqual(state['cursor'], 'c2')


class NegativeCacheTest(AuditCase):
    async def test_mode_account_empty_negative_cached(self):
        catalog = QishuiCatalog()
        calls = {'n': 0}

        async def empty(payload):
            calls['n'] += 1
            return []

        with patch.object(account_qishui, 'mode_feed_page',
                          new=empty):
            self.assertEqual(
                await catalog.account_feed_page(FAMILIAR, {}), [])
            self.assertEqual(
                await catalog.account_feed_page(FAMILIAR, {}), [])
        self.assertEqual(calls['n'], 1)
        # Failure cooldown is a different thing: empty must
        # not start it.
        self.assertEqual(catalog._account_page_failed_at, -3600.0)

    async def test_radio_account_empty_negative_cached(self):
        catalog, payloads = self.radio_catalog(
            [([], 'c2', True)],
            anon_pages=[(range(1, 7), 'a1', True),
                        (range(7, 13), 'a2', True),
                        (range(13, 19), 'a3', True)])
        first, degraded = await catalog._radio_feed('123')
        self.assertTrue(degraded)
        self.assertEqual(len(first), 6)
        await self.wait_slot(catalog._radio_prefetch, '123')
        second, _ = await catalog._radio_feed('123')
        self.assertEqual([s.id for s in second],
                         [str(i) for i in range(7, 13)])
        # Live + prefetch + refill: account asked only once.
        self.assertEqual(len(payloads), 1)


class RadioMetaTest(AuditCase):
    async def test_refill_backoff_missing_and_stale(self):
        catalog = QishuiCatalog()
        calls = {'n': 0}

        async def fake_radios(limit=100):
            calls['n'] += 1
            return []

        catalog.radios = fake_radios
        now = time.monotonic()
        catalog._radio_meta_refill_at['123'] = now - 120
        await catalog._refill_radio_meta('123', now + 20)
        self.assertEqual(calls['n'], 0)  # missing: 300s backoff
        catalog._radio_meta['123'] = {'flow_type': 7,
                                      'trigger_info': 'old'}
        catalog._radio_meta_at['123'] = \
            now - QishuiCatalog._SESSION_IDLE - 10
        await catalog._refill_radio_meta('123', now + 20)
        self.assertEqual(calls['n'], 0)  # stale: 1800s backoff

    def test_anon_parse_preserves_account_meta(self):
        catalog = QishuiCatalog()
        catalog._radio_meta['123'] = {'flow_type': 7,
                                      'trigger_info': 'acct'}
        old_at = time.monotonic() - 1000
        catalog._radio_meta_at['123'] = old_at
        result = {'inner_block': [{'resources': [{
            'type': 'radio', 'resource_id': '123',
            'style': {'title': '电台',
                      'link': 'x://r?flow_type=9'
                              '&trigger_info=anon'}}]}]}
        catalog._parse_radios(result, preserve_meta=True)
        self.assertEqual(catalog._radio_meta['123'],
                         {'flow_type': 7, 'trigger_info': 'acct'})
        # Bare repeat (no link) must not stamp old meta fresh.
        bare = {'inner_block': [{'resources': [{
            'type': 'radio', 'resource_id': '123',
            'style': {'title': '电台'}}]}]}
        catalog._parse_radios(bare)
        self.assertEqual(catalog._radio_meta_at['123'], old_at)
        self.assertEqual(catalog._radio_meta['123']['flow_type'],
                         7)


if __name__ == '__main__':
    unittest.main()
