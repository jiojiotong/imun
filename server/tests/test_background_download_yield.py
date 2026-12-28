"""Background downloads yield to the foreground stream.

Production 2026-12-22: flac24bit whole-song downloads of
36-46MB landed at 0.5-3.4MB/s over 10-38s each; four workers
at up to 6 segments apiece crowded the pipe the playing song
streams over (play-two-seconds-then-stutter) and starved the
next prefetch. Queue priority only reorders queued work, so
running prefetch/head/upgrade downloads now share one
aggregate rate allowance and a 3-segment cap -- a foreground
tap's own download included, since it otherwise saturates the
pipe against its own stream. The tier is
not capped: the prefetch still lands flac24bit, just slower.

Also pinned: a connection-reset retry stays segmented (3
segments), never single-stream -- the old single-stream retry
ran at 0.7MB/s for 38.5s on 《客官不可以》.
"""
import asyncio
import re
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from app import audio_sources, resolve as R, song_cache
from app.config import settings

CONTENT = b"fLaC" + b"\x00" * (6 * 1024 * 1024 - 4)


class RateLimiterTest(unittest.TestCase):
    def fake_limiter(self):
        clock = {"now": 1000.0}
        sleeps = []

        def sleep(seconds):
            sleeps.append(seconds)
            clock["now"] += seconds

        limiter = song_cache._RateLimiter(
            now=lambda: clock["now"], sleep=sleep)
        return limiter, clock, sleeps

    def test_aggregate_spacing_across_downloads(self):
        limiter, clock, sleeps = self.fake_limiter()
        rate = 1024 * 1024
        # Two downloads interleaving 512KiB chunks share the
        # one allowance: the 1s burst (1MB at this rate) is
        # free, every later chunk waits its bytes/rate behind
        # the previous booking.
        for _ in range(4):
            limiter.acquire(512 * 1024, rate=rate)
        self.assertEqual(clock["now"] - 1000.0, 0.5)
        for _ in range(4):
            limiter.acquire(512 * 1024, rate=rate)
        self.assertEqual(clock["now"] - 1000.0, 2.5)
        self.assertTrue(all(s <= 0.25 for s in sleeps))

    def test_idle_limiter_does_not_bank_debt(self):
        limiter, clock, _sleeps = self.fake_limiter()
        limiter.acquire(1024 * 1024, rate=1024 * 1024)
        clock["now"] += 60.0
        limiter.acquire(1024 * 1024, rate=1024 * 1024)
        self.assertEqual(clock["now"], 1060.0)

    def test_abort_and_shutdown_interrupt_wait(self):
        limiter, _clock, _sleeps = self.fake_limiter()
        limiter.acquire(8 * 1024 * 1024, rate=1024 * 1024)
        abort = threading.Event()
        abort.set()
        with self.assertRaises(song_cache._SegmentFallback):
            limiter.acquire(1024, abort=abort, rate=1024 * 1024)
        song_cache._shutdown.set()
        try:
            with self.assertRaises(song_cache._DownloadFail):
                limiter.acquire(1024, rate=1024 * 1024)
        finally:
            song_cache._shutdown.clear()

    def test_constants_keep_prefetch_landing_in_a_song(self):
        rate = song_cache.BACKGROUND_DOWNLOAD_RATE_BYTES
        # One 46MB flac24bit alone lands in ~23s; four sharing
        # still beat the min-rate floor and the deadline.
        self.assertGreaterEqual(rate, 1536 * 1024)
        self.assertLessEqual(rate, 2560 * 1024)
        self.assertGreater(rate / 4,
                           song_cache.DOWNLOAD_MIN_RATE_BYTES * 4)
        self.assertLess(46 * 1024 * 1024 / (rate / 4),
                        song_cache.DOWNLOAD_DEADLINE_SECONDS)
        self.assertEqual(song_cache.BACKGROUND_DOWNLOAD_SEGMENTS, 3)
        self.assertGreaterEqual(
            song_cache._DOWNLOAD_RESET_RETRY_SEGMENTS, 2)
        self.assertLess(song_cache._DOWNLOAD_RESET_RETRY_SEGMENTS,
                        song_cache.DOWNLOAD_SEGMENTS)

    def test_segment_count_caps(self):
        count = song_cache._download_segment_count
        big = 40 * 1024 * 1024
        self.assertEqual(count(big), 6)
        self.assertEqual(
            count(big, cap=song_cache.BACKGROUND_DOWNLOAD_SEGMENTS),
            3)
        self.assertEqual(
            count(big,
                  cap=song_cache._DOWNLOAD_RESET_RETRY_SEGMENTS), 3)
        self.assertEqual(count(512 * 1024, cap=3), 2)


class BackgroundDownloadTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.local = Path(self._tmp.name) / "cache"
        self.nas = Path(self._tmp.name) / "nas"
        self.local.mkdir(parents=True)
        self.nas.mkdir(parents=True)
        self._saved = (settings.song_cache_dir,
                       settings.song_cache_nas_dir,
                       settings.song_cache_max_bytes,
                       song_cache._prune_last,
                       song_cache._DOWNLOAD_RESET_RETRY_DELAY_SECONDS)
        settings.song_cache_dir = str(self.local)
        settings.song_cache_nas_dir = str(self.nas)
        settings.song_cache_max_bytes = 10 ** 12
        song_cache._prune_last = 0.0
        song_cache._DOWNLOAD_RESET_RETRY_DELAY_SECONDS = 0.01
        song_cache._invalidate_index()
        song_cache._ready_cache.clear()
        song_cache._download_failed.clear()
        song_cache._download_actual.clear()
        with song_cache._lock:
            song_cache._host_timeout_failures.clear()
            song_cache._host_breaker_until.clear()
        # Fresh limiter so one test's bookings never throttle
        # the next; rate patched huge where only the booking
        # (not the waiting) is under test.
        self._saved_limiter = song_cache._background_download_limiter
        song_cache._background_download_limiter = \
            song_cache._RateLimiter()

    def tearDown(self):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if not any(song_cache._pending_count(name) for name in
                       ("_download", "_sync_to_nas", "_pull_back",
                        "_alias", "_tier_alias")):
                break
            time.sleep(0.02)
        song_cache._background_download_limiter = self._saved_limiter
        (settings.song_cache_dir, settings.song_cache_nas_dir,
         settings.song_cache_max_bytes, song_cache._prune_last,
         song_cache._DOWNLOAD_RESET_RETRY_DELAY_SECONDS) = \
            self._saved
        song_cache._invalidate_index()
        song_cache._download_failed.clear()
        self._tmp.cleanup()

    def meta(self, **kw):
        data = {"url": "https://cdn.example/song.flac",
                "digest": "b" * 16, "platform": "wy",
                "song_id": "123", "quality": "flac24bit",
                "title": "test", "artist": "a",
                "duration_ms": 0, "source_name": "src",
                "_priority": 0, "_queued_at": time.monotonic()}
        data.update(kw)
        return data

    @staticmethod
    def range_of(request):
        value = request.headers.get("range") or ""
        match = re.fullmatch(r"bytes=(\d+)-(\d*)", value)
        if not match:
            return None
        return int(match.group(1)), match.group(2)

    def range_handler(self, seen, segment_status=None):
        def handler(request):
            rng = self.range_of(request)
            seen.append(rng)
            if rng is None:
                return httpx.Response(
                    200, content=CONTENT,
                    headers={"content-type": "audio/flac",
                             "content-length": str(len(CONTENT))})
            start, end = rng
            if start > 0 and segment_status is not None:
                return httpx.Response(segment_status, content=b"no")
            end = int(end) if end else len(CONTENT) - 1
            body = CONTENT[start:end + 1]
            return httpx.Response(
                206, content=body,
                headers={"content-type": "audio/flac",
                         "content-length": str(len(body)),
                         "content-range": f"bytes {start}-{end}/"
                                          f"{len(CONTENT)}"})
        return handler

    def download_with(self, handler, meta):
        client = httpx.Client(
            transport=httpx.MockTransport(handler),
            follow_redirects=False)
        booked = []
        real_acquire = \
            song_cache._background_download_limiter.acquire

        def recording_acquire(nbytes, abort=None, rate=None,
                              download_class="next"):
            booked.append(nbytes)
            return real_acquire(nbytes, abort=abort,
                                rate=rate or 10 ** 12,
                                download_class=download_class)

        with patch.multiple(
                audio_sources,
                validate_public_url=lambda url: url,
                _probe_http_client=lambda: client), \
                patch.object(
                    song_cache._background_download_limiter,
                    "acquire", recording_acquire), \
                patch.object(song_cache, "schedule_sync",
                             return_value=True):
            landed = song_cache._download(meta)
        return landed, booked

    def test_background_capped_segments_and_rate_booked(self):
        seen = []
        landed, booked = self.download_with(
            self.range_handler(seen), self.meta(_background=True))
        self.assertTrue(landed)
        # Head + 3 segments, no plain GET: the flac24bit tier
        # itself is not capped, only its transfer shape.
        self.assertEqual(len(seen), 4)
        self.assertNotIn(None, seen)
        self.assertEqual(sum(booked), len(CONTENT))
        files = list(self.local.glob("wy_123_*.flac"))
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].read_bytes(), CONTENT)

    def test_explicit_opt_out_unlimited_six_segments(self):
        seen = []
        landed, booked = self.download_with(
            self.range_handler(seen), self.meta(_background=False))
        self.assertTrue(landed)
        self.assertEqual(len(seen), 7)  # head + 6 segments
        self.assertEqual(booked, [])

    def test_background_single_stream_fallback_still_limited(self):
        seen = []
        landed, booked = self.download_with(
            self.range_handler(seen, segment_status=403),
            self.meta(_background=True))
        self.assertTrue(landed)
        self.assertIn(None, seen)  # refusal fell back plain GET
        # Head + refused segments + whole plain GET all booked
        # against the allowance: the fallback is not a
        # rate-limit escape hatch.
        self.assertGreater(sum(booked), len(CONTENT))

    def test_background_rate_limit_actually_spaces_transfer(self):
        # Real clock, small allowance: a 6MB background file at
        # 2MB/s with a 2MB burst cannot land in under ~2s.
        seen = []
        started = time.monotonic()
        with patch.object(song_cache,
                          "BACKGROUND_DOWNLOAD_RATE_BYTES",
                          2 * 1024 * 1024):
            client = httpx.Client(
                transport=httpx.MockTransport(
                    self.range_handler(seen)),
                follow_redirects=False)
            with patch.multiple(
                    audio_sources,
                    validate_public_url=lambda url: url,
                    _probe_http_client=lambda: client), \
                    patch.object(song_cache, "schedule_sync",
                                 return_value=True):
                self.assertTrue(song_cache._download(
                    self.meta(_background=True)))
        self.assertGreaterEqual(time.monotonic() - started, 1.8)

    def test_reset_retry_stays_segmented_and_lands(self):
        seen = []
        state = {"heads": 0}

        def handler(request):
            rng = self.range_of(request)
            seen.append(rng)
            start, end = rng
            if start == 0:
                state["heads"] += 1
            elif state["heads"] == 1:
                raise httpx.ReadError(
                    "[Errno 104] Connection reset by peer",
                    request=request)
            end = int(end) if end else len(CONTENT) - 1
            body = CONTENT[start:end + 1]
            return httpx.Response(
                206, content=body,
                headers={"content-type": "audio/flac",
                         "content-length": str(len(body)),
                         "content-range": f"bytes {start}-{end}/"
                                          f"{len(CONTENT)}"})

        landed, _booked = self.download_with(
            handler, self.meta(_background=True))
        self.assertTrue(landed)
        # Never a plain GET; retry is head + 3 segments.
        self.assertNotIn(None, seen)
        self.assertEqual(state["heads"], 2)
        retry = seen[seen.index((0, str(
            song_cache.DOWNLOAD_FIRST_RANGE_BYTES - 1)), 1):]
        self.assertEqual(len(retry), 4)
        files = list(self.local.glob("wy_123_*.flac"))
        self.assertEqual(files[0].read_bytes(), CONTENT)

    def test_schedule_download_carries_background_flag(self):
        captured = []

        def fake_schedule(fn, meta, executor=None, max_pending=None):
            captured.append(meta)
            return True

        with patch.object(song_cache, "_schedule", fake_schedule):
            self.assertTrue(song_cache.schedule_download(
                "https://cdn.example/a.flac", "a" * 16, "wy", "1",
                "flac24bit", "t", "a", 0, "src", background=True))
            # Default is background too: only an explicit
            # opt-out downloads at full speed.
            self.assertTrue(song_cache.schedule_download(
                "https://cdn.example/a.flac", "c" * 16, "wy", "2",
                "flac24bit", "t", "a", 0, "src"))
            self.assertTrue(song_cache.schedule_download(
                "https://cdn.example/a.flac", "d" * 16, "wy", "3",
                "flac24bit", "t", "a", 0, "src", background=False))
        self.assertTrue(captured[0]["_background"])
        self.assertTrue(captured[1]["_background"])
        self.assertFalse(captured[2]["_background"])


class ResolveBackgroundFlagTest(unittest.TestCase):
    def resolve_once(self, background, upgrade=False):
        req = R.ResolveRequest(
            title=f"yield-song-{background}-{upgrade}",
            artists=["a"], duration_ms=240000,
            platform="wy", platform_id="1")
        sources = [{"id": 501, "name": "s501",
                    "script_hash": "h501",
                    "capabilities": {
                        "wy": {"actions": ["musicUrl"],
                               "qualitys": ["320k"]}}}]

        async def fake_search(req_, sources_, caps, platforms,
                              timeout, background=False):
            return {"platform": "wy", "id": "wy1", "extra": {}}

        async def fake_race(buckets, req_, budget_end, attempts,
                            background=False, **kw):
            cands = [c for b in buckets.values() for c in b]
            cand = min(cands, key=lambda c: c.rank)
            return cand, "https://cdn.example/320k", True, 10

        async def fake_warm(source):
            return None

        pool = type("P", (), {
            "peek": staticmethod(lambda sid: None),
            "worker_for": staticmethod(fake_warm)})()
        calls = []

        def fake_schedule_download(*args, **kwargs):
            calls.append(kwargs)
            return True

        with patch.object(R, "_load_sources", lambda: sources), \
                patch.object(R, "_search_identity", fake_search), \
                patch.object(R, "_race_buckets", fake_race), \
                patch.object(R, "pool", pool), \
                patch.object(R, "_schedule_upgrade",
                             lambda *a, **kw: False), \
                patch.object(R, "_set_last_winner",
                             lambda *a, **kw: None), \
                patch.object(song_cache, "schedule_download",
                             fake_schedule_download):
            R._resolved_cache.clear()
            try:
                status, _body = asyncio.run(
                    R._resolve_track_inner(
                        req, 1, background=background,
                        upgrade=upgrade))
            finally:
                R._resolved_cache.clear()
        self.assertEqual(status, 200)
        self.assertEqual(len(calls), 1)
        return calls[0]

    def test_prefetch_and_upgrade_downloads_are_background(self):
        self.assertTrue(
            self.resolve_once(background=True)["background"])
        self.assertTrue(self.resolve_once(
            background=True, upgrade=True)["background"])

    def test_foreground_tap_download_also_yields(self):
        # The tap's own whole-song download competes with its
        # own stream in its first seconds; it is background
        # relative to playback too.
        self.assertTrue(
            self.resolve_once(background=False)["background"])


if __name__ == "__main__":
    unittest.main()
