"""dig100b-a passes 1-10: server race/resolve, new angles.

1 candidate IO shape (musicUrl reply + musicInfo types)
2 probe mime/magic precedence (video/mp4 m4a, CDN mime spellings)
3 candidate launch floor past the race budget
4 first-wave source diversity
5 race attempt-row completeness (live losers, same-source fallback)
6 phase/cache exception robustness + cross-phase tie-break inputs
7 prefetch batch generation ordering vs cache-check latency
8 health score decay + last-winner bonus expiry
9 explicit-tier foreground cross-phase grace (phase_grace wiring
  is covered by construction; the race-level grace it reuses is
  covered in test_tier_upgrade)
10 unwrap envelope shapes (list/data-string/text-json/nested)
"""
import asyncio
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
_tmp = tempfile.mkdtemp(prefix="imun-dig100ba-test-")
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_tmp}/t.db")
os.environ.setdefault("JWT_SECRET", "x" * 44)
os.environ.setdefault("SONG_CACHE_DIR", f"{_tmp}/cache")
os.environ.setdefault("SONG_CACHE_NAS_DIR", f"{_tmp}/nas")

from app import audio_sources  # noqa: E402
from app import resolve as R  # noqa: E402


def req(title="晴天", **kw):
    kw.setdefault("artists", ["周杰伦"])
    kw.setdefault("duration_ms", 240000)
    return R.ResolveRequest(title=title, **kw)


def cand(sid=1, platform="wy", token="flac", rank=0):
    return R._Candidate(
        {"id": sid, "name": f"s{sid}", "script_hash": f"h{sid}"},
        platform, token, {"songmid": "1"}, rank)


class StateMixin(unittest.TestCase):
    def setUp(self):
        self._saved = (
            dict(R._health), R._health_loaded, R._last_winner,
            R._last_winner_platform, R._last_winner_at,
            dict(R._resolved_cache), dict(R._prefetch_generation),
            dict(R._prefetch_latest_keys),
            dict(R._prefetch_head_generation),
            dict(R._prefetch_head_latest_keys),
            set(R._prefetch_inflight), R._prefetch_gate)
        R._health.clear()
        R._health_loaded = True
        R._last_winner = None
        R._last_winner_platform = None
        R._last_winner_at = 0.0
        R._resolved_cache.clear()
        R._prefetch_generation.clear()
        R._prefetch_latest_keys.clear()
        R._prefetch_head_generation.clear()
        R._prefetch_head_latest_keys.clear()
        R._prefetch_inflight.clear()
        R._prefetch_gate = None

    def tearDown(self):
        for timer in (R._health_timer, R._identity_timer):
            if timer is not None:
                timer.cancel()
        (health, loaded, winner, winner_platform, winner_at,
         resolved, gen, latest, head_gen, head_latest, inflight,
         gate) = self._saved
        R._health.clear(); R._health.update(health)
        R._health_loaded = loaded
        R._last_winner = winner
        R._last_winner_platform = winner_platform
        R._last_winner_at = winner_at
        R._resolved_cache.clear(); R._resolved_cache.update(resolved)
        R._prefetch_generation.clear()
        R._prefetch_generation.update(gen)
        R._prefetch_latest_keys.clear()
        R._prefetch_latest_keys.update(latest)
        R._prefetch_head_generation.clear()
        R._prefetch_head_generation.update(head_gen)
        R._prefetch_head_latest_keys.clear()
        R._prefetch_head_latest_keys.update(head_latest)
        R._prefetch_inflight.clear()
        R._prefetch_inflight.update(inflight)
        R._prefetch_gate = gate


class Pass1CandidateShapeTest(StateMixin,
                             unittest.IsolatedAsyncioTestCase):
    async def test_url_spellings_normalised(self):
        for raw, want in (
                ("  https://cdn.example/a.flac  ",
                 "https://cdn.example/a.flac"),
                ("//cdn.example/a.flac",
                 "https://cdn.example/a.flac"),
                ("HTTPS://cdn.example/A.flac",
                 "https://cdn.example/A.flac")):
            async def fake_call(*a, **k):
                return {"url": raw}

            async def fake_probe(url, dur, timeout):
                return {"ok": True, "kind": "playable"}

            with patch.object(R.pool, "call", fake_call), \
                    patch.object(R, "_probe", fake_probe):
                kind, url, _reason, _ms = await R._run_candidate(
                    cand(), req(), time.monotonic() + 5)
            self.assertEqual((kind, url), ("live", want), raw)

    async def test_empty_url_dead_without_probe(self):
        async def fake_call(*a, **k):
            return {"url": "   "}

        async def fake_probe(url, dur, timeout):
            raise AssertionError("probe must not run")

        with patch.object(R.pool, "call", fake_call), \
                patch.object(R, "_probe", fake_probe):
            kind, url, _r, _ms = await R._run_candidate(
                cand(), req(), time.monotonic() + 5)
        self.assertEqual((kind, url), ("dead", ""))

    def test_music_info_declares_requested_tier_only(self):
        info = R._music_info(req(), "wy", "1", token="320k")
        self.assertEqual(info["types"],
                         [{"type": "320k", "size": ""}])
        self.assertEqual(info["_types"], {"320k": {"size": ""}})
        buckets = R._build_buckets(
            req(quality="128k"),
            [{"id": 1, "name": "s1", "script_hash": "h1"}],
            {1: {"wy": {"actions": ["musicUrl"],
                        "qualitys": ["flac", "128k"]}}},
            {"wy": "1"})
        tokens = {c.token for b in buckets.values() for c in b}
        self.assertEqual(tokens, {"128k"})
        only = next(iter(buckets.values()))[0]
        self.assertEqual(only.info["_types"], {"128k": {"size": ""}})


class Pass2ProbeMimeTest(StateMixin):
    def _probe(self, mime, body, url):
        def fake_fetch(u, method="GET", headers=None, max_bytes=0,
                       timeout=None):
            return {"status": 206,
                    "headers": {"content-type": mime,
                                "content-range":
                                    "bytes 0-41/5000000"},
                    "body": body, "url": u, "truncated": False}
        with patch.object(audio_sources, "fetch_public", fake_fetch):
            return audio_sources.probe_media(url, 240000)

    def test_video_mp4_labelled_m4a_plays(self):
        ftyp = b"\x00\x00\x00\x18ftypM4A " + b"\x00" * 32
        verdict = self._probe("video/mp4", ftyp,
                              "https://cdn.example/a.m4a")
        self.assertTrue(verdict["ok"], verdict)
        # A real video file (isom brand, .mp4) keeps the refusal;
        # the M4A brand above is an audio brand wherever it sits.
        verdict = self._probe(
            "video/mp4",
            b"\x00\x00\x00\x18ftypisom" + b"\x00" * 32,
            "https://cdn.example/a.mp4")
        self.assertFalse(verdict["ok"], verdict)
        verdict = self._probe("video/webm", ftyp,
                              "https://cdn.example/a.m4a")
        self.assertFalse(verdict["ok"], verdict)

    def test_cdn_mime_spellings(self):
        for mime, body, url in (
                ("audio/x-mpeg", b"ID3" + b"\x00" * 40,
                 "https://cdn.example/a.mp3"),
                ("audio/3gpp",
                 b"\x00\x00\x00\x18ftyp3gp4" + b"\x00" * 32,
                 "https://cdn.example/a.3gp")):
            verdict = self._probe(mime, body, url)
            self.assertTrue(verdict["ok"], (mime, verdict))


class Pass3LaunchFloorTest(StateMixin,
                           unittest.IsolatedAsyncioTestCase):
    async def test_delay_past_deadline_never_calls(self):
        candidate = cand()
        candidate.delay = 0.05
        calls = []

        async def fake_call(*a, **k):
            calls.append(1)
            return {"url": "https://cdn.example/a.flac"}

        with patch.object(R.pool, "call", fake_call):
            kind, _url, _r, _ms = await R._run_candidate(
                candidate, req(), time.monotonic() + 0.01)
        self.assertEqual(kind, "truncated")
        self.assertEqual(calls, [])
        self.assertFalse(candidate.called)


class Pass4FirstWaveDiversityTest(StateMixin):
    def test_one_source_cannot_fill_first_wave(self):
        sources = [{"id": i, "name": f"s{i}", "script_hash": f"h{i}"}
                   for i in (1, 2, 3, 4, 5)]
        caps = {1: {p: {"actions": ["musicUrl"],
                        "qualitys": ["flac"]}
                    for p in ("wy", "tx", "kg", "kw")}}
        for i in (2, 3, 4, 5):
            caps[i] = {"wy": {"actions": ["musicUrl"],
                              "qualitys": ["flac"]}}
        R._health[1] = {"s": 20, "f": 0, "streak": 0,
                        "last_fail": 0, "last_ok": time.time(),
                        "ss": 0, "sf": 0, "last_search": 0,
                        "hash": "h1"}
        buckets = R._build_buckets(
            req(), sources, caps,
            {"wy": "1", "tx": "2", "kg": "3", "kw": "4"})
        first = [c for c in buckets[0] if c.delay == 0.0]
        self.assertEqual(len(first), R.FIRST_WAVE)
        self.assertEqual(len({c.source["id"] for c in first}),
                         R.FIRST_WAVE)


class Pass5AttemptRowsTest(StateMixin,
                           unittest.IsolatedAsyncioTestCase):
    async def _race(self, candidates, fakes):
        attempts = []

        async def fake_run(candidate, req_, deadline,
                           background=False):
            return fakes[id(candidate)]

        with patch.object(R, "_run_candidate", fake_run):
            outcome = await R._race_buckets(
                {0: candidates}, req(),
                time.monotonic() + 5, attempts)
        return outcome, attempts

    async def test_live_loser_and_fallback_rows(self):
        winner, loser, fallback = cand(1), cand(2, "tx"), cand(3, "kg")
        fakes = {id(winner): ("live", "https://a/x.flac", "", 10),
                 id(loser): ("live", "https://b/x.flac", "", 10),
                 id(fallback): ("unreachable", "https://c/x.flac",
                                "后端无响应（超时）", 10)}
        outcome, attempts = await self._race(
            [winner, loser, fallback], fakes)
        self.assertIs(outcome[0], winner)
        rows = {(a["source_id"], a["result"]) for a in attempts}
        self.assertIn((2, "success"), rows)
        self.assertIn((3, "fail"), rows)

    async def test_same_source_fallback_row_kept(self):
        winner, fallback = cand(1), cand(1, "tx")
        fakes = {id(winner): ("live", "https://a/x.flac", "", 10),
                 id(fallback): ("unreachable", "https://c/x.flac",
                                "后端无响应（超时）", 10)}
        _outcome, attempts = await self._race(
            [winner, fallback], fakes)
        self.assertEqual(
            [(a["platform"], a["result"]) for a in attempts],
            [("tx", "fail")])


class Pass6RobustnessTest(StateMixin,
                          unittest.IsolatedAsyncioTestCase):
    async def test_resolved_probe_exception_is_network(self):
        entry = {"url": "https://cdn.example/a.flac",
                 "quality": "flac", "expires": time.monotonic() + 60,
                 "verified_at": 0.0, "confirmed": True}

        async def boom(url, dur, timeout):
            raise RuntimeError("probe bug")

        with patch.object(R, "_probe", boom):
            verdict = await R._probe_resolved_entry(entry, req(), 1.0)
        self.assertEqual(verdict["kind"], "network")
        self.assertFalse(verdict["ok"])

    async def test_confirm_cancel_clears_flag(self):
        entry = {"confirmed": False, "confirming": False,
                 "expires": time.monotonic() + 60}

        async def hang(url, dur, timeout):
            await asyncio.sleep(10)

        with patch.object(R, "_probe", hang):
            task = asyncio.create_task(R._confirm_unconfirmed(
                req(), cand(), "https://cdn.example/a.flac", entry))
            await asyncio.sleep(0.05)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertNotIn("confirming", entry)

    async def test_cache_task_failure_is_miss(self):
        async def boom():
            raise RuntimeError("cache bug")

        task = asyncio.create_task(boom())
        await asyncio.sleep(0.05)
        self.assertIsNone(
            R._cache_task_result(task, "file", req()))
        task2 = asyncio.create_task(boom())
        self.assertIsNone(
            await R._await_cache_task(task2, "file", req()))


class Pass7PrefetchOrderTest(StateMixin,
                             unittest.IsolatedAsyncioTestCase):
    async def test_slow_first_batch_cannot_supersede_second(self):
        spawned = []
        cancels = []

        async def fake_prefetch(rq, user_id, generation=0,
                                priority=0):
            spawned.append((rq.title, generation))

        async def slow_cached(rq):
            await asyncio.sleep(0.2 if rq.title == "旧" else 0.01)
            return False

        def item(title):
            return {"title": title, "artists": ["周杰伦"],
                    "duration_ms": 240000}

        with patch.object(R, "_prefetch_one", fake_prefetch), \
                patch.object(R, "_already_cached", slow_cached), \
                patch.object(R, "_cancel_stale_queued_downloads",
                             lambda reqs: cancels.append(
                                 [r.title for r in reqs])), \
                patch.object(R.runtime, "allowed", lambda *a: True):
            first = asyncio.create_task(R.prefetch_tracks(
                payload={"items": [item("旧")]},
                user=SimpleNamespace(id=77003)))
            await asyncio.sleep(0.05)
            second = await R.prefetch_tracks(
                payload={"items": [item("新")]},
                user=SimpleNamespace(id=77003))
            await first
            await asyncio.sleep(0.05)
        self.assertEqual(second["queued"], 1)
        # The second (current) batch holds the latest generation;
        # the stale first batch registered first, not last.
        self.assertEqual(
            R._prefetch_latest_keys[77003],
            {R._prefetch_key(req("新"), 77003)})
        self.assertEqual(cancels, [["旧"], ["新"]])

    async def test_cache_check_failure_still_queues(self):
        async def boom(rq):
            raise RuntimeError("nas bug")

        async def fake_prefetch(rq, user_id, generation=0,
                                priority=0):
            return None

        with patch.object(R, "_prefetch_one", fake_prefetch), \
                patch.object(R, "_already_cached", boom), \
                patch.object(R, "_cancel_stale_queued_downloads",
                             lambda reqs: 0), \
                patch.object(R.runtime, "allowed", lambda *a: True):
            result = await R.prefetch_tracks(
                payload={"items": [{"title": "甲",
                                    "artists": ["周杰伦"],
                                    "duration_ms": 240000}]},
                user=SimpleNamespace(id=77004))
            await asyncio.sleep(0.05)
        self.assertEqual(result["queued"], 1, result)


class Pass8HealthStalenessTest(StateMixin):
    def test_music_score_decays(self):
        R._health[9] = {"s": 20, "f": 0, "streak": 0,
                        "last_fail": 0,
                        "last_ok": time.time() - 365 * 86400,
                        "ss": 0, "sf": 0, "last_search": 0,
                        "hash": "h9"}
        self.assertLess(R._health_score(9, "h9"), 1.0)
        R._health[9]["last_ok"] = time.time()
        self.assertAlmostEqual(R._health_score(9, "h9"), 40.0,
                               delta=0.1)

    def test_winner_bonus_expires(self):
        R._set_last_winner(9, "wy")
        self.assertGreater(R._winner_bonus(9, "wy", "h9"), 0)
        R._last_winner_at = time.time() - \
            R.WINNER_BONUS_TTL_SECONDS - 1
        self.assertEqual(R._winner_bonus(9, "wy", "h9"), 0)


class Pass9ExplicitPhaseGraceTest(StateMixin,
                                  unittest.IsolatedAsyncioTestCase):
    async def test_explicit_flac_waits_sibling_grace(self):
        source = {"id": 1, "name": "s1", "script_hash": "h1",
                  "capabilities": {
                      p: {"actions": ["musicUrl"],
                          "qualitys": ["flac", "320k"]}
                      for p in ("wy", "tx")}}
        pick = {"platform": "tx", "id": "9", "extra": {}}
        race_calls = []

        async def fake_race(buckets, req_, budget_end, attempts,
                            background=False, **kw):
            race_calls.append(buckets)
            if len(race_calls) == 1:
                # Carried phase: 320k confirms at once.
                low = [c for b in buckets.values() for c in b
                       if c.token == "320k"][0]
                return (low, "https://a/x.mp3", True, 5)
            await asyncio.sleep(0.05)
            high = [c for b in buckets.values() for c in b
                    if c.token == "flac"][0]
            return (high, "https://b/x.flac", True, 50)

        async def none_async(*a, **k):
            return None

        async def fake_search(*a, **k):
            return pick

        async def fake_warm(source_):
            return None

        worker = SimpleNamespace(
            script_hash="h1", capabilities=source["capabilities"])
        with patch.object(R, "_lookup_file", none_async), \
                patch.object(R, "_resolved_cache_hit", none_async), \
                patch.object(R, "_load_sources",
                             lambda: [source]), \
                patch.object(R.pool, "worker_for", fake_warm), \
                patch.object(R.pool, "peek", lambda sid: worker), \
                patch.object(R, "_identity_cache_peek",
                             lambda r, p: pick), \
                patch.object(R, "_search_identity", fake_search), \
                patch.object(R, "_race_buckets", fake_race), \
                patch.object(R.song_cache, "schedule_download",
                             lambda *a, **k: True):
            status, body = await R._resolve_track_inner(
                req(quality="flac", platform="wy",
                    platform_id="1"), 1)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["quality"], "flac", body)


class Pass10UnwrapShapesTest(StateMixin,
                             unittest.IsolatedAsyncioTestCase):
    async def test_envelope_shapes(self):
        cases = [
            (b'[{"url":"https://cdn.example/a.flac"}]',
             "application/json"),
            (b'{"data":"https://cdn.example/a.flac"}',
             "application/json"),
            (b'{"url":"https://cdn.example/a.flac"}', "text/plain"),
            (b'{"data":{"data":{"url":'
             b'"https://cdn.example/a.flac"}}}',
             "application/json"),
            (b'{"result":[{"play_url":'
             b'"//cdn.example/a.flac"}]}', "application/json"),
        ]
        for body, ctype in cases:
            def fake_fetch(url, method="GET", headers=None,
                           max_bytes=0, timeout=None, body=body,
                           ctype=ctype):
                return {"status": 200,
                        "headers": {"content-type": ctype},
                        "body": b"" if method == "HEAD" else body,
                        "url": url, "truncated": False}
            with patch.object(audio_sources, "fetch_public",
                              fake_fetch):
                out = await R._unwrap_endpoint(
                    "https://api.example/api/play?type=url", 2.0)
            self.assertEqual(out, "https://cdn.example/a.flac",
                             body)


if __name__ == "__main__":
    unittest.main()
