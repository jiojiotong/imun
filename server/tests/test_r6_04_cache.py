"""Deep audit round 6, passes 16-20 (song cache).

16 prefetch/foreground download-queue contention variants,
17 download/cache vs quality-switch combinations,
18 NAS sync combinations (offline/read-only/full/backlog/
   version conflict/prune races),
19 same song under official vs source-only track IDs,
20 cache-key identity variants (re-verification probes).
"""
import errno
import hashlib
import json
import os
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from app import audio_sources, song_cache
from app import resolve as R
from app.config import settings

AUDIO = b"fLaC" + b"\x00" * (400 * 1024)
SMALL = b"fLaC" + b"\x01" * 100000
SMALL2 = b"fLaC" + b"\x02" * 100000


def req(**kw):
    data = dict(title="晴天", artists=["周杰伦"], duration_ms=269000,
                platform="wy", platform_id="1")
    data.update(kw)
    return R.ResolveRequest(**data)


class Round6CacheTest(unittest.TestCase):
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
        with song_cache._lock:
            song_cache._sync_deferred.clear()
        song_cache._download_failed.clear()
        song_cache._download_actual.clear()
        song_cache._nas_alias_checked.clear()
        song_cache._nas_alias_warned.clear()

    def tearDown(self):
        # Let async cache work finish before the temp dirs go.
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

    def wait_for(self, predicate, what, timeout=10):
        deadline = time.monotonic() + timeout
        while not predicate():
            self.assertLess(time.monotonic(), deadline,
                            f"timed out: {what}")
            time.sleep(0.02)

    def write_song(self, directory, name, data=SMALL, sidecar=None):
        path = directory / name
        path.write_bytes(data)
        if sidecar is not None:
            path.with_suffix(".json").write_text(
                json.dumps(sidecar), encoding="utf-8")
        song_cache._invalidate_index()
        return path

    def mock_download(self, content=AUDIO, status=200):
        calls = {"count": 0}

        def handler(request):
            calls["count"] += 1
            return httpx.Response(
                status, content=content,
                headers={"content-type": "audio/flac",
                         "content-length": str(len(content))})

        client = httpx.Client(
            transport=httpx.MockTransport(handler),
            follow_redirects=False)
        return calls, patch.multiple(
            audio_sources,
            validate_public_url=lambda url: url,
            _probe_http_client=lambda: client)

    def download_meta(self, **kw):
        meta = {"url": "https://cdn.example/song.flac",
                "digest": "b" * 16, "platform": "wy",
                "song_id": "123", "quality": "flac",
                "title": "测试歌", "artist": "甲",
                "duration_ms": 20000, "source_name": "src"}
        meta.update(kw)
        return meta

    # -- pass 16: prefetch vs foreground download queue ---------

    def test_cancel_queued_downloads_keeps_running_and_kept(self):
        gate = threading.Event()
        ran = []
        started = []

        def blocking(meta):
            started.append(meta["digest"])
            gate.wait(10)
            ran.append(meta["digest"])

        blocking.__name__ = "_download"
        # 4 workers busy, 3 queued behind them. Wait until the
        # four are actually running: queued-but-not-popped items
        # are cancellable by design (dig11-20), so cancelling
        # before the workers pop them would take those too.
        for i in range(7):
            self.assertTrue(song_cache._schedule(
                blocking, {"digest": f"{i:016x}", "quality": "flac"},
                executor=song_cache._download_executor,
                max_pending=song_cache._MAX_PENDING_DOWNLOADS))
        self.wait_for(lambda: len(started) == 4, "4 downloads running")
        # Window slid: keep only digest 5 of the queued three.
        cancelled = song_cache.cancel_queued_downloads({f"{5:016x}"})
        self.assertEqual(cancelled, 2)
        gate.set()
        self.wait_for(
            lambda: song_cache._pending_count("_download") == 0,
            "download drain")
        self.assertIn(f"{5:016x}", ran)
        self.assertNotIn(f"{4:016x}", ran)
        self.assertNotIn(f"{6:016x}", ran)
        self.assertEqual(len(ran), 5)  # 4 running + 1 kept

    def test_stale_queued_download_dropped_without_backoff(self):
        ran = []

        def record(meta):
            ran.append(meta["digest"])

        record.__name__ = "_download"
        with patch.object(song_cache,
                          "_DOWNLOAD_QUEUE_STALE_SECONDS", -1):
            self.assertTrue(song_cache._schedule(
                record, {"digest": "a" * 16, "quality": "flac"},
                executor=song_cache._download_executor,
                max_pending=song_cache._MAX_PENDING_DOWNLOADS))
            self.wait_for(
                lambda: song_cache._pending_count("_download") == 0,
                "stale drop")
        self.assertEqual(ran, [])
        # No failure backoff: re-ensuring is immediate.
        self.assertEqual(song_cache._download_failed, {})

    def test_stale_part_swept_at_600s_fresh_kept(self):
        old_part = self.local / "wy_x_flac_aaaaaaaaaaaaaaaa.12345678.part"
        fresh_part = self.local / "wy_y_flac_bbbbbbbbbbbbbbbb.12345678.part"
        old_part.write_bytes(SMALL)
        fresh_part.write_bytes(SMALL)
        aged = time.time() - 700
        os.utime(old_part, (aged, aged))
        settings.song_cache_max_bytes = 0  # no cap; sweep still runs
        song_cache._prune_local()
        self.assertFalse(old_part.exists())
        self.assertTrue(fresh_part.exists())

    def test_low_free_space_prunes_before_download(self):
        # Cache filled the disk: prune must run before the fetch,
        # not only after a landing that can now never happen.
        name = "wy_old_flac_aaaaaaaaaaaaaaaa.flac"
        old = self.write_song(self.local, name, AUDIO)
        self.write_song(self.nas, name, AUDIO)
        aged = time.time() - 7200
        os.utime(old, (aged, aged))
        settings.song_cache_max_bytes = 1
        calls, mock = self.mock_download(status=500)
        with mock, patch.object(
                song_cache.shutil, "disk_usage",
                lambda path: SimpleNamespace(free=1024)):
            self.assertFalse(song_cache._download(
                self.download_meta()))
        self.assertEqual(calls["count"], 1)
        self.assertFalse(old.exists(), "pre-download prune did not run")
        self.assertTrue((self.nas / name).exists())

    def test_enospc_download_no_backoff_and_prunes(self):
        def full(url):
            raise OSError(errno.ENOSPC, "No space left on device")

        with patch.object(audio_sources, "validate_public_url", full), \
                patch.object(song_cache, "_prune_local") as prune:
            self.assertFalse(song_cache._download(
                self.download_meta()))
        prune.assert_called_with(force=True)
        self.assertEqual(song_cache._download_failed, {})

    # -- pass 17: quality-switch combinations -------------------

    def test_explicit_320_serves_flac_only_file_via_alias(self):
        digest = "a" * 16
        name = f"wy_123_flac_{digest}.flac"
        source = self.write_song(
            self.local, name, SMALL,
            {"quality": "flac", "duration_ms": 20000,
             "sha256": hashlib.sha256(SMALL).hexdigest()})
        hit = song_cache.lookup(digest, "320k")
        self.assertIsNotNone(hit, "explicit 320k pinned by flac file")
        info, where = hit
        self.assertEqual(where, "local")
        self.assertEqual(info["quality"], "320k")
        alias = self.local / f"wy_123_320k_{digest}.flac"
        self.assertTrue(alias.is_file())
        self.assertEqual(os.stat(alias).st_ino,
                         os.stat(source).st_ino)
        sidecar = json.loads(
            alias.with_suffix(".json").read_text(encoding="utf-8"))
        self.assertEqual(sidecar["quality"], "320k")

    def test_explicit_flac_prefers_alias_over_low_copy(self):
        digest = "a" * 16
        self.write_song(self.local, f"wy_123_320k_{digest}.mp3",
                        SMALL)
        self.write_song(self.local, f"wy_123_flac24bit_{digest}.flac",
                        SMALL2)
        hit = song_cache.lookup(digest, "flac")
        self.assertIsNotNone(hit)
        self.assertEqual(hit[0]["quality"], "flac")
        self.assertTrue(
            (self.local / f"wy_123_flac_{digest}.flac").is_file())

    def test_existing_claimed_tier_file_never_overwritten(self):
        digest = "a" * 16
        low = self.write_song(
            self.local, f"wy_123_320k_{digest}.mp3", SMALL)
        self.write_song(self.local, f"wy_123_flac_{digest}.flac",
                        SMALL2)
        hit = song_cache.lookup(digest, "320k")
        self.assertEqual(hit[0]["filename"], low.name)
        self.assertEqual(low.read_bytes(), SMALL)

    def test_claimed_320_actual_flac_lands_claimed_alias(self):
        calls, mock = self.mock_download()
        with mock:
            self.assertTrue(song_cache._download(
                self.download_meta(quality="320k")))
        digest = "b" * 16
        self.assertTrue(
            (self.local / f"wy_123_flac_{digest}.flac").is_file())
        self.assertTrue(
            (self.local / f"wy_123_320k_{digest}.flac").is_file())
        hit = song_cache.lookup(digest, "320k")
        self.assertEqual(hit[0]["quality"], "320k")
        hit = song_cache.lookup(digest, "auto")
        self.assertEqual(hit[0]["quality"], "flac")

    # -- pass 18: NAS combinations ------------------------------

    def test_readonly_nas_still_serves_and_pulls_back(self):
        digest = "a" * 16
        name = f"wy_123_flac_{digest}.flac"
        self.write_song(self.nas, name, SMALL)
        real_access = os.access

        def fake_access(path, mode):
            if str(path) == str(self.nas) and mode & os.W_OK:
                return False
            return real_access(path, mode)

        with patch.object(song_cache.os, "access", fake_access):
            song_cache._ready_cache.clear()
            self.assertFalse(song_cache._nas_ready())
            self.assertTrue(song_cache._nas_readable())
            hit = song_cache.lookup(digest, "auto")
            self.assertIsNotNone(hit, "read-only NAS archive invisible")
            self.assertEqual(hit[1], "nas")
            # Sync refuses cleanly instead of queueing to fail.
            self.assertFalse(song_cache.schedule_sync(name))
            self.assertEqual(song_cache._sync_failed, {})
            self.wait_for(lambda: (self.local / name).is_file(),
                          "pull-back from read-only NAS")

    def test_sync_queue_full_defers_instead_of_dropping(self):
        gate = threading.Event()
        ran = []

        def blocking_sync(filename):
            gate.wait(10)
            ran.append(filename)

        blocking_sync.__name__ = "_sync_to_nas"
        with patch.object(song_cache, "_sync_to_nas", blocking_sync), \
                patch.object(song_cache, "_MAX_PENDING_SYNCS", 1), \
                patch.object(song_cache,
                             "_SYNC_DEFERRED_POLL_SECONDS", 0.05):
            self.assertTrue(song_cache.schedule_sync("one.flac"))
            self.assertTrue(song_cache.schedule_sync("two.flac"))
            self.assertIn("two.flac", song_cache._sync_deferred)
            gate.set()
            self.wait_for(lambda: "two.flac" in ran,
                          "deferred sync drains")
            self.wait_for(lambda: not song_cache._sync_deferred,
                          "deferred set empty")
        self.assertIn("one.flac", ran)

    def test_sync_keeps_newer_nas_copy_and_converges_local(self):
        name = "wy_123_flac_aaaaaaaaaaaaaaaa.flac"
        self.write_song(self.local, name, SMALL, {
            "cached_at": 100,
            "sha256": hashlib.sha256(SMALL).hexdigest()})
        self.write_song(self.nas, name, SMALL2, {
            "cached_at": 200,
            "sha256": hashlib.sha256(SMALL2).hexdigest()})
        song_cache._sync_to_nas(name)
        self.assertEqual((self.nas / name).read_bytes(), SMALL2)
        self.wait_for(
            lambda: (self.local / name).read_bytes() == SMALL2,
            "local converges to newer NAS copy")

    def test_pull_keeps_newer_local_copy_and_converges_nas(self):
        name = "wy_123_flac_aaaaaaaaaaaaaaaa.flac"
        self.write_song(self.local, name, SMALL, {
            "cached_at": 200,
            "sha256": hashlib.sha256(SMALL).hexdigest()})
        self.write_song(self.nas, name, SMALL2, {
            "cached_at": 100,
            "sha256": hashlib.sha256(SMALL2).hexdigest()})
        song_cache._pull_back(name)
        self.assertEqual((self.local / name).read_bytes(), SMALL)
        self.wait_for(
            lambda: (self.nas / name).read_bytes() == SMALL,
            "NAS converges to newer local copy")

    def test_prune_spares_last_copy_when_nas_file_removed(self):
        name = "wy_123_flac_aaaaaaaaaaaaaaaa.flac"
        local_file = self.write_song(self.local, name, AUDIO)
        aged = time.time() - 7200
        os.utime(local_file, (aged, aged))
        settings.song_cache_max_bytes = 1
        # Fresh sync-ok stamp, but the archive file is gone.
        song_cache._sync_ok[name] = time.monotonic()
        song_cache._prune_local()
        self.assertTrue(local_file.exists(),
                        "prune deleted last copy on a stale stamp")
        self.wait_for(lambda: (self.nas / name).is_file(),
                      "heal sync re-archives")

    def test_startup_sweeps_stale_nas_part(self):
        old_part = self.nas / "wy_x_flac_aaaaaaaaaaaaaaaa.12345678.part"
        fresh_part = self.nas / "wy_y_flac_bbbbbbbbbbbbbbbb.12345678.part"
        old_part.write_bytes(SMALL)
        fresh_part.write_bytes(SMALL)
        aged = time.time() - 700
        os.utime(old_part, (aged, aged))
        song_cache.sync_missing_to_nas()
        self.assertFalse(old_part.exists())
        self.assertTrue(fresh_part.exists())

    # -- pass 19: official vs source-only track IDs -------------

    def test_digest_unified_when_artists_present(self):
        official = req(platform="qs", platform_id="official-1")
        source_only = req(platform="kw", platform_id="MUSIC_999")
        self.assertEqual(R._song_digest(official),
                         R._song_digest(source_only))
        # Artist missing on both sides: carried IDs split it.
        bare_official = req(artists=[], platform="wy",
                            platform_id="123")
        bare_source = req(artists=[], platform="kw",
                          platform_id="MUSIC_123")
        self.assertNotEqual(R._song_digest(bare_official),
                            R._song_digest(bare_source))

    def test_same_platform_id_aliases_across_digests_no_fetch(self):
        digest_a, digest_b = "a" * 16, "b" * 16
        source = self.write_song(
            self.local, f"wy_123_flac_{digest_a}.flac", SMALL,
            {"duration_ms": 20000})
        with patch.object(
                audio_sources, "validate_public_url",
                side_effect=AssertionError("must not fetch")):
            self.assertTrue(song_cache._download(
                self.download_meta(digest=digest_b)))
        alias = self.local / f"wy_123_flac_{digest_b}.flac"
        self.assertTrue(alias.is_file())
        self.assertEqual(os.stat(alias).st_ino,
                         os.stat(source).st_ino)
        self.assertIsNotNone(song_cache.lookup(digest_b, "auto"))

    def test_landing_unifies_lower_tier_other_digest(self):
        digest_a, digest_b = "a" * 16, "b" * 16
        self.write_song(self.local, f"wy_124_128k_{digest_a}.mp3",
                        SMALL, {"duration_ms": 20000})
        calls, mock = self.mock_download()
        with mock:
            self.assertTrue(song_cache._download(self.download_meta(
                digest=digest_b, song_id="124")))
        self.assertEqual(calls["count"], 1)
        self.wait_for(
            lambda: (self.local
                     / f"wy_124_flac_{digest_a}.flac").is_file(),
            "fresh file aliased to the other identity digest")

    def test_same_id_far_duration_not_aliased(self):
        digest_a, digest_b = "a" * 16, "b" * 16
        source = self.write_song(
            self.local, f"wy_123_flac_{digest_a}.flac", SMALL,
            {"duration_ms": 300000})
        calls, mock = self.mock_download()
        with mock:
            self.assertTrue(song_cache._download(
                self.download_meta(digest=digest_b)))
        self.assertEqual(calls["count"], 1, "far-duration take aliased")
        landed = self.local / f"wy_123_flac_{digest_b}.flac"
        self.assertTrue(landed.is_file())
        self.assertNotEqual(os.stat(landed).st_ino,
                            os.stat(source).st_ino)

    # -- pass 20: identity variants (re-verification) -----------

    def test_live_bracket_positions_unified(self):
        studio = R._identity_key(req(), include_duration=False)
        live = R._identity_key(req(title="晴天 (Live)"),
                               include_duration=False)
        for title in ("晴天 Live", "(Live) 晴天", "晴天（现场版）",
                      "晴天 现场版", "晴天现场版"):
            self.assertEqual(
                R._identity_key(req(title=title),
                                include_duration=False), live, title)
        self.assertNotEqual(live, studio)

    def test_feat_billing_order_unified_diff_singer_split(self):
        duet = R._identity_key(
            req(artists=["周杰伦", "蔡依林"]), include_duration=False)
        for artists in (["蔡依林", "周杰伦"], ["周杰伦 feat. 蔡依林"],
                        ["周杰伦 / 蔡依林"]):
            self.assertEqual(
                R._identity_key(req(artists=artists),
                                include_duration=False), duet, artists)
        self.assertNotEqual(
            R._identity_key(req(artists=["林俊杰"]),
                            include_duration=False),
            R._identity_key(req(), include_duration=False))

    def test_traditional_covered_chars_unified(self):
        self.assertEqual(
            R._identity_key(req(artists=["周杰倫"]),
                            include_duration=False),
            R._identity_key(req(), include_duration=False))

    # Cross-file (resolve.py identity key): fixed in the round-6
    # coordinator integration (title feat guests, English version
    # markers, t2s additions, live prefix, remaster year).
    def test_feat_in_title_not_studio(self):
        self.assertNotEqual(
            R._identity_key(req(title="晴天 (feat. 蔡依林)"),
                            include_duration=False),
            R._identity_key(req(), include_duration=False))

    def test_english_version_markers_not_studio(self):
        studio = R._identity_key(req(), include_duration=False)
        for title in ("晴天 (Piano Version)",
                      "晴天 (Guitar Version)",
                      "晴天 (Orchestral Version)",
                      "晴天 (Karaoke Version)",
                      "晴天 (Female Version)",
                      "晴天 (Cantonese Version)",
                      "晴天 (A Cappella)",
                      "晴天 (Backing Track)"):
            self.assertNotEqual(
                R._identity_key(req(title=title),
                                include_duration=False),
                studio, title)

    def test_traditional_uncovered_chars_unified(self):
        for trad, simp in (("張學友", "张学友"), ("李榮浩", "李荣浩")):
            self.assertEqual(
                R._identity_key(req(title="吻别", artists=[trad]),
                                include_duration=False),
                R._identity_key(req(title="吻别", artists=[simp]),
                                include_duration=False), trad)
        self.assertEqual(
            R._identity_key(req(title="讓我歡喜讓我憂"),
                            include_duration=False),
            R._identity_key(req(title="让我欢喜让我忧"),
                            include_duration=False))

    def test_live_cn_front_unified(self):
        self.assertEqual(
            R._identity_key(req(title="现场版 晴天"),
                            include_duration=False),
            R._identity_key(req(title="晴天（现场版）"),
                            include_duration=False))

    def test_remaster_year_split(self):
        self.assertNotEqual(
            R._identity_key(req(title="晴天 (Remastered 2024)"),
                            include_duration=False),
            R._identity_key(req(title="晴天 (Remastered 2011)"),
                            include_duration=False))


if __name__ == "__main__":
    unittest.main()
