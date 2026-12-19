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
         active, cache_dir, nas_dir) = self._saved
        R._health.clear(); R._health.update(health)
        R._health_loaded = loaded
        R._identity_loaded = id_loaded
        R._identity_cache.clear(); R._identity_cache.update(identity)
        R._identity_miss_cache.clear()
        R._identity_miss_cache.update(miss)
        R._identity_inflight.clear()
        R._identity_inflight.update(inflight)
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
                patch.object(R, "SEARCHER_HEDGE_SECONDS", 0.15):
            started = time.monotonic()
            pick = await R._search_identity(
                req(), sources(101, 102), caps(101, 102), ["kw"],
                5.0)
            elapsed = time.monotonic() - started
        self.assertEqual(pick["id"], "kw2")
        self.assertEqual(calls, [101, 102])
        self.assertLess(elapsed, 1.0)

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
                patch.object(R, "SEARCHER_HEDGE_SECONDS", 10.0):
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
