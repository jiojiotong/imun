"""Dig round 2 (50 passes) regression tests.

Covers: own-source non-ASCII token, update-loop sleep/backoff
quantization + failed-candidate sha verdicts, SWR stale vs
degraded, bench noted restore + atomic probe claim, Hei
maintenance bench, qs rate gate, NAS sha-serialized sync +
startup pre-filter, redirect pin, healthz observability.
No network: fetch/probe injected or mocked.
"""
import asyncio
import json
import os
import secrets
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

_root = tempfile.mkdtemp(prefix="imun-dig-r2-")
os.environ["DATABASE_URL"] = f"sqlite:///{_root}/test.db"
os.environ["IMUN_SOURCE_UPDATE_STATE_FILE"] = \
    f"{_root}/source-update-state.json"
os.environ.setdefault("JWT_SECRET", secrets.token_urlsafe(44))
os.environ.setdefault("SONG_CACHE_DIR", f"{_root}/cache")
os.environ.setdefault("SONG_CACHE_NAS_DIR", f"{_root}/nas")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app import audio_sources, catalog, own_source  # noqa: E402
from app import resolve as R  # noqa: E402
from app import song_cache, source_updates  # noqa: E402
from app.db import AudioSource, SessionLocal, init_db  # noqa: E402

OLD = ("/*\n * @name 测试源\n * @version v2.0.0\n */\n"
       "lx.on('request', () => {}); // musicUrl v2")
SHRUNK = ("/*\n * @name 测试源\n * @version v2.1.0\n */\n"
          "lx.on('request', () => {}); // musicUrl shrunk")
OLDER = ("/*\n * @name 测试源\n * @version v1.0.0\n */\n"
         "lx.on('request', () => {}); // musicUrl old")
URL = "https://example.com/source.js"
WIDE_CAPS = json.dumps({
    "kg": {"actions": ["musicUrl"],
           "qualitys": ["128k", "320k", "flac"]},
    "wy": {"actions": ["musicUrl"],
           "qualitys": ["128k", "320k", "flac"]}})
NARROW_CAPS = json.dumps({
    "kg": {"actions": ["musicUrl"], "qualitys": ["128k"]}})


def _seed(script=OLD, version="v2.0.0", caps=WIDE_CAPS):
    with SessionLocal() as db:
        row = AudioSource(name="测试源", script=script,
                          version=version, enabled=True,
                          source_url=URL, capabilities=caps)
        db.add(row)
        db.commit()
        return row.id


class OwnSourceTokenTests(unittest.TestCase):
    def test_non_ascii_token_is_401_and_rate_counted(self):
        own_source._hits.clear()
        own_source._auth_fail_logged.clear()

        class Req:
            headers = {"authorization": "Bearer 中文令牌猜测"}
            client = type("C", (), {"host": "1.2.3.4"})()

        body = own_source.MusicUrlRequest(track_id="123")
        with patch.object(own_source, "own_token",
                          return_value="x" * 40):
            for _ in range(31):
                resp = asyncio.run(
                    own_source.qs_music_url(Req(), body))
        # First 30 are 401, the 31st trips the authfail limit:
        # the non-ASCII token counted instead of 500ing past it.
        self.assertEqual(resp.status_code, 429)
        self.assertEqual(
            len(own_source._hits["authfail:1.2.3.4"]), 30)


class SourceUpdateRound2Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()

    def setUp(self):
        with SessionLocal() as db:
            db.query(AudioSource).delete()
            db.commit()
        source_updates._state_cache = None
        source_updates._state_cache_path = None
        try:
            os.unlink(os.environ["IMUN_SOURCE_UPDATE_STATE_FILE"])
        except OSError:
            pass

    def test_sleep_runs_to_nearest_due_not_fixed_6h(self):
        now = 1_000_000.0
        # Live rows: ghost entries (no enabled source) are
        # pruned by _next_sleep_seconds since round 3.
        first = _seed()
        second = _seed()
        source_updates._record(
            first, status="failed", message="x", now=now,
            failed=True)  # due now+3600
        self.assertAlmostEqual(
            source_updates._next_sleep_seconds(now), 3600,
            delta=1)
        # Floor 5min, cap 6h.
        source_updates._record(
            second, status="unchanged", message="x", now=now)
        self.assertAlmostEqual(
            source_updates._next_sleep_seconds(now + 3590),
            300, delta=1)

    def test_shrink_candidate_sha_skips_second_probe(self):
        row_id = _seed()
        probes = []

        async def probe(*args):
            probes.append(args)
            return True, NARROW_CAPS, "ok"

        first = asyncio.run(source_updates.check_one(
            row_id, fetch=lambda url: (url, SHRUNK),
            probe=probe, manual=True, now=1000.0))
        self.assertEqual(first["status"], "failed")
        self.assertEqual(len(probes), 1)
        # Same bytes again (past manual cooldown): no probe.
        second = asyncio.run(source_updates.check_one(
            row_id, fetch=lambda url: (url, SHRUNK),
            probe=probe, manual=True, now=1000.0 + 7200))
        self.assertEqual(second["status"], "skipped")
        self.assertEqual(len(probes), 1)
        # Failure count not re-incremented by the skip.
        self.assertEqual(second["consecutive_failures"], 1)

    def test_downgrade_keeps_failure_count_and_skips(self):
        row_id = _seed()
        # Earn a failure first.
        def boom(url):
            raise audio_sources.ScriptError("HTTP 502",
                                            status=502)
        asyncio.run(source_updates.check_one(
            row_id, fetch=boom, manual=True, now=1000.0))
        probes = []

        async def probe(*args):
            probes.append(args)
            return True, WIDE_CAPS, "ok"

        result = asyncio.run(source_updates.check_one(
            row_id, fetch=lambda url: (url, OLDER),
            probe=probe, manual=True, now=1000.0 + 7200))
        self.assertEqual(result["status"], "unchanged")
        self.assertEqual(result["consecutive_failures"], 1)
        again = asyncio.run(source_updates.check_one(
            row_id, fetch=lambda url: (url, OLDER),
            probe=probe, manual=True, now=1000.0 + 14400))
        self.assertEqual(again["status"], "skipped")
        self.assertEqual(again["consecutive_failures"], 1)
        self.assertEqual(probes, [])


class CatalogStaleTests(unittest.TestCase):
    def setUp(self):
        catalog._cache.clear()
        catalog._pending.clear()
        catalog._refresh_failed.clear()

    def test_swr_stale_is_not_degraded(self):
        key = (catalog.runtime.version, "netease", "list", 30)
        catalog._cache[key] = (
            time.monotonic() - 10, (["row"], False),
            time.monotonic() - 400)

        async def fetch():
            await asyncio.sleep(0.05)
            return (["fresh"], False)

        async def run():
            result = await catalog._cached(
                ("netease", "list", 30), 300, fetch)
            # Let the background revalidation land.
            await asyncio.sleep(0.1)
            return result

        result = asyncio.run(run())
        rows, degraded = result
        self.assertEqual(rows, ["row"])
        self.assertFalse(degraded)
        self.assertEqual(result.stale_kind, "swr")

    def test_stale_if_error_is_degraded(self):
        key = (catalog.runtime.version, "netease", "detail", "1")
        catalog._cache[key] = (
            time.monotonic() - 10, ("detail", False),
            time.monotonic() - 400)

        async def fetch():
            raise catalog.UpstreamProviderError(
                "netease", "down", status_code=502)

        result = asyncio.run(catalog._cached(
            ("netease", "detail", "1"), 300, fetch))
        self.assertEqual(result[0], "detail")
        self.assertTrue(result[1])
        self.assertEqual(result.stale_kind, "error")


class BenchRound2Tests(unittest.TestCase):
    def setUp(self):
        R._search_unsupported_until.clear()
        R._search_unsupported_streak.clear()
        R._search_bench_noted_at.clear()
        R._search_probe_claims.clear()
        R._maintenance_until.clear()
        R._bench_loaded = True

    def test_noted_restored_when_expiry_passed_long_bench(self):
        # Simulate the load path directly: streak 55, noted
        # 2 days ago, stored exp (noted+1800) long past.
        key = (99, "hash", "tx", "search")
        now = time.monotonic()
        R._search_unsupported_streak[key] = 55
        R._search_bench_noted_at[key + ("unsupported",)] = \
            now - 2 * 86400
        effective = R._search_unsupported_until_effective(key)
        self.assertGreater(effective, now + 4 * 86400)
        src = {"id": 99, "script_hash": "hash", "name": "裤佬"}
        self.assertTrue(R._search_unsupported_benched(
            src, "tx", "search"))

    def test_try_claim_is_single_flight(self):
        src = {"id": 7, "script_hash": "h", "name": "s"}
        self.assertTrue(R._try_claim_search_probe(
            src, "kw", "error", 60))
        self.assertFalse(R._try_claim_search_probe(
            src, "kw", "error", 60))
        R._release_search_probe(src, "kw", "error")
        self.assertTrue(R._try_claim_search_probe(
            src, "kw", "error", 60))

    def test_concurrent_notes_count_every_streak(self):
        src = {"id": 8, "script_hash": "h", "name": "s"}
        with patch.object(R, "_schedule_bench_flush",
                          lambda: None):
            threads = [threading.Thread(
                target=R._note_search_error,
                args=(src, "kw", "error")) for _ in range(20)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(
            R._search_error_streak[(8, "h", "kw")], 20)

    def test_maintenance_bench_seconds(self):
        self.assertEqual(
            R._maintenance_bench_seconds("系统维护中"), 3600)
        # Dig round 6: an explicit announced end caps the
        # floor at the announced remainder (was 3600, benching
        # Hei up to an hour past its own recovery).
        self.assertEqual(
            R._maintenance_bench_seconds(
                "维护中，预计30分钟后完成"), 1800)
        self.assertEqual(
            R._maintenance_bench_seconds(
                "维护中，预计2小时后完成"), 7200)
        self.assertEqual(
            R._maintenance_bench_seconds(
                "维护中，预计100小时后完成"), 86400)

    def test_maintenance_note_benches_without_health(self):
        src = {"id": 9, "script_hash": "h", "name": "Hei"}
        with patch.object(R, "_schedule_bench_flush",
                          lambda: None):
            R._note_maintenance(src, "服务器维护中，预计2小时完成")
        self.assertTrue(R._maintenance_benched(src))
        self.assertNotIn(9, R._health)


class QsGateTests(unittest.TestCase):
    def setUp(self):
        R._qs_gate.clear()

    def _cand(self, token, source_id=42):
        cand = R._Candidate(
            {"id": source_id, "name": "墨澜",
             "script_hash": "h"}, "qs", token,
            {"songmid": "x"}, 0)
        return cand

    def test_burst_then_rate_limit(self):
        async def run():
            deadline = time.monotonic() + 5
            started = time.monotonic()
            for _ in range(3):
                self.assertTrue(await R._qs_gate_acquire(
                    self._cand("flac"), False, deadline))
            burst_ms = (time.monotonic() - started) * 1000
            fourth = asyncio.create_task(R._qs_gate_acquire(
                self._cand("320k"), False, deadline))
            await asyncio.sleep(0.05)
            self.assertFalse(fourth.done())
            self.assertTrue(await fourth)
            return burst_ms, (time.monotonic() - started)

        burst_ms, total = asyncio.run(run())
        self.assertLess(burst_ms, 50)
        self.assertGreaterEqual(total, 0.3)

    def test_background_yields_to_foreground_waiter(self):
        async def run():
            deadline = time.monotonic() + 5
            # Drain the bucket with background calls.
            for _ in range(3):
                await R._qs_gate_acquire(
                    self._cand("flac"), True, deadline)
            order = []

            async def bg():
                await R._qs_gate_acquire(
                    self._cand("flac"), True, deadline)
                order.append("bg")

            async def fg():
                await asyncio.sleep(0.02)
                await R._qs_gate_acquire(
                    self._cand("flac"), False, deadline)
                order.append("fg")

            await asyncio.gather(bg(), fg())
            return order

        self.assertEqual(asyncio.run(run()), ["fg", "bg"])

    def test_low_tier_waits_for_flac_and_320k(self):
        async def run():
            deadline = time.monotonic() + 5
            await R._qs_gate_acquire(
                self._cand("flac"), False, deadline)
            await R._qs_gate_acquire(
                self._cand("320k"), False, deadline)
            low = asyncio.create_task(R._qs_gate_acquire(
                self._cand("128k"), False, deadline))
            await asyncio.sleep(0.1)
            blocked = not low.done()
            R._qs_gate_release(self._cand("flac"), False)
            admitted = await asyncio.wait_for(low, 2)
            return blocked, admitted

        blocked, admitted = asyncio.run(run())
        self.assertTrue(blocked)
        self.assertTrue(admitted)


class SongCacheRound2Tests(unittest.TestCase):
    def test_sync_ok_cap_above_archive_size(self):
        song_cache._sync_ok.clear()
        for i in range(1500):
            song_cache._stamp_sync_ok(f"f{i}.flac")
        self.assertEqual(len(song_cache._sync_ok), 1500)
        song_cache._sync_ok.clear()

    def test_sha_lock_serializes_alias_syncs(self):
        order = []

        def worker(name, hold):
            with song_cache._sha_copy_lock("abc", name):
                order.append(f"{name}-in")
                time.sleep(hold)
                order.append(f"{name}-out")

        threads = [threading.Thread(target=worker,
                                     args=("a", 0.15)),
                   threading.Thread(target=worker,
                                     args=("b", 0))]
        for t in threads:
            t.start()
            time.sleep(0.02)
        for t in threads:
            t.join()
        self.assertEqual(order, ["a-in", "a-out", "b-in",
                                 "b-out"])


class RedirectPinTests(unittest.TestCase):
    def test_pin_refuses_cross_host_hop_before_following(self):
        calls = []

        class FakeResponse:
            status_code = 302
            headers = {"location":
                       "https://evil.example.com/x.js"}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        class FakeClient:
            def stream(self, method, url, **kwargs):
                calls.append(url)
                return FakeResponse()

        with patch.object(audio_sources, "_probe_http_client",
                          return_value=FakeClient()), \
                patch.object(audio_sources,
                             "validate_public_url",
                             side_effect=lambda u, **kw: u):
            with self.assertRaises(
                    audio_sources.ScriptError):
                audio_sources.fetch_public(
                    "http://154.217.245.200:5000/x.js",
                    allow_panel=True,
                    redirect_pin=("154.217.245.200", 5000))
        # Only the first hop was ever requested.
        self.assertEqual(len(calls), 1)


class ObservabilityTests(unittest.TestCase):
    def test_source_update_observability_shape(self):
        info = source_updates.update_observability()
        self.assertIn("running", info)
        self.assertIn("next_due_at", info)
        self.assertNotIn("message", json.dumps(info))

    def test_signer_observability_shape(self):
        from app import account_qishui
        info = account_qishui.signer_observability()
        self.assertIn("cooling_down", info)
        self.assertNotIn("token", json.dumps(info).lower()
                         .replace("cooldown", ""))


if __name__ == "__main__":
    unittest.main()
