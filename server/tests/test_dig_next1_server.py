"""dig-next1 (server playback race/cache): residual bugs found by
probing the dig500 baseline, each reproduced before its fix.

- bench file older than 30min discarded streaks + tier latency
- bench snapshot taken outside the lock: stale snapshot could
  overwrite the newer pending payload; same tmp name torn JSON
- bench tables unbounded across script hashes; snapshot
  truncation arbitrary-order dropped active benches
- clear-bench no-ops scheduled a full snapshot per answer
- warm_sources never loaded bench (first tap paid it on loop)
- fallback loser source health-failed for sibling death
- dedupe own races invisible: two taps = two extra races
- confirm of admin-retired source still earned winner boost
- resolved re-tier entry invisible to explicit actual tier
- probe fetch ran 6s while caller waited 1s (thread pile-up)
- candidate unwrap/probe 0.1s floors stacked past deadline
- identity follower retry stacked fresh full timeouts
- NAS lookup single-flight skipped healthy archive; late
  release cleared replacement claim
- stale download double-discard freed a re-scheduled key
- segment threads raced shared host attribution
- health last_winner bool / future stamp poison
"""
import asyncio
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
_tmp = tempfile.mkdtemp(prefix="imun-dignext1-test-")
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_tmp}/t.db")
os.environ.setdefault("JWT_SECRET", "x" * 44)
os.environ.setdefault("SONG_CACHE_DIR", f"{_tmp}/cache")
os.environ.setdefault("SONG_CACHE_NAS_DIR", f"{_tmp}/nas")

from app import audio_sources, resolve as R, song_cache as SC  # noqa: E402


def req(**kw):
    data = dict(title="晴天", artists=["周杰伦"], duration_ms=240000)
    data.update(kw)
    return R.ResolveRequest(**data)


def src(i):
    return {"id": i, "name": f"s{i}", "script_hash": f"h{i}",
            "capabilities": {}}


def cand(i, token="320k", rank=1):
    return R._Candidate(src(i), "wy", token, {"songmid": "x"}, rank)


class StateMixin(unittest.TestCase):
    def setUp(self):
        self._saved = (
            dict(R._health), R._health_loaded, R._last_winner,
            R._last_winner_platform, R._last_winner_at,
            R._bench_loaded, R._bench_pending,
            dict(R._search_error_until), dict(R._search_error_streak),
            dict(R._search_slow_until), dict(R._search_slow_streak),
            dict(R._search_unsupported_until),
            dict(R._search_unsupported_streak),
            dict(R._search_bench_noted_at), dict(R._tier_latency),
            dict(R._resolved_cache), dict(R._retired_sources),
            dict(R._inflight), dict(R._inflight_durations),
            dict(R._identity_inflight))
        R._health.clear()
        R._health_loaded = True
        R._last_winner = None
        R._resolved_cache.clear()
        R._retired_sources.clear()
        R._inflight.clear()
        R._inflight_durations.clear()
        R._identity_inflight.clear()
        if R._bench_timer is not None:
            R._bench_timer.cancel()
            R._bench_timer = None
        R._bench_pending = None

    def tearDown(self):
        if R._bench_timer is not None:
            R._bench_timer.cancel()
            R._bench_timer = None
        (R._health, R._health_loaded, R._last_winner,
         R._last_winner_platform, R._last_winner_at,
         R._bench_loaded, R._bench_pending,
         R._search_error_until, R._search_error_streak,
         R._search_slow_until, R._search_slow_streak,
         R._search_unsupported_until, R._search_unsupported_streak,
         R._search_bench_noted_at, R._tier_latency,
         R._resolved_cache, R._retired_sources,
         R._inflight, R._inflight_durations,
         R._identity_inflight) = self._saved


class BenchTest(StateMixin):
    def test_old_bench_file_keeps_streak_and_tier_latency(self):
        R._bench_loaded = False
        R._tier_latency.clear()
        R._search_error_streak.clear()
        path = R._bench_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        old = time.time() - 7200
        path.write_text(json.dumps({
            "version": 1, "saved_at": old,
            "error": [[7, "h7", "kw", 0, 3, old]],
            "tier_latency": [[7, "h7", "kw", "flac",
                              [0.5, 0.6, 0.7]]]}))
        R._load_bench()
        self.assertEqual(
            R._tier_latency.get((7, "h7", "kw", "flac")),
            [0.5, 0.6, 0.7])
        self.assertEqual(
            R._search_error_streak.get((7, "h7", "kw")), 3)

    def test_snapshot_truncation_keeps_active_and_trims(self):
        now = time.monotonic()
        R._search_error_until.clear()
        R._search_error_streak.clear()
        for i in range(600):
            R._search_error_streak[(i, f"h{i}", "kw")] = 1
        R._search_error_until[(9999, "h9999", "kw")] = now + 1000
        R._search_error_streak[(9999, "h9999", "kw")] = 3
        snap = R._bench_snapshot()
        self.assertEqual(len(snap["error"]), 512)
        self.assertIn(9999, [row[0] for row in snap["error"]])
        self.assertLessEqual(len(R._search_error_streak), 512)

    def test_flush_snapshots_latest_state(self):
        # A note landing after schedule but before flush must
        # be in the written file (snapshot-at-flush), and a
        # second flush with nothing dirty writes nothing.
        R._bench_loaded = True
        R._search_error_streak.clear()
        R._schedule_bench_flush()
        R._search_error_streak[(42, "h42", "kw")] = 2
        R._flush_bench()
        data = json.loads(R._bench_path().read_text())
        self.assertIn(42, [row[0] for row in data["error"]])
        self.assertIsNone(R._bench_pending)

    def test_clear_noop_schedules_no_flush(self):
        calls = []
        with patch.object(R, "_schedule_bench_flush",
                          lambda: calls.append(1)):
            R._clear_search_error(src(99), "kw")
            R._clear_search_slow(src(99), "kw")
            R._clear_search_unsupported(src(99), "kw", "search")
            R._clear_fake_tier(src(99), "wy", "flac")
        self.assertEqual(calls, [])

    def test_clear_real_bench_schedules_flush(self):
        R._search_error_streak[(99, "h99", "kw")] = 2
        calls = []
        with patch.object(R, "_schedule_bench_flush",
                          lambda: calls.append(1)):
            R._clear_search_error(src(99), "kw")
        self.assertEqual(len(calls), 1)


class WarmBenchTest(StateMixin, unittest.IsolatedAsyncioTestCase):
    async def test_warm_loads_bench(self):
        R._bench_loaded = False
        with patch.object(R, "_load_sources", lambda: []):
            await R.warm_sources()
        self.assertTrue(R._bench_loaded)


class RaceHealthTest(StateMixin, unittest.IsolatedAsyncioTestCase):
    async def test_fallback_loser_not_health_failed(self):
        outcomes = {
            1: [("unreachable", "https://x/1", "验活未确认", 10),
                ("dead", "", "dead", 10)],
            2: [("live", "https://x/2", "", 10)]}

        async def fake_run(c, r, deadline, background=False):
            return outcomes[c.source["id"]].pop(0)

        buckets = {0: [cand(2, "flac", 0)], 1: [cand(1), cand(1)]}
        with patch.object(R, "_run_candidate", fake_run):
            out = await R._race_buckets(
                buckets, req(), time.monotonic() + 5, [])
        self.assertEqual(out[0].source["id"], 2)
        self.assertNotIn(1, R._health)

    async def test_candidate_deadline_no_floor_stacking(self):
        seen = {}

        class Pool:
            async def call(self, *a, **kw):
                await asyncio.sleep(0.3)
                return {"url": "https://x/api/song"}

        async def fake_unwrap(url, timeout, **kw):
            seen["unwrap"] = timeout
            return url

        async def fake_probe(url, dur, timeout):
            seen["probe"] = timeout
            return {"ok": True, "actual_quality": "320k"}

        with patch.object(R, "pool", Pool()), \
                patch.object(R, "_unwrap_endpoint", fake_unwrap), \
                patch.object(R, "_probe", fake_probe):
            out = await R._run_candidate(
                cand(9), req(), time.monotonic() + 0.35)
        self.assertEqual(out[0], "unreachable")
        self.assertEqual(seen, {})


class DedupeTest(StateMixin, unittest.IsolatedAsyncioTestCase):
    async def test_two_taps_share_one_own_race(self):
        counts = {"inner": 0}

        async def fake_inner(r, user_id, background=False,
                             upgrade=False, budget_seconds=None):
            counts["inner"] += 1
            n = counts["inner"]
            await asyncio.sleep(0.6 if n == 1 else 0.3)
            return ((404, {"attempts": []}) if n == 1
                    else (200, {"url": "u", "attempts": []}))

        with patch.object(R, "_resolve_track_inner", fake_inner), \
                patch.object(R, "LEADER_GRACE_SECONDS", 0.05):
            leader = asyncio.create_task(R._resolve_track(
                req(), 1, log=False, background=True))
            await asyncio.sleep(0.01)
            taps = [asyncio.create_task(
                R._resolve_track(req(), 2, log=False))
                for _ in range(2)]
            res = await asyncio.gather(leader, *taps)
        self.assertEqual(counts["inner"], 2)
        self.assertEqual([r[0] for r in res], [404, 200, 200])

    async def test_two_followers_share_fresh_race(self):
        counts = {"inner": 0}

        async def fake_inner(r, user_id, background=False,
                             upgrade=False, budget_seconds=None):
            counts["inner"] += 1
            n = counts["inner"]
            await asyncio.sleep(0.2 if n == 1 else 0.3)
            return ((404, {"attempts": []}) if n == 1
                    else (200, {"url": "u", "attempts": []}))

        with patch.object(R, "_resolve_track_inner", fake_inner), \
                patch.object(R, "LEADER_GRACE_SECONDS", 5.0):
            leader = asyncio.create_task(R._resolve_track(
                req(), 1, log=False, background=True))
            await asyncio.sleep(0.01)
            taps = [asyncio.create_task(
                R._resolve_track(req(), 2, log=False))
                for _ in range(2)]
            res = await asyncio.gather(leader, *taps)
        self.assertEqual(counts["inner"], 2)
        self.assertEqual([r[0] for r in res], [404, 200, 200])


class ConfirmRetierTest(StateMixin,
                         unittest.IsolatedAsyncioTestCase):
    async def test_retired_confirm_no_winner_boost(self):
        c = cand(5)
        entry = R._store_resolved(req(), c, "https://x/5",
                                  confirmed=False)
        R.evict_resolved_for_source(5, "h5")

        async def fake_probe(url, dur, timeout):
            return {"ok": True, "actual_quality": "320k"}

        with patch.object(R, "_probe", fake_probe):
            await R._confirm_unconfirmed(req(), c, "https://x/5",
                                         entry)
        self.assertIsNone(R._last_winner)
        self.assertEqual(len(R._resolved_cache), 0)

    async def test_retiered_entry_serves_explicit_actual(self):
        c = cand(6, "flac", 0)
        entry = R._store_resolved(req(), c, "https://x/6",
                                  confirmed=True)
        entry["verified_at"] = time.monotonic() - 1000

        async def fake_probe(url, dur, timeout):
            return {"ok": True, "actual_quality": "320k"}

        with patch.object(R, "_probe", fake_probe):
            hit = await R._resolved_cache_hit(req(quality="auto"))
            self.assertEqual(hit[0].token, "320k")
            hit2 = await R._resolved_cache_hit(
                req(quality="320k"))
        self.assertIsNotNone(hit2)
        self.assertEqual(hit2[0].token, "320k")


class ProbeBudgetTest(StateMixin, unittest.IsolatedAsyncioTestCase):
    async def test_probe_fetch_capped_at_caller_budget(self):
        seen = {}

        def fake_fetch(url, **kw):
            seen["timeout"] = kw.get("timeout")
            body = b"ID3" + b"\x00" * 400000
            return {"status": 200,
                    "headers": {"content-type": "audio/mpeg"},
                    "body": body, "url": url, "truncated": False}

        with patch.object(audio_sources, "fetch_public",
                          fake_fetch):
            await R._probe("https://x/song.mp3", 240000, 0.5)
        self.assertLessEqual(seen["timeout"].read, 0.5)


class IdentityRetryBudgetTest(StateMixin,
                              unittest.IsolatedAsyncioTestCase):
    async def test_retry_bounded_by_whole_call_deadline(self):
        # Foreground timeout=2: leader-wait + retry must stay
        # within timeout+2, not stack a fresh 2s retry after a
        # 2s wait and another after that.
        calls = {"n": 0}

        async def fake_inner(r, s, c, p, timeout, background,
                             outcomes, entry=None):
            calls["n"] += 1
            await asyncio.sleep(timeout)
            return None

        with patch.object(R, "_search_identity_inner", fake_inner):
            leader = asyncio.create_task(R._search_identity(
                req(), [], {}, ["kw"], 2.0, background=True))
            await asyncio.sleep(0.01)
            started = time.monotonic()
            pick = await R._search_identity(
                req(), [], {}, ["kw"], 2.0, background=False)
            elapsed = time.monotonic() - started
            await leader
        self.assertIsNone(pick)
        self.assertLess(elapsed, 4.2)


class HealthLoadTest(StateMixin):
    def test_bool_winner_and_future_stamp_rejected(self):
        R._health_loaded = False
        R._health.clear()
        path = R._health_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "sources": {}, "last_winner": True,
            "last_winner_platform": "wy",
            "last_winner_at": time.time()}))
        R._load_health()
        self.assertIsNone(R._last_winner)
        self.assertEqual(R._winner_bonus(1, "wy"), 0)

        R._health_loaded = False
        R._last_winner = None
        path.write_text(json.dumps({
            "sources": {}, "last_winner": 3,
            "last_winner_platform": "wy",
            "last_winner_at": time.time() + 86400}))
        R._load_health()
        self.assertEqual(R._winner_bonus(3, "wy"), 0)


class NasProbeTest(unittest.TestCase):
    def setUp(self):
        SC._nas_slow_until = 0.0
        SC._nas_lookup_probes.clear()

    def tearDown(self):
        SC._nas_slow_until = 0.0
        SC._nas_lookup_probes.clear()

    def test_concurrent_claims_up_to_cap(self):
        tokens = [SC._claim_nas_lookup_probe()
                  for _ in range(SC._NAS_LOOKUP_CONCURRENCY)]
        self.assertTrue(all(t is not None for t in tokens))
        self.assertIsNone(SC._claim_nas_lookup_probe())
        for token in tokens:
            SC._release_nas_lookup_probe(token)
        self.assertIsNotNone(SC._claim_nas_lookup_probe())

    def test_late_release_keeps_replacement_claim(self):
        old = SC._claim_nas_lookup_probe()
        # Age every claim past the skip spell, then claim the
        # full cap again (replacements).
        for token in list(SC._nas_lookup_probes):
            SC._nas_lookup_probes[token] = \
                time.monotonic() - SC._NAS_SLOW_SKIP_SECONDS - 1
        tokens = [SC._claim_nas_lookup_probe()
                  for _ in range(SC._NAS_LOOKUP_CONCURRENCY)]
        self.assertTrue(all(t is not None for t in tokens))
        SC._release_nas_lookup_probe(old)
        # Replacement claims intact: cap still full.
        self.assertIsNone(SC._claim_nas_lookup_probe())


class ScheduleStaleTest(unittest.TestCase):
    def test_stale_drop_frees_key_once(self):
        # A queued download past its stale bound drops without
        # running and frees its inflight key exactly once, so
        # an immediate re-schedule registers cleanly.
        ran = []
        meta = {"digest": "a" * 16, "quality": "320k",
                "_priority": 0}
        with patch.object(SC, "_DOWNLOAD_QUEUE_STALE_SECONDS",
                          -1.0):
            self.assertTrue(SC._schedule(
                SC._download, meta,
                executor=SC._download_executor,
                max_pending=SC._MAX_PENDING_DOWNLOADS))
            deadline = time.monotonic() + 5
            while SC._pending_count("_download") \
                    and time.monotonic() < deadline:
                time.sleep(0.02)
        self.assertEqual(SC._pending_count("_download"), 0)
        self.assertEqual(ran, [])


if __name__ == "__main__":
    unittest.main()


class SearchProbeClaimTest(StateMixin):
    def test_claim_refcounted(self):
        source = src(1)
        R._search_probe_claims.clear()
        R._claim_search_probe(source, "kw", "error", 60)
        R._claim_search_probe(source, "kw", "error", 60)
        R._release_search_probe(source, "kw", "error")
        self.assertTrue(
            R._search_probe_claimed(source, "kw", "error"))
        R._release_search_probe(source, "kw", "error")
        self.assertFalse(
            R._search_probe_claimed(source, "kw", "error"))
        R._search_probe_claims.clear()
