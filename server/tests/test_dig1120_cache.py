"""Dig passes 11-20: cache/download/NAS song_cache fixes.

11 priority-executor claimed-cancel, 12 index pending/stat,
13 queue-full log throttle, 14 schedule submit race + alias
dedupe, 15 breaker host + whole-file 206, 16 segment local-IO
fatal, 17 zero-size/concurrent copy/sync-ok cap, 18 prune
monotonic + double verify, 19 NAS ready warn/backoff/deferred/
refresh-stuck, 20 signed-url backoff key/host table/stamp order.
"""
import builtins
import errno
import hashlib
import json
import logging
import os
import re
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from app import audio_sources, song_cache
from app.config import settings

FLAC = b"fLaC" + b"\x00" * 400_000
BIG = b"fLaC" + b"\x00" * (2 * 1024 * 1024 - 4)


def fname(digest="a" * 16, quality="flac", ext="flac", sid="123",
          platform="wy"):
    return f"{platform}_{sid}_{quality}_{digest}.{ext}"


class Dig1120CacheTest(unittest.TestCase):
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
                       song_cache._SYNC_DEFERRED_POLL_SECONDS)
        settings.song_cache_dir = str(self.local)
        settings.song_cache_nas_dir = str(self.nas)
        settings.song_cache_max_bytes = 10 ** 12
        song_cache._prune_last = None
        self._reset()

    def _reset(self):
        song_cache._invalidate_index()
        song_cache._ready_cache.clear()
        song_cache._ready_warned.clear()
        song_cache._throttled_warned.clear()
        song_cache._sync_ok.clear()
        song_cache._sync_failed.clear()
        song_cache._download_failed.clear()
        song_cache._download_actual.clear()
        with song_cache._lock:
            song_cache._sync_deferred.clear()
            song_cache._host_timeout_failures.clear()
            song_cache._host_breaker_until.clear()
            song_cache._inflight.clear()
            song_cache._download_futures.clear()
        song_cache._shutdown.clear()

    def tearDown(self):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if not any(song_cache._pending_count(name) for name in
                       ("_download", "_sync_to_nas", "_pull_back",
                        "_alias", "_tier_alias")):
                break
            time.sleep(0.02)
        with song_cache._lock:
            song_cache._sync_deferred.clear()
        (settings.song_cache_dir, settings.song_cache_nas_dir,
         settings.song_cache_max_bytes, song_cache._prune_last,
         song_cache._SYNC_DEFERRED_POLL_SECONDS) = self._saved
        self._reset()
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
        client = httpx.Client(
            transport=httpx.MockTransport(handler),
            follow_redirects=False)
        return patch.multiple(
            audio_sources,
            validate_public_url=lambda url: url,
            _probe_http_client=lambda: client)

    # 11 ------------------------------------------------------
    def test_executor_queued_cancellable_and_shutdown_cancels(self):
        pool = song_cache._PriorityExecutor(
            max_workers=1, thread_name_prefix="dig11")
        gate, started = threading.Event(), threading.Event()
        ran = []
        try:
            pool.submit(lambda: (started.set(), gate.wait(5)))
            self.assertTrue(started.wait(2))
            low = pool.submit(lambda: ran.append("low"), priority=10)
            high = pool.submit(lambda: ran.append("high"), priority=0)
            # Both still queued behind the blocked worker: the
            # low one must be cancellable even though a burst
            # claim would once have marked it running.
            self.assertTrue(low.cancel())
            gate.set()
            high.result(timeout=5)
            self.assertEqual(ran, ["high"])
        finally:
            gate.set()
            pool.shutdown(wait=True)
        pool = song_cache._PriorityExecutor(
            max_workers=1, thread_name_prefix="dig11b")
        gate, started = threading.Event(), threading.Event()
        pool.submit(lambda: (started.set(), gate.wait(5)))
        self.assertTrue(started.wait(2))
        queued = pool.submit(lambda: ran.append("queued"))
        pool.shutdown(wait=False, cancel_futures=True)
        gate.set()
        time.sleep(0.3)
        self.assertTrue(queued.cancelled())
        self.assertNotIn("queued", ran)

    # 12 ------------------------------------------------------
    def test_index_pending_survives_stale_listdir(self):
        name = fname()
        (self.local / name).write_bytes(FLAC)
        song_cache._index_for(self.local)
        song_cache._index_add(self.local, name)
        with patch.object(song_cache.os, "listdir", lambda d: []):
            song_cache._build_index(
                self.local, str(self.local), time.monotonic())
        self.assertIsNotNone(
            song_cache._indexed_pick(self.local, "a" * 16, "flac"))

    def test_stat_hiccup_does_not_drop_index_entry(self):
        name = fname()
        (self.local / name).write_bytes(FLAC)
        song_cache._index_for(self.local)
        self.assertIsNotNone(
            song_cache._indexed_pick(self.local, "a" * 16, "flac"))
        with patch.object(song_cache, "_regular_file_stat",
                          lambda p: None):
            self.assertIsNone(song_cache._indexed_pick(
                self.local, "a" * 16, "flac"))
        # Negative cache expires; entry was never dropped.
        for entries in song_cache._index[str(self.local)][1].values():
            for entry in entries:
                entry["_stat_retry_at"] = 0.0
        self.assertIsNotNone(
            song_cache._indexed_pick(self.local, "a" * 16, "flac"))

    # 13 ------------------------------------------------------
    def test_queue_full_log_throttled(self):
        with song_cache._lock:
            for i in range(song_cache._MAX_PENDING_SYNCS):
                song_cache._inflight.add(("_pull_back", f"x{i}"))
        messages = []
        handler = logging.Handler()
        handler.emit = lambda r: messages.append(r.getMessage())
        song_cache.log.addHandler(handler)
        try:
            for _ in range(20):
                song_cache.schedule_pull_back(fname())
        finally:
            song_cache.log.removeHandler(handler)
        self.assertEqual(len(messages), 1)

    # 14 ------------------------------------------------------
    def test_cancel_during_submit_window(self):
        pool = song_cache._PriorityExecutor(
            max_workers=1, thread_name_prefix="dig14")
        gate, started = threading.Event(), threading.Event()
        pool.submit(lambda: (started.set(), gate.wait(5)))
        self.assertTrue(started.wait(2))
        ran = threading.Event()

        def fake_download(meta):
            ran.set()
        fake_download.__name__ = "_download"
        real_submit = pool.submit
        cancelled = []

        def slow_submit(fn, priority=0):
            thread = threading.Thread(target=lambda: cancelled.append(
                song_cache.cancel_queued_downloads(())))
            thread.start()
            time.sleep(0.3)
            return real_submit(fn, priority=priority)
        pool.submit = slow_submit
        try:
            self.assertTrue(song_cache._schedule(
                fake_download,
                {"digest": "a" * 16, "quality": "flac"},
                executor=pool, max_pending=12))
            time.sleep(0.5)
            gate.set()
            time.sleep(0.3)
            self.assertEqual(cancelled, [1])
            self.assertFalse(ran.is_set())
        finally:
            gate.set()
            pool.shutdown(wait=True)

    def test_alias_dedupe_per_source_file(self):
        gate = threading.Event()
        for _ in range(2):
            song_cache._sync_executor.submit(lambda: gate.wait(5))
        time.sleep(0.2)
        info1 = {"platform": "wy", "song_id": "1", "quality": "flac",
                 "digest": "a" * 16, "ext": "flac",
                 "filename": fname(sid="1")}
        info2 = {"platform": "qs", "song_id": "2", "quality": "flac",
                 "digest": "a" * 16, "ext": "mp3",
                 "filename": fname(sid="2", ext="mp3", platform="qs")}
        try:
            self.assertTrue(song_cache.schedule_alias(info1, "b" * 16))
            self.assertTrue(song_cache.schedule_alias(info2, "b" * 16))
        finally:
            gate.set()

    # 15 ------------------------------------------------------
    def test_breaker_charges_redirect_target_host(self):
        def handler(request):
            if "redirector" in str(request.url):
                return httpx.Response(302, headers={
                    "location": "https://cdn-dead.example/song.flac"})
            raise httpx.ReadTimeout("slow", request=request)
        with self.mock_client(handler):
            self.assertFalse(song_cache._download(self.meta(
                url="https://redirector.example/song.flac")))
        self.assertIn("cdn-dead.example",
                      song_cache._host_timeout_failures)
        self.assertNotIn("redirector.example",
                         song_cache._host_timeout_failures)

    def test_plain_get_whole_file_206_lands(self):
        def handler(request):
            if request.headers.get("range"):
                return httpx.Response(403)
            return httpx.Response(
                206, content=FLAC,
                headers={"content-type": "audio/flac",
                         "content-length": str(len(FLAC)),
                         "content-range":
                             f"bytes 0-{len(FLAC) - 1}/{len(FLAC)}"})
        with self.mock_client(handler):
            self.assertTrue(song_cache._download(self.meta()))
        self.assertTrue(list(self.local.glob("wy_123_flac_*.flac")))

    # 16 ------------------------------------------------------
    def test_segment_enospc_no_single_stream_retry(self):
        requests = []

        def handler(request):
            rng = request.headers.get("range")
            requests.append(rng)
            match = re.fullmatch(r"bytes=(\d+)-(\d*)", rng or "")
            if not match:
                return httpx.Response(
                    200, content=BIG,
                    headers={"content-type": "audio/flac",
                             "content-length": str(len(BIG))})
            start = int(match.group(1))
            end = int(match.group(2)) if match.group(2) \
                else len(BIG) - 1
            body = BIG[start:end + 1]
            return httpx.Response(
                206, content=body,
                headers={"content-type": "audio/flac",
                         "content-length": str(len(body)),
                         "content-range":
                             f"bytes {start}-{end}/{len(BIG)}"})
        real_open = builtins.open

        class BadSink:
            def __init__(self, raw):
                self.raw = raw

            def write(self, data):
                if self.raw.tell() > \
                        song_cache.DOWNLOAD_FIRST_RANGE_BYTES:
                    raise OSError(errno.ENOSPC, "No space left")
                return self.raw.write(data)

            def seek(self, *args):
                return self.raw.seek(*args)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return self.raw.__exit__(*args)

        def fake_open(path, mode="r", *args, **kwargs):
            raw = real_open(path, mode, *args, **kwargs)
            return BadSink(raw) if mode == "r+b" else raw
        with self.mock_client(handler), \
                patch.object(builtins, "open", fake_open):
            self.assertFalse(song_cache._download(self.meta()))
        self.assertNotIn(None, requests)  # no plain-GET retry

    # 17 ------------------------------------------------------
    def test_zero_size_never_syncs_or_pulls(self):
        name = fname()
        (self.local / name).write_bytes(b"")
        song_cache._sync_to_nas(name)
        self.assertFalse((self.nas / name).exists())
        self.assertNotIn(name, song_cache._sync_ok)
        (self.nas / name).write_bytes(b"")
        (self.local / name).unlink()
        song_cache._pull_back(name)
        self.assertFalse((self.local / name).exists())

    def test_concurrent_sync_pull_converge(self):
        name = fname()
        for directory, byte in ((self.local, b"A"), (self.nas, b"B")):
            (directory / name).write_bytes(byte * 100_000)
            (directory / name).with_suffix(".json").write_text(
                json.dumps({
                    "sha256": hashlib.sha256(
                        byte * 100_000).hexdigest(),
                    "cached_at": 1000}))
        real_copy = song_cache._copy_verified

        def slow_copy(source, target, deadline_seconds=None,
                      fsync=False):
            time.sleep(0.3)
            return real_copy(source, target, deadline_seconds, fsync)
        with patch.object(song_cache, "_copy_verified", slow_copy):
            threads = [threading.Thread(target=fn, args=(name,))
                       for fn in (song_cache._sync_to_nas,
                                  song_cache._pull_back)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual((self.local / name).read_bytes(),
                         (self.nas / name).read_bytes())
        sidecar = json.loads(
            (self.local / name).with_suffix(".json").read_text())
        self.assertEqual(
            sidecar["sha256"],
            hashlib.sha256((self.local / name).read_bytes()).hexdigest())

    def test_sync_ok_cap_via_pull_stamps(self):
        for i in range(1100):
            song_cache._stamp_sync_ok(f"f{i}")
        self.assertLessEqual(len(song_cache._sync_ok), 1000)

    # 18 ------------------------------------------------------
    def test_prune_first_scan_not_throttled_by_zero(self):
        name = fname()
        (self.local / name).write_bytes(FLAC)
        (self.nas / name).write_bytes(FLAC)
        old = time.time() - 10000
        os.utime(self.local / name, (old, old))
        settings.song_cache_max_bytes = 1000
        song_cache._prune_last = None
        with patch.object(song_cache.time, "monotonic",
                          lambda: 10.0):
            song_cache._prune_local(force=False)
        self.assertFalse((self.local / name).exists())

    def test_prune_verifies_candidate_once(self):
        name = fname()
        (self.local / name).write_bytes(FLAC)
        old = time.time() - 10000
        os.utime(self.local / name, (old, old))
        settings.song_cache_max_bytes = 1000
        song_cache._stamp_sync_ok(name)
        calls = []
        real_verify = song_cache._same_file_verified
        with patch.object(
                song_cache, "_same_file_verified",
                lambda a, b: (calls.append(1), real_verify(a, b))[1]), \
                patch.object(song_cache, "schedule_sync",
                             lambda name: False):
            song_cache._prune_local(force=True)
        self.assertEqual(len(calls), 1)
        self.assertTrue((self.local / name).exists())  # unsynced, spared

    # 19 ------------------------------------------------------
    def test_nas_not_ready_warns_first_time(self):
        settings.song_cache_nas_dir = str(
            Path(self._tmp.name) / "missing-nas")
        messages = []
        handler = logging.Handler()
        handler.emit = lambda r: messages.append(r.getMessage())
        song_cache.log.addHandler(handler)
        try:
            self.assertFalse(song_cache._nas_ready())
        finally:
            song_cache.log.removeHandler(handler)
        self.assertTrue(messages and "NAS" in messages[0])

    def test_copy_failure_backoff_not_cleared_by_heal(self):
        name = fname()
        (self.local / name).write_bytes(FLAC)
        song_cache._mark_sync_failed("sync", name, "OSError: quota")
        self.assertFalse(song_cache.schedule_sync(name))
        self.assertTrue(song_cache._sync_backed_off("sync", name))
        # local-file-gone backoff still clears on re-landing.
        song_cache._mark_sync_failed(
            "sync", name, "local-file-gone")
        self.assertTrue(song_cache.schedule_sync(name))

    def test_deferred_backed_off_name_stays_parked_then_lands(self):
        name = fname()
        (self.local / name).write_bytes(FLAC)
        song_cache._SYNC_DEFERRED_POLL_SECONDS = 0.05
        song_cache._mark_sync_failed("sync", name, "OSError: quota")
        self.assertTrue(song_cache._defer_sync(name))
        time.sleep(0.4)
        with song_cache._lock:
            self.assertIn(name, song_cache._sync_deferred)
        self.assertFalse((self.nas / name).exists())
        # Backoff expires: feeder drains it without a play/restart.
        with song_cache._lock:
            song_cache._sync_failed[("sync", name)] = (
                time.monotonic() - 1, "OSError: quota")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline \
                and not (self.nas / name).exists():
            time.sleep(0.05)
        self.assertTrue((self.nas / name).exists())

    def test_refresh_claim_takeover_after_stuck(self):
        registry = {}
        token = song_cache._claim_refresh(registry, "k")
        self.assertIsNotNone(token)
        self.assertIsNone(song_cache._claim_refresh(registry, "k"))
        registry["k"] = time.monotonic() \
            - song_cache._REFRESH_STUCK_SECONDS - 1
        token2 = song_cache._claim_refresh(registry, "k")
        self.assertIsNotNone(token2)
        # Hung thread returning late must not clear the new claim.
        song_cache._release_refresh(registry, "k", token)
        self.assertEqual(registry.get("k"), token2)

    # 20 ------------------------------------------------------
    def test_rotated_signature_still_backed_off(self):
        key = song_cache._download_key(
            "a" * 16, "https://cdn.example/song.flac?sig=OLD&exp=1")
        with song_cache._lock:
            song_cache._download_failed[key] = \
                time.monotonic() + 600
        self.assertFalse(song_cache.schedule_download(
            "https://cdn.example/song.flac?sig=NEW&exp=2",
            "a" * 16, "wy", "1", "flac", "t", "a", 1000, "s"))

    def test_host_table_evicts_oldest_not_all(self):
        for i in range(256):
            song_cache._record_host_timeout(f"h{i}.example")
            song_cache._record_host_timeout(f"h{i}.example")
        song_cache._record_host_timeout("new.example")
        open_count = sum(
            1 for host in list(song_cache._host_breaker_until)
            if song_cache._host_breaker_open(host))
        self.assertEqual(open_count, 255)
        self.assertEqual(len(song_cache._host_timeout_failures), 256)

    def test_stamp_refresh_moves_to_newest(self):
        for i in range(1000):
            song_cache._stamp_sync_ok(f"f{i}")
        song_cache._stamp_sync_ok("f0")  # refreshed
        song_cache._stamp_sync_ok("new")
        self.assertIn("f0", song_cache._sync_ok)
        self.assertNotIn("f1", song_cache._sync_ok)


if __name__ == "__main__":
    unittest.main()
