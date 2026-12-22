"""Prefetch queue pressure (production 2026-12-22 13:58 CST).

Prefetch dones ran 5.9-10s with high queue_ms and the first
song's resolve took 5.5s. Replay: a 10-item next batch at 4
slots, each cold service = identity search ~1.4s + the 4.5s
background exposure floor held in-slot after a playable 320k
already confirmed (~0.65s) -- items 5-8 queue ~5.9s, 9-10
~11.8s. The tier hunt, not the gate order, was the serializer:
priority/reserve already reordered the queue, but every
running race kept its slot for the full hunt while queued
next tracks had no address at all.

Covered: queue-pressure shrink of the exposure/phase hunt
(no pressure -> full floor; explicit upgrade floor never
shrinks; pressure arriving mid-hunt shrinks via poll),
background identity queue priority (next ahead of
head/upgrade queued earlier), and download connection-reset
segmented retry + short backoff (timeouts not retried).
"""
import asyncio
import hashlib
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from app import resolve as R
from app import song_cache
from app.config import settings

REQ = R.ResolveRequest(title="tier-song", artists=["a"],
                       duration_ms=240000, platform="kw",
                       platform_id="1")


class PressureExposureTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._saved_gate = R._prefetch_gate
        self._saved = (R.BACKGROUND_MIN_HIGHER_EXPOSURE,
                       R.BACKGROUND_PRESSURE_EXPOSURE)
        R.BACKGROUND_MIN_HIGHER_EXPOSURE = 1.6
        R.BACKGROUND_PRESSURE_EXPOSURE = 0.4
        R._fake_tier.clear()
        self.lat = {"flac": 5.0, "320k": 0.1}
        lat = self.lat

        async def fake_call(source, platform, action, info,
                            timeout=None, background=False, **kw):
            await asyncio.sleep(lat[info["type"]])
            return {"url": f"https://cdn.example/{info['type']}.audio"}

        self._pool = R.pool
        R.pool = type("P", (), {"call": staticmethod(fake_call)})()
        self._patches = [
            patch.object(R, "_probe",
                         lambda url, d, t: asyncio.sleep(
                             0, result={"ok": True})),
            patch.object(R, "_unwrap_endpoint",
                         lambda url, timeout, **kw: asyncio.sleep(
                             0, result=url)),
            patch.object(R, "_record_health", lambda *a, **kw: None),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in self._patches:
            p.stop()
        R.pool = self._pool
        R._prefetch_gate = self._saved_gate
        (R.BACKGROUND_MIN_HIGHER_EXPOSURE,
         R.BACKGROUND_PRESSURE_EXPOSURE) = self._saved
        R._fake_tier.clear()

    def _buckets(self):
        buckets = {}
        for rank, token, delay in [(0, "flac", 0.0),
                                   (2, "320k", 0.1)]:
            cand = R._Candidate({"id": rank + 1, "name": f"s{rank}"},
                                "kw", token, {}, rank)
            cand.delay = delay
            buckets[rank] = [cand]
        return buckets

    def _queue_next_waiter(self):
        gate = R._PrefetchGate(R.PREFETCH_CONCURRENCY)
        gate.waiters.append({
            "priority": R.PREFETCH_PRIORITY_NEXT, "seq": 0,
            "event": asyncio.Event(), "granted": False,
            "stale": lambda: False, "key": "queued-next"})
        R._prefetch_gate = gate

    async def _race(self, **kw):
        started = time.monotonic()
        outcome = await R._race_buckets(
            self._buckets(), REQ, time.monotonic() + 9, [],
            background=True, **kw)
        return time.monotonic() - started, outcome

    async def test_no_pressure_keeps_full_exposure(self):
        R._prefetch_gate = R._PrefetchGate(R.PREFETCH_CONCURRENCY)
        elapsed, outcome = await self._race()
        self.assertEqual(outcome[0].token, "320k")
        self.assertGreater(elapsed, 1.4)

    async def test_queue_pressure_settles_playable_winner(self):
        self._queue_next_waiter()
        elapsed, outcome = await self._race()
        self.assertEqual(outcome[0].token, "320k")
        # Exposure shrinks to 0.4s from the flac call; the
        # below-desired winner earns a slotless upgrade race
        # in finish() instead of holding the gate slot.
        self.assertLess(elapsed, 0.9)
        self.assertTrue(R._below_desired(REQ, outcome[0].token))

    async def test_pressure_arriving_mid_hunt_shrinks(self):
        R._prefetch_gate = R._PrefetchGate(R.PREFETCH_CONCURRENCY)
        task = asyncio.create_task(self._race())
        await asyncio.sleep(0.3)
        self._queue_next_waiter()
        elapsed, outcome = await asyncio.wait_for(task, 3)
        self.assertEqual(outcome[0].token, "320k")
        self.assertLess(elapsed, 1.1)

    async def test_explicit_upgrade_floor_never_shrinks(self):
        self._queue_next_waiter()
        elapsed, outcome = await self._race(
            tier_grace=R.UPGRADE_HIGHER_TIER_GRACE,
            prefer_tier_over_confirmed=True,
            min_higher_exposure=1.6)
        self.assertEqual(outcome[0].token, "320k")
        self.assertGreater(elapsed, 1.4)

    def _queue_waiter(self, priority):
        gate = R._PrefetchGate(R.PREFETCH_CONCURRENCY)
        gate.waiters.append({
            "priority": priority, "seq": 0,
            "event": asyncio.Event(), "granted": False,
            "stale": lambda: False, "key": "queued"})
        R._prefetch_gate = gate
        return gate

    async def _race_as(self, priority):
        token = R._background_priority_var.set(priority)
        try:
            return await self._race()
        finally:
            R._background_priority_var.reset(token)

    async def test_head_batch_queued_behind_itself_shrinks(self):
        # Mode/radio feed warm + playlist-head preheat: a
        # 6-song head batch runs 3 wide (reserved slot), the
        # other three queued. Counting only next-track
        # waiters as pressure left every song paying identity
        # + the full exposure floor in two serial waves
        # (~11.8s production scale to warm the batch).
        self._queue_waiter(R.PREFETCH_PRIORITY_HEAD)
        elapsed, outcome = await self._race_as(
            R.PREFETCH_PRIORITY_HEAD)
        self.assertEqual(outcome[0].token, "320k")
        self.assertLess(elapsed, 0.9)

    async def test_head_queue_does_not_shrink_next_race(self):
        # Speculative head work queued behind the playing
        # queue must not cut a next-track race's tier hunt.
        self._queue_waiter(R.PREFETCH_PRIORITY_HEAD)
        elapsed, outcome = await self._race_as(
            R.PREFETCH_PRIORITY_NEXT)
        self.assertEqual(outcome[0].token, "320k")
        self.assertGreater(elapsed, 1.4)

    async def test_running_batch_mates_shrink_last_wave(self):
        # Last wave of a batch: nobody queued, but batch-mates
        # are still running unwarm. Waiter-only pressure let
        # exactly those songs hunt the full floor in-slot, so
        # their playable address was filed seconds after it
        # was in hand.
        gate = R._PrefetchGate(R.PREFETCH_CONCURRENCY)
        gate._running_priorities = {
            "self": [R.PREFETCH_PRIORITY_HEAD],
            "mate": [R.PREFETCH_PRIORITY_HEAD]}
        R._prefetch_gate = gate
        elapsed, outcome = await self._race_as(
            R.PREFETCH_PRIORITY_HEAD)
        self.assertEqual(outcome[0].token, "320k")
        self.assertLess(elapsed, 0.9)

    async def test_head_batch_of_six_warms_in_two_short_waves(self):
        # Whole-batch replay at scaled constants: identity
        # 0.28s in-slot + race settle. Full-floor service was
        # 0.28+1.6 per song, makespan ~3.8s; pressure service
        # is 0.28+0.4, makespan ~1.4s (production scale
        # 11.8s -> 5.2s for identity 1.4s + exposure
        # 4.5s/1.2s).
        gate = R._PrefetchGate(R.PREFETCH_CONCURRENCY)
        R._prefetch_gate = gate
        done = []

        async def item(i):
            token = R._background_priority_var.set(
                R.PREFETCH_PRIORITY_HEAD)
            try:
                granted = await gate.acquire(
                    R.PREFETCH_PRIORITY_HEAD, lambda: False,
                    f"k{i}")
                self.assertTrue(granted)
                try:
                    await asyncio.sleep(0.28)  # identity search
                    outcome = await R._race_buckets(
                        self._buckets(), REQ,
                        time.monotonic() + 9, [], background=True)
                    done.append(outcome[0].token)
                finally:
                    gate.release(R.PREFETCH_PRIORITY_HEAD, f"k{i}")
            finally:
                R._background_priority_var.reset(token)

        started = time.monotonic()
        await asyncio.gather(*(item(i) for i in range(6)))
        elapsed = time.monotonic() - started
        self.assertEqual(done, ["320k"] * 6)
        self.assertLess(elapsed, 2.0)


class IdentityPriorityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._saved = (dict(R._identity_cache),
                       dict(R._identity_miss_cache),
                       dict(R._identity_inflight),
                       R._background_identity_active,
                       list(R._background_identity_queue),
                       settings.song_cache_dir,
                       settings.song_cache_nas_dir,
                       R._health_loaded, R._identity_loaded)
        settings.song_cache_dir = self._tmp.name + "/cache"
        settings.song_cache_nas_dir = self._tmp.name + "/nas"
        R._identity_cache.clear()
        R._identity_miss_cache.clear()
        R._identity_inflight.clear()
        R._background_identity_active = 0
        R._background_identity_queue.clear()
        R._health_loaded = True
        R._identity_loaded = True

    def tearDown(self):
        (cache, miss, inflight, active, queue, cache_dir,
         nas_dir, health_loaded, identity_loaded) = self._saved
        R._identity_cache.clear(); R._identity_cache.update(cache)
        R._identity_miss_cache.clear()
        R._identity_miss_cache.update(miss)
        R._identity_inflight.clear()
        R._identity_inflight.update(inflight)
        R._background_identity_active = active
        R._background_identity_queue.clear()
        R._background_identity_queue.extend(queue)
        settings.song_cache_dir = cache_dir
        settings.song_cache_nas_dir = nas_dir
        R._health_loaded = health_loaded
        R._identity_loaded = identity_loaded
        self._tmp.cleanup()

    async def test_next_search_jumps_queued_upgrade_search(self):
        calls = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls.append(info["keyword"])
            await asyncio.sleep(0.35)
            return {"results": [{
                "name": info["keyword"], "singer": "a",
                "id": "kw1", "interval": "04:00"}]}

        def make_req(title):
            return R.ResolveRequest(
                title=title, artists=["a"], duration_ms=240000,
                platform="qs", platform_id="1")

        sources = [{"id": 101, "name": "s101",
                    "script_hash": "h101"}]
        caps = {101: {"kw": {"actions": ["search"],
                             "qualitys": ["flac"]}}}

        async def search(title, priority):
            R._background_priority_var.set(priority)
            return await R._search_identity(
                make_req(title), sources, caps, ["kw"], 5.0,
                background=True)

        with patch.object(R.pool, "call", fake), \
                patch.object(R, "BACKGROUND_IDENTITY_CONCURRENCY", 1):
            first = asyncio.create_task(
                search("第一首", R.PREFETCH_PRIORITY_NEXT))
            await asyncio.sleep(0.05)
            upgrade = asyncio.create_task(
                search("升级首", R.PREFETCH_PRIORITY_UPGRADE))
            await asyncio.sleep(0.05)
            nxt = asyncio.create_task(
                search("下一首", R.PREFETCH_PRIORITY_NEXT))
            await asyncio.gather(first, upgrade, nxt)
        # The upgrade search queued first but the next-track
        # search takes the freed identity slot ahead of it.
        # (Each search asks title+artist, then title alone.)
        bare = [c for c in calls if " " not in c]
        self.assertEqual(bare, ["第一首", "下一首", "升级首"])


class DownloadResetTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.local = Path(self._tmp.name) / "cache"
        self.nas = Path(self._tmp.name) / "nas"
        self.local.mkdir(parents=True)
        self.nas.mkdir(parents=True)
        self._saved = (settings.song_cache_dir,
                       settings.song_cache_nas_dir,
                       settings.song_cache_max_bytes,
                       song_cache._DOWNLOAD_RESET_RETRY_DELAY_SECONDS)
        settings.song_cache_dir = str(self.local)
        settings.song_cache_nas_dir = str(self.nas)
        settings.song_cache_max_bytes = 10 ** 12
        song_cache._DOWNLOAD_RESET_RETRY_DELAY_SECONDS = 0.01
        song_cache._invalidate_index()
        song_cache._ready_cache.clear()
        song_cache._download_failed.clear()

    def tearDown(self):
        (settings.song_cache_dir, settings.song_cache_nas_dir,
         settings.song_cache_max_bytes,
         song_cache._DOWNLOAD_RESET_RETRY_DELAY_SECONDS) = self._saved
        song_cache._invalidate_index()
        song_cache._download_failed.clear()
        self._tmp.cleanup()

    def _meta(self):
        return {"url": "https://cdn.example/a.flac",
                "digest": "a" * 16, "platform": "kw",
                "song_id": "1", "quality": "flac",
                "title": "绝情晃一杯", "artist": "a",
                "duration_ms": 0, "source_name": "s",
                "_priority": 0, "_queued_at": time.monotonic()}

    def _reset(self):
        return httpx.ReadError(
            "[Errno 104] Connection reset by peer",
            request=httpx.Request(
                "GET", "https://cdn.example/a.flac"))

    def test_reset_retries_segmented_and_lands(self):
        body = b"fLaC" + b"\x00" * 400_000
        calls = []

        def fake_fetch(meta, part, started, title,
                       segment_cap=None):
            calls.append(segment_cap)
            if segment_cap is None:
                raise self._reset()
            part.write_bytes(body)
            return {"total": len(body), "ext": "flac",
                    "declared": str(len(body)),
                    "content_encoding": "", "head": body[:64],
                    "sha256": hashlib.sha256(body).hexdigest(),
                    "segments": segment_cap, "host": "cdn.example"}

        with patch.object(song_cache, "_fetch_song_file",
                          fake_fetch), \
                patch.object(song_cache, "schedule_sync",
                             return_value=True):
            self.assertTrue(song_cache._download(self._meta()))
        self.assertEqual(calls, [None,
                                song_cache._DOWNLOAD_RESET_RETRY_SEGMENTS])

    def test_reset_twice_short_backoff(self):
        calls = []

        def fake_fetch(meta, part, started, title,
                       segment_cap=None):
            calls.append(segment_cap)
            raise self._reset()

        with patch.object(song_cache, "_fetch_song_file",
                          fake_fetch):
            self.assertFalse(song_cache._download(self._meta()))
        self.assertEqual(calls, [None,
                                song_cache._DOWNLOAD_RESET_RETRY_SEGMENTS])
        key = song_cache._download_key("a" * 16,
                                       "https://cdn.example/a.flac")
        backoff = song_cache._download_failed[key] - time.monotonic()
        self.assertGreater(backoff, 30)
        self.assertLess(backoff, 120)

    def test_timeout_not_retried_full_backoff(self):
        calls = []

        def fake_fetch(meta, part, started, title,
                       segment_cap=None):
            calls.append(segment_cap)
            raise httpx.ReadTimeout(
                "stalled",
                request=httpx.Request(
                    "GET", "https://cdn.example/a.flac"))

        with patch.object(song_cache, "_fetch_song_file",
                          fake_fetch):
            self.assertFalse(song_cache._download(self._meta()))
        self.assertEqual(calls, [None])
        key = song_cache._download_key("a" * 16,
                                       "https://cdn.example/a.flac")
        backoff = song_cache._download_failed[key] - time.monotonic()
        self.assertGreater(backoff, 300)


if __name__ == "__main__":
    unittest.main()
