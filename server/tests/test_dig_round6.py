"""Dig round 6 fixes: confident gate, state cache invalidation,
manual-check semantics, grace-cut bench, maintenance floor,
qs gate wait, unconfirmed lossless demotion, netease
unverified vs degraded, idempotent deletes, loop self-heal."""
import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
_tmp = tempfile.mkdtemp(prefix="imun-dig-r6-test-")
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_tmp}/t.db")
os.environ.setdefault("JWT_SECRET", "dig6-test-secret-0123456789abcdef")
os.environ.setdefault("SONG_CACHE_DIR", f"{_tmp}/cache")
os.environ.setdefault("SONG_CACHE_NAS_DIR", f"{_tmp}/nas")

from app import resolve as R  # noqa: E402
from app import source_updates as SU  # noqa: E402


def req(title="光年之外", artists=("G.E.M. 邓紫棋",), dur=235505):
    return R.ResolveRequest(title=title, artists=list(artists),
                            duration_ms=dur)


class ConfidentGateTest(unittest.TestCase):
    def test_claim_plus_guest_lying_duration_not_confident(self):
        hit = {"name": "光年之外 (热爱版)",
               "singer": "G.E.M. 邓紫棋、艾热",
               "duration_ms": 234000}
        self.assertFalse(R._identity_acceptable(req(), hit))
        self.assertFalse(R._identity_confident(req(), hit))

    def test_claim_alone_acceptable_but_not_confident(self):
        hit = {"name": "光年之外 (热爱版)",
               "singer": "G.E.M. 邓紫棋",
               "duration_ms": 234000}
        self.assertTrue(R._identity_acceptable(req(), hit))
        self.assertFalse(R._identity_confident(req(), hit))

    def test_clean_hit_confident(self):
        hit = {"name": "光年之外", "singer": "G.E.M. 邓紫棋",
               "duration_ms": 235000}
        self.assertTrue(R._identity_confident(req(), hit))


class StateCacheInvalidationTest(unittest.TestCase):
    def test_external_write_reloads(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "state.json")
            with open(path, "w") as fh:
                json.dump({"sources": {"1": {"next_due_at": 111}}},
                          fh)
            with patch.object(SU.audio_sources,
                              "update_state_path",
                              return_value=path):
                SU._state_cache = None
                SU._state_cache_path = None
                SU._state_cache_stamp = None
                with SU._state_lock:
                    first = SU._load_state_locked()
                self.assertEqual(
                    first["sources"]["1"]["next_due_at"], 111)
                # Another process writes newer state.
                with open(path, "w") as fh:
                    json.dump({"sources": {
                        "1": {"next_due_at": 222222}}}, fh)
                with SU._state_lock:
                    second = SU._load_state_locked()
                self.assertEqual(
                    second["sources"]["1"]["next_due_at"], 222222)
                SU._state_cache = None
                SU._state_cache_path = None
                SU._state_cache_stamp = None


class ManualStatusSemanticsTest(unittest.TestCase):
    def test_timer_round_hides_old_manual_results(self):
        saved_run = dict(SU._manual_run)
        saved_kind = SU._active_round_kind
        try:
            SU._manual_run.update(
                running=False, results=[{"status": "updated"}],
                error="", round_kind="manual")
            SU._active_round_kind = "timer"
            SU._check_lock.acquire()
            try:
                status = SU.manual_check_status()
            finally:
                SU._check_lock.release()
            self.assertTrue(status["running"])
            self.assertEqual(status["round_kind"], "timer")
            self.assertEqual(status["results"], [])
            self.assertTrue(status["results_stale"])
        finally:
            SU._manual_run.update(saved_run)
            SU._active_round_kind = saved_kind


class GraceCutBenchTest(unittest.TestCase):
    def setUp(self):
        R._grace_cut_until.clear()
        R._grace_cut_streak.clear()
        R._bench_loaded = True

    def tearDown(self):
        R._grace_cut_until.clear()
        R._grace_cut_streak.clear()

    def candidate(self):
        cand = R._Candidate(
            {"id": 99, "name": "杰翔", "script_hash": "h"},
            "kw", "flac", {}, 0)
        cand.called = True
        cand.called_at = time.monotonic() - 2.0
        return cand

    def test_consecutive_cuts_bench_and_delivery_clears(self):
        with patch.object(R, "_schedule_bench_flush",
                          lambda: None), \
                patch.object(R, "_load_bench", lambda: None):
            for _ in range(R.GRACE_CUT_BENCH_THRESHOLD - 1):
                R._note_grace_cut(self.candidate())
            self.assertFalse(R._grace_cut_benched(
                {"id": 99, "script_hash": "h"}, "kw"))
            R._note_grace_cut(self.candidate())
            self.assertTrue(R._grace_cut_benched(
                {"id": 99, "script_hash": "h"}, "kw"))
            R._clear_grace_cut(
                {"id": 99, "script_hash": "h"}, "kw")
            self.assertFalse(R._grace_cut_benched(
                {"id": 99, "script_hash": "h"}, "kw"))

    def test_short_exposure_does_not_count(self):
        cand = self.candidate()
        cand.called_at = time.monotonic() - 0.1
        with patch.object(R, "_schedule_bench_flush",
                          lambda: None), \
                patch.object(R, "_load_bench", lambda: None):
            for _ in range(20):
                R._note_grace_cut(cand)
        self.assertEqual(R._grace_cut_streak, {})


class MaintenanceFloorTest(unittest.TestCase):
    def test_explicit_duration_below_floor(self):
        self.assertEqual(
            R._maintenance_bench_seconds("维护中，预计30分钟恢复"),
            1800)

    def test_explicit_clock_soon(self):
        # 14:10 CST announced, now 14:00 CST.
        import datetime
        tz = datetime.timezone(datetime.timedelta(hours=8))
        now = datetime.datetime(2026, 12, 28, 14, 0,
                                tzinfo=tz).timestamp()
        self.assertEqual(
            R._maintenance_bench_seconds(
                "维护中，预计14:10恢复", now_wall=now), 600)

    def test_no_announcement_keeps_floor(self):
        self.assertEqual(
            R._maintenance_bench_seconds("系统维护中"), 3600)

    def test_long_announcement_unchanged(self):
        self.assertEqual(
            R._maintenance_bench_seconds("维护，预计3小时"),
            3 * 3600)


class QsGateWaitTest(unittest.IsolatedAsyncioTestCase):
    async def test_wait_recorded_on_attempt(self):
        cand = R._Candidate(
            {"id": 7, "name": "墨澜", "script_hash": "h"},
            "qs", "flac", {}, 0)
        state = R._qs_gate_state(7)
        now = time.monotonic()
        state["starts"] = [now, now, now]  # window full
        try:
            ok = await R._qs_gate_acquire(
                cand, False, now + 3.0)
        finally:
            R._qs_gate.pop(7, None)
        self.assertTrue(ok)
        self.assertGreaterEqual(cand.qs_gate_wait_ms, 900)
        row = cand.attempt("success", "", 100)
        self.assertEqual(row["qs_gate_wait_ms"],
                         cand.qs_gate_wait_ms)


class UnconfirmedDemotionTest(unittest.TestCase):
    def cand(self, token="flac"):
        return R._Candidate(
            {"id": 3, "name": "s", "script_hash": "h"},
            "kw", token, {}, 0)

    def test_ogg_claimed_flac_demoted(self):
        cand = self.cand()
        self.assertTrue(R._demote_unconfirmed(
            cand, req(), "https://cdn.example/a.ogg"))
        self.assertEqual(cand.token, "320k")
        self.assertTrue(R._unplayable_suffix(
            "https://cdn.example/a.ogg?x=1"))

    def test_no_evidence_demoted(self):
        cand = self.cand("flac24bit")
        self.assertTrue(R._demote_unconfirmed(
            cand, req(), "https://cdn.example/stream"))
        self.assertEqual(cand.token, "320k")

    def test_flac_suffix_kept(self):
        # Dig round 7: a .flac suffix is the source's own
        # claim, not container evidence -- demoted like any
        # other unproven lossless claim.
        cand = self.cand()
        self.assertTrue(R._demote_unconfirmed(
            cand, req(), "https://cdn.example/a.flac"))
        self.assertEqual(cand.token, "320k")

    def test_proven_ext_kept(self):
        cand = self.cand()
        cand.ext = "flac"
        cand.size_bytes = 30000000
        self.assertFalse(R._demote_unconfirmed(
            cand, req(), "https://cdn.example/stream"))


class NeteaseUnverifiedTest(unittest.TestCase):
    def test_unverified_is_not_stale(self):
        from app import account_netease as AN
        saved = (AN._session_verified_at, AN._session_stale,
                 AN._session_verified_uid)
        try:
            AN._session_verified_at = time.monotonic() - 7200
            AN._session_stale = False
            AN._session_verified_uid = "42"
            with patch.object(
                    AN, "_read",
                    return_value={"user_id": "42",
                                  "cookies": {}}):
                self.assertFalse(AN.session_fresh())
                self.assertFalse(AN.session_stale())
                self.assertTrue(AN.session_unverified())
            AN._session_stale = True
            AN._profile_failed = ("42", time.monotonic())
            with patch.object(
                    AN, "_read",
                    return_value={"user_id": "42",
                                  "cookies": {}}):
                self.assertTrue(AN.session_stale())
                self.assertFalse(AN.session_unverified())
        finally:
            (AN._session_verified_at, AN._session_stale,
             AN._session_verified_uid) = saved


class IdempotentDeleteTest(unittest.TestCase):
    def test_repeat_deletes_204(self):
        from fastapi.testclient import TestClient
        from app.main import app
        client = TestClient(app, base_url='https://testserver')
        client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        # Dig round 7: boot fail-closes registration without an
        # explicitly stored true; this test opens it explicitly.
        from app.ops import runtime
        runtime.controls.registration = True
        r = client.post("/v1/auth/register", json={
            "email": f"dig6_{int(time.time())}@example.com",
            "password": "dig6-password-1",
            "display_name": "dig6 probe"})
        self.assertIn(r.status_code, (200, 201), r.text)
        token = r.json().get("access_token") or \
            r.json().get("token")
        headers = {"Authorization": f"Bearer {token}"}
        # Nonexistent favorite / playlist: repeat-delete state.
        self.assertEqual(client.delete(
            "/v1/me/favorites/999999", headers=headers
        ).status_code, 204)
        self.assertEqual(client.delete(
            "/v1/me/playlists/999999", headers=headers
        ).status_code, 204)
        # Create then delete twice.
        r = client.post("/v1/me/playlists", headers=headers,
                        json={"title": "dig6"})
        self.assertIn(r.status_code, (200, 201), r.text)
        pid = r.json()["id"]
        self.assertEqual(client.delete(
            f"/v1/me/playlists/{pid}", headers=headers
        ).status_code, 204)
        self.assertEqual(client.delete(
            f"/v1/me/playlists/{pid}", headers=headers
        ).status_code, 204)


class LoopSelfHealTest(unittest.IsolatedAsyncioTestCase):
    async def test_inner_crash_restarts(self):
        calls = []

        async def flaky():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("boom")
            raise asyncio.CancelledError()

        saved_restarts = SU._loop_restarts
        with patch.object(SU, "_update_loop_inner", flaky), \
                patch.object(SU, "_sleep_wakeable",
                             lambda s: asyncio.sleep(0)):
            with self.assertRaises(asyncio.CancelledError):
                await SU.update_loop()
        self.assertEqual(len(calls), 2)
        self.assertEqual(SU._loop_restarts, saved_restarts + 1)
        SU._loop_restarts = saved_restarts


if __name__ == "__main__":
    unittest.main()
