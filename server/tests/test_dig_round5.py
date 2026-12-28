"""Dig round 5 fixes: identity wrong-take, playlist shell,
degraded cache overwrite, anonymous refresh, async update
check, bench reload, download classes, size/ext facts,
familiar soft stop."""
import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
_tmp = tempfile.mkdtemp(prefix="imun-dig-r5-test-")
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_tmp}/t.db")
os.environ.setdefault("JWT_SECRET", "x" * 44)
os.environ.setdefault("SONG_CACHE_DIR", f"{_tmp}/cache")
os.environ.setdefault("SONG_CACHE_NAS_DIR", f"{_tmp}/nas")

from app import catalog, resolve as R, song_cache  # noqa: E402
from app import source_updates  # noqa: E402


def req(title="光年之外", artists=("G.E.M. 邓紫棋",), dur=235505):
    return R.ResolveRequest(title=title, artists=list(artists),
                            duration_ms=dur)


class IdentityWrongTakeTest(unittest.TestCase):
    def test_hot_love_version_guest_far_duration_rejected(self):
        # Production evidence: 235.5s studio request picked the
        # 217.5s 热爱版 with guest 艾热 and filed it under the
        # studio digest.
        hit = {"name": "光年之外 (热爱版)",
               "singer": "G.E.M. 邓紫棋、艾热",
               "duration_ms": 217489}
        self.assertFalse(R._identity_acceptable(req(), hit))
        self.assertFalse(R._identity_cacheable(req(), hit))

    def test_unknown_version_suffix_alone_far_rejected(self):
        hit = {"name": "光年之外 (热爱版)",
               "singer": "G.E.M. 邓紫棋",
               "duration_ms": 217489}
        self.assertFalse(R._identity_acceptable(req(), hit))

    def test_guest_alone_far_rejected(self):
        hit = {"name": "光年之外",
               "singer": "G.E.M. 邓紫棋、艾热",
               "duration_ms": 217489}
        self.assertFalse(R._identity_acceptable(req(), hit))

    def test_close_duration_claim_plus_guest_rejected(self):
        # kw search metadata claimed a close duration for the
        # 热爱版 hit in production; claim+guest together reject
        # regardless of the claimed duration.
        hit = {"name": "光年之外 (热爱版)",
               "singer": "G.E.M. 邓紫棋、艾热",
               "duration_ms": 234000}
        self.assertFalse(R._identity_acceptable(req(), hit))
        self.assertFalse(R._identity_cacheable(req(), hit))

    def test_close_duration_claim_alone_serves_uncached(self):
        hit = {"name": "光年之外 (热爱版)",
               "singer": "G.E.M. 邓紫棋",
               "duration_ms": 234000}
        self.assertTrue(R._identity_acceptable(req(), hit))
        # But an unknown version claim never 24h-caches.
        self.assertFalse(R._identity_cacheable(req(), hit))

    def test_far_duration_plain_studio_acceptable_not_cacheable(self):
        hit = {"name": "光年之外", "singer": "G.E.M. 邓紫棋",
               "duration_ms": 217489}
        self.assertTrue(R._identity_acceptable(req(), hit))
        self.assertFalse(R._identity_cacheable(req(), hit))


class ActualDurationTest(unittest.TestCase):
    def _write(self, name, data):
        path = os.path.join(_tmp, name)
        with open(path, "wb") as fh:
            fh.write(data)
        return path

    def test_flac_streaminfo(self):
        info = bytearray(34)
        rate, samples = 44100, 9591257  # 217.489s, the wrong take
        info[10:13] = (rate << 4).to_bytes(3, "big")
        info[13:18] = samples.to_bytes(5, "big")
        data = b"fLaC" + bytes([0, 0, 0, 34]) + bytes(info) + b"\0" * 64
        path = self._write("a.flac", data)
        self.assertEqual(
            song_cache._actual_duration_ms(path, "flac", len(data)),
            217488)  # floor of 9591257/44100 s

    def test_mp3_frame_walk(self):
        # MPEG1 Layer III 128k 44100: frame 417 bytes, 1152 samples.
        frame = bytes([0xFF, 0xFB, 0x90, 0x00]) + b"\0" * 413
        data = frame * 100
        path = self._write("a.mp3", data)
        self.assertEqual(
            song_cache._actual_duration_ms(path, "mp3", len(data)),
            int(100 * 1152 * 1000 / 44100))

    def test_unknown_is_zero(self):
        path = self._write("a.flac2", b"junk" * 32)
        self.assertEqual(
            song_cache._actual_duration_ms(path, "flac", 128), 0)


class PlaylistShellTest(unittest.IsolatedAsyncioTestCase):
    async def test_zero_track_shell_is_degraded(self):
        from app import account_qishui
        from app.provider_qishui import QishuiCatalog
        cat = QishuiCatalog.__new__(QishuiCatalog)
        cat._check_account_flag = lambda: None
        from collections import OrderedDict
        cat._songs = OrderedDict()

        async def fake_read(url, params=None):
            return {"playlist": {"id": "123", "title": "壳歌单",
                                 "count_tracks": 0},
                    "media_resources": [], "has_more": False}
        cat._read = fake_read

        async def no_account(*a, **k):
            return None
        with patch.object(account_qishui, "playlist_detail",
                          no_account), \
                patch.object(account_qishui, "account_identity",
                             lambda: None), \
                patch.object(account_qishui, "STATE",
                             Path("/nonexistent-r5-state")):
            detail, degraded = await cat.playlist_with_status("123")
        self.assertEqual(detail.items, [])
        self.assertTrue(degraded)


class DegradedCacheTest(unittest.IsolatedAsyncioTestCase):
    async def test_degraded_does_not_overwrite_healthy(self):
        key = ("r5test", "shelf")

        async def healthy():
            return (["a", "b"], False)

        async def degraded():
            return ([], True)

        first = await catalog._cached(key, 600, healthy)
        self.assertEqual(first, (["a", "b"], False))
        # Age the entry past the refresh cooldown, keep it
        # unexpired, then refresh into a degraded result.
        for cache_key, entry in list(catalog._cache.items()):
            if cache_key[1:] == key:
                catalog._cache[cache_key] = (
                    entry[0], entry[1], time.monotonic() - 60)
        second = await catalog._cached(key, 600, degraded,
                                       refresh=True)
        self.assertEqual(second, (["a", "b"], False))


class AnonymousRefreshTest(unittest.TestCase):
    def test_refresh_logged_in_only(self):
        self.assertFalse(catalog._effective_refresh(True, None))
        self.assertFalse(catalog._effective_refresh(False, None))
        user = SimpleNamespace(id=7)
        self.assertTrue(catalog._effective_refresh(True, user))
        self.assertFalse(catalog._effective_refresh(False, user))


class AsyncUpdateCheckTest(unittest.IsolatedAsyncioTestCase):
    async def test_start_returns_immediately_and_polls(self):
        async def slow_check(manual=True):
            await asyncio.sleep(0.3)
            return {"running": False,
                    "results": [{"id": 1, "status": "ok"}]}
        with patch.object(source_updates, "check_all", slow_check):
            started = time.monotonic()
            status = source_updates.start_manual_check()
            elapsed = time.monotonic() - started
            self.assertTrue(status["started"])
            self.assertTrue(status["running"])
            self.assertLess(elapsed, 0.1)
            again = source_updates.start_manual_check()
            self.assertFalse(again["started"])
            await source_updates._manual_task
        final = source_updates.manual_check_status()
        self.assertFalse(final["running"])
        self.assertEqual(final["results"],
                         [{"id": 1, "status": "ok"}])
        self.assertIsNotNone(final["finished_at"])


class BenchReloadTest(unittest.TestCase):
    def test_mtime_reload_merges_maintenance(self):
        R._load_bench()
        path = R._bench_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "saved_at": time.time(),
                   "maintenance": [[999001, "hashx", "-",
                                    time.time() + 3600]]}
        path.write_text(json.dumps(payload))
        future = time.time() + 2
        os.utime(path, (future, future))
        R._bench_mtime_checked_at = 0.0
        try:
            R._load_bench()
            self.assertTrue(R._maintenance_benched(
                {"id": 999001, "script_hash": "hashx"}))
        finally:
            with R._dead_lock:
                R._maintenance_until.pop((999001, "hashx"), None)


class DownloadClassTest(unittest.TestCase):
    def test_three_classes(self):
        self.assertEqual(song_cache._download_class({}), "next")
        self.assertEqual(
            song_cache._download_class({"_priority": 0.3}), "next")
        self.assertEqual(
            song_cache._download_class({"_priority": 5.3}), "head")
        self.assertEqual(
            song_cache._download_class({"_priority": 10}),
            "upgrade")
        self.assertLess(song_cache.DOWNLOAD_PRIORITY_NEXT,
                        song_cache.DOWNLOAD_PRIORITY_HEAD)
        self.assertLess(song_cache.DOWNLOAD_PRIORITY_HEAD,
                        song_cache.DOWNLOAD_PRIORITY_UPGRADE)


class ProbeFactsTest(unittest.TestCase):
    def test_stamp_size_and_ext(self):
        cand = R._Candidate.__new__(R._Candidate)
        cand.size_bytes = None
        cand.ext = ""
        R._stamp_probe_facts(
            cand, {"total": 26507192,
                   "content_type": "audio/flac"},
            "https://cdn.example/x.bin")
        self.assertEqual(cand.size_bytes, 26507192)
        self.assertEqual(cand.ext, "flac")

    def test_implausible_total_not_stamped(self):
        cand = R._Candidate.__new__(R._Candidate)
        cand.size_bytes = None
        cand.ext = ""
        R._stamp_probe_facts(
            cand, {"total": 10 ** 12, "content_type": "text/html"},
            "https://cdn.example/x.mp3?sig=1")
        self.assertIsNone(cand.size_bytes)
        self.assertEqual(cand.ext, "mp3")


class FamiliarSoftStopTest(unittest.TestCase):
    def test_widened_single_draw(self):
        from app.provider_qishui import QishuiCatalog
        cat = QishuiCatalog.__new__(QishuiCatalog)
        now = time.monotonic()
        self.assertTrue(cat._feed_soft_stop(3, now - 2.0))
        self.assertTrue(cat._feed_soft_stop(5, now - 2.0))
        self.assertFalse(cat._feed_soft_stop(2, now - 2.0))
        self.assertFalse(cat._feed_soft_stop(3, now))
        self.assertTrue(cat._feed_soft_stop(6, now))


if __name__ == "__main__":
    unittest.main()
