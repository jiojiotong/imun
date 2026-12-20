"""Stutter lane 1: server download timeouts must not pin workers.

Production 2026-12-20: sf6-cdn-tos ConnectTimeout/ReadTimeout
across songs, download failed ms=30008 queue_ms=17508, prefetch
queue 8-10s, resolve 3542ms. Root causes pinned here:

- read timeout was 30s of silence (the ms=30008), pool timeout
  implicitly 120s;
- a segmented download whose segment timed out fell back to a
  full single-stream retry against the same dead host, pinning
  a worker for a second timeout;
- failure backoff was per (digest, url) only, so one dead CDN
  host re-paid the timeout on every song and could hold all
  four download workers while the next track queued behind it.
"""
import re
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from app import audio_sources, song_cache
from app.config import settings

BIG = b"fLaC" + b"\x00" * (2 * 1024 * 1024 - 4)
SMALL = b"fLaC" + b"\x00" * (400 * 1024)


class RecordingClient:
    """Wraps a MockTransport client, recording stream timeouts."""

    def __init__(self, handler):
        self._client = httpx.Client(
            transport=httpx.MockTransport(handler),
            follow_redirects=False)
        self.timeouts = []

    def stream(self, method, url, headers=None, timeout=None):
        self.timeouts.append(timeout)
        return self._client.stream(
            method, url, headers=headers, timeout=timeout)


class StutterDownloadTest(unittest.TestCase):
    def setUp(self):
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
        with song_cache._lock:
            song_cache._sync_deferred.clear()
            song_cache._host_timeout_failures.clear()
            song_cache._host_breaker_until.clear()
        song_cache._download_failed.clear()
        song_cache._download_actual.clear()
        song_cache._nas_alias_checked.clear()
        song_cache._nas_alias_warned.clear()

    def tearDown(self):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if not any(song_cache._pending_count(name) for name in
                       ("_download", "_sync_to_nas", "_pull_back",
                        "_alias", "_tier_alias")) \
                    and not song_cache._sync_deferred:
                break
            time.sleep(0.02)
        (settings.song_cache_dir, settings.song_cache_nas_dir,
         settings.song_cache_max_bytes,
         song_cache._prune_last) = self._saved
        self._reset_state()
        self._tmp.cleanup()

    def meta(self, **kw):
        data = {"url": "https://cdn.example/song.flac",
                "digest": "b" * 16, "platform": "wy",
                "song_id": "123", "quality": "flac",
                "title": "test", "artist": "a",
                "duration_ms": 20000, "source_name": "src"}
        data.update(kw)
        return data

    def mock_client(self, handler):
        client = RecordingClient(handler)
        return client, patch.multiple(
            audio_sources,
            validate_public_url=lambda url: url,
            _probe_http_client=lambda: client)

    @staticmethod
    def range_of(request):
        value = request.headers.get("range") or ""
        match = re.fullmatch(r"bytes=(\d+)-(\d*)", value)
        if not match:
            return None
        return int(match.group(1)), match.group(2)

    def head_response(self, request, content=BIG):
        start, end = self.range_of(request)
        end = int(end) if end else len(content) - 1
        body = content[start:end + 1]
        return httpx.Response(
            206, content=body,
            headers={"content-type": "audio/flac",
                     "content-length": str(len(body)),
                     "content-range": f"bytes {start}-{end}/"
                                      f"{len(content)}"})

    # -- timeout bounds -------------------------------------------

    def test_download_timeouts_fast_fail(self):
        self.assertLessEqual(
            song_cache.DOWNLOAD_READ_TIMEOUT_SECONDS, 10.0)
        self.assertLessEqual(
            song_cache.DOWNLOAD_POOL_TIMEOUT_SECONDS, 5.0)
        self.assertLessEqual(
            song_cache.DOWNLOAD_CONNECT_TIMEOUT_SECONDS, 5.0)
        self.assertLessEqual(song_cache.DOWNLOAD_DEADLINE_SECONDS,
                             180.0)
        self.assertEqual(song_cache._DOWNLOAD_QUEUE_STALE_SECONDS,
                         60.0)
        self.assertEqual(
            song_cache._DOWNLOAD_QUEUE_STALE_UPGRADE_SECONDS, 240.0)

    # -- segment timeout: no single-stream retry ------------------

    def test_segment_timeout_no_single_stream_fallback(self):
        seen = []

        def handler(request):
            seen.append(self.range_of(request))
            start, _end = self.range_of(request)
            if start == 0:
                return self.head_response(request)
            raise httpx.ReadTimeout("stall", request=request)

        client, mock = self.mock_client(handler)
        with mock:
            self.assertFalse(song_cache._download(self.meta()))
        # Head + segment attempts only; a fallback would be a
        # request with no Range at all.
        self.assertTrue(seen)
        self.assertNotIn(None, seen)
        # Every request carried the fast-fail timeouts.
        for timeout in client.timeouts:
            self.assertEqual(
                timeout.read,
                song_cache.DOWNLOAD_READ_TIMEOUT_SECONDS)
            self.assertEqual(
                timeout.pool,
                song_cache.DOWNLOAD_POOL_TIMEOUT_SECONDS)
            self.assertEqual(
                timeout.connect,
                song_cache.DOWNLOAD_CONNECT_TIMEOUT_SECONDS)
        # Per-url backoff recorded; host timeout counted once
        # for the whole download, not once per segment.
        self.assertIn(("b" * 16, "https://cdn.example/song.flac"),
                      song_cache._download_failed)
        self.assertEqual(
            len(song_cache._host_timeout_failures["cdn.example"]), 1)

    def test_segment_refusal_still_falls_back_and_lands(self):
        seen = []

        def handler(request):
            rng = self.range_of(request)
            seen.append(rng)
            if rng is None:
                return httpx.Response(
                    200, content=BIG,
                    headers={"content-type": "audio/flac",
                             "content-length": str(len(BIG))})
            if rng[0] == 0:
                return self.head_response(request)
            return httpx.Response(403, content=b"no")

        _client, mock = self.mock_client(handler)
        with mock:
            self.assertTrue(song_cache._download(self.meta()))
        self.assertIn(None, seen)  # the single-stream fallback ran
        self.assertTrue(list(self.local.glob("wy_123_flac_*.flac")))

    # -- per-host circuit breaker ---------------------------------

    def test_host_breaker_after_two_timeouts(self):
        calls = {"count": 0}

        def handler(request):
            calls["count"] += 1
            if "other.example" in str(request.url):
                return httpx.Response(
                    200, content=SMALL,
                    headers={"content-type": "audio/flac",
                             "content-length": str(len(SMALL))})
            raise httpx.ConnectTimeout("dead", request=request)

        _client, mock = self.mock_client(handler)
        with mock:
            for i in range(2):
                self.assertFalse(song_cache._download(self.meta(
                    url=f"https://cdn.example/s{i}.flac",
                    digest=f"{i:016x}", song_id=str(i))))
            self.assertTrue(
                song_cache._host_breaker_open("cdn.example"))
            # Third song, same host: refused at schedule time,
            # no request, no per-song backoff.
            before = calls["count"]
            self.assertFalse(song_cache.schedule_download(
                "https://cdn.example/s2.flac", "c" * 16, "wy",
                "999", "flac", "t", "a", 20000, "src"))
            self.assertEqual(calls["count"], before)
            self.assertNotIn(
                ("c" * 16, "https://cdn.example/s2.flac"),
                song_cache._download_failed)
            # A queued-before-open download also fails fast at
            # pickup without touching the network.
            self.assertFalse(song_cache._download(self.meta(
                url="https://cdn.example/s3.flac",
                digest="d" * 16, song_id="1000")))
            self.assertEqual(calls["count"], before)
            # Other hosts are unaffected.
            self.assertTrue(song_cache._download(self.meta(
                url="https://other.example/s.flac",
                digest="e" * 16, song_id="1001")))
            self.assertTrue(
                song_cache._host_breaker_open("cdn.example"))
            # Breaker spell over + a landed download clears the
            # host record entirely.
            with song_cache._lock:
                song_cache._host_breaker_until["cdn.example"] = 0.0

            def ok_handler(request):
                return httpx.Response(
                    200, content=SMALL,
                    headers={"content-type": "audio/flac",
                             "content-length": str(len(SMALL))})

            _c2, mock2 = self.mock_client(ok_handler)
            with mock2:
                self.assertTrue(song_cache._download(self.meta(
                    url="https://cdn.example/back.flac",
                    digest="f" * 16, song_id="1002")))
            self.assertNotIn("cdn.example",
                             song_cache._host_timeout_failures)
            self.assertFalse(
                song_cache._host_breaker_open("cdn.example"))

    def test_pool_timeout_does_not_trip_breaker(self):
        self.assertFalse(song_cache._is_host_timeout_failure(
            httpx.PoolTimeout("pool")))
        self.assertTrue(song_cache._is_host_timeout_failure(
            httpx.ReadTimeout("read")))
        self.assertTrue(song_cache._is_host_timeout_failure(
            httpx.ConnectTimeout("connect")))

        def handler(request):
            raise httpx.PoolTimeout("pool", request=request)

        _client, mock = self.mock_client(handler)
        with mock:
            for i in range(2):
                self.assertFalse(song_cache._download(self.meta(
                    url=f"https://cdn.example/p{i}.flac",
                    digest=f"{i + 8:016x}", song_id=str(i + 8))))
        self.assertFalse(song_cache._host_breaker_open("cdn.example"))
        self.assertNotIn("cdn.example",
                         song_cache._host_timeout_failures)

    # -- queue stale bound ----------------------------------------

    def test_upgrade_download_survives_normal_stale_bound(self):
        ran = []

        def record(meta):
            ran.append(meta["digest"])

        record.__name__ = "_download"
        with patch.object(song_cache,
                          "_DOWNLOAD_QUEUE_STALE_SECONDS", -1):
            self.assertTrue(song_cache._schedule(
                record,
                {"digest": "a" * 16, "quality": "flac",
                 "_priority": song_cache.DOWNLOAD_PRIORITY_UPGRADE},
                executor=song_cache._download_executor,
                max_pending=song_cache._MAX_PENDING_DOWNLOADS))
            deadline = time.monotonic() + 5
            while song_cache._pending_count("_download") \
                    and time.monotonic() < deadline:
                time.sleep(0.02)
        self.assertEqual(ran, ["a" * 16])


if __name__ == "__main__":
    unittest.main()
