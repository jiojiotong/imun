"""Dig100 new round passes 11-20: cache/download/NAS/song_cache.

Each test pins one pass's finding: response-context close,
explicit-tier NAS-better rank, ID3-only poison, styp/WAV24
container classification, read-only local cache, first-landing
overwrite race, sync-ok stamp on newer archive, copy onto an
empty directory, startup sync deferral while NAS is down, and
pull-back ENOSPC prune/retry.
"""
import errno
import hashlib
import json
import os
import struct
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from app import audio_sources, song_cache
from app.config import settings

FLAC = b"fLaC" + b"\x00" * (400 * 1024)


class Dig100B1120Test(unittest.TestCase):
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
        self._reset()

    def _reset(self):
        song_cache._invalidate_index()
        song_cache._sync_ok.clear()
        song_cache._sync_failed.clear()
        song_cache._download_failed.clear()
        song_cache._download_actual.clear()
        song_cache._nas_alias_checked.clear()
        song_cache._nas_alias_warned.clear()
        with song_cache._lock:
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
        client = httpx.Client(
            transport=httpx.MockTransport(handler))
        with patch.object(audio_sources, "_probe_http_client",
                          lambda: client), \
                patch.object(audio_sources, "validate_public_url",
                             lambda url: url):
            return song_cache._download(self.meta(**over))

    def wait_for(self, predicate, what, timeout=15):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.05)
        self.fail(f"timed out waiting for {what}")

    # 11: close_ctx recursed into itself; no response context
    # was ever exited (connections leaked on every download).
    def test_download_closes_response_contexts(self):
        exited = []

        class Resp:
            def __init__(self, status, body=b""):
                self.status_code = status
                self.headers = {"content-type": "audio/flac",
                                "content-length": str(len(body))}
                self._body = body

            def iter_bytes(self, _size):
                yield self._body

        class Ctx:
            def __init__(self, resp):
                self._resp = resp

            def __enter__(self):
                return self._resp

            def __exit__(self, *exc):
                exited.append(self._resp.status_code)
                return False

        class Client:
            def stream(self, _method, _url, headers=None,
                       timeout=None):
                if headers and headers.get("Range"):
                    return Ctx(Resp(403))  # Range refused
                return Ctx(Resp(200, FLAC))

        with patch.object(audio_sources, "_probe_http_client",
                          lambda: Client()), \
                patch.object(audio_sources, "validate_public_url",
                             lambda url: url):
            self.assertTrue(song_cache._download(self.meta()))
        self.assertEqual(exited, [403, 200])

    # 12: NAS-better used the auto rank for explicit tiers.
    def test_nas_better_explicit_tier_rank(self):
        digest = "a" * 16
        (self.local / f"wy_1_flac_{digest}.flac").write_bytes(FLAC)
        (self.nas / f"wy_1_flac24bit_{digest}.flac").write_bytes(
            FLAC + b"\x00" * 1000)
        song_cache._index_for(self.local)
        song_cache._index_for(self.nas)
        hit = song_cache.lookup(digest, "flac24bit")
        self.assertEqual((hit[0]["quality"], hit[1]),
                         ("flac24bit", "nas"))
        # Reverse: local exact tier must not be downgraded to
        # the archive's lower tier.
        (self.local / f"wy_1_flac24bit_{digest}.flac").write_bytes(
            FLAC + b"\x00" * 2000)
        (self.nas / f"wy_1_flac_{digest}.flac").write_bytes(FLAC)
        song_cache._invalidate_index()
        song_cache._index_for(self.local)
        song_cache._index_for(self.nas)
        hit = song_cache.lookup(digest, "flac24bit")
        self.assertEqual((hit[0]["quality"], hit[1]),
                         ("flac24bit", "local"))
        # Auto keeps its flac-over-flac24bit preference.
        (self.local / f"wy_1_flac_{digest}.flac").unlink()
        song_cache._invalidate_index()
        song_cache._index_for(self.local)
        song_cache._index_for(self.nas)
        hit = song_cache.lookup(digest, "auto")
        self.assertEqual((hit[0]["quality"], hit[1]),
                         ("flac", "nas"))

    # 13: an ID3 tag claiming the whole file landed as mp3.
    def test_id3_only_file_refused(self):
        size = 400 * 1024
        syncsafe = bytes([(size >> 21) & 0x7F, (size >> 14) & 0x7F,
                          (size >> 7) & 0x7F, size & 0x7F])
        content = b"ID3\x04\x00\x00" + syncsafe + b"\x00" * size
        part = self.local / "x.part"
        part.write_bytes(content)
        self.assertEqual(song_cache._file_magic(part)[0], "")
        self.assertFalse(self.download_with(content))
        self.assertEqual(list(self.local.glob("wy_123_*")), [])

    # 14: styp m4a refused early; 24-bit WAV demoted to flac.
    def test_styp_and_wav24_classification(self):
        self.assertTrue(audio_sources._audio_magic(
            b"\x00\x00\x00\x18stypM4A "))
        content = b"\x00\x00\x00\x18stypM4A " + b"\x00" * (400 * 1024)
        self.assertTrue(self.download_with(content))
        self.assertEqual(
            len(list(self.local.glob("wy_123_320k_*.m4a"))), 1)
        fmt = struct.pack("<HHIIHH", 1, 2, 44100, 44100 * 6, 6, 24)
        wav_head = (b"RIFF" + struct.pack("<I", 36) + b"WAVEfmt "
                    + struct.pack("<I", 16) + fmt)
        self.assertEqual(
            song_cache._actual_quality(
                "flac24bit", "wav", wav_head, 1000000, 20000),
            "flac24bit")
        content = wav_head + b"\x00" * (400 * 1024)
        self.assertTrue(self.download_with(
            content, digest="b" * 16, song_id="124",
            quality="flac24bit"))
        self.assertEqual(
            len(list(self.local.glob(
                "wy_124_flac24bit_*.wav"))), 1)

    # 15: read-only local cache was invisible to lookup, and a
    # re-ensure download failed instead of healing sync.
    def test_read_only_local_cache_still_serves(self):
        digest = "a" * 16
        name = f"wy_123_flac_{digest}.flac"
        (self.local / name).write_bytes(FLAC)
        song_cache._index_add(self.local, name)
        real_access = os.access

        def fake_access(path, mode):
            if str(path) == str(self.local) and mode & os.W_OK:
                return False
            return real_access(path, mode)

        synced = []
        with patch.object(song_cache.os, "access", fake_access), \
                patch.object(song_cache, "schedule_sync",
                             lambda fn: synced.append(fn) or True):
            hit = song_cache.lookup(digest, "auto")
            self.assertEqual((hit[0]["filename"], hit[1]),
                             (name, "local"))
            self.assertTrue(song_cache._download(self.meta()))
        self.assertIn(name, synced)

    # 16: a target landing mid-download was overwritten.
    def test_first_landing_preserved_old_take_replaced(self):
        body = b"fLaC" + b"\x02" * (400 * 1024)

        def fetch_creating(target_name, target_bytes, sidecar_at):
            def fake_fetch(meta, part, started, title):
                target = self.local / target_name
                target.write_bytes(target_bytes)
                if sidecar_at is not None:
                    target.with_suffix(".json").write_text(
                        json.dumps({"cached_at": sidecar_at,
                                    "sha256": "c" * 64}))
                part.write_bytes(body)
                return {"total": len(body), "ext": "flac",
                        "declared": str(len(body)),
                        "content_encoding": "", "head": body[:64],
                        "sha256": hashlib.sha256(body).hexdigest(),
                        "segments": 1, "host": "x"}
            return fake_fetch

        name = "wy_123_flac_" + "a" * 16 + ".flac"
        first = b"fLaC" + b"\x01" * (400 * 1024)
        with patch.object(song_cache, "_fetch_song_file",
                          fetch_creating(name, first, None)), \
                patch.object(song_cache, "schedule_sync",
                             return_value=True):
            self.assertTrue(song_cache._download(self.meta()))
        self.assertEqual((self.local / name).read_bytes(), first)
        # An old archive take pulled back mid-download is
        # replaced by the fresh bytes.
        name2 = "wy_124_flac_" + "b" * 16 + ".flac"
        with patch.object(
                song_cache, "_fetch_song_file",
                fetch_creating(name2, first, int(time.time()) - 3600)), \
                patch.object(song_cache, "schedule_sync",
                             return_value=True):
            self.assertTrue(song_cache._download(self.meta(
                digest="b" * 16, song_id="124")))
        self.assertEqual((self.local / name2).read_bytes(), body)

    # 17: sync-ok was stamped while local/archive disagreed.
    def test_sync_newer_archive_no_ok_stamp(self):
        name = "wy_123_flac_" + "a" * 16 + ".flac"
        (self.local / name).write_bytes(FLAC)
        (self.nas / name).write_bytes(b"fLaC" + b"\x01" * (400 * 1024))
        (self.local / name).with_suffix(".json").write_text(
            json.dumps({"cached_at": 100, "sha256": "a" * 64}))
        (self.nas / name).with_suffix(".json").write_text(
            json.dumps({"cached_at": 200, "sha256": "b" * 64}))
        with patch.object(song_cache, "schedule_pull_back",
                          return_value=False):
            song_cache._sync_to_nas(name)
        self.assertNotIn(name, song_cache._sync_ok)
        # Heal path is not refused as "recently verified".
        with patch.object(song_cache, "schedule_pull_back",
                          return_value=False):
            self.assertTrue(song_cache.schedule_sync(name))
            self.wait_for(
                lambda: not song_cache._pending_count("_sync_to_nas"),
                "heal sync drain")

    # 18: an empty directory wearing the cache name blocked
    # every copy onto it forever.
    def test_copy_onto_empty_directory_heals(self):
        name = "wy_123_flac_" + "a" * 16 + ".flac"
        (self.local / name).write_bytes(FLAC)
        (self.nas / name).mkdir()
        song_cache._sync_to_nas(name)
        self.assertTrue((self.nas / name).is_file())
        self.assertEqual((self.nas / name).read_bytes(), FLAC)

    # 19: startup sync with the NAS mount down dropped the
    # backlog; it now defers and heals when the mount lands.
    def test_startup_sync_defers_until_nas_returns(self):
        name = "wy_123_flac_" + "a" * 16 + ".flac"
        (self.local / name).write_bytes(FLAC)
        missing = Path(self._tmp.name) / "nas-missing"
        settings.song_cache_nas_dir = str(missing)
        song_cache._invalidate_index()
        song_cache.sync_missing_to_nas()
        self.assertIn(name, song_cache._sync_deferred)
        missing.mkdir()
        self.wait_for(lambda: (missing / name).is_file(),
                      "deferred startup sync after NAS returns")
        self.assertEqual((missing / name).read_bytes(), FLAC)

    # 20: pull-back on a full local disk backed off without
    # pruning; it now prunes and retries once.
    def test_pull_back_enospc_prunes_and_retries(self):
        name = "wy_123_flac_" + "a" * 16 + ".flac"
        (self.nas / name).write_bytes(FLAC)
        copies = []
        prunes = []

        def flaky_copy(source, target, fsync=False):
            copies.append(target.name)
            if len(copies) == 1:
                raise OSError(errno.ENOSPC, "full")
            target.write_bytes(Path(source).read_bytes())
            return target.stat().st_size

        with patch.object(song_cache, "_copy_verified", flaky_copy), \
                patch.object(song_cache, "_prune_local",
                             lambda **kw: prunes.append(kw)):
            song_cache._pull_back(name)
        self.assertEqual(len(copies), 2)
        self.assertIn({"force": True}, prunes)
        self.assertTrue((self.local / name).is_file())
        self.assertFalse(song_cache._sync_backed_off("pull", name))
        self.assertIn(name, song_cache._sync_ok)


if __name__ == "__main__":
    unittest.main()
