"""Identity search contention regressions (production 2026-12-19).

Only two kw sources declare search and a call takes 1.3-1.5s.
Prefetch (3 concurrent) plus the tap each launched both
searchers per keyword, the keyword soft cap cancelled every
>2.5s search unanswered and re-searched the next keyword from
zero, background yield waits ate the same budget, and one
abandoned straggler poisoned all_answered so catalog absence
was never negative-cached. answered=False on every cold song.

Covered here: inflight dedupe by cache key (shielded, last
waiter cancels), healthiest-searcher-first with hedging,
zero-answer soft-cap extension, the background concurrency
cap with foreground bypass/promotion, answered/busy/error/
abandoned accounting with per-platform negative-cache proof,
and the search call's yield_wait=False priority.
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


class IdentitySearchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._saved = (
            dict(R._health), R._health_loaded, R._identity_loaded,
            dict(R._identity_cache), dict(R._identity_miss_cache),
            dict(R._identity_inflight),
            dict(R._search_slow_until),
            dict(R._search_unsupported_until),
            dict(R._search_error_until),
            dict(R._search_error_streak),
            dict(R._search_unsupported_streak),
            dict(R._search_slow_streak),
            dict(R._search_bench_noted_at),
            dict(R._search_probe_claims),
            dict(R._identity_retry_streak),
            dict(R._identity_retry_logged),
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
        R._search_slow_until.clear()
        R._search_unsupported_until.clear()
        R._search_error_until.clear()
        R._search_error_streak.clear()
        R._search_unsupported_streak.clear()
        R._search_slow_streak.clear()
        R._search_bench_noted_at.clear()
        R._search_probe_claims.clear()
        R._identity_retry_streak.clear()
        R._identity_retry_logged.clear()
        R._background_identity_active = 0
        # 101 is the healthiest kw searcher, 102 the hedge.
        R._health[101] = {
            "s": 0, "f": 0, "streak": 0, "last_fail": 0.0,
            "last_ok": 0.0, "ss": 10, "sf": 0,
            "last_search": time.time(), "hash": "h101"}

    def tearDown(self):
        for timer in (R._health_timer, R._identity_timer):
            if timer is not None:
                timer.cancel()
        (health, loaded, id_loaded, identity, miss, inflight,
         slow, unsupported, error_until, error_streak,
         unsupported_streak, slow_streak, bench_noted,
         probe_claims, retry_streak, retry_logged,
         active, cache_dir, nas_dir) = self._saved
        R._health.clear(); R._health.update(health)
        R._health_loaded = loaded
        R._identity_loaded = id_loaded
        R._identity_cache.clear(); R._identity_cache.update(identity)
        R._identity_miss_cache.clear()
        R._identity_miss_cache.update(miss)
        R._identity_inflight.clear()
        R._identity_inflight.update(inflight)
        R._search_slow_until.clear()
        R._search_slow_until.update(slow)
        R._search_unsupported_until.clear()
        R._search_unsupported_until.update(unsupported)
        R._search_error_until.clear()
        R._search_error_until.update(error_until)
        R._search_error_streak.clear()
        R._search_error_streak.update(error_streak)
        R._search_unsupported_streak.clear()
        R._search_unsupported_streak.update(unsupported_streak)
        R._search_slow_streak.clear()
        R._search_slow_streak.update(slow_streak)
        R._search_bench_noted_at.clear()
        R._search_bench_noted_at.update(bench_noted)
        R._search_probe_claims.clear()
        R._search_probe_claims.update(probe_claims)
        R._identity_retry_streak.clear()
        R._identity_retry_streak.update(retry_streak)
        R._identity_retry_logged.clear()
        R._identity_retry_logged.update(retry_logged)
        R._background_identity_active = active
        settings.song_cache_dir = cache_dir
        settings.song_cache_nas_dir = nas_dir
        self._tmp.cleanup()

    async def test_dedupe_merges_background_and_foreground(self):
        calls = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls.append((source["id"], background, kw))
            await asyncio.sleep(0.2)
            return {"results": [hit()]}
        with patch.object(R.pool, "call", fake):
            bg = asyncio.create_task(R._search_identity(
                req(), sources(101, 102), caps(101, 102), ["kw"],
                5.0, background=True))
            await asyncio.sleep(0.05)
            fg = asyncio.create_task(R._search_identity(
                req(), sources(101, 102), caps(101, 102), ["kw"],
                5.0))
            bg_pick, fg_pick = await asyncio.gather(bg, fg)
        self.assertEqual(bg_pick["id"], "kw1")
        self.assertEqual(fg_pick["id"], "kw1")
        # One shared search, healthiest searcher only, and the
        # search call does not yield-wait behind playback.
        self.assertEqual(len(calls), 1, calls)
        self.assertEqual(calls[0][0], 101)
        self.assertEqual(calls[0][2].get("yield_wait"), False)

    async def test_dedupe_shield_and_last_waiter_cancels(self):
        cancelled = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            try:
                await asyncio.sleep(0.3)
            except asyncio.CancelledError:
                cancelled.append(source["id"])
                raise
            return {"results": [hit()]}
        with patch.object(R.pool, "call", fake):
            bg = asyncio.create_task(R._search_identity(
                req(), sources(101), caps(101), ["kw"], 5.0,
                background=True))
            await asyncio.sleep(0.05)
            fg = asyncio.create_task(R._search_identity(
                req(), sources(101), caps(101), ["kw"], 5.0))
            await asyncio.sleep(0.05)
            bg.cancel()  # one waiter leaves; the search lives
            with self.assertRaises(asyncio.CancelledError):
                await bg
            pick = await fg
            self.assertEqual(pick["id"], "kw1")
            self.assertEqual(cancelled, [])

            # Last (only) waiter leaving cancels the shared
            # search: carried-phase wins still stop searching.
            R._identity_cache.clear()
            solo = asyncio.create_task(R._search_identity(
                req(title="另一首"), sources(101), caps(101),
                ["kw"], 5.0, background=True))
            await asyncio.sleep(0.05)
            solo.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await solo
            await asyncio.sleep(0.1)
            self.assertEqual(cancelled, [101])
            self.assertEqual(R._identity_inflight, {})

    async def test_hedge_launches_second_on_slow_first(self):
        calls = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls.append(source["id"])
            if source["id"] == 101:
                await asyncio.sleep(5)
            return {"results": [hit(song_id="kw2")]}
        with patch.object(R.pool, "call", fake), \
                patch.object(
                    R, "FOREGROUND_SEARCHER_HEDGE_SECONDS", 0.15):
            started = time.monotonic()
            pick = await R._search_identity(
                req(), sources(101, 102), caps(101, 102), ["kw"],
                5.0)
            elapsed = time.monotonic() - started
        self.assertEqual(pick["id"], "kw2")
        self.assertEqual(calls, [101, 102])
        self.assertLess(elapsed, 1.0)

    # -- foreground hedge pace (production 2026-12-22 first
    # song: resolve 5.5s, both kw searchers timed out at 3.5s).
    # Scaled production arithmetic: soft cap 0.25, foreground
    # hedge 0.16, background hedge 0.18, min window 0.16 (hedge
    # + min window > soft cap), healthy answer 0.14, call
    # timeout 0.35.
    def _scaled_hedge_patches(self, fake):
        return (patch.object(R.pool, "call", fake),
                patch.object(R, "IDENTITY_KEYWORD_SOFT_CAP", 0.25),
                patch.object(R, "BACKGROUND_KEYWORD_SOFT_CAP", 0.25),
                patch.object(
                    R, "FOREGROUND_SEARCHER_HEDGE_SECONDS", 0.16),
                patch.object(R, "SEARCHER_HEDGE_SECONDS", 0.18),
                patch.object(R, "HEDGE_MIN_WINDOW_SECONDS", 0.16),
                patch.object(
                    R, "KEYWORD_LAUNCH_FLOOR_SECONDS", 0.16),
                patch.object(R, "SEARCH_CALL_TIMEOUT_SECONDS", 0.35))

    def _clear_identity_state(self):
        R._identity_cache.clear()
        R._identity_miss_cache.clear()
        R._identity_inflight.clear()
        R._search_error_until.clear()
        R._search_error_streak.clear()
        R._identity_retry_streak.clear()
        R._identity_retry_logged.clear()

    async def test_foreground_hedge_before_soft_cap(self):
        # The foreground window sits just past the healthy
        # 1.3-1.5s band and inside the background window.
        self.assertGreater(
            R.FOREGROUND_SEARCHER_HEDGE_SECONDS, 1.5)
        self.assertLess(R.FOREGROUND_SEARCHER_HEDGE_SECONDS,
                        R.SEARCHER_HEDGE_SECONDS)
        launches = []
        started = time.monotonic()

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            launches.append((round(time.monotonic() - started, 3),
                             source["id"]))
            if source["id"] == 101:
                await asyncio.sleep(timeout)
                raise lx_runtime.LXTimeout("search timeout")
            await asyncio.sleep(0.14)
            return {"results": [hit(song_id="kw2")]}
        patches = self._scaled_hedge_patches(fake)
        for p in patches:
            p.start()
        try:
            pick = await R._search_identity(
                req(), sources(101, 102), caps(101, 102), ["kw"],
                0.6)
            fg_elapsed = time.monotonic() - started
            fg_launches = list(launches)
            # Background keeps the soft-cap hedge: same shape,
            # hedge only at the 0.25 cap, pick a soft-cap later.
            self._clear_identity_state()
            launches.clear()
            started = time.monotonic()
            pick_bg = await R._search_identity(
                req(), sources(101, 102), caps(101, 102), ["kw"],
                0.6, background=True)
            bg_elapsed = time.monotonic() - started
        finally:
            for p in patches:
                p.stop()
        self.assertEqual(pick["id"], "kw2")
        self.assertEqual(pick_bg["id"], "kw2")
        # Foreground hedge at ~0.16 (not the 0.25 soft cap),
        # pick at ~0.30; background hedge at ~0.25, pick ~0.39.
        self.assertLess(fg_launches[1][0], 0.22, fg_launches)
        self.assertLess(fg_elapsed, 0.36)
        self.assertGreaterEqual(launches[1][0], 0.23, launches)
        self.assertGreater(bg_elapsed, fg_elapsed + 0.05)

    async def test_foreground_hedge_spares_healthy_first(self):
        calls = []

        async def healthy(source, platform, action, info,
                          timeout=None, background=False, **kw):
            calls.append(source["id"])
            await asyncio.sleep(0.14)
            return {"results": [hit()]}
        patches = self._scaled_hedge_patches(healthy)
        for p in patches:
            p.start()
        try:
            pick = await R._search_identity(
                req(), sources(101, 102), caps(101, 102), ["kw"],
                0.6)
            self.assertEqual(pick["id"], "kw1")
            # Healthy band answer: no hedge call at all.
            self.assertEqual(calls, [101])

            # Slow-but-healthy first (0.22): the hedge races it
            # but never cuts it; the first pick still wins.
            self._clear_identity_state()
            calls.clear()

            async def slow_first(source, platform, action, info,
                                 timeout=None, background=False,
                                 **kw):
                calls.append(source["id"])
                await asyncio.sleep(
                    0.22 if source["id"] == 101 else 0.14)
                return {"results": [hit(
                    song_id=f"kw{source['id'] - 100}")]}
            with patch.object(R.pool, "call", slow_first):
                started = time.monotonic()
                pick = await R._search_identity(
                    req(), sources(101, 102), caps(101, 102),
                    ["kw"], 0.6)
                elapsed = time.monotonic() - started
        finally:
            for p in patches:
                p.stop()
        self.assertEqual(pick["id"], "kw1")
        self.assertEqual(calls, [101, 102])
        self.assertLess(elapsed, 0.28)

    async def test_answer_after_foreground_hedge_keeps_it(self):
        # First searcher answers empty just after the foreground
        # hedge launched: arming the soft cap must not abandon
        # the hedge before its minimum window (the cap extends).
        calls = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls.append((source["id"], info["keyword"]))
            if source["id"] == 101:
                await asyncio.sleep(0.17)
                return {"results": [hit(name="别的歌")]}
            await asyncio.sleep(0.14)
            return {"results": [hit(song_id="kw2")]}
        patches = self._scaled_hedge_patches(fake)
        for p in patches:
            p.start()
        try:
            started = time.monotonic()
            pick = await R._search_identity(
                req(), sources(101, 102), caps(101, 102), ["kw"],
                0.6)
            elapsed = time.monotonic() - started
        finally:
            for p in patches:
                p.stop()
        self.assertEqual(pick["id"], "kw2")
        self.assertEqual([c[0] for c in calls], [101, 102])
        self.assertLess(elapsed, 0.36)

    async def test_foreground_both_hung_miss_not_negative(self):
        # Both searchers hang to their call timeout: the miss
        # lands before the identity deadline (hedge timeout
        # starts at 0.16, not the soft cap), absence is NOT
        # proven, and only the retry cooldown is written.
        calls = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls.append(source["id"])
            await asyncio.sleep(timeout)
            raise lx_runtime.LXTimeout("search timeout")
        patches = self._scaled_hedge_patches(fake)
        for p in patches:
            p.start()
        try:
            started = time.monotonic()
            pick = await R._search_identity(
                req(), sources(101, 102), caps(101, 102), ["kw"],
                0.6)
            elapsed = time.monotonic() - started
        finally:
            for p in patches:
                p.stop()
        self.assertIsNone(pick)
        self.assertEqual(calls, [101, 102])
        self.assertLess(elapsed, 0.57)
        key = R._identity_cache_key(req(), ["kw"])
        self.assertNotIn(key, R._identity_miss_cache)
        self.assertIn(R._identity_retry_key(key),
                      R._identity_miss_cache)

    async def test_foreground_proven_absence_negative_caches(self):
        # Answered no-exact on both keywords: no hedge is
        # launched into the short answered window, and the
        # proven absence still negative-caches.
        calls = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls.append(source["id"])
            await asyncio.sleep(0.14)
            return {"results": [hit(name="别的歌")]}
        patches = self._scaled_hedge_patches(fake)
        for p in patches:
            p.start()
        try:
            started = time.monotonic()
            pick = await R._search_identity(
                req(), sources(101, 102), caps(101, 102), ["kw"],
                0.6)
            elapsed = time.monotonic() - started
        finally:
            for p in patches:
                p.stop()
        self.assertIsNone(pick)
        self.assertEqual(calls, [101, 101])
        self.assertLess(elapsed, 0.4)
        key = R._identity_cache_key(req(), ["kw"])
        self.assertIn(key, R._identity_miss_cache)

    async def test_promoted_leader_hedges_foreground_pace(self):
        # A tap joining a background leader promotes it: the
        # shared search hedges at the foreground window, not
        # the background soft cap.
        launches = []
        started = time.monotonic()

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            launches.append((round(time.monotonic() - started, 3),
                             source["id"]))
            if source["id"] == 101:
                await asyncio.sleep(timeout)
                raise lx_runtime.LXTimeout("search timeout")
            await asyncio.sleep(0.14)
            return {"results": [hit(song_id="kw2")]}
        patches = self._scaled_hedge_patches(fake)
        for p in patches:
            p.start()
        try:
            bg = asyncio.create_task(R._search_identity(
                req(), sources(101, 102), caps(101, 102), ["kw"],
                0.6, background=True))
            await asyncio.sleep(0.05)
            fg = asyncio.create_task(R._search_identity(
                req(), sources(101, 102), caps(101, 102), ["kw"],
                0.6))
            bg_pick, fg_pick = await asyncio.gather(bg, fg)
            elapsed = time.monotonic() - started
        finally:
            for p in patches:
                p.stop()
        self.assertEqual(bg_pick["id"], "kw2")
        self.assertEqual(fg_pick["id"], "kw2")
        self.assertLess(launches[1][0], 0.22, launches)
        self.assertLess(elapsed, 0.38)

    async def test_second_searcher_on_error_and_no_exact(self):
        calls = []

        async def error_first(source, platform, action, info,
                              timeout=None, background=False, **kw):
            calls.append(source["id"])
            if source["id"] == 101:
                raise lx_runtime.LXError("search down")
            return {"results": [hit(song_id="kw2")]}
        with patch.object(R.pool, "call", error_first):
            pick = await R._search_identity(
                req(), sources(101, 102), caps(101, 102), ["kw"],
                5.0)
        self.assertEqual(pick["id"], "kw2")
        self.assertEqual(calls, [101, 102])

        R._identity_cache.clear()
        calls.clear()

        async def no_exact_first(source, platform, action, info,
                                 timeout=None, background=False,
                                 **kw):
            calls.append(source["id"])
            if source["id"] == 101:
                return {"results": [hit(name="别的歌")]}
            return {"results": [hit(song_id="kw2")]}
        with patch.object(R.pool, "call", no_exact_first):
            pick = await R._search_identity(
                req(), sources(101, 102), caps(101, 102), ["kw"],
                5.0)
        self.assertEqual(pick["id"], "kw2")
        self.assertEqual(calls, [101, 102])

    async def test_zero_answer_keyword_not_soft_capped(self):
        calls = []

        async def slow(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls.append(info["keyword"])
            await asyncio.sleep(0.5)
            return {"results": [hit()]}
        with patch.object(R.pool, "call", slow), \
                patch.object(R, "IDENTITY_KEYWORD_SOFT_CAP", 0.2), \
                patch.object(
                    R, "FOREGROUND_SEARCHER_HEDGE_SECONDS", 10.0):
            pick = await R._search_identity(
                req(), sources(101, 102), caps(101, 102), ["kw"],
                5.0)
        # The 0.5s answer past the 0.2s soft cap is waited for,
        # not cancelled and re-searched under the next keyword.
        self.assertEqual(pick["id"], "kw1")
        self.assertEqual(calls, ["晴天 周杰伦"])

    async def test_background_cap_and_foreground_bypass(self):
        starts = []
        active_bg = 0
        max_bg = 0

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            nonlocal active_bg, max_bg
            title = info["keyword"].split()[0]
            starts.append(title)
            if background:
                active_bg += 1
                max_bg = max(max_bg, active_bg)
            try:
                await asyncio.sleep(0.4)
            finally:
                if background:
                    active_bg -= 1
            return {"results": [hit(name=title, singer="歌手",
                                    song_id=title)]}
        with patch.object(R.pool, "call", fake), \
                patch.object(R, "BACKGROUND_IDENTITY_CONCURRENCY", 1):
            bg1 = asyncio.create_task(R._search_identity(
                req(title="甲歌", artists=["歌手"]), sources(101),
                caps(101), ["kw"], 5.0, background=True))
            await asyncio.sleep(0.05)
            bg2 = asyncio.create_task(R._search_identity(
                req(title="乙歌", artists=["歌手"]), sources(101),
                caps(101), ["kw"], 5.0, background=True))
            await asyncio.sleep(0.05)
            fg = asyncio.create_task(R._search_identity(
                req(title="丙歌", artists=["歌手"]), sources(101),
                caps(101), ["kw"], 5.0))
            picks = await asyncio.gather(bg1, bg2, fg)
        self.assertTrue(all(p is not None for p in picks))
        self.assertEqual(max_bg, 1)
        # Foreground bypassed the queue; 乙歌 waited for the slot.
        self.assertEqual(starts, ["甲歌", "丙歌", "乙歌"])

    async def test_foreground_promotes_queued_background(self):
        starts = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            title = info["keyword"].split()[0]
            starts.append(title)
            await asyncio.sleep(0.5 if title == "甲歌" else 0.1)
            return {"results": [hit(name=title, singer="歌手",
                                    song_id=title)]}
        with patch.object(R.pool, "call", fake), \
                patch.object(R, "BACKGROUND_IDENTITY_CONCURRENCY", 1):
            bg1 = asyncio.create_task(R._search_identity(
                req(title="甲歌", artists=["歌手"]), sources(101),
                caps(101), ["kw"], 5.0, background=True))
            await asyncio.sleep(0.05)
            bg2 = asyncio.create_task(R._search_identity(
                req(title="乙歌", artists=["歌手"]), sources(101),
                caps(101), ["kw"], 5.0, background=True))
            await asyncio.sleep(0.05)
            started = time.monotonic()
            fg_pick = await R._search_identity(
                req(title="乙歌", artists=["歌手"]), sources(101),
                caps(101), ["kw"], 5.0)
            elapsed = time.monotonic() - started
            await asyncio.gather(bg1, bg2)
        # Promoted past the cap instead of queueing behind 甲歌.
        self.assertEqual(fg_pick["id"], "乙歌")
        self.assertEqual(starts, ["甲歌", "乙歌"])
        self.assertLess(elapsed, 0.45)

    async def test_background_queue_timeout_is_busy_miss(self):
        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            return {"results": [hit()]}
        with patch.object(R.pool, "call", fake), \
                patch.object(R, "BACKGROUND_IDENTITY_CONCURRENCY", 0):
            with self.assertLogs("imun.resolve", level="INFO") as logs:
                pick = await R._search_identity(
                    req(), sources(101), caps(101), ["kw"], 0.2,
                    background=True)
        self.assertIsNone(pick)
        self.assertTrue(any("reason=background-queue" in line
                            and "busy=1" in line
                            for line in logs.output), logs.output)
        key = R._identity_cache_key(req(), ["kw"])
        self.assertNotIn(key, R._identity_miss_cache)

    async def test_negative_cache_needs_platform_answers(self):
        # Every keyword answered (no exact): negative-cached,
        # and prefetch does not re-search it.
        calls = {"n": 0}

        async def no_exact(source, platform, action, info,
                           timeout=None, background=False, **kw):
            calls["n"] += 1
            return {"results": [hit(name="别的歌")]}
        with patch.object(R.pool, "call", no_exact):
            with self.assertLogs("imun.resolve", level="INFO") as logs:
                pick = await R._search_identity(
                    req(), sources(101, 102), caps(101, 102),
                    ["kw"], 5.0, background=True)
            self.assertIsNone(pick)
            self.assertTrue(any("negative_cached=True" in line
                                for line in logs.output), logs.output)
            key = R._identity_cache_key(req(), ["kw"])
            self.assertIn(key, R._identity_miss_cache)
            before = calls["n"]
            pick = await R._search_identity(
                req(), sources(101, 102), caps(101, 102), ["kw"],
                5.0, background=True)
            self.assertIsNone(pick)
            self.assertEqual(calls["n"], before)

        # Busy on every searcher: nothing was proven, no
        # negative cache, and the log says busy, not answered.
        R._identity_miss_cache.clear()

        async def busy(source, platform, action, info,
                       timeout=None, background=False, **kw):
            raise lx_runtime.LXError("音源繁忙")
        with patch.object(R.pool, "call", busy):
            with self.assertLogs("imun.resolve", level="INFO") as logs:
                pick = await R._search_identity(
                    req(title="忙歌"), sources(101, 102),
                    caps(101, 102), ["kw"], 5.0, background=True)
        self.assertIsNone(pick)
        self.assertTrue(any("answered=0" in line and "busy=4" in line
                            and "negative_cached=False" in line
                            for line in logs.output), logs.output)
        key = R._identity_cache_key(req(title="忙歌"), ["kw"])
        self.assertNotIn(key, R._identity_miss_cache)

    async def test_abandoned_hedge_does_not_block_negative_cache(self):
        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            if source["id"] == 101:
                return {"results": [hit(name="别的歌")]}
            await asyncio.sleep(5)  # hedge straggler, soft-capped
            return {"results": [hit()]}
        with patch.object(R.pool, "call", fake), \
                patch.object(R, "BACKGROUND_KEYWORD_SOFT_CAP", 0.2), \
                patch.object(R, "SEARCHER_HEDGE_SECONDS", 10.0):
            with self.assertLogs("imun.resolve", level="INFO") as logs:
                pick = await R._search_identity(
                    req(), sources(101, 102), caps(101, 102),
                    ["kw"], 5.0, background=True)
        # 101 answered both keywords; the hedge is no longer
        # launched into the 0.2s soft-cap window it cannot answer
        # inside (2026-12-20: abandoned counts with no answers),
        # and the absence proof still negative-caches.
        self.assertIsNone(pick)
        self.assertTrue(any("abandoned=0" in line
                            and "negative_cached=True" in line
                            for line in logs.output), logs.output)
        key = R._identity_cache_key(req(), ["kw"])
        self.assertIn(key, R._identity_miss_cache)

    async def test_foreground_follower_retries_after_bg_miss(self):
        calls = {"n": 0}

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls["n"] += 1
            await asyncio.sleep(0.1)
            if calls["n"] <= 2:  # background round: both keywords
                return {"results": [hit(name="别的歌")]}
            return {"results": [hit()]}
        with patch.object(R.pool, "call", fake):
            bg = asyncio.create_task(R._search_identity(
                req(), sources(101), caps(101), ["kw"], 5.0,
                background=True))
            await asyncio.sleep(0.05)
            fg = asyncio.create_task(R._search_identity(
                req(), sources(101), caps(101), ["kw"], 5.0))
            bg_pick, fg_pick = await asyncio.gather(bg, fg)
        self.assertIsNone(bg_pick)
        # A tap always searches fresh, even joined to a
        # background miss (which negative-cached meanwhile).
        self.assertEqual(fg_pick["id"], "kw1")
        self.assertEqual(calls["n"], 3)

    async def test_follower_revalidates_shared_pick(self):
        calls = {"n": 0}

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls["n"] += 1
            await asyncio.sleep(0.2)
            if calls["n"] == 1:
                # Singer-less, duration confirms the leader only.
                return {"results": [hit(singer="", song_id="long",
                                        interval="04:29")]}
            return {"results": [hit(singer="", song_id="short",
                                    interval="01:00")]}
        with patch.object(R.pool, "call", fake):
            leader = asyncio.create_task(R._search_identity(
                req(duration_ms=269000), sources(101), caps(101),
                ["kw"], 5.0, background=True))
            await asyncio.sleep(0.05)
            follower = asyncio.create_task(R._search_identity(
                req(duration_ms=60000), sources(101), caps(101),
                ["kw"], 5.0, background=True))
            leader_pick, follower_pick = await asyncio.gather(
                leader, follower)
        self.assertEqual(leader_pick["id"], "long")
        self.assertEqual(follower_pick["id"], "short")

    async def test_bench_never_empties_searchers_restores_earliest(self):
        # Every declared searcher benched (kw slow, tx error):
        # the earliest-expiring bench is put back instead of an
        # empty no-searchers round, and the filter accounting
        # lands in the log.
        now = time.monotonic()
        R._search_slow_until[(101, "h101", "kw")] = now + 100
        R._search_error_until[(103, "h103", "tx")] = now + 10
        calls = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls.append((source["id"], platform))
            return {"results": [hit(name="别的歌")]}
        caps = {101: {"kw": {"actions": ["search"]}},
                103: {"tx": {"actions": ["search"]}}}
        with patch.object(R.pool, "call", fake):
            with self.assertLogs("imun.resolve", level="INFO") as logs:
                pick = await R._search_identity(
                    req(), sources(101, 103), caps, ["kw", "tx"],
                    5.0, background=True)
        self.assertIsNone(pick)
        # Only the restored earliest-expiry searcher was asked.
        self.assertEqual(calls, [(103, "tx"), (103, "tx")])
        self.assertTrue(any(
            "declared=2" in line and "slow_benched=1" in line
            and "error_benched=1" in line
            and "unsupported_benched=0" in line
            and "restored=s103/tx/error" in line
            for line in logs.output), logs.output)

    async def test_only_unsupported_writes_retry_cooldown(self):
        # Only unsupported-benched searchers remain: no search
        # runs, but the retry-cooldown is written so the next
        # prefetch batch does not re-enter the empty round.
        now = time.monotonic()
        for action in ("search", "musicSearch"):
            R._search_unsupported_until[
                (201, "h201", "tx", action)] = now + 100
        calls = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls.append(source["id"])
            return {"results": [hit()]}
        caps = {201: {"tx": {"actions": ["search"]}}}
        with patch.object(R.pool, "call", fake):
            with self.assertLogs("imun.resolve", level="INFO") as logs:
                pick = await R._search_identity(
                    req(), sources(201), caps, ["tx"], 5.0,
                    background=True)
            self.assertIsNone(pick)
            self.assertEqual(calls, [])
            self.assertTrue(any(
                "declared=1" in line
                and "unsupported_benched=1" in line
                and "reason=no-searchers" in line
                for line in logs.output), logs.output)
            key = R._identity_cache_key(req(), ["tx"])
            self.assertNotIn(key, R._identity_miss_cache)
            self.assertIn(R._identity_retry_key(key),
                          R._identity_miss_cache)
            # Next batch backs off on the cooldown, still no calls.
            with self.assertLogs("imun.resolve", level="INFO") as logs:
                pick = await R._search_identity(
                    req(), sources(201), caps, ["tx"], 5.0,
                    background=True)
            self.assertIsNone(pick)
            self.assertEqual(calls, [])
            self.assertTrue(any("reason=retry-cooldown" in line
                                for line in logs.output), logs.output)
            # Nobody declares search at all: same cooldown, and
            # the log says declared=0.
            with self.assertLogs("imun.resolve", level="INFO") as logs:
                pick = await R._search_identity(
                    req(title="无源歌"), sources(201),
                    {201: {"tx": {"actions": ["musicUrl"]}}},
                    ["tx"], 5.0, background=True)
            self.assertIsNone(pick)
            self.assertTrue(any(
                "declared=0" in line
                and "reason=no-searchers" in line
                for line in logs.output), logs.output)
            key = R._identity_cache_key(req(title="无源歌"), ["tx"])
            self.assertIn(R._identity_retry_key(key),
                          R._identity_miss_cache)

    async def test_same_round_slow_bench_negative_caches(self):
        # kw answers, tx hangs and is slow-benched this round:
        # the bench leaves the absence proof immediately, so
        # the miss negative-caches in the same round.
        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            if platform == "tx":
                await asyncio.sleep(5)
            return {"results": [hit(name="别的歌")]}
        caps = {101: {"kw": {"actions": ["search"]}},
                103: {"tx": {"actions": ["search"]}}}
        with patch.object(R.pool, "call", fake), \
                patch.object(R, "BACKGROUND_KEYWORD_SOFT_CAP", 0.2), \
                patch.object(R, "SEARCH_SLOW_FAIR_WINDOW_SECONDS", 0.1), \
                patch.object(R, "KEYWORD_LAUNCH_FLOOR_SECONDS", 0.05):
            with self.assertLogs("imun.resolve", level="INFO") as logs:
                pick = await R._search_identity(
                    req(), sources(101, 103), caps, ["kw", "tx"],
                    2.0, background=True)
        self.assertIsNone(pick)
        self.assertIn((103, "h103", "tx"), R._search_slow_until)
        self.assertTrue(any(
            "answered=2" in line and "abandoned=1" in line
            and "negative_cached=True" in line
            for line in logs.output), logs.output)
        key = R._identity_cache_key(req(), ["kw", "tx"])
        self.assertIn(key, R._identity_miss_cache)

    async def test_hedge_window_uses_prospective_soft_cap(self):
        # Hedge falls due before ANY platform answered, with
        # only a sliver of the prospective soft cap left: it
        # must not launch against the full deadline and get cut
        # by the first answer's soft cap. The slow platform's
        # first searcher still benches on the platform clock.
        calls = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls.append(source["id"])
            if platform == "kw":
                await asyncio.sleep(0.2)
                return {"results": [hit(name="别的歌")]}
            await asyncio.sleep(5)
            return {"results": [hit()]}
        caps = {101: {"kw": {"actions": ["search"]}},
                201: {"tx": {"actions": ["search"]}},
                202: {"tx": {"actions": ["search"]}}}
        with patch.object(R.pool, "call", fake), \
                patch.object(R, "BACKGROUND_KEYWORD_SOFT_CAP", 0.25), \
                patch.object(R, "SEARCHER_HEDGE_SECONDS", 0.15), \
                patch.object(R, "HEDGE_MIN_WINDOW_SECONDS", 0.16), \
                patch.object(R, "SEARCH_SLOW_FAIR_WINDOW_SECONDS", 0.1), \
                patch.object(R, "KEYWORD_LAUNCH_FLOOR_SECONDS", 0.05):
            with self.assertLogs("imun.resolve", level="INFO") as logs:
                pick = await R._search_identity(
                    req(), sources(101, 201, 202), caps,
                    ["kw", "tx"], 2.0, background=True)
        self.assertIsNone(pick)
        # Keyword 1: kw + tx-first only, no hedge. Keyword 2:
        # tx-first excluded, the hedge launches as first.
        self.assertEqual(calls, [101, 201, 101, 202])
        self.assertIn((201, "h201", "tx"), R._search_slow_until)
        self.assertIn((202, "h202", "tx"), R._search_slow_until)
        self.assertTrue(any("negative_cached=True" in line
                            for line in logs.output), logs.output)

    async def test_late_hedge_cut_by_soft_cap_not_benched(self):
        # tx-first errors late, the hedge launches late and is
        # cut by the soft cap after a sliver: the hedge task ran
        # less than the fair window, so it earns NO slow bench
        # (benching a searcher for a window it never got
        # depleted the pool to one). The platform clock only
        # decides the absence proof.
        calls = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls.append(source["id"])
            if source["id"] == 201:
                await asyncio.sleep(0.18)
                raise lx_runtime.LXError("search down")
            if source["id"] == 202:
                await asyncio.sleep(5)
                return {"results": [hit()]}
            await asyncio.sleep(0.2)
            return {"results": [hit(name="别的歌")]}
        caps = {101: {"kw": {"actions": ["search"]}},
                201: {"tx": {"actions": ["search"]}},
                202: {"tx": {"actions": ["search"]}}}
        with patch.object(R.pool, "call", fake), \
                patch.object(R, "BACKGROUND_KEYWORD_SOFT_CAP", 0.45), \
                patch.object(R, "HEDGE_MIN_WINDOW_SECONDS", 0.16), \
                patch.object(R, "SEARCH_SLOW_FAIR_WINDOW_SECONDS", 0.4), \
                patch.object(R, "KEYWORD_LAUNCH_FLOOR_SECONDS", 0.05):
            pick = await R._search_identity(
                req(), sources(101, 201, 202), caps, ["kw", "tx"],
                2.0, background=True)
        self.assertIsNone(pick)
        self.assertEqual(calls, [101, 201, 202, 101])
        # Hedge NOT benched: 0.45s platform but only 0.27s of
        # task runtime against a 0.4s fair window. The errored
        # first searcher is not slow-benched either.
        self.assertNotIn((202, "h202", "tx"), R._search_slow_until)
        self.assertNotIn((201, "h201", "tx"), R._search_slow_until)

    async def test_lxerror_logged_timeout_benches_short(self):
        calls = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls.append((source["id"], platform))
            if platform == "tx":
                raise lx_runtime.LXTimeout("search timeout")
            return {"results": [hit(name="别的歌")]}
        caps = {101: {"kw": {"actions": ["search"]}},
                201: {"tx": {"actions": ["search"]}}}
        with patch.object(R.pool, "call", fake):
            with self.assertLogs("imun.resolve", level="INFO") as logs:
                pick = await R._search_identity(
                    req(), sources(101, 201), caps, ["kw", "tx"],
                    5.0, background=True)
            self.assertIsNone(pick)
            self.assertTrue(any(
                "identity search error source=s201 platform=tx "
                "action=search" in line
                and "category=timeout" in line
                and "reason=search timeout" in line
                for line in logs.output), logs.output)
            # First timeout benches at once but only for the
            # short first-offence bench (one timeout under
            # contention is weak evidence), and the bench
            # leaves this round's proof: negative-cached.
            until = R._search_error_until[(201, "h201", "tx")]
            self.assertTrue(
                R.SEARCH_TIMEOUT_FIRST_BENCH_SECONDS - 10
                < until - time.monotonic()
                <= R.SEARCH_TIMEOUT_FIRST_BENCH_SECONDS)
            self.assertTrue(any("negative_cached=True" in line
                                for line in logs.output), logs.output)
            # Next song, prefetch does not re-ask the benched
            # searcher (but kw still runs: bench != empty set).
            calls.clear()
            with self.assertLogs("imun.resolve", level="INFO") as logs:
                pick = await R._search_identity(
                    req(title="另一首"), sources(101, 201), caps,
                    ["kw", "tx"], 5.0, background=True)
            self.assertIsNone(pick)
            self.assertEqual({c[1] for c in calls}, {"kw"})
            self.assertTrue(any("error_benched=1" in line
                                for line in logs.output), logs.output)

    async def test_repeated_error_benches_answer_resets(self):
        state = {"tx_fails": True}
        calls = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls.append((source["id"], platform))
            if platform == "tx" and state["tx_fails"]:
                raise lx_runtime.LXError("search down")
            return {"results": [hit(name="别的歌")]}
        caps = {101: {"kw": {"actions": ["search"]}},
                201: {"tx": {"actions": ["search"]}}}
        with patch.object(R.pool, "call", fake):
            # First generic error: streak only, no bench, and
            # the un-benched platform blocks the negative cache.
            with self.assertLogs("imun.resolve", level="INFO") as logs:
                pick = await R._search_identity(
                    req(title="甲歌"), sources(101, 201), caps,
                    ["kw", "tx"], 5.0, background=True)
            self.assertIsNone(pick)
            self.assertNotIn((201, "h201", "tx"),
                             R._search_error_until)
            self.assertTrue(any(
                "category=error" in line for line in logs.output),
                logs.output)
            self.assertTrue(any("negative_cached=False" in line
                                for line in logs.output), logs.output)
            # Second consecutive error: short bench, and it
            # leaves this round's proof.
            with self.assertLogs("imun.resolve", level="INFO") as logs:
                pick = await R._search_identity(
                    req(title="乙歌"), sources(101, 201), caps,
                    ["kw", "tx"], 5.0, background=True)
            self.assertIsNone(pick)
            self.assertIn((201, "h201", "tx"),
                          R._search_error_until)
            self.assertTrue(any("negative_cached=True" in line
                                for line in logs.output), logs.output)
            # A foreground tap still asks the benched searcher;
            # its answer lifts the bench and resets the streak.
            state["tx_fails"] = False
            calls.clear()
            pick = await R._search_identity(
                req(title="丙歌"), sources(101, 201), caps,
                ["kw", "tx"], 5.0)
            self.assertIsNone(pick)
            self.assertIn((201, "tx"), calls)
            self.assertNotIn((201, "h201", "tx"),
                             R._search_error_until)
            self.assertNotIn((201, "h201", "tx"),
                             R._search_error_streak)

    async def test_search_call_timeout_capped(self):
        timeouts = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            timeouts.append(timeout)
            return {"results": [hit()]}
        with patch.object(R.pool, "call", fake):
            pick = await R._search_identity(
                req(), sources(101), caps(101), ["kw"], 6.0,
                background=True)
        self.assertEqual(pick["id"], "kw1")
        # One call never eats the whole 6s identity deadline.
        self.assertEqual(timeouts, [R.SEARCH_CALL_TIMEOUT_SECONDS])
        self.assertLessEqual(R.SEARCH_CALL_TIMEOUT_SECONDS, 3.5)

    async def test_unsupported_spelling_benches_action_only(self):
        calls = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls.append((source["id"], action))
            if action == "search":
                raise lx_runtime.LXError("不支持搜索")
            return {"results": [hit(
                name=info["keyword"].split()[0], song_id="tx1")]}
        caps = {201: {"tx": {"actions": ["search"]}}}
        with patch.object(R.pool, "call", fake):
            pick = await R._search_identity(
                req(), sources(201), caps, ["tx"], 5.0,
                background=True)
            self.assertEqual(pick["id"], "tx1")
            self.assertEqual(
                calls, [(201, "search"), (201, "musicSearch")])
            # Only the tried-and-unsupported spelling is benched.
            self.assertIn((201, "h201", "tx", "search"),
                          R._search_unsupported_until)
            self.assertNotIn((201, "h201", "tx", "musicSearch"),
                             R._search_unsupported_until)
            # Next song goes straight to the working spelling.
            R._identity_cache.clear()
            calls.clear()
            pick = await R._search_identity(
                req(title="另一首"), sources(201), caps, ["tx"],
                5.0, background=True)
            self.assertEqual(pick["id"], "tx1")
            self.assertEqual(calls, [(201, "musicSearch")])

    async def test_unsupported_untried_spelling_not_benched_whole(self):
        # "search" answers unsupported too late to try
        # "musicSearch" in this round: only "search" benches,
        # and the next round asks "musicSearch" instead of the
        # whole source sitting benched untested.
        calls = []
        state = {"slow_unsupported": True}

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls.append((source["id"], action))
            if action == "search":
                if state["slow_unsupported"]:
                    await asyncio.sleep(0.28)
                raise lx_runtime.LXError("不支持搜索")
            return {"results": [hit(song_id="tx1")]}
        caps = {201: {"tx": {"actions": ["search"]}}}
        with patch.object(R.pool, "call", fake):
            pick = await R._search_identity(
                req(), sources(201), caps, ["tx"], 0.3,
                background=True)
            self.assertIsNone(pick)
            self.assertEqual(calls, [(201, "search")])
            self.assertIn((201, "h201", "tx", "search"),
                          R._search_unsupported_until)
            self.assertNotIn((201, "h201", "tx", "musicSearch"),
                             R._search_unsupported_until)
            R._identity_miss_cache.clear()
            state["slow_unsupported"] = False
            calls.clear()
            pick = await R._search_identity(
                req(), sources(201), caps, ["tx"], 5.0,
                background=True)
            self.assertEqual(pick["id"], "tx1")
            self.assertEqual(calls, [(201, "musicSearch")])

    async def test_floor_probe_restores_aged_error_bench(self):
        # Production shape: declared=5, 3 unsupported + 1 error
        # benched, searchers=1. The aged error bench is probed
        # back to the floor of 2 instead of leaving a single
        # searcher with no hedge; fresh unsupported benches are
        # respected. The probe answering clears its bench.
        now = time.monotonic()
        R._search_error_until[(201, "h201", "tx")] = now + 100
        R._search_bench_noted_at[(201, "h201", "tx", "error")] = \
            now - R.SEARCH_BENCH_PROBE_AFTER_SECONDS - 1
        for sid, platform in ((202, "kg"), (203, "wy"),
                              (204, "mg")):
            for action in ("search", "musicSearch"):
                R._search_unsupported_until[
                    (sid, f"h{sid}", platform, action)] = now + 1000
                R._search_bench_noted_at[
                    (sid, f"h{sid}", platform, action,
                     "unsupported")] = now
        calls = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls.append(source["id"])
            if platform == "tx":
                return {"results": [hit(song_id="tx1")]}
            return {"results": [hit(name="别的歌")]}
        caps = {101: {"kw": {"actions": ["search"]}},
                201: {"tx": {"actions": ["search"]}},
                202: {"kg": {"actions": ["search"]}},
                203: {"wy": {"actions": ["search"]}},
                204: {"mg": {"actions": ["search"]}}}
        with patch.object(R.pool, "call", fake):
            with self.assertLogs("imun.resolve", level="INFO") as logs:
                pick = await R._search_identity(
                    req(), sources(101, 201, 202, 203, 204), caps,
                    ["kw", "tx", "kg", "wy", "mg"], 5.0,
                    background=True)
        self.assertEqual(pick["id"], "tx1")
        self.assertIn(201, calls)
        self.assertTrue({202, 203, 204}.isdisjoint(calls))
        self.assertNotIn((201, "h201", "tx"), R._search_error_until)
        self.assertTrue(any(
            "declared=5" in line and "searchers=2" in line
            and "unsupported_benched=3" in line
            and "error_benched=1" in line
            and "restored=s201/tx/error" in line
            for line in logs.output), logs.output)

    async def test_fresh_bench_not_probed_to_floor(self):
        # Below the floor but the bench is fresh: the searcher
        # just proved itself dead, probing it again on the next
        # song is the storm the bench exists to stop.
        now = time.monotonic()
        R._search_error_until[(201, "h201", "tx")] = now + 100
        R._search_bench_noted_at[(201, "h201", "tx", "error")] = now
        calls = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls.append(source["id"])
            return {"results": [hit(name="别的歌")]}
        caps = {101: {"kw": {"actions": ["search"]}},
                201: {"tx": {"actions": ["search"]}}}
        with patch.object(R.pool, "call", fake):
            with self.assertLogs("imun.resolve", level="INFO") as logs:
                pick = await R._search_identity(
                    req(), sources(101, 201), caps, ["kw", "tx"],
                    5.0, background=True)
        self.assertIsNone(pick)
        self.assertNotIn(201, calls)
        self.assertTrue(any(
            "searchers=1" in line and "restored=-" in line
            for line in logs.output), logs.output)

    async def test_aged_unsupported_only_searcher_probed(self):
        # Every spelling unsupported-benched but aged: one probe
        # instead of sitting out the whole cooldown (the verdict
        # may have been a song-specific refusal misread). The
        # answering spelling's bench clears; the other stays.
        now = time.monotonic()
        for action in ("search", "musicSearch"):
            R._search_unsupported_until[
                (201, "h201", "tx", action)] = now + 1000
            R._search_bench_noted_at[
                (201, "h201", "tx", action, "unsupported")] = \
                now - R.SEARCH_BENCH_PROBE_AFTER_SECONDS - 1

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            return {"results": [hit(song_id="tx1")]}
        caps = {201: {"tx": {"actions": ["search"]}}}
        with patch.object(R.pool, "call", fake):
            pick = await R._search_identity(
                req(), sources(201), caps, ["tx"], 5.0,
                background=True)
        self.assertEqual(pick["id"], "tx1")
        self.assertNotIn((201, "h201", "tx", "search"),
                         R._search_unsupported_until)
        self.assertIn((201, "h201", "tx", "musicSearch"),
                      R._search_unsupported_until)

    async def test_failed_unsupported_probe_rebenches_fresh(self):
        # A probe that repeats the unsupported verdict re-benches
        # fresh, so it is not probed again next song.
        now = time.monotonic()
        for action in ("search", "musicSearch"):
            R._search_unsupported_until[
                (201, "h201", "tx", action)] = now + 1000
            R._search_bench_noted_at[
                (201, "h201", "tx", action, "unsupported")] = \
                now - R.SEARCH_BENCH_PROBE_AFTER_SECONDS - 1

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            raise lx_runtime.LXError("不支持搜索")
        caps = {201: {"tx": {"actions": ["search"]}}}
        with patch.object(R.pool, "call", fake):
            pick = await R._search_identity(
                req(), sources(201), caps, ["tx"], 5.0,
                background=True)
        self.assertIsNone(pick)
        source = sources(201)[0]
        self.assertFalse(R._bench_probe_aged(
            source, "tx", "unsupported", "search"))
        self.assertFalse(R._bench_probe_aged(
            source, "tx", "unsupported", "musicSearch"))
        # The failed probe's claim is released by the verdict,
        # not held to its TTL (error/slow notes already did).
        self.assertFalse(R._search_probe_claimed(
            source, "tx", "unsupported"))

    async def test_uncovered_platform_aged_slow_probe(self):
        # Pool at the floor (2 kw) but tx has no healthy
        # searcher: its aged slow bench probes back for platform
        # coverage, and answering clears the bench.
        now = time.monotonic()
        R._search_slow_until[(201, "h201", "tx")] = now + 500
        R._search_bench_noted_at[(201, "h201", "tx", "slow")] = \
            now - R.SEARCH_BENCH_PROBE_AFTER_SECONDS - 1
        calls = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls.append(source["id"])
            if platform == "tx":
                return {"results": [hit(song_id="tx1")]}
            return {"results": [hit(name="别的歌")]}
        caps = {101: {"kw": {"actions": ["search"]}},
                102: {"kw": {"actions": ["search"]}},
                201: {"tx": {"actions": ["search"]}}}
        with patch.object(R.pool, "call", fake):
            with self.assertLogs("imun.resolve", level="INFO") as logs:
                pick = await R._search_identity(
                    req(), sources(101, 102, 201), caps,
                    ["kw", "tx"], 5.0, background=True)
        self.assertEqual(pick["id"], "tx1")
        self.assertIn(201, calls)
        self.assertNotIn((201, "h201", "tx"), R._search_slow_until)
        self.assertTrue(any(
            "restored=s201/tx/slow" in line
            for line in logs.output), logs.output)

    def test_probe_interval_doubles_per_failure(self):
        # Half-open backoff: first failure probes after 60s, a
        # searcher that keeps failing its probe (production
        # 3500ms timeout, re-benched round after round) backs
        # off 120/240s, capped, instead of paying a full call
        # timeout every minute inside its bench.
        source = sources(201)[0]
        now = time.monotonic()
        key = (201, "h201", "tx")
        R._search_bench_noted_at[key + ("error",)] = now - 61
        R._search_error_streak[key] = 1
        self.assertTrue(R._bench_probe_aged(
            source, "tx", "error", now=now))
        R._search_error_streak[key] = 2
        self.assertFalse(R._bench_probe_aged(
            source, "tx", "error", now=now))
        R._search_bench_noted_at[key + ("error",)] = now - 121
        self.assertTrue(R._bench_probe_aged(
            source, "tx", "error", now=now))
        # Cap: streak 5 would be 960s uncapped.
        R._search_error_streak[key] = 5
        self.assertEqual(
            R._bench_probe_after(source, "tx", "error"),
            R.SEARCH_BENCH_PROBE_MAX_SECONDS)
        R._search_bench_noted_at[key + ("error",)] = \
            now - R.SEARCH_BENCH_PROBE_MAX_SECONDS + 1
        self.assertFalse(R._bench_probe_aged(
            source, "tx", "error", now=now))
        # Same doubling for slow and per-spelling unsupported.
        R._search_slow_streak[key] = 3
        self.assertEqual(
            R._bench_probe_after(source, "tx", "slow"), 240)
        R._search_unsupported_streak[key + ("search",)] = 2
        self.assertEqual(R._bench_probe_after(
            source, "tx", "unsupported", "search"), 120)
        # No streak (bench noted by an older shape): base 60s.
        self.assertEqual(R._bench_probe_after(
            source, "kg", "error"),
            R.SEARCH_BENCH_PROBE_AFTER_SECONDS)

    async def test_concurrent_searches_single_flight_probe(self):
        # Production shape: declared=5, 3 unsupported fresh + 1
        # error aged, 1 healthy. Two concurrent prefetch
        # searches used to BOTH restore and probe the aged
        # error bench; the duplicate probes contended on its
        # worker, timed out, and re-benched it. Now the first
        # claims the probe and the second runs on the healthy
        # searcher alone, saying so in the log.
        now = time.monotonic()
        R._search_error_until[(201, "h201", "tx")] = now + 100
        R._search_error_streak[(201, "h201", "tx")] = 1
        R._search_bench_noted_at[(201, "h201", "tx", "error")] = \
            now - R.SEARCH_BENCH_PROBE_AFTER_SECONDS - 1
        for sid, platform in ((202, "kg"), (203, "wy"),
                              (204, "mg")):
            for action in ("search", "musicSearch"):
                R._search_unsupported_until[
                    (sid, f"h{sid}", platform, action)] = \
                    now + 1000
                R._search_bench_noted_at[
                    (sid, f"h{sid}", platform, action,
                     "unsupported")] = now
        calls = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls.append(source["id"])
            if platform == "tx":
                await asyncio.sleep(0.3)
                return {"results": [hit(song_id="tx1")]}
            return {"results": [hit(name="别的歌")]}
        caps = {101: {"kw": {"actions": ["search"]}},
                201: {"tx": {"actions": ["search"]}},
                202: {"kg": {"actions": ["search"]}},
                203: {"wy": {"actions": ["search"]}},
                204: {"mg": {"actions": ["search"]}}}
        platforms = ["kw", "tx", "kg", "wy", "mg"]
        with patch.object(R.pool, "call", fake):
            first = asyncio.create_task(R._search_identity(
                req(), sources(101, 201, 202, 203, 204), caps,
                platforms, 5.0, background=True))
            await asyncio.sleep(0.1)
            self.assertIn(201, calls)  # probe in flight
            with self.assertLogs("imun.resolve",
                                 level="INFO") as logs:
                second = await R._search_identity(
                    req(title="稻香"), sources(
                        101, 201, 202, 203, 204), caps,
                    platforms, 5.0, background=True)
            pick = await first
        self.assertEqual(pick["id"], "tx1")
        self.assertIsNone(second)
        # Exactly one probe of the benched searcher ran.
        self.assertEqual(calls.count(201), 1)
        self.assertTrue({202, 203, 204}.isdisjoint(calls))
        self.assertTrue(any(
            "declared=5" in line and "searchers=1" in line
            and "unsupported_benched=3" in line
            and "probe_claimed=1" in line
            for line in logs.output), logs.output)
        # The answering probe cleared bench and claim.
        self.assertNotIn((201, "h201", "tx"),
                         R._search_error_until)
        self.assertFalse(R._search_probe_claimed(
            sources(201)[0], "tx", "error"))

    async def test_failed_probe_backs_off_next_probe(self):
        # The timeout searcher: probe fails with another
        # timeout, streak 2, so the next probe waits 120s of
        # bench age, not 60 -- at 61s the pool stays at the
        # healthy searcher, at 121s it probes again.
        now = time.monotonic()
        key = (201, "h201", "tx")
        R._search_error_until[key] = now + 100
        R._search_error_streak[key] = 1
        R._search_bench_noted_at[key + ("error",)] = \
            now - R.SEARCH_BENCH_PROBE_AFTER_SECONDS - 1
        calls = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls.append(source["id"])
            if platform == "tx":
                raise lx_runtime.LXTimeout("search timeout")
            return {"results": [hit(name="别的歌")]}
        caps = {101: {"kw": {"actions": ["search"]}},
                201: {"tx": {"actions": ["search"]}}}
        with patch.object(R.pool, "call", fake):
            pick = await R._search_identity(
                req(), sources(101, 201), caps, ["kw", "tx"],
                5.0, background=True)
            self.assertIsNone(pick)
            self.assertEqual(calls.count(201), 1)
            self.assertEqual(R._search_error_streak[key], 2)
            # 61s of bench age: aged for streak 1, not streak 2.
            R._search_bench_noted_at[key + ("error",)] = \
                time.monotonic() - 61
            with self.assertLogs("imun.resolve",
                                 level="INFO") as logs:
                pick = await R._search_identity(
                    req(title="乙歌"), sources(101, 201), caps,
                    ["kw", "tx"], 5.0, background=True)
            self.assertIsNone(pick)
            self.assertEqual(calls.count(201), 1)
            self.assertTrue(any(
                "searchers=1" in line and "restored=-" in line
                for line in logs.output), logs.output)
            # 121s: probe again (claim was released by the
            # re-bench verdict, not held to its TTL).
            R._search_bench_noted_at[key + ("error",)] = \
                time.monotonic() - 121
            pick = await R._search_identity(
                req(title="丙歌"), sources(101, 201), caps,
                ["kw", "tx"], 5.0, background=True)
            self.assertIsNone(pick)
            self.assertEqual(calls.count(201), 2)
            self.assertEqual(R._search_error_streak[key], 3)

    async def test_acceptable_exact_cut_never_slow_benches(self):
        # tx ran past the fair window but was cut because kw
        # already delivered the song: no slow bench.
        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            if platform == "tx":
                await asyncio.sleep(5)
            await asyncio.sleep(0.3)
            return {"results": [hit()]}
        caps = {101: {"kw": {"actions": ["search"]}},
                201: {"tx": {"actions": ["search"]}}}
        with patch.object(R.pool, "call", fake), \
                patch.object(R, "SEARCH_SLOW_FAIR_WINDOW_SECONDS",
                             0.2):
            pick = await R._search_identity(
                req(), sources(101, 201), caps, ["kw", "tx"], 5.0,
                background=True)
        self.assertEqual(pick["id"], "kw1")
        self.assertNotIn((201, "h201", "tx"), R._search_slow_until)

    def test_graduated_benches_and_unsupported_accuracy(self):
        source = {"id": 301, "name": "s301", "script_hash": "h301"}

        def remaining(until):
            return until - time.monotonic()

        # Unsupported: first short, repeat long, answer resets.
        R._note_search_unsupported(source, "tx", "search")
        self.assertTrue(
            R.SEARCH_UNSUPPORTED_FIRST_COOLDOWN_SECONDS - 5
            < remaining(R._search_unsupported_until[
                (301, "h301", "tx", "search")])
            <= R.SEARCH_UNSUPPORTED_FIRST_COOLDOWN_SECONDS)
        R._note_search_unsupported(source, "tx", "search")
        self.assertTrue(
            R.SEARCH_UNSUPPORTED_COOLDOWN_SECONDS - 5
            < remaining(R._search_unsupported_until[
                (301, "h301", "tx", "search")])
            <= R.SEARCH_UNSUPPORTED_COOLDOWN_SECONDS)
        R._clear_search_unsupported(source, "tx", "search")
        R._note_search_unsupported(source, "tx", "search")
        self.assertLessEqual(
            remaining(R._search_unsupported_until[
                (301, "h301", "tx", "search")]),
            R.SEARCH_UNSUPPORTED_FIRST_COOLDOWN_SECONDS)
        # Timeout: first short, repeat full. Generic errors
        # still need the repeat threshold.
        self.assertTrue(R._note_search_error(
            source, "tx", "timeout"))
        self.assertLessEqual(
            remaining(R._search_error_until[(301, "h301", "tx")]),
            R.SEARCH_TIMEOUT_FIRST_BENCH_SECONDS)
        self.assertTrue(R._note_search_error(
            source, "tx", "timeout"))
        self.assertTrue(
            R.SEARCH_ERROR_BENCH_SECONDS - 5
            < remaining(R._search_error_until[(301, "h301", "tx")])
            <= R.SEARCH_ERROR_BENCH_SECONDS)
        R._clear_search_error(source, "tx")
        self.assertFalse(R._note_search_error(
            source, "tx", "error"))
        self.assertTrue(R._note_search_error(
            source, "tx", "error"))
        # Slow: first short, repeat long, answer resets.
        R._note_search_slow(source, "tx")
        self.assertLessEqual(
            remaining(R._search_slow_until[(301, "h301", "tx")]),
            R.SEARCH_SLOW_FIRST_BENCH_SECONDS)
        R._note_search_slow(source, "tx")
        self.assertTrue(
            R.SEARCH_SLOW_BENCH_SECONDS - 5
            < remaining(R._search_slow_until[(301, "h301", "tx")])
            <= R.SEARCH_SLOW_BENCH_SECONDS)
        R._clear_search_slow(source, "tx")
        R._note_search_slow(source, "tx")
        self.assertLessEqual(
            remaining(R._search_slow_until[(301, "h301", "tx")]),
            R.SEARCH_SLOW_FIRST_BENCH_SECONDS)
        # Unsupported verdicts are capability-only: song /
        # quality / region refusals are not search verdicts.
        for text in ("不支持搜索", "该平台不支持",
                     "Invalid search results",
                     "Unsupported action",
                     "does not support search"):
            self.assertTrue(R._is_search_unsupported(
                lx_runtime.LXError(text)), text)
        for text in ("该歌曲不支持播放", "不支持无损",
                     "不支持该音质",
                     "not supported in your region"):
            self.assertFalse(R._is_search_unsupported(
                lx_runtime.LXError(text)), text)

    def test_error_bench_outlasts_probe_backoff(self):
        # A searcher timing out every time (production kw
        # 3500ms, re-benched round after round): the probe
        # interval doubles 60/120/240/480, so the bench must
        # double past it too. Capped at 180s it expired before
        # the 240s probe was due and the searcher returned as
        # fully healthy to pay another full call timeout.
        source = sources(201)[0]
        key = (201, "h201", "kw")
        durations = []
        for _ in range(5):
            before = time.monotonic()
            self.assertTrue(R._note_search_error(
                source, "kw", "timeout"))
            durations.append(
                R._search_error_until[key] - before)
            # Bench outlasts the probe interval at this streak.
            self.assertGreater(
                durations[-1],
                R._bench_probe_after(source, "kw", "error"))
        self.assertEqual(
            [round(d) for d in durations],
            [R.SEARCH_TIMEOUT_FIRST_BENCH_SECONDS,
             R.SEARCH_ERROR_BENCH_SECONDS,
             2 * R.SEARCH_ERROR_BENCH_SECONDS,
             R.SEARCH_ERROR_BENCH_MAX_SECONDS,
             R.SEARCH_ERROR_BENCH_MAX_SECONDS])
        # An answer resets the streak and the graduation.
        R._clear_search_error(source, "kw")
        before = time.monotonic()
        R._note_search_error(source, "kw", "timeout")
        self.assertLessEqual(
            R._search_error_until[key] - before,
            R.SEARCH_TIMEOUT_FIRST_BENCH_SECONDS + 1)

    async def test_retry_cooldown_escalates_and_logs_once(self):
        # Consecutive unproven misses of one song double the
        # cooldown 45/90/180, capped at 300, instead of a fixed
        # 45s re-search/re-log drumbeat; a pick/proven absence
        # (the clear) resets it to the base.
        key = "song|kw"
        self.assertEqual(
            [R._write_identity_retry_cooldown(key)
             for _ in range(5)],
            [45, 90, 180, 300, 300])
        R._clear_identity_retry(key)
        self.assertEqual(R._write_identity_retry_cooldown(key), 45)
        # Inside one cooldown window, repeated prefetch batches
        # neither re-search nor re-log the miss: one
        # retry-cooldown line per window.
        cache_key = R._identity_cache_key(req(), ["kw"])
        R._write_identity_retry_cooldown(cache_key)
        calls = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls.append(source["id"])
            return {"results": [hit()]}
        with patch.object(R.pool, "call", fake):
            with self.assertLogs("imun.resolve",
                                 level="INFO") as logs:
                for _ in range(3):
                    pick = await R._search_identity(
                        req(), sources(101), caps(101), ["kw"],
                        5.0, background=True)
                    self.assertIsNone(pick)
        self.assertEqual(calls, [])
        self.assertEqual(
            sum("reason=retry-cooldown" in line
                for line in logs.output), 1, logs.output)

    async def test_uncovered_unsupported_aged_probe_beyond_floor(self):
        # Pool at the floor (2 healthy kw) but tx and kg have
        # only aged unsupported benches: one of them probes
        # back for platform coverage instead of both sitting
        # out 300/1800s while counting in declared=. Exactly
        # one beyond-floor unsupported probe per search.
        now = time.monotonic()
        for sid, platform, until in ((201, "tx", 500),
                                     (202, "kg", 900)):
            for action in ("search", "musicSearch"):
                R._search_unsupported_until[
                    (sid, f"h{sid}", platform, action)] = \
                    now + until
                R._search_bench_noted_at[
                    (sid, f"h{sid}", platform, action,
                     "unsupported")] = \
                    now - R.SEARCH_BENCH_PROBE_AFTER_SECONDS - 1
        calls = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls.append(source["id"])
            if platform == "tx":
                return {"results": [hit(song_id="tx1")]}
            return {"results": [hit(name="别的歌")]}
        caps = {101: {"kw": {"actions": ["search"]}},
                102: {"kw": {"actions": ["search"]}},
                201: {"tx": {"actions": ["search"]}},
                202: {"kg": {"actions": ["search"]}}}
        with patch.object(R.pool, "call", fake):
            with self.assertLogs("imun.resolve", level="INFO") as logs:
                pick = await R._search_identity(
                    req(), sources(101, 102, 201, 202), caps,
                    ["kw", "tx", "kg"], 5.0, background=True)
        self.assertEqual(pick["id"], "tx1")
        self.assertIn(201, calls)
        self.assertNotIn(202, calls)
        self.assertNotIn((201, "h201", "tx", "search"),
                         R._search_unsupported_until)
        self.assertTrue(any(
            "declared=4" in line and "searchers=3" in line
            and "unsupported_benched=2" in line
            and "restored=s201/tx/unsupported" in line
            for line in logs.output), logs.output)

    async def test_search_call_does_not_yield_wait(self):
        worker = lx_runtime._Worker(
            {"id": 999101, "name": "x", "script": "", "version": ""})
        worker._fg_calls = lx_runtime.BACKGROUND_YIELD_AT

        async def fake_send(message):
            for fut in list(worker.calls.values()):
                if not fut.done():
                    fut.set_result({"results": []})
        worker._send = fake_send
        started = time.monotonic()
        reply = await worker.call(
            "kw", "search", {}, timeout=2.0, background=True,
            yield_wait=False)
        self.assertEqual(reply, {"results": []})
        self.assertLess(time.monotonic() - started, 0.5)
        # Default background calls still yield (busy here).
        with self.assertRaises(lx_runtime.LXError):
            await worker.call("kw", "musicUrl", {}, timeout=0.3,
                              background=True)


if __name__ == "__main__":
    unittest.main()
