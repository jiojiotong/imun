"""Dig500 follow-ups: queue-stale drain widening, NAS same-sha
link dedupe + single sidecar read, upgrade size cap, NAS-down
warning throttle, signer-warm one-line logs, shelf/radios
stale-while-revalidate."""
import asyncio
import hashlib
import json
import os
import re
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from app import account_qishui, audio_sources, catalog, song_cache
from app.config import settings
from app.ops import runtime
from app.transport import UpstreamProviderError

FLAC = b"fLaC" + b"\x00" * 400_000
SHA = hashlib.sha256(FLAC).hexdigest()


def fname(digest="a" * 16, quality="flac", ext="flac", sid="1"):
    return f"wy_{sid}_{quality}_{digest}.{ext}"


def write_song(directory, name, sha=SHA, cached_at=1000):
    (directory / name).write_bytes(FLAC)
    stem = name.rsplit(".", 1)[0]
    (directory / f"{stem}.json").write_text(json.dumps(
        {"sha256": sha, "cached_at": cached_at, "size": len(FLAC)}))


class CacheBase(unittest.TestCase):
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
        song_cache._ready_cache.clear()
        song_cache._ready_warned.clear()
        song_cache._sync_ok.clear()
        song_cache._sync_failed.clear()
        song_cache._download_failed.clear()
        song_cache._download_actual.clear()
        song_cache._nas_alias_checked.clear()
        song_cache._nas_sha_names.clear()
        with song_cache._throttled_lock:
            song_cache._throttled_warned.clear()
        with song_cache._lock:
            song_cache._sync_deferred.clear()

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
        self._reset()
        self._tmp.cleanup()


class QueueStaleTest(CacheBase):
    def _blockers_and_target(self, release, ran):
        def record(meta):
            if meta["digest"].startswith("f"):
                release.wait(5)
            ran.append(meta["digest"])
        record.__name__ = "_download"
        for i in range(4):
            self.assertTrue(song_cache._schedule(
                record,
                {"digest": f"f{i}" + "0" * 14,
                 "quality": "flac24bit", "_priority": 0},
                executor=song_cache._download_executor,
                max_pending=song_cache._MAX_PENDING_DOWNLOADS))
        # Let the four workers pick the blockers up.
        time.sleep(0.1)
        self.assertTrue(song_cache._schedule(
            record,
            {"digest": "a" * 16, "quality": "flac24bit",
             "_priority": 0},
            executor=song_cache._download_executor,
            max_pending=song_cache._MAX_PENDING_DOWNLOADS))
        return record

    def _wait_ran(self, ran, digest):
        deadline = time.monotonic() + 5
        while digest not in ran and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertIn(digest, ran)

    def test_fifth_queued_survives_past_base_stale_bound(self):
        # Base bound 0.05s, but four flac24bit ahead at the
        # 2MiB/s aggregate allowance widen it by ~76s: the fifth
        # download waits legitimately and must not stale-drop.
        release = threading.Event()
        ran = []
        with patch.object(song_cache,
                          "_DOWNLOAD_QUEUE_STALE_SECONDS", 0.05):
            self._blockers_and_target(release, ran)
            time.sleep(0.3)
            release.set()
            self._wait_ran(ran, "a" * 16)

    def test_rewarm_refreshes_queued_stale_clock(self):
        # Drain widening neutralized (huge rate): only the
        # rewarm re-ensure keeps the queued download alive.
        release = threading.Event()
        ran = []
        with patch.object(song_cache,
                          "_DOWNLOAD_QUEUE_STALE_SECONDS", 0.35), \
                patch.object(
                    song_cache, "BACKGROUND_DOWNLOAD_RATE_BYTES",
                    10 ** 15):
            record = self._blockers_and_target(release, ran)
            time.sleep(0.2)
            # Still wanted: re-ensure refreshes the stale clock.
            self.assertFalse(song_cache._schedule(
                record,
                {"digest": "a" * 16, "quality": "flac24bit",
                 "_priority": 0},
                executor=song_cache._download_executor,
                max_pending=song_cache._MAX_PENDING_DOWNLOADS))
            time.sleep(0.25)  # 0.45s queued, 0.25s since rewarm
            release.set()
            self._wait_ran(ran, "a" * 16)


class NasDedupeTest(CacheBase):
    def test_alias_sync_links_same_sha_instead_of_copying(self):
        original = fname(digest="a" * 16)
        alias = fname(digest="b" * 16)
        write_song(self.local, original)
        os.link(self.local / original, self.local / alias)
        write_song(self.local, alias)  # sidecar for the alias name
        write_song(self.nas, original)
        copies = []
        real_copy = song_cache._copy_verified

        def counting_copy(source, target, **kw):
            copies.append(Path(source).name)
            return real_copy(source, target, **kw)

        with patch.object(song_cache, "_copy_verified",
                          counting_copy):
            song_cache._sync_to_nas(alias)
        self.assertEqual(
            os.stat(self.nas / alias).st_ino,
            os.stat(self.nas / original).st_ino)
        # Only the sidecar may copy; the audio must not.
        self.assertNotIn(alias, copies)

    def test_registry_links_without_local_hardlink(self):
        original = fname(digest="a" * 16)
        other = fname(digest="c" * 16, sid="2")
        write_song(self.local, original)
        write_song(self.local, other)  # same bytes, own inode
        song_cache._sync_to_nas(original)  # registers the sha
        self.assertTrue((self.nas / original).exists())
        song_cache._sync_to_nas(other)
        self.assertEqual(
            os.stat(self.nas / other).st_ino,
            os.stat(self.nas / original).st_ino)

    def test_hardlink_refusal_falls_back_to_copy(self):
        original = fname(digest="a" * 16)
        alias = fname(digest="b" * 16)
        write_song(self.local, original)
        os.link(self.local / original, self.local / alias)
        write_song(self.local, alias)
        write_song(self.nas, original)
        with patch.object(song_cache.os, "link",
                          side_effect=PermissionError(
                              "CIFS refuses hardlinks")):
            with self.assertLogs("imun.song_cache",
                                 level="WARNING") as logs:
                song_cache._sync_to_nas(alias)
        self.assertEqual((self.nas / alias).read_bytes(), FLAC)
        self.assertNotEqual(
            os.stat(self.nas / alias).st_ino,
            os.stat(self.nas / original).st_ino)
        self.assertTrue(any("hardlink failed" in line
                            and "full copy" in line
                            for line in logs.output))

    def test_sync_reads_each_sidecar_once(self):
        name = fname()
        write_song(self.local, name)
        write_song(self.nas, name)
        reads = []
        real = song_cache._sidecar_data

        def counting(path):
            reads.append(str(path))
            return real(path)

        with patch.object(song_cache, "_sidecar_data", counting):
            song_cache._sync_to_nas(name)
        self.assertEqual(reads.count(str(self.local / name)), 1)
        self.assertEqual(reads.count(str(self.nas / name)), 1)


class UpgradeCapTest(CacheBase):
    def meta(self, **kw):
        data = {"url": "https://cdn.example/song.flac",
                "digest": "b" * 16, "platform": "wy",
                "song_id": "123", "quality": "flac24bit",
                "title": "test", "artist": "a",
                "duration_ms": 20000, "source_name": "src",
                "_priority": song_cache.DOWNLOAD_PRIORITY_UPGRADE,
                "_background": True}
        data.update(kw)
        return data

    def handler(self, request):
        value = request.headers.get("range") or ""
        match = re.fullmatch(r"bytes=(\d+)-(\d*)", value)
        if match:
            start = int(match.group(1))
            end = int(match.group(2)) if match.group(2) \
                else len(FLAC) - 1
            body = FLAC[start:end + 1]
            return httpx.Response(
                206, content=body,
                headers={"content-type": "audio/flac",
                         "content-length": str(len(body)),
                         "content-range":
                             f"bytes {start}-{end}/{len(FLAC)}"})
        return httpx.Response(
            200, content=FLAC,
            headers={"content-type": "audio/flac",
                     "content-length": str(len(FLAC))})

    def run_download(self, meta):
        client = httpx.Client(
            transport=httpx.MockTransport(self.handler),
            follow_redirects=False)
        with patch.multiple(
                audio_sources,
                validate_public_url=lambda url: url,
                _probe_http_client=lambda: client), \
                patch.object(song_cache,
                             "_UPGRADE_DOWNLOAD_MAX_BYTES",
                             100_000):
            return song_cache._download(meta)

    def test_oversized_upgrade_skipped_with_playable_copy(self):
        write_song(self.local, fname(digest="b" * 16,
                                     quality="320k", ext="mp3",
                                     sid="123"))
        song_cache._invalidate_index()
        self.assertTrue(self.run_download(self.meta()))
        self.assertFalse(
            (self.local / fname(digest="b" * 16,
                                quality="flac24bit",
                                sid="123")).exists())
        # No failure backoff: a later tap re-checks at once.
        self.assertEqual(song_cache._download_failed, {})

    def test_normal_priority_download_not_capped(self):
        write_song(self.local, fname(digest="b" * 16,
                                     quality="320k", ext="mp3",
                                     sid="123"))
        song_cache._invalidate_index()
        self.assertTrue(self.run_download(self.meta(
            _priority=song_cache.DOWNLOAD_PRIORITY_NORMAL)))
        self.assertTrue(
            (self.local / fname(digest="b" * 16, quality="flac",
                                sid="123")).exists())

    def test_upgrade_without_playable_copy_not_capped(self):
        write_song(self.local, fname(digest="b" * 16,
                                     quality="128k", ext="mp3",
                                     sid="123"))
        song_cache._invalidate_index()
        self.assertTrue(self.run_download(self.meta()))
        self.assertTrue(
            (self.local / fname(digest="b" * 16, quality="flac",
                                sid="123")).exists())


class ReadyWarnTest(CacheBase):
    def test_warn_state_change_hourly_summary_and_recovery(self):
        directory = self.nas
        with self.assertLogs("imun.song_cache",
                             level="INFO") as logs:
            for _ in range(50):
                song_cache._warn_not_ready(
                    directory, "NAS", "missing (mount down?)")
            # An hour passes: one summary, not 50 lines.
            state = song_cache._ready_warned[f"{directory}|w"]
            state["last_warn"] -= 3601
            song_cache._warn_not_ready(
                directory, "NAS", "missing (mount down?)")
            song_cache._note_ready(directory, "NAS")
        warnings = [line for line in logs.output
                    if "not usable" in line]
        self.assertEqual(len(warnings), 2)
        self.assertIn("49 repeats suppressed", warnings[1])
        self.assertTrue(any("usable again" in line
                            for line in logs.output))

    def test_reason_change_warns_at_once(self):
        with self.assertLogs("imun.song_cache",
                             level="WARNING") as logs:
            song_cache._warn_not_ready(self.nas, "NAS", "missing")
            song_cache._warn_not_ready(
                self.nas, "NAS", "not writable")
        self.assertEqual(len(logs.output), 2)


class FakeAccount:
    def __init__(self, sign_error=None, cookie_error=None):
        self.context = object()
        self._sign_failed_at = -3600.0
        self._sign_error = sign_error
        self._cookie_error = cookie_error

    async def _cookie_header(self):
        if self._cookie_error is not None:
            raise self._cookie_error
        return "sessionid=x"

    async def _sign(self, url, headers, method="GET", body=""):
        if self._sign_error is not None:
            self._sign_failed_at = time.monotonic()
            raise self._sign_error
        return {"x-helios": "h", "x-medusa": "m"}


class WarmLogTest(unittest.IsolatedAsyncioTestCase):
    async def warm(self, account):
        with patch.object(account_qishui, "_ensure_account",
                          AsyncMock(return_value=account)):
            with self.assertLogs("imun.platform_login",
                                 level="INFO") as logs:
                self.assertTrue(
                    await account_qishui.warm_account())
        return logs.output

    async def test_signer_real_fault_one_line_no_traceback(self):
        account = FakeAccount(
            sign_error=RuntimeError("qishui signer incomplete"))
        output = await self.warm(account)
        warnings = [line for line in output
                    if "warm signer failed" in line]
        self.assertEqual(len(warnings), 1)
        self.assertIn("kind=signer-incomplete", warnings[0])
        self.assertNotIn("Traceback", "\n".join(output))
        self.assertEqual(account._sign_failed_at, -3600.0)

    async def test_signer_transient_distinguished(self):
        account = FakeAccount(
            sign_error=ConnectionError("refused"))
        output = await self.warm(account)
        self.assertTrue(any("kind=transient-connect" in line
                            for line in output))
        self.assertNotIn("Traceback", "\n".join(output))

    async def test_cookie_refill_failure_one_line(self):
        account = FakeAccount(
            cookie_error=TimeoutError("slow"))
        output = await self.warm(account)
        warnings = [line for line in output
                    if "cookie refill failed" in line]
        self.assertEqual(len(warnings), 1)
        self.assertIn("kind=transient-timeout", warnings[0])
        self.assertNotIn("Traceback", "\n".join(output))


class ShelfSwrTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        catalog._cache.clear()
        catalog._pending.clear()
        catalog._refresh_failed.clear()

    def seed_expired(self, key, value=(["old"], False)):
        catalog._cache[(runtime.version, *key)] = (
            time.monotonic() - 10, value, time.monotonic() - 400)

    async def drain(self, key):
        task = catalog._pending.get((runtime.version, *key))
        if task is not None:
            await task

    async def test_expired_shelf_serves_stale_then_refreshes(self):
        key = ("qishui", "list", 30)
        self.seed_expired(key)
        calls = []

        async def fetch():
            calls.append(1)
            await asyncio.sleep(0.05)
            return (["new"], False)

        started = time.monotonic()
        result = await catalog._cached(key, 300, fetch)
        rows, degraded = result
        self.assertEqual(rows, ["old"])
        # SWR stale is not degraded (dig round 2): the last
        # healthy draw, marked stale separately.
        self.assertFalse(degraded)
        self.assertEqual(result.stale_kind, "swr")
        self.assertLess(time.monotonic() - started, 0.04)
        await self.drain(key)
        rows, degraded = await catalog._cached(key, 300, fetch)
        self.assertEqual(rows, ["new"])
        self.assertFalse(degraded)
        self.assertEqual(len(calls), 1)

    async def test_expired_radios_serves_stale(self):
        key = ("qishui", "radios", 100)
        self.seed_expired(key)

        async def fetch():
            return (["new"], False)

        result = await catalog._cached(key, 300, fetch)
        rows, degraded = result
        self.assertEqual(rows, ["old"])
        self.assertFalse(degraded)
        self.assertEqual(result.stale_kind, "swr")
        await self.drain(key)
        rows, _ = await catalog._cached(key, 300, fetch)
        self.assertEqual(rows, ["new"])

    async def test_no_cache_fetches_synchronously(self):
        async def fetch():
            return (["new"], False)

        rows, degraded = await catalog._cached(
            ("qishui", "list", 30), 300, fetch)
        self.assertEqual(rows, ["new"])
        self.assertFalse(degraded)

    async def test_explicit_refresh_fetches_synchronously(self):
        key = ("qishui", "list", 30)
        self.seed_expired(key)

        async def fetch():
            return (["new"], False)

        rows, degraded = await catalog._cached(
            key, 300, fetch, refresh=True)
        self.assertEqual(rows, ["new"])
        self.assertFalse(degraded)

    async def test_background_failure_keeps_stale_and_throttles(self):
        key = ("qishui", "list", 30)
        self.seed_expired(key)
        calls = []

        async def boom():
            calls.append(1)
            raise UpstreamProviderError(
                "qishui", "down", status_code=502)

        result = await catalog._cached(key, 300, boom)
        rows, degraded = result
        self.assertEqual(rows, ["old"])
        # SWR serve before the background failure lands: not
        # degraded yet, stale-marked instead.
        self.assertFalse(degraded)
        self.assertEqual(result.stale_kind, "swr")
        await self.drain(key)
        # Cooldown: next tap serves stale without respawning.
        rows, _ = await catalog._cached(key, 300, boom)
        self.assertEqual(rows, ["old"])
        await self.drain(key)
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
