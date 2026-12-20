"""Dig passes 51-100 (cache/download/NAS): regression tests.

51-60 lookup/index/pick, 61-70 download validation, 71-80 NAS
sync/alias/prune, 81-100 client cache/download (Swift tests in
Dig500CacheTests.swift).
"""
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from app import admin, song_cache
from app.config import settings

FLAC = b"fLaC" + b"\x00" * 1000


def fname(digest="a" * 16, quality="flac", ext="flac", sid="1"):
    return f"wy_{sid}_{quality}_{digest}.{ext}"


class Dig500CacheTest(unittest.TestCase):
    def setUp(self):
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
        song_cache._invalidate_index()
        song_cache._ready_cache.clear()
        song_cache._sync_ok.clear()
        song_cache._sync_failed.clear()
        with song_cache._lock:
            song_cache._sync_deferred.clear()
        song_cache._nas_alias_checked.clear()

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
         settings.song_cache_max_bytes) = self._saved
        song_cache._invalidate_index()
        self._tmp.cleanup()

    def test_auto_local_flac24_not_displaced_by_nas_flac(self):
        local_name = fname(quality="flac24bit")
        nas_name = fname(quality="flac")
        (self.local / local_name).write_bytes(FLAC)
        (self.nas / nas_name).write_bytes(FLAC)
        song_cache._index_for(self.nas)
        hit = song_cache.lookup("a" * 16, "auto")
        self.assertIsNotNone(hit)
        self.assertEqual(hit[1], "local")
        self.assertEqual(hit[0]["quality"], "flac24bit")

    def test_auto_local_lossy_still_upgraded_by_nas_flac(self):
        (self.local / fname(quality="128k", ext="mp3")).write_bytes(FLAC)
        (self.nas / fname(quality="flac")).write_bytes(FLAC)
        song_cache._index_for(self.nas)
        hit = song_cache.lookup("a" * 16, "auto")
        self.assertEqual(hit[1], "nas")
        self.assertEqual(hit[0]["quality"], "flac")

    def test_magic_frame_sync_fields_validated(self):
        # Bitrate index 15 is invalid; bare sync is not MP3.
        self.assertEqual(
            song_cache._magic_ext(bytes([0xFF, 0xFB, 0xF0, 0])), "")
        self.assertEqual(
            song_cache._magic_ext(bytes([0xFF, 0xFB, 0x90, 0])), "mp3")
        self.assertEqual(
            song_cache._magic_ext(bytes([0xFF, 0xF1, 0x40, 0])), "aac")

    def test_index_pending_readd_does_not_evict_backlog(self):
        for i in range(512):
            song_cache._index_add(
                self.local, fname(digest=f"{i:016x}", sid=str(i)))
        song_cache._index_add(
            self.local, fname(digest=f"{0:016x}", sid="0"))
        pending = song_cache._index_pending[str(self.local)]
        self.assertEqual(len(pending), 512)
        self.assertIn(fname(digest=f"{0:016x}", sid="0"), pending)
        self.assertIn(fname(digest=f"{1:016x}", sid="1"), pending)

    def test_duration_compatible_float_string_and_bool(self):
        path = self.local / fname()
        path.write_bytes(FLAC)
        sidecar = self.local / (fname().rsplit(".", 1)[0] + ".json")
        sidecar.write_text(json.dumps({"duration_ms": "240000.5"}))
        self.assertFalse(song_cache._duration_compatible(path, 1000))
        self.assertTrue(song_cache._duration_compatible(path, 240000))
        sidecar.write_text(json.dumps({"duration_ms": True}))
        self.assertTrue(song_cache._duration_compatible(path, 100000))

    def test_negative_duration_is_unknown_not_a_verdict(self):
        self.assertEqual(
            song_cache._actual_quality("flac", "mp3", b"", 1_000_000, -1000),
            "320k")
        self.assertEqual(
            song_cache._actual_quality("320k", "mp3", b"", 1_000_000, 0),
            "320k")

    def test_alias_does_not_clobber_newer_target(self):
        source = self.local / fname(digest="b" * 16, sid="2")
        target = self.local / fname(digest="c" * 16, sid="2")
        source.write_bytes(b"OLD" * 100)
        target.write_bytes(b"NEW" * 100)
        for path, at, sha in ((source, 100, "a" * 64),
                              (target, 200, "b" * 64)):
            path.with_suffix(".json").write_text(
                json.dumps({"cached_at": at, "sha256": sha}))
        song_cache._alias({
            "platform": "wy", "song_id": "2", "quality": "flac",
            "digest": "c" * 16, "ext": "flac",
            "filename": source.name, "from_digest": "b" * 16})
        self.assertEqual(target.read_bytes()[:3], b"NEW")

    def test_prune_spares_file_replaced_during_verify(self):
        settings.song_cache_max_bytes = 10
        victim = self.local / fname(digest="d" * 16, sid="3")
        victim.write_bytes(b"V" * 1000)
        (self.nas / victim.name).write_bytes(b"V" * 1000)
        old = time.time() - 10000
        os.utime(victim, (old, old))
        original = song_cache._same_file_verified

        def replace_mid_verify(a, b):
            result = original(a, b)
            fresh = self.local / "fresh.part"
            fresh.write_bytes(b"N" * 1000)
            os.replace(fresh, victim)
            return result

        with patch.object(song_cache, "_same_file_verified",
                          replace_mid_verify):
            song_cache._prune_local(force=True)
        self.assertTrue(victim.exists())
        self.assertEqual(victim.read_bytes()[:1], b"N")

    def test_same_file_verified_sha_case_insensitive(self):
        a = self.local / "a.flac"
        b = self.local / "b.flac"
        a.write_bytes(b"1234")
        b.write_bytes(b"1234")
        (self.local / "a.json").write_text(
            json.dumps({"sha256": "AB" * 32}))
        (self.local / "b.json").write_text(
            json.dumps({"sha256": "ab" * 32}))
        self.assertTrue(song_cache._same_file_verified(a, b))

    def test_admin_scan_ignores_zero_byte_songs(self):
        (self.local / fname()).write_bytes(b"")
        (self.local / fname(digest="b" * 16, sid="2")).write_bytes(FLAC)
        usage = admin._scan_song_cache_dir(str(self.local))
        self.assertEqual(usage["files"], 1)
        self.assertEqual(usage["bytes"], len(FLAC))


if __name__ == "__main__":
    unittest.main()
