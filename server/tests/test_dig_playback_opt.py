"""Playback-latency dig 2026-12-21: identity/prefetch/download.

Production evidence (213 prefetch dones, 96 identity-searcher
lines, 110 identity search errors, 91 landed downloads):
identity miss median ~5.5s over two keywords, searchers=1 in
34/96 lines, 20/110 search errors were 未找到相关歌曲 counted
as errors, prefetch queue_ms p75=5090 behind 3 slots, grace
cuts waited median 4.55s, downloads median 9.0MB/4.4s at
4 segments (~0.7MB/s per connection on sf6-cdn-tos).
"""
import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from app import resolve as R
from app import song_cache
from app.config import settings
from app.lx_runtime import LXError


def req(title="晴天", artist="周杰伦"):
    return R.ResolveRequest(
        title=title, artists=[artist], duration_ms=269000,
        platform="qs", platform_id="1")


class PlaybackOptTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._saved = (
            settings.song_cache_dir, settings.song_cache_nas_dir,
            dict(R._health), R._health_loaded, R._identity_loaded,
            R._bench_loaded, R._bench_pending,
            dict(R._identity_cache), dict(R._identity_miss_cache),
            dict(R._search_unsupported_until),
            dict(R._search_unsupported_streak),
            dict(R._search_error_until),
            dict(R._search_error_streak),
            dict(R._search_slow_until),
            dict(R._search_bench_noted_at),
            dict(R._search_probe_claims),
            dict(R._tier_latency), dict(R._search_active),
            R._background_identity_active)
        settings.song_cache_dir = self._tmp.name + "/cache"
        settings.song_cache_nas_dir = self._tmp.name + "/nas"
        for table in (R._health, R._identity_cache,
                      R._identity_miss_cache,
                      R._search_unsupported_until,
                      R._search_unsupported_streak,
                      R._search_error_until, R._search_error_streak,
                      R._search_slow_until, R._search_bench_noted_at,
                      R._search_probe_claims, R._tier_latency,
                      R._search_active):
            table.clear()
        R._health_loaded = True
        R._identity_loaded = True
        R._bench_loaded = True
        R._bench_pending = None
        R._background_identity_active = 0

    def tearDown(self):
        if R._bench_timer is not None:
            R._bench_timer.cancel()
        (settings.song_cache_dir, settings.song_cache_nas_dir,
         health, R._health_loaded, R._identity_loaded,
         R._bench_loaded, R._bench_pending,
         identity, miss, unsupported, unsupported_streak,
         error_until, error_streak, slow, noted, claims,
         tier_latency, search_active,
         R._background_identity_active) = self._saved
        for table, saved in (
                (R._health, health), (R._identity_cache, identity),
                (R._identity_miss_cache, miss),
                (R._search_unsupported_until, unsupported),
                (R._search_unsupported_streak, unsupported_streak),
                (R._search_error_until, error_until),
                (R._search_error_streak, error_streak),
                (R._search_slow_until, slow),
                (R._search_bench_noted_at, noted),
                (R._search_probe_claims, claims),
                (R._tier_latency, tier_latency),
                (R._search_active, search_active)):
            table.clear()
            table.update(saved)
        self._tmp.cleanup()

    async def test_empty_result_is_answered_not_error_benched(self):
        # 未找到相关歌曲 is an answered empty search: no error
        # bench after repeats, and the miss negative-caches.
        self.assertEqual(
            R._search_error_category(LXError("未找到相关歌曲")),
            "empty")
        srcs = [{"id": 101, "name": "kw-a", "script_hash": "h101"}]
        caps = {101: {"kw": {"actions": ["search"],
                             "qualitys": ["flac"]}}}

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            await asyncio.sleep(0.01)
            raise LXError("未找到相关歌曲")

        with patch.object(R.pool, "call", fake):
            for i in range(2):
                pick = await R._search_identity(
                    req(f"冷门{i}", "歌手"), srcs, caps, ["kw"],
                    2.0, background=True)
                self.assertIsNone(pick)
        self.assertFalse(R._search_error_until)
        self.assertFalse(R._search_error_streak)
        self.assertEqual(len(R._identity_miss_cache), 2)

    async def test_keyword_ends_without_waiting_restored_probe(self):
        # kw healthy answers empty at once; the tx searcher is
        # unsupported-benched and probe-aged (restored) but
        # hangs. The keyword must not wait out the soft cap
        # for it, and the miss must negative-cache.
        srcs = [{"id": 101, "name": "kw-good",
                 "script_hash": "h101"},
                {"id": 103, "name": "tx-dead",
                 "script_hash": "h103"}]
        caps = {101: {"kw": {"actions": ["search"],
                             "qualitys": ["flac"]}},
                103: {"tx": {"actions": ["search"],
                             "qualitys": ["flac"]}}}
        now = time.monotonic()
        for action in ("search", "musicSearch"):
            R._search_unsupported_until[
                (103, "h103", "tx", action)] = now + 1800
            R._search_unsupported_streak[
                (103, "h103", "tx", action)] = 3
            R._search_bench_noted_at[
                (103, "h103", "tx", action,
                 "unsupported")] = now - 600

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            if platform == "kw":
                await asyncio.sleep(0.02)
                return {"results": []}
            await asyncio.sleep(5)
            raise LXError("不支持的操作: " + action)

        with patch.object(R.pool, "call", fake), \
                patch.object(R, "BACKGROUND_KEYWORD_SOFT_CAP", 0.5), \
                patch.object(R, "HEDGE_MIN_WINDOW_SECONDS", 0.3), \
                patch.object(R, "KEYWORD_LAUNCH_FLOOR_SECONDS", 0.3):
            started = time.monotonic()
            pick = await R._search_identity(
                req(), srcs, caps, ["tx", "kw"], 3.0,
                background=True)
            elapsed = time.monotonic() - started
        self.assertIsNone(pick)
        # Two keywords at the 0.5s cap would be >=0.5s; the
        # healthy answers land in ~0.04s total.
        self.assertLess(elapsed, 0.4)
        self.assertIn(
            R._identity_cache_key(req(), ["tx", "kw"]),
            R._identity_miss_cache)

    async def test_concurrent_searches_spread_over_searchers(self):
        # Three concurrent identity searches used to pile all
        # three first-wave calls on the healthiest kw searcher.
        R._health[101] = {
            "s": 0, "f": 0, "streak": 0, "last_fail": 0.0,
            "last_ok": 0.0, "ss": 10, "sf": 0,
            "last_search": time.time(), "hash": "h101"}
        srcs = [{"id": 101, "name": "kw-a", "script_hash": "h101"},
                {"id": 102, "name": "kw-b", "script_hash": "h102"}]
        caps = {i: {"kw": {"actions": ["search"],
                           "qualitys": ["flac"]}}
                for i in (101, 102)}
        peak = {101: 0, 102: 0}
        current = {101: 0, 102: 0}

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            current[source["id"]] += 1
            peak[source["id"]] = max(peak[source["id"]],
                                     current[source["id"]])
            await asyncio.sleep(0.15)
            current[source["id"]] -= 1
            name = info["keyword"].split()[0]
            return {"results": [{"name": name, "singer": "歌手",
                                 "id": "k" + name,
                                 "interval": "04:29"}]}

        with patch.object(R.pool, "call", fake):
            picks = await asyncio.gather(*(
                R._search_identity(
                    req(f"歌{i}", "歌手"), srcs, caps, ["kw"],
                    5.0, background=True)
                for i in range(3)))
        self.assertTrue(all(picks))
        self.assertLessEqual(max(peak.values()), 2)
        self.assertGreaterEqual(min(peak.values()), 1)
        self.assertFalse(R._search_active)

    def test_tier_latency_survives_restart(self):
        R._tier_latency[(7, "h1", "kw", "flac24bit")] = [0.6, 0.8]
        R._schedule_bench_flush()
        R._flush_bench()
        path = Path(settings.song_cache_dir) / "resolve-bench.json"
        self.assertIn("tier_latency",
                      json.loads(path.read_text()))
        # Restart: tables empty, load from the snapshot.
        R._tier_latency.clear()
        R._bench_loaded = False
        R._load_bench()
        self.assertEqual(
            R._tier_latency.get((7, "h1", "kw", "flac24bit")),
            [0.6, 0.8])

    def test_download_segments_and_prefetch_width(self):
        self.assertEqual(song_cache.DOWNLOAD_SEGMENTS, 6)
        self.assertEqual(
            song_cache._download_segment_count(9 * 1024 * 1024), 6)
        self.assertEqual(
            song_cache._download_segment_count(1536 * 1024), 3)
        self.assertEqual(R.PREFETCH_CONCURRENCY, 4)
        self.assertGreaterEqual(R.BACKGROUND_IDENTITY_CONCURRENCY,
                                R.PREFETCH_CONCURRENCY)


if __name__ == "__main__":
    unittest.main()
