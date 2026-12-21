"""Round 7 B: lookup slots/timeout, unwrap errors, download speed.

Production 2026-12-20 00:28: persist lookup-timeout + lookup-slots
around a 7390ms resolve, unwrap HEAD/GET ScriptError with no
source/reason, and single-connection flac downloads at
0.9-2.0MB/s while another file landed at 37MB/s.
"""
import asyncio
import hashlib
import logging
import re
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from app import audio_sources, song_cache
from app import resolve as R
from app.config import settings


def big_audio(megabytes=9):
    # Each 64KiB block is uniquely marked so a segment written at
    # the wrong offset cannot accidentally compare equal.
    blocks = [i.to_bytes(4, "little") * 16384
              for i in range(megabytes * 16)]
    return b"fLaC" + b"".join(blocks)[4:]


class Round7BTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.local = Path(self._tmp.name) / "cache"
        self.nas = Path(self._tmp.name) / "nas"
        self.local.mkdir(parents=True)
        self.nas.mkdir(parents=True)
        self._saved = (settings.song_cache_dir,
                       settings.song_cache_nas_dir,
                       settings.song_cache_max_bytes,
                       song_cache._prune_last)
        settings.song_cache_dir = str(self.local)
        settings.song_cache_nas_dir = str(self.nas)
        settings.song_cache_max_bytes = 10 ** 12
        song_cache._prune_last = 0.0
        self._reset_state()

    def _reset_state(self):
        song_cache._invalidate_index()
        song_cache._ready_cache.clear()
        song_cache._ready_warned.clear()
        song_cache._sync_ok.clear()
        song_cache._sync_failed.clear()
        song_cache._download_failed.clear()
        song_cache._download_actual.clear()
        song_cache._nas_alias_checked.clear()
        song_cache._nas_alias_warned.clear()
        R._persist_warned.clear()
        R._lookup_inflight.clear()

    def tearDown(self):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if not any(song_cache._pending_count(name) for name in
                       ("_download", "_sync_to_nas", "_pull_back",
                        "_alias", "_tier_alias")):
                break
            time.sleep(0.02)
        (settings.song_cache_dir, settings.song_cache_nas_dir,
         settings.song_cache_max_bytes,
         song_cache._prune_last) = self._saved
        self._reset_state()
        self._tmp.cleanup()

    def wait_for(self, predicate, what, timeout=10):
        deadline = time.monotonic() + timeout
        while not predicate():
            self.assertLess(time.monotonic(), deadline,
                            f"timed out: {what}")
            time.sleep(0.02)

    # -- lookup ---------------------------------------------------

    def test_lookup_single_flight_same_digest(self):
        calls = []

        def slow_lookup(digest, quality):
            calls.append(digest)
            time.sleep(0.3)
            return {"quality": "flac"}, "local"

        async def run():
            return await asyncio.gather(*(
                R._lookup_file("a" * 16, "auto") for _ in range(5)))

        with patch.object(song_cache, "lookup", slow_lookup):
            results = asyncio.run(run())
        self.assertEqual(len(calls), 1)
        self.assertTrue(all(r and r[1] == "local" for r in results))

    def test_lookup_total_deadline_bounds_serial_digests(self):
        def slow_miss(digest, quality):
            time.sleep(0.4)
            return None

        async def run():
            deadline = time.monotonic() + 0.5
            started = time.monotonic()
            first = await R._lookup_file("a" * 16, "auto",
                                         deadline=deadline)
            second = await R._lookup_file("b" * 16, "auto",
                                          deadline=deadline)
            return first, second, time.monotonic() - started

        with patch.object(song_cache, "lookup", slow_miss):
            first, second, elapsed = asyncio.run(run())
        self.assertIsNone(first)
        self.assertIsNone(second)
        # Old behaviour: 0.4 + a fresh 0.8 cap on the second digest.
        self.assertLess(elapsed, 0.75)

    def test_lookup_waits_for_slot_within_deadline(self):
        # All 8 slots held by (abandoned) lookups, one frees in
        # 150ms: the old non-blocking acquire was an instant
        # false miss; now the lookup waits inside its budget.
        # Take every free slot (a previous test's abandoned lookup
        # may still hold one; that only helps this scenario).
        held = 0
        while R._lookup_slots.acquire(blocking=False):
            held += 1
        self.assertGreater(held, 0)
        timer = threading.Timer(
            0.15, lambda: [R._lookup_slots.release()
                           for _ in range(held)])
        timer.start()
        try:
            with patch.object(
                    song_cache, "lookup",
                    lambda d, q: ({"quality": "flac"}, "local")):
                started = time.monotonic()
                result = asyncio.run(R._lookup_file("c" * 16, "auto"))
                elapsed = time.monotonic() - started
        finally:
            timer.join()
        self.assertIsNotNone(result)
        self.assertGreaterEqual(elapsed, 0.1)
        self.assertLess(elapsed, R.LOOKUP_TIMEOUT)

    def test_nas_slow_breaker_skips_archive_but_serves_local(self):
        digest = "d" * 16
        name = f"wy_123_flac_{digest}.flac"
        (self.nas / name).write_bytes(b"fLaC" + b"\x00" * 100000)
        song_cache._invalidate_index()
        self.assertIsNotNone(song_cache.lookup(digest, "auto"))
        # Open the breaker as a slow NAS touch would.
        song_cache._note_nas_lookup_latency(
            time.monotonic() - 1.0, "archive-pick")
        self.assertTrue(song_cache._nas_lookup_skipped())
        # NAS-only song now misses fast (race/address instead of
        # queueing behind the relay)...
        self.assertIsNone(song_cache.lookup(digest, "auto"))
        # ...while a local hit still serves during the spell.
        (self.local / name).write_bytes(b"fLaC" + b"\x00" * 100000)
        song_cache._invalidate_index(self.local)
        hit = song_cache.lookup(digest, "auto")
        self.assertIsNotNone(hit)
        self.assertEqual(hit[1], "local")

    def test_ready_expired_verdict_served_stale_single_flight(self):
        # Seed an expired readable verdict; the refresh check is
        # slow and now says unusable. The lookup must return the
        # stale verdict at once, not pay the CIFS check itself.
        key = f"{self.nas}|r"
        song_cache._ready_cache[key] = (time.monotonic() - 1, True)
        checks = []

        def slow_check(directory, create, label, write=True):
            checks.append(1)
            time.sleep(0.4)
            return False

        with patch.object(song_cache, "_ready_uncached", slow_check):
            started = time.monotonic()
            self.assertTrue(song_cache._nas_readable())
            self.assertLess(time.monotonic() - started, 0.2)
            # Concurrent expired-verdict reads share one refresh.
            self.assertTrue(song_cache._nas_readable())
            self.wait_for(
                lambda: song_cache._ready_cache[key][1] is False,
                "ready refresh lands")
        self.assertEqual(len(checks), 1)
        self.assertFalse(song_cache._nas_readable())

    # -- unwrap ---------------------------------------------------

    def unwrap_with(self, fetch):
        with patch.object(audio_sources, "fetch_public", fetch):
            return asyncio.run(R._unwrap_endpoint(
                "https://api.example/api/song?id=1", 1.0,
                source_name="测试源", platform="kw", quality="flac"))

    def test_unwrap_dead_head_skips_get_and_logs_reason(self):
        calls = []
        records = []
        handler = logging.Handler()
        handler.emit = lambda record: records.append(
            record.getMessage())
        R.log.addHandler(handler)
        try:
            def fetch(url, **kwargs):
                calls.append(kwargs.get("method", "GET"))
                raise audio_sources.ScriptError(
                    "地址域名不存在", status=502, kind="dead")

            result = self.unwrap_with(fetch)
        finally:
            R.log.removeHandler(handler)
        self.assertEqual(result, "https://api.example/api/song?id=1")
        self.assertEqual(calls, ["HEAD"])  # no doomed GET retry
        joined = "\n".join(records)
        self.assertIn("测试源", joined)
        self.assertIn("host=api.example", joined)
        self.assertIn("地址域名不存在", joined)
        self.assertIn("kind=dead", joined)
        self.assertNotIn("id=1", joined)  # signed query never logged

    def test_unwrap_head_audio_and_404_skip_get(self):
        for status, headers in (
                (200, {"content-type": "audio/flac"}),
                (404, {"content-type": "text/html"})):
            calls = []

            def fetch(url, **kwargs):
                calls.append(kwargs.get("method", "GET"))
                return {"status": status, "headers": headers,
                        "body": b"", "url": url, "truncated": False}

            self.unwrap_with(fetch)
            self.assertEqual(calls, ["HEAD"], status)

    def test_unwrap_head_refused_then_get_json(self):
        calls = []

        def fetch(url, **kwargs):
            method = kwargs.get("method", "GET")
            calls.append(method)
            if method == "HEAD":
                return {"status": 405, "headers": {}, "body": b"",
                        "url": url, "truncated": False}
            return {"status": 200,
                    "headers": {"content-type": "application/json"},
                    "body": b'{"url": "https://cdn.example/x.flac"}',
                    "url": url, "truncated": False}

        result = self.unwrap_with(fetch)
        self.assertEqual(result, "https://cdn.example/x.flac")
        self.assertEqual(calls, ["HEAD", "GET"])

    def test_unwrap_transient_head_error_still_gets(self):
        calls = []

        def fetch(url, **kwargs):
            method = kwargs.get("method", "GET")
            calls.append(method)
            if method == "HEAD":
                raise audio_sources.ScriptError(
                    "上游请求失败", status=502, kind="network")
            return {"status": 200,
                    "headers": {"content-type": "audio/flac"},
                    "body": b"fLaC", "url": url, "truncated": False}

        result = self.unwrap_with(fetch)
        self.assertEqual(result, "https://api.example/api/song?id=1")
        self.assertEqual(calls, ["HEAD", "GET"])

    # -- download -------------------------------------------------

    def download_meta(self, **kw):
        meta = {"url": "https://cdn.example/song.flac",
                "digest": "e" * 16, "platform": "wy",
                "song_id": "123", "quality": "flac",
                "title": "分段歌", "artist": "甲",
                "duration_ms": 20000, "source_name": "src",
                "_queued_at": time.monotonic() - 2.0,
                "_priority": song_cache.DOWNLOAD_PRIORITY_NORMAL}
        meta.update(kw)
        return meta

    def range_client(self, content, segment_status=206):
        seen = {"ranges": [], "plain": 0}
        lock = threading.Lock()

        def handler(request):
            range_header = request.headers.get("range")
            with lock:
                if range_header:
                    seen["ranges"].append(range_header)
                else:
                    seen["plain"] += 1
            if not range_header:
                return httpx.Response(
                    200, content=content,
                    headers={"content-type": "audio/flac",
                             "content-length": str(len(content))})
            match = re.fullmatch(r"bytes=(\d+)-(\d*)", range_header)
            start = int(match.group(1))
            end = int(match.group(2)) if match.group(2) \
                else len(content) - 1
            if start >= song_cache.DOWNLOAD_FIRST_RANGE_BYTES \
                    and segment_status != 206:
                return httpx.Response(segment_status, content=b"no")
            body = content[start:end + 1]
            return httpx.Response(
                206, content=body,
                headers={"content-type": "audio/flac",
                         "content-length": str(len(body)),
                         "content-range":
                             f"bytes {start}-{end}/{len(content)}"})

        client = httpx.Client(
            transport=httpx.MockTransport(handler),
            follow_redirects=False)
        return seen, patch.multiple(
            audio_sources,
            validate_public_url=lambda url: url,
            _probe_http_client=lambda: client)

    def test_segmented_download_lands_exact_bytes(self):
        content = big_audio(9)
        seen, mock = self.range_client(content)
        records = []
        handler = logging.Handler()
        handler.emit = lambda record: records.append(
            record.getMessage())
        song_cache.log.addHandler(handler)
        try:
            with mock:
                self.assertTrue(
                    song_cache._download(self.download_meta()))
        finally:
            song_cache.log.removeHandler(handler)
        landed = list(self.local.glob("wy_123_flac_*.flac"))
        self.assertEqual(len(landed), 1)
        self.assertEqual(landed[0].read_bytes(), content)
        sidecar = landed[0].with_suffix(".json")
        import json
        self.assertEqual(
            json.loads(sidecar.read_text())["sha256"],
            hashlib.sha256(content).hexdigest())
        # Head range + 4 parallel segment ranges, no plain GET.
        self.assertEqual(seen["plain"], 0)
        self.assertEqual(len(seen["ranges"]), 5)
        joined = "\n".join(records)
        self.assertIn("segments=4", joined)
        self.assertIn("host=cdn.example", joined)
        self.assertIn("mb_s=", joined)
        queue_ms = int(re.search(r"queue_ms=(\d+)", joined).group(1))
        self.assertGreaterEqual(queue_ms, 1900)

    def test_segment_refusal_falls_back_to_single_stream(self):
        content = big_audio(9)
        seen, mock = self.range_client(content, segment_status=403)
        with mock:
            self.assertTrue(
                song_cache._download(self.download_meta()))
        landed = list(self.local.glob("wy_123_flac_*.flac"))
        self.assertEqual(len(landed), 1)
        self.assertEqual(landed[0].read_bytes(), content)
        self.assertEqual(seen["plain"], 1)

    def test_small_download_uses_head_plus_rest_range(self):
        # > head range, < segment minimum (1MB).
        content = big_audio(1)[:768 * 1024]
        seen, mock = self.range_client(content)
        with mock:
            self.assertTrue(
                song_cache._download(self.download_meta()))
        landed = list(self.local.glob("wy_123_flac_*.flac"))
        self.assertEqual(landed[0].read_bytes(), content)
        self.assertEqual(seen["plain"], 0)
        self.assertEqual(len(seen["ranges"]), 2)

    def test_small_rest_range_refusal_falls_back(self):
        # Head Range served, rest Range refused: the plain GET
        # must still land it (this used to hard-fail http-403).
        content = big_audio(1)[:768 * 1024]
        seen, mock = self.range_client(content, segment_status=403)
        with mock:
            self.assertTrue(
                song_cache._download(self.download_meta()))
        landed = list(self.local.glob("wy_123_flac_*.flac"))
        self.assertEqual(landed[0].read_bytes(), content)
        self.assertEqual(seen["plain"], 1)

    def test_segment_count_scales_with_remainder(self):
        count = song_cache._download_segment_count
        self.assertEqual(count(512 * 1024), 2)
        self.assertEqual(count(1024 * 1024), 2)
        self.assertEqual(count(1536 * 1024), 3)
        self.assertEqual(count(2 * 1024 * 1024), 4)
        self.assertEqual(count(40 * 1024 * 1024), 4)

    def test_midsize_download_segments(self):
        # 320k-sized file: under the old 8MB threshold it was
        # single-connection; now head + 4 segments, no plain GET.
        content = big_audio(6)
        seen, mock = self.range_client(content)
        with mock:
            self.assertTrue(
                song_cache._download(self.download_meta()))
        landed = list(self.local.glob("wy_123_flac_*.flac"))
        self.assertEqual(landed[0].read_bytes(), content)
        self.assertEqual(seen["plain"], 0)
        self.assertEqual(len(seen["ranges"]), 5)
        # 1.5MB: remainder ~1.37MB -> 3 segments, not 4.
        content = big_audio(2)[:1536 * 1024]
        seen, mock = self.range_client(content)
        with mock:
            self.assertTrue(song_cache._download(
                self.download_meta(digest="a" * 16, song_id="124")))
        landed = list(self.local.glob("wy_124_flac_*.flac"))
        self.assertEqual(landed[0].read_bytes(), content)
        self.assertEqual(seen["plain"], 0)
        self.assertEqual(len(seen["ranges"]), 4)

    def test_priority_executor_reorders_queue_only(self):
        pool = song_cache._PriorityExecutor(
            max_workers=1, thread_name_prefix="test-prio")
        gate = threading.Event()
        order = []
        try:
            first = pool.submit(
                lambda: (gate.wait(5), order.append("first")))
            upgrade = pool.submit(
                lambda: order.append("upgrade"),
                priority=song_cache.DOWNLOAD_PRIORITY_UPGRADE)
            normal = pool.submit(lambda: order.append("normal"))
            gate.set()
            for future in (first, upgrade, normal):
                future.result(timeout=5)
        finally:
            pool.shutdown(wait=True)
        self.assertEqual(order, ["first", "normal", "upgrade"])

    def test_queue_full_evicts_upgrade_before_normal(self):
        gate = threading.Event()
        ran = []

        def blocking(meta):
            gate.wait(10)
            ran.append(meta["digest"])

        blocking.__name__ = "_download"

        def meta(digest, priority):
            return {"digest": digest, "quality": "flac",
                    "_priority": priority}

        normal = song_cache.DOWNLOAD_PRIORITY_NORMAL
        upgrade = song_cache.DOWNLOAD_PRIORITY_UPGRADE
        try:
            for i in range(4):  # occupy every download worker
                self.assertTrue(song_cache._schedule(
                    blocking, meta(f"{i:016x}", normal),
                    executor=song_cache._download_executor,
                    max_pending=5))
            self.assertTrue(song_cache._schedule(
                blocking, meta(f"{9:016x}", upgrade),
                executor=song_cache._download_executor,
                max_pending=5))
            # Queue full: the next-track download evicts the
            # queued upgrade, not a normal download.
            self.assertTrue(song_cache._schedule(
                blocking, meta(f"{7:016x}", normal),
                executor=song_cache._download_executor,
                max_pending=5))
        finally:
            gate.set()
        self.wait_for(
            lambda: song_cache._pending_count("_download") == 0,
            "download queue drains")
        self.assertIn(f"{7:016x}", ran)
        self.assertNotIn(f"{9:016x}", ran)

    def test_schedule_download_carries_priority(self):
        captured = {}

        def fake_schedule(fn, meta, executor=None, max_pending=None):
            captured.update(meta)
            return True

        with patch.object(song_cache, "_schedule", fake_schedule), \
                patch.object(song_cache, "_actual_already_on_disk",
                             lambda *a: False):
            self.assertTrue(song_cache.schedule_download(
                "https://cdn.example/x.flac", "f" * 16, "wy", "1",
                "flac", "歌", "甲", 1000, "src",
                priority=song_cache.DOWNLOAD_PRIORITY_UPGRADE))
        self.assertEqual(captured["_priority"],
                         song_cache.DOWNLOAD_PRIORITY_UPGRADE)
        self.assertIn("_queued_at", captured)


if __name__ == "__main__":
    unittest.main()
