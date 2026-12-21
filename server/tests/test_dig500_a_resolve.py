"""dig500-a passes 1-50: server race/resolve deep dig.

Fixes pinned here (each reproduced before the fix):
- undeclared fallback suppressing a declared-tier health failure
- _run_candidate NameError on a pre-call (launch-delay) failure
- identity keyword search dropping hits of a task that completed
  after the wait batch was taken
- shared resolved re-probe capped by a short-budget leader
- prefetch stale-drop re-queue marker discarded by the old item
- finish() side-effect failure turning a playable address into 404
"""
import asyncio
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
_tmp = tempfile.mkdtemp(prefix="imun-dig500a-test-")
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_tmp}/t.db")
os.environ.setdefault("JWT_SECRET", "x" * 44)
os.environ.setdefault("SONG_CACHE_DIR", f"{_tmp}/cache")
os.environ.setdefault("SONG_CACHE_NAS_DIR", f"{_tmp}/nas")

from app import resolve as R  # noqa: E402


def req(**kw):
    data = dict(title="晴天", artists=["周杰伦"], duration_ms=240000)
    data.update(kw)
    return R.ResolveRequest(**data)


def src(i):
    return {"id": i, "name": f"s{i}", "script_hash": f"h{i}",
            "capabilities": {}}


def cand(i, token="flac", rank=0, undeclared=False):
    candidate = R._Candidate(src(i), "wy", token, {"songmid": "x"}, rank)
    candidate.undeclared = undeclared
    return candidate


class StateMixin(unittest.TestCase):
    def setUp(self):
        self._saved = (dict(R._health), R._health_loaded,
                       R._identity_loaded, dict(R._identity_cache),
                       dict(R._identity_miss_cache),
                       dict(R._resolved_cache),
                       dict(R._resolved_probe_inflight),
                       set(R._prefetch_inflight),
                       dict(R._prefetch_inflight_owners),
                       R._prefetch_gate)
        R._health.clear()
        R._health_loaded = True
        R._identity_loaded = True
        R._identity_cache.clear()
        R._identity_miss_cache.clear()
        R._resolved_cache.clear()
        R._resolved_probe_inflight.clear()
        R._prefetch_inflight.clear()
        R._prefetch_inflight_owners.clear()
        R._prefetch_gate = None

    def tearDown(self):
        for timer in (R._health_timer, R._identity_timer):
            if timer is not None:
                timer.cancel()
        (health, loaded, id_loaded, identity, miss, resolved,
         probe_inflight, prefetch, owners, gate) = self._saved
        R._health.clear(); R._health.update(health)
        R._health_loaded = loaded
        R._identity_loaded = id_loaded
        R._identity_cache.clear(); R._identity_cache.update(identity)
        R._identity_miss_cache.clear()
        R._identity_miss_cache.update(miss)
        R._resolved_cache.clear(); R._resolved_cache.update(resolved)
        R._resolved_probe_inflight.clear()
        R._resolved_probe_inflight.update(probe_inflight)
        R._prefetch_inflight.clear()
        R._prefetch_inflight.update(prefetch)
        R._prefetch_inflight_owners.clear()
        R._prefetch_inflight_owners.update(owners)
        R._prefetch_gate = gate


class RaceFixTests(StateMixin):
    def test_undeclared_fallback_does_not_suppress_declared_failure(self):
        async def fake(candidate, req_, deadline, background=False):
            candidate.called = True
            candidate.called_at = time.monotonic()
            if candidate.undeclared:
                return ("unreachable", "u1", "验活未确认", 10)
            return ("dead", "", "播放地址已失效", 10)

        async def run():
            with patch.object(R, "_run_candidate", fake):
                return await R._race_buckets(
                    {3: [cand(1, "128k", 3, undeclared=True)],
                     0: [cand(1, "flac", 0)]},
                    req(), time.monotonic() + 5, [], tier_grace=0.01)
        outcome = asyncio.run(run())
        self.assertEqual(outcome[1], "u1")
        self.assertEqual(R._health.get(1, {}).get("f"), 1)

    def test_declared_fallback_still_suppresses_own_failure(self):
        async def fake(candidate, req_, deadline, background=False):
            candidate.called = True
            candidate.called_at = time.monotonic()
            if candidate.token == "320k":
                return ("unreachable", "u1", "验活未确认", 10)
            return ("dead", "", "播放地址已失效", 10)

        async def run():
            with patch.object(R, "_run_candidate", fake):
                return await R._race_buckets(
                    {2: [cand(1, "320k", 2)], 0: [cand(1, "flac", 0)]},
                    req(), time.monotonic() + 5, [], tier_grace=0.01)
        outcome = asyncio.run(run())
        self.assertEqual(outcome[1], "u1")
        self.assertNotIn(1, R._health)

    def test_run_candidate_pre_call_failure_is_dead_not_nameerror(self):
        candidate = cand(1)
        candidate.delay = 0.01
        real_sleep = asyncio.sleep

        async def bad_sleep(delay):
            if delay == 0.01:
                raise RuntimeError("sleep boom")
            return await real_sleep(delay)

        async def run():
            with patch.object(R.asyncio, "sleep", bad_sleep):
                return await R._run_candidate(
                    candidate, req(), time.monotonic() + 2)
        kind, _url, _reason, _ms = asyncio.run(run())
        self.assertEqual(kind, "dead")


class IdentityKeywordFixTests(StateMixin):
    def test_done_after_batch_hits_are_collected(self):
        hit = {"name": "晴天", "singer": "周杰伦",
               "duration_ms": 240000, "extra": {}}

        async def one(source, platform, action, keyword, effective):
            return [dict(hit, platform=platform, id=platform + "1")], \
                "answered"

        real_wait = asyncio.wait
        calls = {"n": 0}

        async def wait_one(pending, timeout=None,
                           return_when=None):
            # Both searchers answer at once; hand back only the tx
            # task as the batch, leaving the completed kg task in
            # pending exactly as a completion racing the batch
            # would. Its hits must still be collected.
            done, _ = await real_wait(
                pending, timeout=timeout, return_when=return_when)
            calls["n"] += 1
            if calls["n"] == 1 and len(done) > 1:
                keep = {next(iter(done))}
                return keep, set(pending) - keep
            return done, set(pending) - done

        async def run():
            counts = {"answered": 0, "busy": 0, "error": 0,
                      "abandoned": 0}
            with patch.object(R.asyncio, "wait", wait_one):
                pick = await R._identity_keyword_search(
                    req(),
                    [(src(1), "tx", "search", ("search",)),
                     (src(2), "kg", "search", ("search",))],
                    time.monotonic() + 3, False, one,
                    lambda h: True,
                    lambda h: 0 if h["platform"] == "kg" else 1,
                    counts, time.monotonic(),
                    R._identity_cache_key(req(), ["tx", "kg"]),
                    ["tx", "kg"], set())
            return pick, counts
        pick, counts = asyncio.run(run())
        self.assertEqual(pick["platform"], "kg")
        self.assertEqual(counts["answered"], 2)
        self.assertEqual(counts["abandoned"], 0)


class ResolvedProbeFixTests(StateMixin):
    def test_long_waiter_not_capped_by_short_leader(self):
        entry = R._store_resolved(
            req(), cand(1), "https://cdn.example/a.flac", True)
        entry["verified_at"] = 0
        calls = []

        async def slow_probe(url, duration_ms, timeout):
            calls.append(timeout)
            await asyncio.sleep(min(timeout, 0.3))
            if timeout < 0.25:
                return {"ok": False, "kind": "timeout",
                        "message": "后端无响应（超时）"}
            return {"ok": True}

        async def run():
            with patch.object(R, "_probe", slow_probe):
                leader = asyncio.create_task(
                    R._probe_resolved_entry(entry, req(), 0.05))
                await asyncio.sleep(0.01)
                waiter = await R._probe_resolved_entry(
                    entry, req(), 1.0)
                return await leader, waiter
        leader_verdict, waiter_verdict = asyncio.run(run())
        self.assertEqual(leader_verdict["kind"], "timeout")
        self.assertTrue(waiter_verdict["ok"])
        self.assertEqual(len(calls), 2)


class PrefetchOwnerFixTests(StateMixin):
    def test_stale_drop_requeue_marker_survives_old_finally(self):
        async def run():
            gate = R._get_prefetch_gate()
            holders = [asyncio.create_task(
                gate.acquire(0, lambda: False, f"hold{i}"))
                for i in range(R.PREFETCH_CONCURRENCY)]
            await asyncio.sleep(0.02)
            request = req()
            key0 = R._prefetch_key(request, 7)
            R._prefetch_register_batch(7, {key0})
            # Old item queued behind the holders.
            R._queue_prefetch(request, 7, 1, R.PREFETCH_PRIORITY_NEXT)
            await asyncio.sleep(0.02)
            key = R._prefetch_key(request, 7)
            self.assertIn(key, R._prefetch_inflight)
            # Superseding batch: register generation 2 without the
            # song, drop stale (frees the key), then the song is
            # wanted again and re-queued under a new owner.
            R._prefetch_register_batch(7, set())
            gate.drop_stale()
            self.assertNotIn(key, R._prefetch_inflight)
            R._queue_prefetch(request, 7, 2, R.PREFETCH_PRIORITY_NEXT)
            self.assertIn(key, R._prefetch_inflight)
            # Let the dropped item wake and run its finally.
            await asyncio.sleep(0.05)
            self.assertIn(key, R._prefetch_inflight)
            for i in range(R.PREFETCH_CONCURRENCY):
                gate.release(0, f"hold{i}")
            await asyncio.sleep(0.05)
        with patch.object(R, "_resolve_track",
                          lambda *a, **k: asyncio.sleep(
                              0, result=(200, {}))), \
                patch.object(R, "_resolved_peek_warm",
                             lambda r: False):
            asyncio.run(run())


class FinishGuardFixTests(StateMixin):
    def _inner_with_winner(self, **patches):
        source = dict(src(1), script="x", capabilities={
            "wy": {"actions": ["musicUrl"], "qualitys": ["flac"]}})

        async def race(buckets, req_, budget_end, attempts,
                       background=False, **kw):
            candidate = list(buckets.values())[0][0]
            return (candidate, "https://cdn.example/a.flac", True, 10)

        async def run():
            with patch.object(
                    R, "_lookup_file",
                    lambda *a, **k: asyncio.sleep(0, result=None)), \
                    patch.object(
                        R, "_resolved_cache_hit",
                        lambda *a, **k: asyncio.sleep(0, result=None)), \
                    patch.object(R, "_load_sources",
                                 lambda: [source]), \
                    patch.object(R.pool, "peek", return_value=None), \
                    patch.object(
                        R, "_search_identity",
                        lambda *a, **k: asyncio.sleep(0, result=None)), \
                    patch.object(R, "_race_buckets", race):
                return await R._resolve_track_inner(
                    req(platform="wy", platform_id="1"), 7)
        return run

    def test_schedule_download_failure_still_serves(self):
        with patch.object(R.song_cache, "schedule_download",
                          side_effect=RuntimeError("disk boom")):
            status, body = asyncio.run(self._inner_with_winner()())
        self.assertEqual(status, 200)
        self.assertEqual(body["url"], "https://cdn.example/a.flac")

    def test_store_resolved_failure_still_serves(self):
        with patch.object(R.song_cache, "schedule_download",
                          lambda *a, **k: True), \
                patch.object(R, "_store_resolved",
                             side_effect=RuntimeError("cache boom")):
            status, body = asyncio.run(self._inner_with_winner()())
        self.assertEqual(status, 200)
        self.assertEqual(body["quality"], "flac")


if __name__ == "__main__":
    unittest.main()
