"""2026-12-20 production regressions: feed assembly + identity waste.

Feed: familiar mode paid 4 serial upstream pages (6 songs each,
~1.5s apiece, 5.8s total) chasing a 30-song target that
4 pages x 6 can never reach. Assembly now soft-stops at a usable
batch once the soft budget is spent, but repeat-heavy draws keep
paging and fast pages still assemble the full batch.

Identity: error=2 on every song (searchers declaring search they
cannot do, re-asked per keyword and blocking negative-cache),
abandoned=9 on one foreground miss (errored/abandoned searchers
relaunched per keyword, hedges launched into cap windows they
cannot answer inside), and a foreground re-search after prefetch
had already picked the song (pick not 24h-cacheable, or filed
under a different platform-list key).
"""
import asyncio
import tempfile
import time
import unittest
from unittest.mock import patch

from app import account_qishui, lx_runtime
from app import resolve as R
from app.config import settings
from app.provider_qishui import QishuiCatalog
from app.schemas import CatalogItem

FAMILIAR = {'id': 'familiar', 'title': '熟悉模式', 'scene': ''}


def song(i):
    return CatalogItem(id=str(i), provider='qishui', kind='song',
                       title=f'歌{i}', subtitle='歌手',
                       duration_ms=200000)


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def time(self):
        return 1700000000.0


class FeedSoftStopTest(unittest.IsolatedAsyncioTestCase):
    def _catalog(self, clock):
        catalog = QishuiCatalog()
        catalog._feed_account_flag = 'a1'
        return catalog

    async def test_slow_six_song_pages_return_first_page(self):
        clock = FakeClock()
        catalog = self._catalog(clock)
        calls = {'n': 0}

        async def account_page(mode, payload, **_kw):
            calls['n'] += 1
            clock.now += 1.4  # production page latency
            start = (calls['n'] - 1) * 6
            return [song(i) for i in range(start + 1, start + 7)]

        catalog.account_feed_page = account_page
        with patch('app.provider_qishui.time', clock), \
                patch.object(account_qishui, 'account_identity',
                             lambda: 'a1'):
            rows, degraded = await catalog.feed_with_status(
                mode=FAMILIAR)
        # One page / 6 songs / ~1.4s: the tap pays a single
        # upstream page; the client tail refill draws the next
        # batch in the background while music plays. (Was two
        # pages / 12 songs / ~2.8s, still felt slow on tap.)
        self.assertEqual(calls['n'], 1)
        self.assertEqual(len(rows), 6)
        self.assertFalse(degraded)

    async def test_repeat_heavy_draw_keeps_paging(self):
        clock = FakeClock()
        catalog = self._catalog(clock)
        pages = [[song(i) for i in range(1, 4)],
                 [song(i) for i in range(1, 4)],      # all repeats
                 [song(i) for i in range(4, 7)],
                 [song(i) for i in range(7, 13)]]
        calls = {'n': 0}

        async def account_page(mode, payload, **_kw):
            calls['n'] += 1
            clock.now += 1.4
            return pages[calls['n'] - 1]

        catalog.account_feed_page = account_page
        with patch('app.provider_qishui.time', clock), \
                patch.object(account_qishui, 'account_identity',
                             lambda: 'a1'):
            rows, _degraded = await catalog.feed_with_status(
                mode=FAMILIAR)
        # Dig round 5 widened single draw: 3 fresh songs after
        # a real page's latency is a playable batch -- the tap
        # no longer pays serial repeat pages to reach 6; the
        # background refill tops the queue up while they play.
        self.assertEqual(calls['n'], 1)
        self.assertEqual([r.id for r in rows],
                         [str(i) for i in range(1, 4)])

    async def test_fast_pages_also_return_first_page(self):
        clock = FakeClock()
        catalog = self._catalog(clock)
        calls = {'n': 0}

        async def account_page(mode, payload, **_kw):
            calls['n'] += 1
            clock.now += 0.1
            start = (calls['n'] - 1) * 6
            return [song(i) for i in range(start + 1, start + 7)]

        catalog.account_feed_page = account_page
        with patch('app.provider_qishui.time', clock), \
                patch.object(account_qishui, 'account_identity',
                             lambda: 'a1'):
            rows, _degraded = await catalog.feed_with_status(
                mode=FAMILIAR)
        # Even fast pages return after one page: queue depth
        # beyond the first batch is the refill's job, and a
        # uniform small batch keeps tap latency predictable.
        self.assertEqual(calls['n'], 1)
        self.assertEqual(len(rows), 6)

    async def test_radio_soft_stop(self):
        clock = FakeClock()
        catalog = self._catalog(clock)
        catalog._radio_meta['123'] = {'flow_type': 2,
                                      'trigger_info': ''}
        catalog._radio_meta_at['123'] = clock.now
        calls = {'n': 0}

        async def radio_page(payload):
            calls['n'] += 1
            clock.now += 1.4
            start = (calls['n'] - 1) * 6
            return ([song(i) for i in range(start + 1, start + 7)],
                    str(calls['n']), True)

        with patch('app.provider_qishui.time', clock), \
                patch.object(account_qishui, 'account_identity',
                             lambda: 'a1'), \
                patch.object(account_qishui, 'radio_feed_page_full',
                             radio_page):
            rows, degraded = await catalog.feed_with_status(
                radio='123')
        self.assertEqual(calls['n'], 1)
        self.assertEqual(len(rows), 6)
        self.assertFalse(degraded)


def req(**kw):
    data = dict(title="晴天", artists=["周杰伦"], duration_ms=269000,
                platform="qs", platform_id="1")
    data.update(kw)
    return R.ResolveRequest(**data)


def sources(*ids):
    return [{"id": i, "name": f"s{i}", "script_hash": f"h{i}"}
            for i in ids]


def hit(name="晴天", singer="周杰伦", song_id="kw1",
        interval="04:29"):
    return {"name": name, "singer": singer, "id": song_id,
            "interval": interval}


class IdentityWasteTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._saved = (
            dict(R._health), R._health_loaded, R._identity_loaded,
            dict(R._identity_cache), dict(R._identity_miss_cache),
            dict(R._identity_inflight),
            dict(R._search_unsupported_until),
            R._background_identity_active,
            settings.song_cache_dir, settings.song_cache_nas_dir)
        settings.song_cache_dir = self._tmp.name + "/cache"
        settings.song_cache_nas_dir = self._tmp.name + "/nas"
        R._health.clear()
        R._health_loaded = True
        R._identity_loaded = True
        R._identity_cache.clear()
        R._identity_miss_cache.clear()
        R._identity_inflight.clear()
        R._search_unsupported_until.clear()
        R._search_slow_until.clear()
        R._search_error_until.clear()
        R._search_error_streak.clear()
        R._background_identity_active = 0
        R._health[101] = {
            "s": 0, "f": 0, "streak": 0, "last_fail": 0.0,
            "last_ok": 0.0, "ss": 10, "sf": 0,
            "last_search": time.time(), "hash": "h101"}

    def tearDown(self):
        for timer in (R._health_timer, R._identity_timer):
            if timer is not None:
                timer.cancel()
        (health, loaded, id_loaded, identity, miss, inflight,
         unsupported, active, cache_dir, nas_dir) = self._saved
        R._health.clear(); R._health.update(health)
        R._health_loaded = loaded
        R._identity_loaded = id_loaded
        R._identity_cache.clear(); R._identity_cache.update(identity)
        R._identity_miss_cache.clear()
        R._identity_miss_cache.update(miss)
        R._identity_inflight.clear()
        R._identity_inflight.update(inflight)
        R._search_unsupported_until.clear()
        R._search_unsupported_until.update(unsupported)
        R._search_slow_until.clear()
        R._search_error_until.clear()
        R._search_error_streak.clear()
        R._background_identity_active = active
        settings.song_cache_dir = cache_dir
        settings.song_cache_nas_dir = nas_dir
        self._tmp.cleanup()

    async def test_unsupported_searcher_benched(self):
        calls = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls.append((source["id"], platform, action))
            if source["id"] == 201:
                raise lx_runtime.LXError("不支持搜索")
            return {"results": [hit(name="别的歌")]}

        caps = {201: {"tx": {"actions": ["search"]}},
                101: {"kw": {"actions": ["search"]}}}
        with patch.object(R.pool, "call", fake):
            pick = await R._search_identity(
                req(), sources(201, 101), caps, ["tx", "kw"], 5.0,
                background=True)
            self.assertIsNone(pick)
            # Asked once (search + musicSearch spelling), not
            # again under the second keyword.
            self.assertEqual(
                [c for c in calls if c[0] == 201],
                [(201, "tx", "search"), (201, "tx", "musicSearch")])
            # Foreground ignores the retry cooldown but not the
            # bench: tx is not asked, kw answers both keywords,
            # and the proven miss negative-caches (the benched
            # platform no longer blocks the proof).
            with self.assertLogs("imun.resolve", level="INFO") as logs:
                pick = await R._search_identity(
                    req(), sources(201, 101), caps, ["tx", "kw"], 5.0)
            self.assertIsNone(pick)
            self.assertEqual(
                len([c for c in calls if c[0] == 201]), 2)
            self.assertTrue(any("error=0" in line
                                and "negative_cached=True" in line
                                for line in logs.output), logs.output)
            # Prefetch now hits the negative cache: no calls at all.
            before = len(calls)
            pick = await R._search_identity(
                req(), sources(201, 101), caps, ["tx", "kw"], 5.0,
                background=True)
            self.assertIsNone(pick)
            self.assertEqual(len(calls), before)

    async def test_errored_searcher_not_relaunched_next_keyword(self):
        calls = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls.append(source["id"])
            if source["id"] == 101:
                raise lx_runtime.LXError("search down")
            return {"results": [hit(name="别的歌")]}

        caps = {i: {"kw": {"actions": ["search"]}}
                for i in (101, 102)}
        with patch.object(R.pool, "call", fake):
            pick = await R._search_identity(
                req(), sources(101, 102), caps, ["kw"], 5.0)
        self.assertIsNone(pick)
        # 101 errored under keyword 1 and is not asked again
        # under keyword 2; the hedge answers both keywords.
        self.assertEqual(calls, [101, 102, 102])

    async def test_abandoned_searcher_not_relaunched_next_keyword(self):
        calls = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls.append(source["id"])
            if source["id"] == 201:
                await asyncio.sleep(5)
            return {"results": [hit(name="别的歌")]}

        caps = {201: {"tx": {"actions": ["search"]}},
                101: {"kw": {"actions": ["search"]}}}
        with patch.object(R.pool, "call", fake), \
                patch.object(R, "IDENTITY_KEYWORD_SOFT_CAP", 0.3), \
                patch.object(R, "SEARCHER_HEDGE_SECONDS", 10.0):
            with self.assertLogs("imun.resolve", level="INFO") as logs:
                pick = await R._search_identity(
                    req(), sources(201, 101), caps, ["tx", "kw"], 5.0)
        self.assertIsNone(pick)
        # The slow tx searcher was abandoned at keyword 1's soft
        # cap and not relaunched into keyword 2's identical cap.
        self.assertEqual(calls.count(201), 1)
        self.assertEqual(calls.count(101), 2)
        self.assertTrue(any("abandoned=1" in line
                            for line in logs.output), logs.output)

    async def test_short_pick_reused_by_foreground(self):
        calls = {"n": 0}

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls["n"] += 1
            # Right singer, far-off duration: acceptable, but not
            # 24h-cacheable.
            return {"results": [hit(interval="01:00")]}

        caps = {101: {"kw": {"actions": ["search"]}}}
        with patch.object(R.pool, "call", fake):
            bg = await R._search_identity(
                req(), sources(101), caps, ["kw"], 5.0,
                background=True)
            self.assertEqual(bg["id"], "kw1")
            self.assertEqual(calls["n"], 1)
            # The tap minutes later reuses the short pick instead
            # of re-searching from zero.
            fg = await R._search_identity(
                req(), sources(101), caps, ["kw"], 5.0)
            self.assertEqual(fg["id"], "kw1")
            self.assertEqual(calls["n"], 1)
            # A different-duration take does not inherit it.
            other = await R._search_identity(
                req(duration_ms=60000), sources(101), caps, ["kw"],
                5.0)
            self.assertEqual(other["id"], "kw1")
            self.assertEqual(calls["n"], 2)

    async def test_pick_reused_across_platform_variants(self):
        calls = {"n": 0}

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls["n"] += 1
            await asyncio.sleep(0.1)
            return {"results": [hit()]}

        caps = {101: {"kw": {"actions": ["search"]}}}
        with patch.object(R.pool, "call", fake):
            # Prefetch carried qs: searches tx/kg/kw.
            bg = await R._search_identity(
                req(), sources(101), caps, ["tx", "kg", "kw"], 5.0,
                background=True)
            self.assertEqual(bg["id"], "kw1")
            self.assertEqual(calls["n"], 1)
            # Tap carried nothing: searches wy/tx/kg/kw under a
            # different key, but reuses the filed pick.
            fg = await R._search_identity(
                req(platform=None, platform_id=""), sources(101),
                caps, ["wy", "tx", "kg", "kw"], 5.0)
            self.assertEqual(fg["id"], "kw1")
            self.assertEqual(calls["n"], 1)

    async def test_inflight_joined_across_platform_variants(self):
        calls = {"n": 0}

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls["n"] += 1
            await asyncio.sleep(0.2)
            return {"results": [hit()]}

        caps = {101: {"kw": {"actions": ["search"]}}}
        with patch.object(R.pool, "call", fake):
            bg = asyncio.create_task(R._search_identity(
                req(), sources(101), caps, ["tx", "kg", "kw"], 5.0,
                background=True))
            await asyncio.sleep(0.05)
            fg = asyncio.create_task(R._search_identity(
                req(platform=None, platform_id=""), sources(101),
                caps, ["wy", "tx", "kg", "kw"], 5.0))
            bg_pick, fg_pick = await asyncio.gather(bg, fg)
        self.assertEqual(bg_pick["id"], "kw1")
        self.assertEqual(fg_pick["id"], "kw1")
        self.assertEqual(calls["n"], 1)


if __name__ == "__main__":
    unittest.main()


class ModeFeedWarmTest(unittest.IsolatedAsyncioTestCase):
    async def test_warm_catalog_songs_queues_first_page_once(self):
        # Tap latency: the feed batch's resolves start server-side
        # in parallel with the response trip; a repeat warm of
        # the same batch queues nothing twice.
        spawned = []

        def fake_spawn(coro):
            spawned.append(coro)
            coro.close()

        items = [song(i) for i in range(1, 9)]
        for item in items:
            item.metadata = {'artists': '歌手甲 / 歌手乙',
                             'album': '专辑'}
        with patch.object(R, '_spawn', fake_spawn):
            queued = R.warm_catalog_songs(items)
            again = R.warm_catalog_songs(items)
        try:
            self.assertEqual(queued, 6)   # first page only
            self.assertEqual(again, 0)    # already inflight
            self.assertEqual(len(spawned), 6)
        finally:
            R._prefetch_inflight.clear()
