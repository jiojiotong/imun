"""dig passes 1-10: server-side race (resolve.py).

1 fake-tier distinct-song strikes   6 dedupe leader failure
2 probe exception classification    7 prefetch gate cancel/release
3 race candidate-task exception     8 unwrap envelope/redirect pick
4 delivered-then-cut health         9 LRU refresh eviction
5 health decay resurrection        10 musicInfo/URL canonicalisation
"""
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
_tmp = tempfile.mkdtemp(prefix="imun-dig110-test-")
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_tmp}/t.db")
os.environ.setdefault("JWT_SECRET", "x" * 44)
os.environ.setdefault("SONG_CACHE_DIR", f"{_tmp}/cache")
os.environ.setdefault("SONG_CACHE_NAS_DIR", f"{_tmp}/nas")

from app import resolve as R  # noqa: E402


def req(**kw):
    kw.setdefault("title", "晴天")
    kw.setdefault("artists", ["周杰伦"])
    kw.setdefault("duration_ms", 240000)
    return R.ResolveRequest(**kw)


def cand(sid=1, token="flac", rank=0, platform="wy"):
    return R._Candidate(
        {"id": sid, "name": f"s{sid}", "script_hash": "h"},
        platform, token, {"songmid": "x"}, rank)


class StateMixin(unittest.TestCase):
    def setUp(self):
        self._saved = (dict(R._health), R._health_loaded,
                       dict(R._fake_tier), dict(R._inflight),
                       dict(R._inflight_durations),
                       dict(R._foreground_digests),
                       dict(R._prefetch_satisfied),
                       dict(R._upgrade_attempts))
        R._health.clear()
        R._health_loaded = True
        R._fake_tier.clear()
        R._inflight.clear()
        R._inflight_durations.clear()
        R._foreground_digests.clear()
        R._prefetch_satisfied.clear()
        R._upgrade_attempts.clear()
        self._flush = patch.object(
            R, "_schedule_health_flush", lambda: None)
        self._flush.start()

    def tearDown(self):
        self._flush.stop()
        for timer in (R._health_timer, R._identity_timer):
            if timer is not None:
                timer.cancel()
        (health, loaded, fake, inflight, durations, foreground,
         satisfied, upgrade) = self._saved
        R._health.clear(); R._health.update(health)
        R._health_loaded = loaded
        R._fake_tier.clear(); R._fake_tier.update(fake)
        R._inflight.clear(); R._inflight.update(inflight)
        R._inflight_durations.clear()
        R._inflight_durations.update(durations)
        R._foreground_digests.clear()
        R._foreground_digests.update(foreground)
        R._prefetch_satisfied.clear()
        R._prefetch_satisfied.update(satisfied)
        R._upgrade_attempts.clear()
        R._upgrade_attempts.update(upgrade)


class Pass1FakeTierTest(StateMixin):
    def test_aba_is_two_distinct_songs_not_three(self):
        source = {"id": 1, "name": "s", "script_hash": "h"}
        for title in ("A", "B", "A"):
            R._note_fake_tier(source, "wy", "flac", "320k", title)
        entry = R._fake_tier[(1, "h", "wy")]["flac"]
        self.assertEqual(entry["strikes"], 2)

    def test_same_title_different_artist_counts_twice(self):
        source = {"id": 1, "name": "s", "script_hash": "h"}
        for artist in ("歌手甲", "歌手乙"):
            candidate = cand()
            candidate.source = source
            R._demote_to_actual(
                candidate, {"actual_quality": "320k"},
                req(artists=[artist]))
        self.assertEqual(
            R._fake_tier[(1, "h", "wy")]["flac"]["strikes"], 2)
        self.assertTrue(R._fake_tier_benched(source, "wy", "flac"))

    def test_lone_old_strike_expires(self):
        source = {"id": 1, "name": "s", "script_hash": "h"}
        R._note_fake_tier(source, "wy", "flac", "320k", "A")
        entry = R._fake_tier[(1, "h", "wy")]["flac"]
        # Strike memory outlives the bench: a repeat fake just
        # past the bench still counts as the second strike.
        entry["last_at"] = time.monotonic() - (
            R.FAKE_TIER_BENCH_SECONDS + 1)
        entry["until"] = 0.0
        R._note_fake_tier(source, "wy", "flac", "320k", "B")
        self.assertEqual(entry["strikes"], 2)
        self.assertTrue(R._fake_tier_benched(source, "wy", "flac"))
        # Past the strike memory it is a lone strike again.
        entry["last_at"] = time.monotonic() - (
            R.FAKE_TIER_STRIKE_MEMORY_SECONDS + 1)
        entry["until"] = 0.0
        R._note_fake_tier(source, "wy", "flac", "320k", "C")
        self.assertEqual(entry["strikes"], 1)
        self.assertFalse(R._fake_tier_benched(source, "wy", "flac"))


class Pass2ProbeExceptionTest(StateMixin):
    def test_probe_raise_is_unreachable_not_dead(self):
        async def fake_call(*args, **kwargs):
            return {"url": "https://cdn.example/x.flac"}

        async def run():
            with patch.object(R.pool, "call", fake_call), \
                    patch.object(R.audio_sources, "probe_media",
                                 side_effect=RuntimeError("boom")):
                return await R._run_candidate(
                    cand(), req(), time.monotonic() + 5)

        kind, url, _reason, _ms = asyncio.run(run())
        self.assertEqual(kind, "unreachable")
        self.assertEqual(url, "https://cdn.example/x.flac")


class Pass3RaceExceptionTest(StateMixin):
    def test_candidate_task_exception_does_not_orphan_field(self):
        attempts = []

        async def flaky(candidate, _req, _deadline, background=False):
            if candidate.source["id"] == 1:
                raise RuntimeError("handler bug")
            await asyncio.sleep(0.05)
            return ("live", "https://cdn.example/x.flac", "", 10)

        async def run():
            with patch.object(R, "_run_candidate", flaky):
                return await R._race_buckets(
                    {0: [cand(1), cand(2)]}, req(),
                    time.monotonic() + 2, attempts)

        outcome = asyncio.run(run())
        self.assertEqual(outcome[1], "https://cdn.example/x.flac")
        self.assertEqual([a["source_id"] for a in attempts], [1])


class Pass4DeliveredCutTest(StateMixin):
    def test_delivered_candidate_cut_at_budget_no_health_failure(self):
        async def ok_call(*args, **kwargs):
            return {"url": "https://cdn.example/x.flac"}

        def slow_probe(url, duration_ms, timeout_seconds=6.0):
            time.sleep(1.0)
            return {"ok": True}

        attempts = []

        async def run():
            with patch.object(R.pool, "call", ok_call), \
                    patch.object(R.audio_sources, "probe_media",
                                 slow_probe):
                return await R._race_buckets(
                    {0: [cand(7)]}, req(),
                    time.monotonic() + 0.3, attempts)

        self.assertIsNone(asyncio.run(run()))
        self.assertEqual(attempts[0]["reason"], "验活未确认")
        self.assertNotIn(7, R._health)


class Pass5HealthDecayTest(StateMixin):
    def test_one_success_does_not_resurrect_old_history(self):
        old = time.time() - 60 * 86400
        R._health[1] = {"s": 20, "f": 0, "streak": 0,
                        "last_fail": 0, "last_ok": old, "ss": 0,
                        "sf": 0, "last_search": 0, "hash": "h"}
        self.assertAlmostEqual(R._health_score(1, "h"), 10.0,
                               places=1)
        R._record_health(1, True, script_hash="h")
        self.assertAlmostEqual(R._health_score(1, "h"), 12.0,
                               places=1)


class Pass6LeaderFailureTest(StateMixin):
    def test_follower_races_own_after_leader_exception(self):
        calls = 0

        async def inner(_req, _user, background=False, upgrade=False,
                        budget_seconds=None):
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.05)
            if calls == 1:
                raise RuntimeError("leader bug")
            return 200, {"url": "https://cdn.example/x.flac",
                         "attempts": []}

        async def run():
            with patch.object(R, "_resolve_track_inner", inner):
                leader = asyncio.create_task(
                    R._resolve_track(req(), 1, log=False))
                await asyncio.sleep(0.01)
                follower = asyncio.create_task(
                    R._resolve_track(req(), 1, log=False))
                return await asyncio.gather(leader, follower)

        (leader_status, _), (follower_status, _) = asyncio.run(run())
        self.assertEqual(leader_status, 404)
        self.assertEqual(follower_status, 200)
        self.assertEqual(calls, 2)


class Pass7GateTest(StateMixin):
    def test_cancel_after_grant_releases_key_record(self):
        async def run():
            gate = R._PrefetchGate(1)
            self.assertTrue(await gate.acquire(
                R.PREFETCH_PRIORITY_NEXT, lambda: False, "k1"))
            waiter = asyncio.create_task(gate.acquire(
                R.PREFETCH_PRIORITY_HEAD, lambda: False, "k2"))
            await asyncio.sleep(0.02)
            gate.release(R.PREFETCH_PRIORITY_NEXT, "k1")
            waiter.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await waiter
            self.assertEqual(gate.running, 0)
            self.assertEqual(gate.running_head, 0)
            self.assertEqual(gate._running_priorities, {})
            gate.release(R.PREFETCH_PRIORITY_HEAD, "k2")
            self.assertEqual(gate.running, 0)

        asyncio.run(run())

    def test_same_key_double_grant_releases_both(self):
        async def run():
            gate = R._PrefetchGate(2)
            self.assertTrue(await gate.acquire(0, lambda: False, "k"))
            self.assertTrue(await gate.acquire(0, lambda: False, "k"))
            gate.release(0, "k")
            self.assertEqual(gate.running, 1)
            gate.release(0, "k")
            self.assertEqual(gate.running, 0)
            self.assertEqual(gate._running_priorities, {})

        asyncio.run(run())


class Pass8UnwrapTest(StateMixin):
    def test_envelope_prefers_audio_url_over_cover(self):
        def fetch(url, method="GET", headers=None, max_bytes=0,
                  timeout=None):
            if method == "HEAD":
                return {"status": 200, "url": url, "body": b"",
                        "headers": {"content-type": "application/json"}}
            body = json.dumps({
                "url": "https://cdn.example/cover.jpg",
                "audio_url": "https://cdn.example/song.flac",
            }).encode()
            return {"status": 200, "url": url, "body": body,
                    "headers": {"content-type": "application/json"}}

        async def run():
            with patch.object(R.audio_sources, "fetch_public", fetch):
                return await R._unwrap_endpoint(
                    "https://api.example/api/x", 1.0)

        self.assertEqual(asyncio.run(run()),
                         "https://cdn.example/song.flac")

    def test_head_redirect_to_html_envelope_reads_body(self):
        def fetch(url, method="GET", headers=None, max_bytes=0,
                  timeout=None):
            if method == "HEAD":
                return {"status": 200, "body": b"",
                        "url": "https://api.example/landing",
                        "headers": {"content-type": "text/html"}}
            body = json.dumps(
                {"url": "https://cdn.example/song.flac"}).encode()
            return {"status": 200, "body": body,
                    "url": "https://api.example/landing",
                    "headers": {"content-type": "text/html"}}

        async def run():
            with patch.object(R.audio_sources, "fetch_public", fetch):
                return await R._unwrap_endpoint(
                    "https://api.example/api/x", 1.0)

        self.assertEqual(asyncio.run(run()),
                         "https://cdn.example/song.flac")


class Pass9LruTest(StateMixin):
    def test_satisfied_refresh_evicts_nobody(self):
        for i in range(R.CACHE_LIMIT):
            R._prefetch_satisfied[f"k{i}"] = time.monotonic() + 600
        request = req()
        R._prefetch_satisfied[R._prefetch_satisfied_key(request)] = \
            time.monotonic() + 600
        R._prefetch_satisfied.pop(next(iter(R._prefetch_satisfied)))
        before = len(R._prefetch_satisfied)
        R._note_prefetch_satisfied(request)
        self.assertEqual(len(R._prefetch_satisfied), before)
        self.assertEqual(
            next(reversed(R._prefetch_satisfied)),
            R._prefetch_satisfied_key(request))

    def test_upgrade_attempt_refresh_moves_to_recent_end(self):
        for i in range(R.CACHE_LIMIT):
            R._upgrade_attempts[f"d{i}"] = (time.monotonic(), 300)
        R._note_upgrade_attempt("d0", 300)
        self.assertIn("d0", R._upgrade_attempts)
        self.assertEqual(next(reversed(R._upgrade_attempts)), "d0")
        R._note_upgrade_attempt("new", 300)
        self.assertIn("d0", R._upgrade_attempts)
        self.assertNotIn("d1", R._upgrade_attempts)


class Pass10InputTest(StateMixin):
    def test_unicode_digit_handle_does_not_crash_music_info(self):
        info = R._music_info(
            req(platform="tx", platform_id="²"), "tx", "²")
        self.assertEqual(info["songId"], 0)
        info = R._music_info(req(), "tx", "mid",
                             extra={"songId": "9" * 30})
        self.assertEqual(info["songId"], 0)

    def test_normalize_embedded_whitespace_and_control(self):
        self.assertEqual(
            R._normalize_music_url(
                " https://cdn.example/a b.flac?x=1\t2\n"),
            "https://cdn.example/a%20b.flac?x=12")


if __name__ == "__main__":
    unittest.main()
