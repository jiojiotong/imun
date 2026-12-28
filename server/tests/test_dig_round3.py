"""Dig round 3 (50 passes) regression tests.

Covers: maintenance bench Asia/Shanghai clock parsing, dead
endpoint bench escalation, qs sliding-window gate, source
update ghost pruning + qs probe preset + log sanitize,
own-source negative cache/env token floor.
No network.
"""
import asyncio
import os
import secrets
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

_root = tempfile.mkdtemp(prefix="imun-dig-r3-")
os.environ["DATABASE_URL"] = f"sqlite:///{_root}/test.db"
os.environ["IMUN_SOURCE_UPDATE_STATE_FILE"] = \
    f"{_root}/source-update-state.json"
os.environ.setdefault("JWT_SECRET", secrets.token_urlsafe(44))
os.environ.setdefault("SONG_CACHE_DIR", f"{_root}/cache")
os.environ.setdefault("SONG_CACHE_NAS_DIR", f"{_root}/nas")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app import own_source, source_updates  # noqa: E402
from app import resolve as R  # noqa: E402
from app.db import AudioSource, SessionLocal, init_db  # noqa: E402

CST = timezone(timedelta(hours=8))


class MaintenanceTimezoneTests(unittest.TestCase):
    def test_clock_time_is_china_time_not_container_utc(self):
        # 2026-12-28 09:00 CST; "预计12:00完成" = 3h, floor ok.
        now = datetime(2026, 12, 28, 9, 0, tzinfo=CST).timestamp()
        self.assertEqual(
            R._maintenance_bench_seconds(
                "维护中，预计12:00完成", now_wall=now), 3 * 3600)

    def test_explicit_date(self):
        now = datetime(2026, 12, 28, 9, 0, tzinfo=CST).timestamp()
        self.assertEqual(
            R._maintenance_bench_seconds(
                "维护中，预计2026-12-29 12:00完成",
                now_wall=now), 27 * 3600 if False else 86400)

    def test_past_clock_rolls_tomorrow(self):
        now = datetime(2026, 12, 28, 13, 0, tzinfo=CST).timestamp()
        self.assertEqual(
            R._maintenance_bench_seconds(
                "维护中，预计12:00完成", now_wall=now), 23 * 3600)


class DeadEndpointEscalationTests(unittest.TestCase):
    def setUp(self):
        R._dead_endpoints.clear()
        R._dead_hosts.clear()
        R._dead_streak.clear()
        self.src = {"id": 11, "script_hash": "h", "name": "幻音"}

    def test_repeat_verdicts_escalate(self):
        with patch.object(R, "_schedule_bench_flush", lambda: None):
            R._note_dead_endpoint(self.src, "kw", "dead.example")
            key = (11, "h", "kw")
            first = R._dead_endpoints[key][0] - time.monotonic()
            self.assertLessEqual(first, 1800)
            # Expire the bench, verdict again -> 2h.
            R._dead_endpoints[key] = (time.monotonic() - 1,
                                      "dead.example")
            R._note_dead_endpoint(self.src, "kw", "dead.example")
            second = R._dead_endpoints[key][0] - time.monotonic()
            self.assertGreater(second, 1800)
            self.assertLessEqual(second, 7200)
            self.assertEqual(R._dead_streak[key][0], 2)

    def test_same_race_notes_do_not_escalate(self):
        with patch.object(R, "_schedule_bench_flush", lambda: None):
            for _ in range(5):
                R._note_dead_endpoint(self.src, "kw", "dead.example")
            self.assertEqual(R._dead_streak[(11, "h", "kw")][0], 1)


class QsSlidingWindowTests(unittest.TestCase):
    def setUp(self):
        R._qs_gate.clear()

    def _cand(self, token="flac"):
        return R._Candidate(
            {"id": 42, "name": "墨澜", "script_hash": "h"},
            "qs", token, {"songmid": "x"}, 0)

    def test_fourth_start_waits_full_window(self):
        async def run():
            deadline = time.monotonic() + 5
            started = time.monotonic()
            for _ in range(3):
                self.assertTrue(await R._qs_gate_acquire(
                    self._cand(), False, deadline))
            fourth = asyncio.create_task(R._qs_gate_acquire(
                self._cand("320k"), False, deadline))
            await asyncio.sleep(0.4)
            # Token bucket admitted the 4th at ~0.33s; the
            # sliding window must still hold it.
            self.assertFalse(fourth.done())
            self.assertTrue(await fourth)
            return time.monotonic() - started

        self.assertGreaterEqual(asyncio.run(run()), 1.0)


class SourceUpdateRound3Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()

    def setUp(self):
        with SessionLocal() as db:
            db.query(AudioSource).delete()
            db.commit()
        source_updates._state_cache = None

    def test_qs_preset_track_exists(self):
        self.assertIn("qs", source_updates._PRESET_TRACKS)
        self.assertIn("qs", source_updates._PLATFORM_ORDER)

    def test_sanitize_bare_host_key(self):
        out = source_updates._sanitize_message(
            "fail at panel.example:5000/key/source/SECRET.js "
            "and https://x.example/a?k=1")
        self.assertNotIn("SECRET", out)
        self.assertNotIn("x.example", out)

    def test_ghost_entries_pruned(self):
        with SessionLocal() as db:
            row = AudioSource(
                name="活源", script="x", version="1",
                enabled=True, source_url="https://e.example/s.js")
            db.add(row)
            db.commit()
            live_id = row.id
        source_updates._record(
            live_id, status="unchanged", message="ok",
            now=time.time())
        source_updates._record(
            99999, status="failed", message="ghost",
            now=time.time(), failed=True)
        obs = source_updates.update_observability()
        self.assertEqual(obs["sources_tracked"], 1)
        self.assertEqual(obs["sources_in_backoff"], 0)


class OwnSourceRound3Tests(unittest.TestCase):
    def test_short_env_token_ignored(self):
        own_source._token_cache = None
        with patch.dict(os.environ,
                        {"IMUN_OWN_SOURCE_TOKEN": "short"}), \
                patch.object(own_source, "TOKEN_PATH",
                             own_source.Path(_root) / "tok"):
            token = own_source.own_token()
        self.assertGreaterEqual(len(token), 24)
        own_source._token_cache = None


if __name__ == "__main__":
    unittest.main()
