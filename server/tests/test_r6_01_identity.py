"""Round-6 deep audit passes 1-5: identity dedupe / hedging /
background cap / outcome accounting / budget alignment variants.

Each test pins a variant probed against e2e3751: a third
duration joining a follower's retry got the retry leader's
pick unchecked; a wrong-singer exact hit suppressed the hedge
holding the right recording and then negative-cached the
song; promotion stuck after the promoting tap left; the
background queue let late arrivals steal a queued search's
slot; simultaneous answers were counted abandoned; a tap
timed out at its own 5s joining a 6s prefetch leader whose
pick landed in the last second; a next-keyword launch at the
deadline counted as a search-health failure; a singer-less
far-duration exact negative-cached the key for the duration
that would have accepted it; and busy prefetches re-asked
the same searchers on every batch with no backoff.
"""
import asyncio
import tempfile
import time
import unittest
from unittest.mock import patch

from app import lx_runtime
from app import resolve as R
from app.config import settings


def req(**kw):
    data = dict(title="晴天", artists=["周杰伦"], duration_ms=269000,
                platform="qs", platform_id="1")
    data.update(kw)
    return R.ResolveRequest(**data)


def sources(*ids):
    return [{"id": i, "name": f"s{i}", "script_hash": f"h{i}"}
            for i in ids]


def caps(*ids, platform="kw"):
    return {i: {platform: {"actions": ["search"],
                           "qualitys": ["flac"]}} for i in ids}


def hit(name="晴天", singer="周杰伦", song_id="kw1",
        interval="04:29"):
    return {"name": name, "singer": singer, "id": song_id,
            "interval": interval}


class R6IdentityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._saved = (
            dict(R._health), R._health_loaded, R._identity_loaded,
            dict(R._identity_cache), dict(R._identity_miss_cache),
            dict(R._identity_inflight),
            R._background_identity_active,
            list(R._background_identity_queue),
            settings.song_cache_dir, settings.song_cache_nas_dir)
        settings.song_cache_dir = self._tmp.name + "/cache"
        settings.song_cache_nas_dir = self._tmp.name + "/nas"
        R._health.clear()
        R._health_loaded = True
        R._identity_loaded = True
        R._identity_cache.clear()
        R._identity_miss_cache.clear()
        R._identity_inflight.clear()
        R._background_identity_active = 0
        R._background_identity_queue.clear()
        R._health[101] = {
            "s": 0, "f": 0, "streak": 0, "last_fail": 0.0,
            "last_ok": 0.0, "ss": 10, "sf": 0,
            "last_search": time.time(), "hash": "h101"}

    def tearDown(self):
        for timer in (R._health_timer, R._identity_timer):
            if timer is not None:
                timer.cancel()
        (health, loaded, id_loaded, identity, miss, inflight,
         active, queue, cache_dir, nas_dir) = self._saved
        R._health.clear(); R._health.update(health)
        R._health_loaded = loaded
        R._identity_loaded = id_loaded
        R._identity_cache.clear(); R._identity_cache.update(identity)
        R._identity_miss_cache.clear()
        R._identity_miss_cache.update(miss)
        R._identity_inflight.clear()
        R._identity_inflight.update(inflight)
        R._background_identity_active = active
        R._background_identity_queue.clear()
        R._background_identity_queue.extend(queue)
        settings.song_cache_dir = cache_dir
        settings.song_cache_nas_dir = nas_dir
        self._tmp.cleanup()

    # Pass 1: inflight dedupe variants -------------------------

    async def test_retry_join_third_duration_never_unchecked(self):
        calls = {"n": 0}

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls["n"] += 1
            await asyncio.sleep(0.15)
            if calls["n"] == 1:
                return {"results": [hit(singer="", song_id="long",
                                        interval="04:29")]}
            return {"results": [hit(singer="", song_id="short",
                                    interval="01:00")]}
        with patch.object(R.pool, "call", fake):
            leader = asyncio.create_task(R._search_identity(
                req(duration_ms=269000), sources(101), caps(101),
                ["kw"], 5.0, background=True))
            await asyncio.sleep(0.03)
            fa = asyncio.create_task(R._search_identity(
                req(duration_ms=60000), sources(101), caps(101),
                ["kw"], 5.0, background=True))
            fc = asyncio.create_task(R._search_identity(
                req(duration_ms=120000), sources(101), caps(101),
                ["kw"], 5.0, background=True))
            lp, ap, cp = await asyncio.gather(leader, fa, fc)
        self.assertEqual(lp["id"], "long")
        self.assertEqual(ap["id"], "short")
        # C joined A's retry; the short take fails C's gate and
        # must not be returned unchecked.
        self.assertTrue(cp is None or R._identity_acceptable(
            req(duration_ms=120000), cp), cp)

    async def test_leader_exception_propagates_and_cleans(self):
        async def boom(*a, **k):
            await asyncio.sleep(0.1)
            raise RuntimeError("boom")
        with patch.object(R, "_search_identity_inner", boom):
            t1 = asyncio.create_task(R._search_identity(
                req(), sources(101), caps(101), ["kw"], 5.0,
                background=True))
            await asyncio.sleep(0.03)
            t2 = asyncio.create_task(R._search_identity(
                req(), sources(101), caps(101), ["kw"], 5.0))
            res = await asyncio.gather(t1, t2,
                                       return_exceptions=True)
        await asyncio.sleep(0.05)
        self.assertEqual([type(r).__name__ for r in res],
                         ["RuntimeError", "RuntimeError"])
        self.assertEqual(R._identity_inflight, {})
        self.assertEqual(R._background_identity_active, 0)
        self.assertEqual(R._background_identity_queue, [])

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            return {"results": [hit()]}
        with patch.object(R.pool, "call", fake):
            pick = await R._search_identity(
                req(), sources(101), caps(101), ["kw"], 5.0)
        self.assertEqual(pick["id"], "kw1")

    async def test_different_quality_merges_one_search(self):
        # Identity is quality/user independent: merging is
        # correct and must stay one upstream search.
        calls = {"n": 0}

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls["n"] += 1
            await asyncio.sleep(0.15)
            return {"results": [hit()]}
        with patch.object(R.pool, "call", fake):
            a = asyncio.create_task(R._search_identity(
                req(quality="flac"), sources(101), caps(101),
                ["kw"], 5.0, background=True))
            await asyncio.sleep(0.03)
            b = asyncio.create_task(R._search_identity(
                req(quality="128k"), sources(101), caps(101),
                ["kw"], 5.0))
            pa, pb = await asyncio.gather(a, b)
        self.assertEqual((pa["id"], pb["id"]), ("kw1", "kw1"))
        self.assertEqual(calls["n"], 1)

    async def test_fg_follower_waits_out_bg_leader_deadline(self):
        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            await asyncio.sleep(0.55)
            return {"results": [hit()]}
        with patch.object(R.pool, "call", fake):
            bg = asyncio.create_task(R._search_identity(
                req(), sources(101), caps(101), ["kw"], 0.6,
                background=True))
            await asyncio.sleep(0.03)
            # Own timeout 0.4 < leader deadline; pick at ~0.55.
            fg_pick = await R._search_identity(
                req(), sources(101), caps(101), ["kw"], 0.4)
            bg_pick = await bg
        self.assertEqual(fg_pick["id"], "kw1")
        self.assertEqual(bg_pick["id"], "kw1")

    # Pass 2: hedging variants ---------------------------------

    async def test_wrong_singer_exact_does_not_suppress_hedge(self):
        calls = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls.append(source["id"])
            if source["id"] == 101:
                return {"results": [hit(singer="别人",
                                        song_id="wrong")]}
            return {"results": [hit(song_id="right")]}
        with patch.object(R.pool, "call", fake):
            pick = await R._search_identity(
                req(), sources(101, 102), caps(101, 102), ["kw"],
                5.0, background=True)
        self.assertEqual(pick["id"], "right")
        self.assertEqual(calls, [101, 102])
        key = R._identity_cache_key(req(), ["kw"])
        self.assertNotIn(key, R._identity_miss_cache)

    async def test_hedge_not_launched_into_the_cap(self):
        calls = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls.append(source["id"])
            await asyncio.sleep(5)
            return {"results": [hit()]}
        with patch.object(R.pool, "call", fake), \
                patch.object(R, "FOREGROUND_SEARCHER_HEDGE_SECONDS", 0.24):
            # Hedge due at 0.24 with 0.06 left to the deadline:
            # launching it only burns a worker + abandoned count.
            pick = await R._search_identity(
                req(), sources(101, 102), caps(101, 102), ["kw"],
                0.3)
        self.assertIsNone(pick)
        self.assertEqual(calls, [101])

    async def test_search_health_counted_once_per_source(self):
        R._health[101].update({"ss": 0, "sf": 0,
                               "last_search": time.time()})

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            await asyncio.sleep(0.05)
            return {"results": [hit(song_id=f"{platform}1")]}
        caps2 = {101: {"kw": {"actions": ["search"]},
                       "tx": {"actions": ["search"]}}}
        with patch.object(R.pool, "call", fake):
            pick = await R._search_identity(
                req(), sources(101), caps2, ["kw", "tx"], 5.0)
        self.assertIsNotNone(pick)
        # One source, two platforms, one observation.
        self.assertAlmostEqual(R._health[101]["ss"], 1.0, delta=0.1)
        self.assertEqual(R._health[101]["sf"], 0)

    # Pass 3: background cap + promotion -----------------------

    async def test_promotion_revoked_when_fg_waiter_leaves(self):
        starts = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            title = info["keyword"].split()[0]
            starts.append(title)
            await asyncio.sleep(0.5 if title == "甲歌" else 0.05)
            return {"results": [hit(name=title, singer="歌手",
                                    song_id=title)]}
        with patch.object(R.pool, "call", fake), \
                patch.object(R, "BACKGROUND_IDENTITY_CONCURRENCY", 1):
            bg1 = asyncio.create_task(R._search_identity(
                req(title="甲歌", artists=["歌手"]), sources(101),
                caps(101), ["kw"], 5.0, background=True))
            await asyncio.sleep(0.03)
            bg2 = asyncio.create_task(R._search_identity(
                req(title="乙歌", artists=["歌手"]), sources(101),
                caps(101), ["kw"], 5.0, background=True))
            await asyncio.sleep(0.03)
            fg = asyncio.create_task(R._search_identity(
                req(title="乙歌", artists=["歌手"]), sources(101),
                caps(101), ["kw"], 5.0))
            await asyncio.sleep(0.01)
            fg.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await fg
            await asyncio.gather(bg1, bg2)
        # 乙歌 waited for 甲歌's slot; promotion left with the tap.
        self.assertEqual(starts, ["甲歌", "乙歌"])
        self.assertEqual(R._background_identity_active, 0)
        self.assertEqual(R._background_identity_queue, [])

    async def test_background_queue_is_fifo(self):
        starts = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            title = info["keyword"].split()[0]
            starts.append(title)
            await asyncio.sleep(0.22)
            return {"results": [hit(name=title, singer="歌手",
                                    song_id=title)]}
        with patch.object(R.pool, "call", fake), \
                patch.object(R, "BACKGROUND_IDENTITY_CONCURRENCY", 1):
            a = asyncio.create_task(R._search_identity(
                req(title="甲歌", artists=["歌手"]), sources(101),
                caps(101), ["kw"], 5.0, background=True))
            await asyncio.sleep(0.03)
            b = asyncio.create_task(R._search_identity(
                req(title="乙歌", artists=["歌手"]), sources(101),
                caps(101), ["kw"], 5.0, background=True))
            await asyncio.sleep(0.20)
            c = asyncio.create_task(R._search_identity(
                req(title="丙歌", artists=["歌手"]), sources(101),
                caps(101), ["kw"], 5.0, background=True))
            await asyncio.gather(a, b, c)
        self.assertEqual(starts, ["甲歌", "乙歌", "丙歌"])

    async def test_promoted_leader_calls_take_fg_priority(self):
        seen = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            title = info["keyword"].split()[0]
            seen.append((title, background))
            await asyncio.sleep(0.4 if title == "甲歌" else 0.05)
            return {"results": [hit(name=title, singer="歌手",
                                    song_id=title)]}
        with patch.object(R.pool, "call", fake), \
                patch.object(R, "BACKGROUND_IDENTITY_CONCURRENCY", 1):
            bg1 = asyncio.create_task(R._search_identity(
                req(title="甲歌", artists=["歌手"]), sources(101),
                caps(101), ["kw"], 5.0, background=True))
            await asyncio.sleep(0.03)
            bg2 = asyncio.create_task(R._search_identity(
                req(title="乙歌", artists=["歌手"]), sources(101),
                caps(101), ["kw"], 5.0, background=True))
            await asyncio.sleep(0.03)
            fg = asyncio.create_task(R._search_identity(
                req(title="乙歌", artists=["歌手"]), sources(101),
                caps(101), ["kw"], 5.0))
            await asyncio.gather(bg1, bg2, fg)
        self.assertEqual(seen, [("甲歌", True), ("乙歌", False)])

    async def test_cancel_running_bg_releases_slot(self):
        starts = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            title = info["keyword"].split()[0]
            starts.append(title)
            await asyncio.sleep(0.5 if title == "甲歌" else 0.05)
            return {"results": [hit(name=title, singer="歌手",
                                    song_id=title)]}
        with patch.object(R.pool, "call", fake), \
                patch.object(R, "BACKGROUND_IDENTITY_CONCURRENCY", 1):
            bg1 = asyncio.create_task(R._search_identity(
                req(title="甲歌", artists=["歌手"]), sources(101),
                caps(101), ["kw"], 5.0, background=True))
            await asyncio.sleep(0.03)
            bg2 = asyncio.create_task(R._search_identity(
                req(title="乙歌", artists=["歌手"]), sources(101),
                caps(101), ["kw"], 5.0, background=True))
            await asyncio.sleep(0.03)
            bg1.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await bg1
            pick2 = await bg2
        self.assertEqual(pick2["id"], "乙歌")
        self.assertEqual(starts, ["甲歌", "乙歌"])
        self.assertEqual(R._background_identity_active, 0)
        self.assertEqual(R._background_identity_queue, [])

    # Pass 4: counts / negative cache / cooldown ---------------

    async def test_simultaneous_answers_not_counted_abandoned(self):
        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            await asyncio.sleep(0.1)
            return {"results": [hit(song_id=f"{platform}1")]}
        caps2 = {101: {"kw": {"actions": ["search"]},
                       "tx": {"actions": ["search"]}}}
        with patch.object(R.pool, "call", fake):
            with self.assertLogs("imun.resolve", level="INFO") as logs:
                pick = await R._search_identity(
                    req(), sources(101), caps2, ["kw", "tx"], 5.0)
        self.assertIsNotNone(pick)
        self.assertTrue(any("answered=2" in line
                            and "abandoned=0" in line
                            for line in logs.output), logs.output)

    async def test_partial_platform_busy_no_negative_cooldown(self):
        calls = {"n": 0}

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls["n"] += 1
            if platform == "tx":
                raise lx_runtime.LXError("音源繁忙")
            return {"results": [hit(name="别的歌")]}
        caps2 = {101: {"kw": {"actions": ["search"]},
                       "tx": {"actions": ["search"]}}}
        with patch.object(R.pool, "call", fake):
            pick = await R._search_identity(
                req(), sources(101), caps2, ["kw", "tx"], 5.0,
                background=True)
            self.assertIsNone(pick)
            key = R._identity_cache_key(req(), ["kw", "tx"])
            # kw answered, tx busy: absence not proven.
            self.assertNotIn(key, R._identity_miss_cache)
            before = calls["n"]
            pick = await R._search_identity(
                req(), sources(101), caps2, ["kw", "tx"], 5.0,
                background=True)
            self.assertIsNone(pick)
            self.assertEqual(calls["n"], before)  # cooldown
            # A tap ignores the cooldown and searches fresh.
            pick = await R._search_identity(
                req(), sources(101), caps2, ["kw", "tx"], 5.0)
            self.assertIsNone(pick)
            self.assertGreater(calls["n"], before)

    async def test_busy_prefetch_backs_off_not_negative(self):
        calls = {"n": 0}

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls["n"] += 1
            raise lx_runtime.LXError("音源繁忙")
        with patch.object(R.pool, "call", fake):
            for _ in range(5):
                pick = await R._search_identity(
                    req(), sources(101, 102), caps(101, 102),
                    ["kw"], 5.0, background=True)
                self.assertIsNone(pick)
        # One busy round (2 keywords x 2 searchers), then cooldown.
        self.assertEqual(calls["n"], 4)
        key = R._identity_cache_key(req(), ["kw"])
        self.assertNotIn(key, R._identity_miss_cache)

    async def test_duration_gated_exact_not_negative_cached(self):
        calls = {"n": 0}

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls["n"] += 1
            return {"results": [hit(singer="", song_id="s60",
                                    interval="01:00")]}
        with patch.object(R.pool, "call", fake):
            pa = await R._search_identity(
                req(duration_ms=269000), sources(101), caps(101),
                ["kw"], 5.0, background=True)
            self.assertIsNone(pa)
            pb = await R._search_identity(
                req(duration_ms=60000), sources(101), caps(101),
                ["kw"], 5.0, background=True)
        self.assertEqual(pb["id"], "s60")
        self.assertGreater(calls["n"], 2)

    # Pass 5: budget alignment ---------------------------------

    async def test_next_keyword_at_deadline_not_health_failure(self):
        R._health[101].update({"ss": 0, "sf": 0,
                               "last_search": time.time()})
        calls = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls.append(info["keyword"])
            await asyncio.sleep(0.45)
            return {"results": []}  # answered empty: neutral
        with patch.object(R.pool, "call", fake), \
                patch.object(R, "SEARCHER_HEDGE_SECONDS", 10.0):
            pick = await R._search_identity(
                req(), sources(101), caps(101), ["kw"], 0.5)
        self.assertIsNone(pick)
        # Second keyword had <0.25s left: never launched, and
        # no search-health failure for a barely-asked call.
        self.assertEqual(calls, ["晴天 周杰伦"])
        self.assertEqual(R._health[101]["sf"], 0)

    async def test_worst_case_keyword_slicing_bounded(self):
        # Answered-no-exact + slow hedge per keyword: soft caps
        # slice the budget, the deadline bounds the total, the
        # late hedge exact is ignored (no pick-cache pollution),
        # and proven absence negative-caches.
        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            if source["id"] == 101:
                return {"results": [hit(name="别的歌")]}
            await asyncio.sleep(5)
            return {"results": [hit(song_id="late-exact")]}
        with patch.object(R.pool, "call", fake), \
                patch.object(R, "BACKGROUND_KEYWORD_SOFT_CAP", 0.2), \
                patch.object(R, "HEDGE_MIN_WINDOW_SECONDS", 0.1), \
                patch.object(R, "KEYWORD_LAUNCH_FLOOR_SECONDS", 0.1), \
                patch.object(R, "SEARCHER_HEDGE_SECONDS", 10.0):
            started = time.monotonic()
            pick = await R._search_identity(
                req(), sources(101, 102), caps(101, 102), ["kw"],
                0.55, background=True)
            elapsed = time.monotonic() - started
        self.assertIsNone(pick)
        self.assertLess(elapsed, 0.8)
        key = R._identity_cache_key(req(), ["kw"])
        self.assertIn(key, R._identity_miss_cache)
        self.assertNotIn(key, R._identity_cache)

    def test_budget_constants_align_with_client(self):
        # Server: phase delay + identity search + pick race fit
        # the 9s total; client caps sit above it (14s request,
        # 16s music-source bound in UnblockResolver).
        self.assertLess(
            R.IDENTITY_PHASE_DELAY + R.IDENTITY_FALLBACK_TIMEOUT,
            R.TOTAL_BUDGET)
        self.assertLess(R.IDENTITY_TIMEOUT, R.TOTAL_BUDGET)
        self.assertLess(R.TOTAL_BUDGET, 14)
        self.assertLess(R.BACKGROUND_IDENTITY_TIMEOUT,
                        R.BACKGROUND_TOTAL_BUDGET)
        # Soft cap + hedge window stay inside one keyword slice
        # of the identity budget.
        self.assertLess(R.SEARCHER_HEDGE_SECONDS,
                        R.IDENTITY_FALLBACK_TIMEOUT)
        self.assertLess(R.IDENTITY_KEYWORD_SOFT_CAP,
                        R.IDENTITY_FALLBACK_TIMEOUT)


if __name__ == "__main__":
    unittest.main()
