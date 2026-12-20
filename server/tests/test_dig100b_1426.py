"""Dig100 passes 14-26: server cache/download/NAS/stream.

Each test pins one pass's finding: stream heal, symlink
verification, index invalidation generation, rest-range encoding,
ID3-tagged FLAC / exotic-container landing, priority-executor
claim semantics, sync/pull sidecar convergence, prune accounting,
NAS-alias config, deferred-sync spawn retry, same-ID alias guard,
schedule_download identity validation, shutdown/warm robustness.
"""
import json
import os
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from app import admin, audio_sources, song_cache
from app.config import settings

FLAC = b"fLaC" + b"\x00" * (400 * 1024)


def id3_wrap(payload, tag_size=2000):
    size = tag_size
    syncsafe = bytes([(size >> 21) & 0x7F, (size >> 14) & 0x7F,
                      (size >> 7) & 0x7F, size & 0x7F])
    return b"ID3\x04\x00\x00" + syncsafe + b"\x00" * tag_size + payload


class Dig100BTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.local = Path(self._tmp.name) / "cache"
        self.nas = Path(self._tmp.name) / "nas"
        self.local.mkdir(parents=True)
        self.nas.mkdir(parents=True)
        self._saved = (settings.song_cache_dir,
                       settings.song_cache_nas_dir,
                       settings.song_cache_max_bytes)
        settings.song_cache_dir = str(self.local)
        settings.song_cache_nas_dir = str(self.nas)
        settings.song_cache_max_bytes = 10 ** 12
        self._reset()

    def _reset(self):
        song_cache._invalidate_index()
        song_cache._sync_ok.clear()
        song_cache._sync_failed.clear()
        song_cache._download_failed.clear()
        song_cache._download_actual.clear()
        song_cache._nas_alias_checked.clear()
        song_cache._nas_alias_warned.clear()
        song_cache._sync_deferred.clear()

    def tearDown(self):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if not any(song_cache._pending_count(name) for name in
                       ("_download", "_sync_to_nas", "_pull_back",
                        "_alias", "_tier_alias")):
                break
            time.sleep(0.02)
        (settings.song_cache_dir, settings.song_cache_nas_dir,
         settings.song_cache_max_bytes) = self._saved
        self._reset()
        self._tmp.cleanup()

    def meta(self, **over):
        base = {"url": "https://cdn.example/song.flac",
                "digest": "a" * 16, "platform": "wy",
                "song_id": "123", "quality": "flac",
                "title": "t", "artist": "a", "duration_ms": 10000,
                "source_name": "s"}
        base.update(over)
        return base

    def download_with(self, content, **over):
        def handler(request):
            return httpx.Response(200, content=content, headers={
                "content-type": "audio/flac",
                "content-length": str(len(content))})
        transport = httpx.MockTransport(handler)
        client = httpx.Client(transport=transport)
        with patch.object(audio_sources, "_probe_http_client",
                          lambda: client), \
                patch.object(audio_sources, "validate_public_url",
                             lambda url: url):
            return song_cache._download(self.meta(**over))

    # 14: stream first-range heals sync, later ranges do not
    def test_stream_first_range_schedules_sync(self):
        name = "wy_1_flac_" + "a" * 16 + ".flac"
        (self.local / name).write_bytes(FLAC)
        song_cache._index_add(self.local, name)
        calls = []

        class Req:
            def __init__(self, range_header):
                self.headers = {"range": range_header} if range_header else {}

        url = song_cache.stream_url(name)
        from urllib.parse import parse_qs, urlsplit
        query = parse_qs(urlsplit(url).query)
        exp, sig = int(query["exp"][0]), query["sig"][0]
        with patch.object(song_cache, "schedule_sync",
                          lambda fn: calls.append(fn)):
            song_cache.stream_cached(Req("bytes=1000-"), name, exp, sig)
            self.assertEqual(calls, [])
            song_cache.stream_cached(Req("bytes=0-"), name, exp, sig)
            song_cache.stream_cached(Req(""), name, exp, sig)
        self.assertEqual(calls, [name, name])

    # 15: symlink target never verifies as synced
    def test_same_file_verified_rejects_symlink(self):
        name = "wy_1_flac_" + "a" * 16 + ".flac"
        (self.local / name).write_bytes(FLAC)
        outside = Path(self._tmp.name) / "outside.bin"
        outside.write_bytes(FLAC)
        (self.nas / name).symlink_to(outside)
        self.assertFalse(song_cache._same_file_verified(
            self.local / name, self.nas / name))
        song_cache._sync_to_nas(name)
        self.assertFalse((self.nas / name).is_symlink())
        self.assertEqual((self.nas / name).read_bytes(), FLAC)

    # 16: invalidate during index build is not resurrected
    def test_index_invalidate_generation(self):
        name = "wy_1_flac_" + "a" * 16 + ".flac"
        (self.local / name).write_bytes(FLAC)
        real_listdir = os.listdir

        def slow_listdir(path):
            names = real_listdir(path)
            song_cache._invalidate_index(self.local)
            return names

        with patch.object(song_cache.os, "listdir", slow_listdir):
            song_cache._build_index(self.local, str(self.local),
                                    time.monotonic())
        self.assertNotIn(str(self.local), song_cache._index)

    # 17: small-file rest range must refuse content-encoding
    def test_rest_range_encoded_falls_back(self):
        content = FLAC[:600 * 1024]  # under segment threshold
        seen = {"plain": 0}

        def handler(request):
            range_header = request.headers.get("range", "")
            if not range_header:
                seen["plain"] += 1
                return httpx.Response(200, content=content, headers={
                    "content-type": "audio/flac"})
            start, _, end = range_header[6:].partition("-")
            start = int(start)
            end = int(end) if end else len(content) - 1
            headers = {"content-range":
                       f"bytes {start}-{end}/{len(content)}",
                       "content-type": "audio/flac"}
            body = content[start:end + 1]
            if start > 0:
                # A genuinely gzip-encoded rest slice: ranges
                # address compressed bytes, so the download must
                # refuse it and fall back, not splice decompressed
                # bytes at compressed offsets.
                import gzip
                headers["content-encoding"] = "gzip"
                body = gzip.compress(body)
            return httpx.Response(206, content=body, headers=headers)

        client = httpx.Client(transport=httpx.MockTransport(handler))
        with patch.object(audio_sources, "_probe_http_client",
                          lambda: client), \
                patch.object(audio_sources, "validate_public_url",
                             lambda url: url):
            self.assertTrue(song_cache._download(self.meta()))
        self.assertEqual(seen["plain"], 1)  # fell back single-stream
        landed = list(self.local.glob("wy_123_flac_*.flac"))
        self.assertEqual(landed[0].read_bytes(), content)

    # 18: ID3-tagged FLAC lands as flac; exotic container refused
    def test_id3_tagged_flac_lands_flac(self):
        content = id3_wrap(FLAC)
        self.assertTrue(self.download_with(content))
        landed = list(self.local.glob("wy_123_*_*.flac"))
        self.assertEqual(len(landed), 1)
        self.assertIn("_flac_", landed[0].name)
        self.assertEqual(landed[0].read_bytes(), content)
        self.assertEqual(list(self.local.glob("*.mp3")), [])

    def test_exotic_container_mislabelled_refused(self):
        content = b"wvpk" + b"\x00" * (400 * 1024)
        self.assertFalse(self.download_with(
            content, digest="b" * 16, song_id="124"))
        self.assertEqual(
            list(self.local.glob("wy_124_*")), [])

    def test_file_magic_id3_mp3(self):
        part = self.local / "x.part"
        part.write_bytes(id3_wrap(b"\xff\xfb" + b"\x00" * 1000))
        ext, _head = song_cache._file_magic(part)
        self.assertEqual(ext, "mp3")

    # 19: queued futures stay cancellable until a worker pops
    # them (dig11-20: claim-at-submit marking broke under
    # priority reordering -- a claimed low item sat queued
    # behind a jumping high item while marked running)
    def test_priority_executor_claim_semantics(self):
        pool = song_cache._PriorityExecutor(
            max_workers=1, thread_name_prefix="test-claim")
        gate = threading.Event()
        started = threading.Event()
        order = []
        try:
            first = pool.submit(
                lambda: (started.set(), gate.wait(5),
                         order.append("first")))
            self.assertTrue(started.wait(2))
            queued = [pool.submit(
                (lambda i=i: order.append(i)), priority=10 - i)
                for i in range(5)]
            # None of the queued five may be marked running.
            for future in queued:
                self.assertTrue(future.cancel())
            gate.set()
            first.result(timeout=5)
            # Idle worker runs the next submit at once; once it
            # has popped the item, cancel refuses.
            ran = threading.Event()
            claimed = pool.submit(ran.set)
            self.assertTrue(ran.wait(2))
            self.assertFalse(claimed.cancel())
        finally:
            gate.set()
            pool.shutdown(wait=True)
        self.assertEqual(order, ["first"])
        self.assertEqual(pool._idle, 0)

    # 20: stale target sidecar dropped; missing source no backoff;
    # pull stamps sync-ok
    def test_sidecar_convergence_and_pull_stamp(self):
        name = "wy_2_flac_" + "b" * 16 + ".flac"
        (self.local / name).write_bytes(FLAC)
        (self.nas / name).write_bytes(FLAC)
        (self.nas / name).with_suffix(".json").write_text(
            json.dumps({"sha256": "deadbeef", "cached_at": 1}))
        song_cache._sync_to_nas(name)
        self.assertFalse(
            (self.nas / name).with_suffix(".json").exists())
        self.assertTrue(song_cache._same_file_verified(
            self.local / name, self.nas / name))
        # Missing source backs off, but the backoff clears as
        # soon as the file exists again (re-landing heals).
        ghost = "wy_9_flac_" + "c" * 16 + ".flac"
        song_cache._sync_to_nas(ghost)
        self.assertTrue(song_cache._sync_backed_off("sync", ghost))
        self.assertFalse(song_cache.schedule_sync(ghost))
        (self.local / ghost).write_bytes(FLAC)
        self.assertTrue(song_cache.schedule_sync(ghost))
        # Pull-back stamps sync-ok.
        name2 = "wy_3_flac_" + "d" * 16 + ".flac"
        (self.nas / name2).write_bytes(FLAC)
        song_cache._pull_back(name2)
        self.assertTrue((self.local / name2).is_file())
        self.assertIn(name2, song_cache._sync_ok)

    # 21: prune accounting ignores symlinks, sweeps empty dirs
    def test_prune_symlink_and_empty_dir(self):
        outside = Path(self._tmp.name) / "big.bin"
        outside.write_bytes(b"\x00" * (1024 * 1024))
        link = self.local / ("wy_4_flac_" + "e" * 16 + ".flac")
        link.symlink_to(outside)
        empty = self.local / ("wy_5_flac_" + "f" * 16 + ".flac")
        empty.mkdir()
        old = time.time() - 10000
        os.utime(empty, (old, old))
        settings.song_cache_max_bytes = 10
        song_cache._prune_local(force=True)
        self.assertTrue(link.is_symlink())       # operator's link kept
        self.assertTrue(outside.is_file())       # target untouched
        self.assertFalse(empty.exists())         # empty dir swept

    def test_download_onto_empty_dir_name(self):
        target = self.local / ("wy_123_flac_" + "a" * 16 + ".flac")
        target.mkdir()
        self.assertTrue(self.download_with(FLAC))
        self.assertTrue(target.is_file())

    # 22: empty NAS = local-only boots; alias rechecked on TTL;
    # admin does not double-count an aliased archive
    def test_empty_nas_config_and_admin_alias(self):
        settings.song_cache_nas_dir = ""
        from pydantic import SecretStr
        saved_secret = settings.jwt_secret
        settings.jwt_secret = SecretStr("x" * 40)
        try:
            settings.validate_runtime()  # must not raise
        finally:
            settings.jwt_secret = saved_secret
        self.assertIsNone(song_cache._nas_dir())
        settings.song_cache_nas_dir = str(self.local)
        song_cache._nas_alias_checked.clear()
        self.assertTrue(song_cache._nas_is_local_alias())
        # Operator fixes the alias; after TTL it is noticed.
        settings.song_cache_nas_dir = str(self.nas)
        key = (str(self.local), str(self.nas))
        song_cache._nas_alias_checked[key] = (
            time.monotonic() - 3600, True)
        self.assertFalse(song_cache._nas_is_local_alias())
        # Admin: aliased NAS reports unconfigured, not a copy.
        settings.song_cache_nas_dir = str(self.local)
        admin._song_cache_usage_cache.update(
            key=None, at=0.0, value=None, inflight=None)
        usage = admin.song_cache_usage(refresh=True)
        self.assertFalse(usage["nas"]["configured"])

    # 23: deferred sync spawn failure retries on next defer
    def test_deferred_sync_spawn_retry(self):
        name = "wy_6_flac_" + "1" * 16 + ".flac"
        (self.local / name).write_bytes(FLAC)
        real_thread = threading.Thread

        class Boom:
            def __init__(self, *args, **kwargs):
                pass

            def start(self):
                raise RuntimeError("no threads")

        with patch.object(song_cache.threading, "Thread", Boom):
            self.assertFalse(song_cache._defer_sync(name))
            self.assertIn(name, song_cache._sync_deferred)
        # Next defer (same parked name) spawns the feeder now.
        self.assertTrue(song_cache._defer_sync(name))
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if (self.nas / name).is_file() and \
                    not song_cache._sync_deferred:
                break
            time.sleep(0.02)
        self.assertTrue((self.nas / name).is_file())
        self.assertIs(threading.Thread, real_thread)

    # 24: missing song_id never same-ID aliases another song
    def test_missing_id_no_same_id_alias(self):
        other = self.local / ("wy_song_flac_" + "2" * 16 + ".flac")
        other.write_bytes(FLAC)
        other.with_suffix(".json").write_text(json.dumps(
            {"duration_ms": 10000, "sha256": "x"}))
        song_cache._index_add(self.local, other.name)
        content = b"fLaC" + b"\x07" * (400 * 1024)
        self.assertTrue(self.download_with(
            content, digest="3" * 16, song_id="song"))
        landed = self.local / ("wy_song_flac_" + "3" * 16 + ".flac")
        self.assertEqual(landed.read_bytes(), content)

    # 25: schedule_download identity validation + own-url shape
    def test_schedule_download_validation(self):
        url = "https://cdn.example/song.flac"
        for platform, quality, digest in (
                ("xx", "flac", "a" * 16), ("wy", "auto", "a" * 16),
                ("wy", "flac", "ZZZ"), ("wy", "999k", "a" * 16)):
            self.assertFalse(song_cache.schedule_download(
                url, digest, platform, "1", quality, "t", "a",
                10000, "s"))
        # Upstream path merely containing the cache segment is
        # not our signed URL and must not be refused for that.
        with patch.object(song_cache, "_schedule",
                          return_value=True) as schedule:
            self.assertTrue(song_cache.schedule_download(
                "https://cdn.example/v1/me/cache/song.flac",
                "a" * 16, "wy", "1", "flac", "t", "a", 10000, "s"))
            schedule.assert_called_once()
        own = song_cache.stream_url(
            "wy_1_flac_" + "a" * 16 + ".flac")
        self.assertFalse(song_cache.schedule_download(
            own, "a" * 16, "wy", "1", "flac", "t", "a", 10000, "s"))

    # 26: warm spawn failure swallowed; shutdown refuses sync park
    def test_warm_spawn_failure_and_shutdown_sync(self):
        class Boom:
            def __init__(self, *args, **kwargs):
                pass

            def start(self):
                raise RuntimeError("no threads")

        with patch.object(song_cache.threading, "Thread", Boom):
            song_cache.warm_index()  # must not raise
        song_cache._shutdown.set()
        try:
            self.assertFalse(song_cache.schedule_sync(
                "wy_1_flac_" + "a" * 16 + ".flac"))
            self.assertFalse(song_cache._defer_sync(
                "wy_1_flac_" + "a" * 16 + ".flac"))
            self.assertEqual(song_cache._sync_deferred, set())
        finally:
            song_cache._shutdown.clear()


if __name__ == "__main__":
    unittest.main()
