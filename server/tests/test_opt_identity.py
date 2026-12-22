"""opt-identity: measured optimizations, production shapes scaled.

1. Zero-answer identity hedge: with production constants
   (hedge 1.8s + min window 1.6s > soft cap 2.5s) the timed
   hedge could never launch, so a hung first searcher meant a
   foreground miss with the second searcher idle. The hedge
   now launches at soft-cap expiry (zero answers only).
2. Adaptive exposure floor: a source with >=3 proven genuine
   deliveries at a tier shrinks its 4.5s background floor to
   2x its slowest proven delivery + 0.5s (min 2.0s); unknown
   or slow sources keep the full floor, and a genuine
   delivery inside the margin still wins.
3. Desired-tier file grace: a confirmed desired-tier address
   waits 50ms, not 300ms, for a slow file lookup to beat it;
   below-desired/unconfirmed keep the full grace.
4. Negative-cache variant reuse: a proven miss (or retry
   cooldown) filed under a platform superset covers subset
   requests; a subset miss never covers a superset request.
5. Pure title normalization is lru-cached (same results).
"""
import asyncio
import tempfile
import time
import unittest
from unittest.mock import patch

from app import lx_runtime
from app import resolve as R
from app import song_cache
from app.config import settings


def req(**kw):
    data = dict(title="晴天", artists=["周杰伦"], duration_ms=269000,
                platform="qs", platform_id="1")
    data.update(kw)
    return R.ResolveRequest(**data)


def hit(song_id="kw2"):
    return {"name": "晴天", "singer": "周杰伦", "id": song_id,
            "interval": "04:29"}


class OptIdentityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._saved = (dict(R._health), R._health_loaded,
                       R._identity_loaded, dict(R._identity_cache),
                       dict(R._identity_miss_cache),
                       dict(R._identity_inflight),
                       dict(R._tier_latency),
                       dict(R._search_error_until),
                       dict(R._search_slow_until),
                       settings.song_cache_dir,
                       settings.song_cache_nas_dir)
        settings.song_cache_dir = self._tmp.name + "/cache"
        settings.song_cache_nas_dir = self._tmp.name + "/nas"
        R._health.clear()
        R._health_loaded = True
        R._identity_loaded = True
        R._identity_cache.clear()
        R._identity_miss_cache.clear()
        R._identity_inflight.clear()
        R._tier_latency.clear()
        R._search_error_until.clear()
        R._search_slow_until.clear()
        R._health[101] = {
            "s": 0, "f": 0, "streak": 0, "last_fail": 0.0,
            "last_ok": 0.0, "ss": 10, "sf": 0,
            "last_search": time.time(), "hash": "h101"}

    def tearDown(self):
        for timer in (R._health_timer, R._identity_timer):
            if timer is not None:
                timer.cancel()
        (health, loaded, id_loaded, identity, miss, inflight,
         latency, error_until, slow_until,
         cache_dir, nas_dir) = self._saved
        R._health.clear(); R._health.update(health)
        R._health_loaded = loaded
        R._identity_loaded = id_loaded
        R._identity_cache.clear(); R._identity_cache.update(identity)
        R._identity_miss_cache.clear()
        R._identity_miss_cache.update(miss)
        R._identity_inflight.clear()
        R._identity_inflight.update(inflight)
        R._tier_latency.clear(); R._tier_latency.update(latency)
        R._search_error_until.clear()
        R._search_error_until.update(error_until)
        R._search_slow_until.clear()
        R._search_slow_until.update(slow_until)
        settings.song_cache_dir = cache_dir
        settings.song_cache_nas_dir = nas_dir
        self._tmp.cleanup()

    # -- 1. zero-answer hedge ------------------------------------
    async def test_zero_answer_hedge_launches_at_window(self):
        # Scaled production arithmetic: foreground hedge 0.15
        # + min window 0.16 > soft cap 0.25, first searcher
        # hangs to its call timeout. The zero-answer hedge
        # launches at its window (soft cap extends), not at
        # the cap; deadline leaves no keyword-2 window.
        calls = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls.append(source["id"])
            if source["id"] == 101:
                await asyncio.sleep(timeout or 5)
                raise lx_runtime.LXTimeout("search timeout")
            await asyncio.sleep(0.14)
            return {"results": [hit()]}
        srcs = [{"id": i, "name": f"s{i}", "script_hash": f"h{i}"}
                for i in (101, 102)]
        caps = {i: {"kw": {"actions": ["search"]}} for i in (101, 102)}
        with patch.object(R.pool, "call", fake), \
                patch.object(R, "IDENTITY_KEYWORD_SOFT_CAP", 0.25), \
                patch.object(R, "FOREGROUND_SEARCHER_HEDGE_SECONDS", 0.15), \
                patch.object(R, "HEDGE_MIN_WINDOW_SECONDS", 0.16), \
                patch.object(R, "SEARCH_CALL_TIMEOUT_SECONDS", 0.6):
            started = time.monotonic()
            pick = await R._search_identity(
                req(), srcs, caps, ["kw"], 0.55)
            elapsed = time.monotonic() - started
        self.assertEqual(pick["id"], "kw2")
        self.assertEqual(calls, [101, 102])
        self.assertLess(elapsed, 0.5)

    async def test_answer_after_hedge_does_not_cut_it(self):
        # First searcher answers empty just after the hedge
        # launched: arming the soft cap
        # must not abandon the hedge before it answers.
        calls = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls.append(source["id"])
            if source["id"] == 101:
                # Answers after the 0.15 hedge launch, before
                # the hedge answers at 0.29: the armed 0.25 soft
                # cap must extend, not cut the hedge.
                await asyncio.sleep(0.2)
                return {"results": [{"name": "别的歌",
                                     "singer": "周杰伦",
                                     "id": "x", "interval": "04:29"}]}
            await asyncio.sleep(0.14)
            return {"results": [hit()]}
        srcs = [{"id": i, "name": f"s{i}", "script_hash": f"h{i}"}
                for i in (101, 102)]
        caps = {i: {"kw": {"actions": ["search"]}} for i in (101, 102)}
        with patch.object(R.pool, "call", fake), \
                patch.object(R, "IDENTITY_KEYWORD_SOFT_CAP", 0.25), \
                patch.object(R, "FOREGROUND_SEARCHER_HEDGE_SECONDS", 0.15), \
                patch.object(R, "HEDGE_MIN_WINDOW_SECONDS", 0.16):
            pick = await R._search_identity(
                req(), srcs, caps, ["kw"], 2.0)
        self.assertEqual(pick["id"], "kw2")
        self.assertEqual(calls, [101, 102])  # one keyword only

    # -- 2. adaptive exposure floor ------------------------------
    def _race(self, delays, background=True):
        async def fake_run(candidate, rq, deadline_at,
                           background=False):
            candidate.called = True
            candidate.called_at = time.monotonic()
            delay = delays[candidate.source["id"]]
            await asyncio.sleep(delay)
            return ("live", "https://cdn.example/x", "",
                    int(delay * 1000))

        def cand(sid, token, rank):
            return R._Candidate(
                {"id": sid, "name": f"s{sid}",
                 "script_hash": f"h{sid}"}, "kw", token, {},
                rank=rank)
        buckets = {0: [cand(201, "flac24bit", 0)],
                   1: [cand(202, "flac", 1)]}
        with patch.object(R, "_run_candidate", fake_run):
            started = time.monotonic()
            outcome = asyncio.run(R._race_buckets(
                buckets, req(), time.monotonic() + 12, [],
                background=background))
            return outcome, time.monotonic() - started

    def test_adaptive_floor_shrinks_for_proven_fast_source(self):
        for _ in range(3):
            R._note_tier_latency(
                R._Candidate({"id": 201, "name": "s201",
                              "script_hash": "h201"},
                             "kw", "flac24bit", {}, rank=0), 800)
        # Proven max 0.8s -> floor 2.1s, not 4.5s.
        outcome, elapsed = self._race({201: 10.0, 202: 0.65})
        self.assertEqual(outcome[0].token, "flac")
        self.assertLess(elapsed, 2.6)
        self.assertGreater(elapsed, 1.9)

    def test_adaptive_floor_genuine_within_margin_wins(self):
        for _ in range(3):
            R._note_tier_latency(
                R._Candidate({"id": 201, "name": "s201",
                              "script_hash": "h201"},
                             "kw", "flac24bit", {}, rank=0), 800)
        outcome, elapsed = self._race({201: 1.4, 202: 0.65})
        self.assertEqual(outcome[0].token, "flac24bit")
        self.assertLess(elapsed, 1.7)

    def test_adaptive_floor_unknown_source_keeps_full(self):
        # Only 2 samples: not proven, full 4.5s floor (scaled
        # check via the helper, race would take 4.5s).
        cand = R._Candidate({"id": 201, "name": "s201",
                             "script_hash": "h201"},
                            "kw", "flac24bit", {}, rank=0)
        self.assertEqual(R._candidate_exposure(cand, 4.5), 4.5)
        R._note_tier_latency(cand, 800)
        R._note_tier_latency(cand, 800)
        self.assertEqual(R._candidate_exposure(cand, 4.5), 4.5)
        R._note_tier_latency(cand, 800)
        self.assertAlmostEqual(
            R._candidate_exposure(cand, 4.5), 2.1)
        # A slow proven source keeps (nearly) the full floor.
        slow = R._Candidate({"id": 203, "name": "s203",
                             "script_hash": "h203"},
                            "kw", "flac24bit", {}, rank=0)
        for _ in range(3):
            R._note_tier_latency(slow, 2500)
        self.assertEqual(R._candidate_exposure(slow, 4.5), 4.5)
        # Fake-tier (demoted) deliveries never record.
        fake = R._Candidate({"id": 204, "name": "s204",
                             "script_hash": "h204"},
                            "kw", "flac24bit", {}, rank=0)
        fake.token = "320k"
        for _ in range(3):
            R._note_tier_latency(fake, 100)
        self.assertNotIn((204, "h204", "kw", "flac24bit"),
                         R._tier_latency)

    # -- 3. desired-tier file grace ------------------------------
    async def _file_grace(self, token, confirmed):
        info = {"quality": "flac", "platform": "kw",
                "song_id": "1", "filename": "kw_1_flac_x.flac"}

        async def lookup(digest, quality, deadline=None):
            await asyncio.sleep(0.25)
            return info, "nas"

        async def resolved(rq, background=False):
            cand = R._Candidate({"id": 301, "name": "s301",
                                 "script_hash": "h301"},
                                "kw", token, {})
            return cand, "https://cdn.example/x", confirmed, {}
        with patch.object(R, "_lookup_file", lookup), \
                patch.object(R, "_resolved_cache_hit", resolved), \
                patch.object(R, "_schedule_upgrade",
                             lambda *a, **k: False), \
                patch.object(song_cache, "schedule_download",
                             lambda *a, **k: False), \
                patch.object(song_cache, "schedule_alias",
                             lambda *a, **k: False):
            started = time.monotonic()
            status, body = await R._resolve_track_inner(req(), 1)
            return status, body, time.monotonic() - started

    async def test_desired_confirmed_address_short_grace(self):
        status, body, elapsed = await self._file_grace(
            "flac", True)
        self.assertEqual(status, 200)
        self.assertEqual(body["source_name"], "s301")
        self.assertLess(elapsed, 0.15)

    async def test_below_desired_address_full_grace(self):
        status, body, elapsed = await self._file_grace(
            "320k", True)
        self.assertEqual(status, 200)
        self.assertEqual(body["source_name"], "缓存")
        self.assertGreaterEqual(elapsed, 0.25)

    async def test_unconfirmed_desired_address_full_grace(self):
        status, body, elapsed = await self._file_grace(
            "flac", False)
        self.assertEqual(status, 200)
        self.assertEqual(body["source_name"], "缓存")
        self.assertGreaterEqual(elapsed, 0.25)

    # -- 4. negative-cache variant reuse -------------------------
    async def test_miss_superset_covers_subset(self):
        key = R._identity_cache_key(req(), ["tx", "kg", "kw"])
        R._identity_miss_cache[key] = time.monotonic() + 300
        calls = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls.append(source["id"])
            return {"results": []}
        srcs = [{"id": 101, "name": "s101", "script_hash": "h101"}]
        caps = {101: {"kw": {"actions": ["search"]}}}
        with patch.object(R.pool, "call", fake):
            pick = await R._search_identity(
                req(), srcs, caps, ["kg", "kw"], 6.0,
                background=True)
        self.assertIsNone(pick)
        self.assertEqual(calls, [])

    async def test_miss_subset_never_covers_superset(self):
        key = R._identity_cache_key(req(), ["kg", "kw"])
        R._identity_miss_cache[key] = time.monotonic() + 300
        calls = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls.append((source["id"], platform))
            return {"results": [hit()]}
        srcs = [{"id": 101, "name": "s101", "script_hash": "h101"}]
        caps = {101: {"kw": {"actions": ["search"]},
                      "wy": {"actions": ["search"]}}}
        with patch.object(R.pool, "call", fake):
            pick = await R._search_identity(
                req(), srcs, caps, ["wy", "kg", "kw"], 6.0,
                background=True)
        self.assertEqual(pick["id"], "kw2")
        self.assertTrue(calls)

    async def test_retry_cooldown_superset_covers_subset(self):
        key = R._identity_cache_key(req(), ["tx", "kg", "kw"])
        R._identity_miss_cache[R._identity_retry_key(key)] = (
            time.monotonic() + 45)
        calls = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls.append(source["id"])
            return {"results": [hit()]}
        srcs = [{"id": 101, "name": "s101", "script_hash": "h101"}]
        caps = {101: {"kw": {"actions": ["search"]}}}
        with patch.object(R.pool, "call", fake):
            pick = await R._search_identity(
                req(), srcs, caps, ["kw"], 6.0, background=True)
        self.assertIsNone(pick)
        self.assertEqual(calls, [])

    # -- 5. cached normalization ---------------------------------
    def test_title_functions_cached_and_stable(self):
        title = "晴天 (Live) feat. 蔡依林 现场版"
        self.assertEqual(R._title_core_raw(title),
                         R._title_core_compute(title))
        self.assertEqual(R._version_tag(title),
                         R._version_tag_compute(title))
        self.assertEqual(R._title_feat_artists(title),
                         R._title_feat_artists_compute(title))
        self.assertEqual(R._normalized("周杰倫 Jay"),
                         "周杰伦jay")
        hits_before = R._title_core_cached.cache_info().hits
        R._title_core_raw(title)
        self.assertGreater(
            R._title_core_cached.cache_info().hits, hits_before)
        # Mutating a returned guest list must not poison cache.
        guests = R._title_feat_artists(title)
        guests.append("污染")
        self.assertNotIn("污染", R._title_feat_artists(title))


if __name__ == "__main__":
    unittest.main()
