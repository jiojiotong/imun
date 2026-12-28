"""Dead-endpoint / proven-unsupported occupancy (2026-12-22).

Production shape (13:58-13:59 CST): 幻音's NXDOMAIN host
(music-dl.sayqz.com) still raced every song, and 裤佬SVIP's
unsupported searcher (streak 14, bench 1800s) kept being
restored/probed. Root causes: a dead-endpoint bench only demoted
the candidate to the second wave (0.35s in background, so any
healthy candidate slower than that still launched it and paid a
musicUrl call), a tier bucket containing only the dead source
launched it first-wave, and the unsupported half-open probe
interval capped at 480s inside an 1800s bench while the
uncovered-platform clause restored it beyond the healthy floor
-- as the sole searcher of its platform it launched first-wave
every probe round, however high the streak.
"""
import asyncio
import tempfile
import time
import unittest
from unittest.mock import patch

from app import lx_runtime
from app import resolve as R
from app.config import settings


def req(title="晴天", artist="周杰伦"):
    return R.ResolveRequest(title=title, artists=[artist],
                            duration_ms=269000, platform="qs",
                            platform_id="1")


def hit(name="晴天", song_id="kw1"):
    return {"name": name, "singer": "周杰伦", "id": song_id,
            "interval": "04:29"}


class OccupancyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._saved = (settings.song_cache_dir,
                       settings.song_cache_nas_dir,
                       R._bench_loaded, R._health_loaded,
                       R._identity_loaded)
        settings.song_cache_dir = self._tmp.name + "/cache"
        settings.song_cache_nas_dir = self._tmp.name + "/nas"
        R._bench_loaded = True
        R._health_loaded = True
        R._identity_loaded = True
        for table in (R._health, R._identity_cache,
                      R._identity_miss_cache, R._identity_inflight,
                      R._dead_endpoints, R._dead_hosts,
                      R._search_unsupported_until,
                      R._search_unsupported_streak,
                      R._search_slow_until, R._search_error_until,
                      R._search_error_streak, R._search_slow_streak,
                      R._search_bench_noted_at, R._search_probe_claims,
                      R._search_active):
            table.clear()
        R._background_identity_active = 0
        R._background_identity_queue.clear()

    def tearDown(self):
        for timer in (R._health_timer, R._bench_timer):
            if timer is not None:
                timer.cancel()
        (settings.song_cache_dir, settings.song_cache_nas_dir,
         R._bench_loaded, R._health_loaded,
         R._identity_loaded) = self._saved
        self._tmp.cleanup()

    def _bench_unsupported(self, sid, platform, streak, noted_ago,
                           until_in=1300):
        now = time.monotonic()
        for action in ("search", "musicSearch"):
            R._search_unsupported_until[
                (sid, f"h{sid}", platform, action)] = now + until_in
            R._search_unsupported_streak[
                (sid, f"h{sid}", platform, action)] = streak
            R._search_bench_noted_at[
                (sid, f"h{sid}", platform, action,
                 "unsupported")] = now - noted_ago

    # --- dead endpoint -------------------------------------------------
    async def test_dead_benched_candidate_never_launches(self):
        srcs = [
            {"id": 201, "name": "幻音音源", "script_hash": "h201"},
            {"id": 202, "name": "healthy", "script_hash": "h202"}]
        caps = {s["id"]: {"kw": {"actions": ["musicUrl"],
                                 "qualitys": ["flac"]}}
                for s in srcs}
        R._note_dead_endpoint(srcs[0], "kw", "music-dl.sayqz.com")
        calls = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls.append(source["id"])
            # Healthy slower than the 0.35s background wave: the
            # dead candidate used to launch second-wave here.
            await asyncio.sleep(0.6)
            return {"url": "https://cdn.example.com/song.flac"}

        def fake_probe(url, duration_ms, timeout_seconds=6.0):
            return {"ok": True, "kind": "playable", "message": ""}

        song = req()
        with patch.object(R.pool, "call", fake), \
                patch.object(R.audio_sources, "probe_media",
                             fake_probe):
            for _ in range(3):
                buckets = R._build_buckets(
                    song, srcs, caps, {"kw": "kw1"},
                    wave_delay=R.BACKGROUND_WAVE_DELAY)
                raced = [c.source["id"] for b in buckets.values()
                         for c in b]
                self.assertEqual(raced, [202])
                outcome = await R._race_buckets(
                    buckets, song, time.monotonic() + 5, [],
                    background=True)
                self.assertEqual(outcome[0].source["id"], 202)
        # 3 races: healthy called 3x, dead source 0x.
        self.assertEqual(calls, [202, 202, 202])

    async def test_dead_only_bucket_and_run_candidate_shortcut(self):
        src = {"id": 201, "name": "幻音音源", "script_hash": "h201"}
        caps = {201: {"kw": {"actions": ["musicUrl"],
                             "qualitys": ["flac"]}}}
        R._note_dead_endpoint(src, "kw", "music-dl.sayqz.com")
        # Sole candidate is dead-benched: no bucket at all (it
        # used to launch first-wave as an all-demoted bucket).
        self.assertEqual(
            R._build_buckets(req(), [src], caps, {"kw": "kw1"}),
            {})
        # A candidate built before the bench landed (concurrent
        # race) must not call musicUrl either.
        candidate = R._Candidate(src, "kw", "flac",
                                 {"songmid": "kw1"})
        calls = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls.append(source["id"])
            return {"url": "https://music-dl.sayqz.com/a.flac"}

        with patch.object(R.pool, "call", fake):
            kind, _url, reason, _ms = await R._run_candidate(
                candidate, req(), time.monotonic() + 5,
                background=True)
        self.assertEqual(calls, [])
        self.assertEqual(kind, "truncated")
        self.assertEqual(reason, "地址域名不存在")
        # Recovery: bench expiry and script-hash change both
        # make the source raceable again.
        key = (201, "h201", "kw")
        R._dead_endpoints[key] = (time.monotonic() - 1,
                                  "music-dl.sayqz.com")
        buckets = R._build_buckets(req(), [src], caps,
                                   {"kw": "kw1"})
        self.assertEqual(
            [c.source["id"] for b in buckets.values() for c in b],
            [201])
        R._note_dead_endpoint(src, "kw", "music-dl.sayqz.com")
        changed = dict(src, script_hash="h201-new")
        buckets = R._build_buckets(req(), [changed], caps,
                                   {"kw": "kw1"})
        self.assertEqual(
            [c.source["id"] for b in buckets.values() for c in b],
            [201])

    # --- proven unsupported -------------------------------------------
    async def test_high_streak_unsupported_not_probed_healthy_pool(self):
        # Streak 14, bench noted 481s ago: aged under the old
        # 480s probe cap, pool at the floor (2 healthy kw), tx
        # uncovered. It used to restore beyond the floor and
        # launch first-wave as tx's sole searcher, every round.
        self._bench_unsupported(201, "tx", streak=14, noted_ago=481)
        calls = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls.append(source["id"])
            if platform == "tx":
                raise lx_runtime.LXError("不支持搜索")
            return {"results": [hit(name=info["keyword"].split()[0])]}

        caps = {101: {"kw": {"actions": ["search"]}},
                102: {"kw": {"actions": ["search"]}},
                201: {"tx": {"actions": ["search"]}}}
        srcs = [{"id": i, "name": f"s{i}", "script_hash": f"h{i}"}
                for i in (101, 102, 201)]
        with patch.object(R.pool, "call", fake):
            for title in ("晴天", "稻香", "青花瓷"):
                pick = await R._search_identity(
                    req(title), srcs, caps, ["kw", "tx"], 5.0,
                    background=True)
                self.assertIsNotNone(pick)
        self.assertNotIn(201, calls)

    def test_unsupported_probe_interval_stretches_with_streak(self):
        source = {"id": 201, "name": "s201", "script_hash": "h201"}
        # At the long-bench streak there is no half-open
        # probe inside the 7-day bench at all.
        expected = {1: 60, 2: 120, 3: 240, 4: 480, 5: 960,
                    6: 1800, 9: 1800,
                    10: R.SEARCH_UNSUPPORTED_LONG_COOLDOWN_SECONDS,
                    14: R.SEARCH_UNSUPPORTED_LONG_COOLDOWN_SECONDS}
        for streak, seconds in expected.items():
            R._search_unsupported_streak[
                (201, "h201", "tx", "search")] = streak
            self.assertEqual(
                R._bench_probe_after(source, "tx", "unsupported",
                                     "search"),
                seconds, f"streak={streak}")
        # Slow/error keep the 480s cap: they are capable
        # searchers recovering, not proven-incapable ones.
        R._search_error_streak[(201, "h201", "tx")] = 14
        self.assertEqual(
            R._bench_probe_after(source, "tx", "error"),
            R.SEARCH_BENCH_PROBE_MAX_SECONDS)

    async def test_below_floor_probe_waits_for_stretched_interval(self):
        # Pool below the floor (1 healthy kw): a streak-5
        # unsupported bench noted 481s ago is no longer aged
        # (probe interval 960s); noted 961s ago it probes once.
        caps = {101: {"kw": {"actions": ["search"]}},
                201: {"tx": {"actions": ["search"]}}}
        srcs = [{"id": i, "name": f"s{i}", "script_hash": f"h{i}"}
                for i in (101, 201)]
        calls = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls.append(source["id"])
            if platform == "tx":
                raise lx_runtime.LXError("不支持搜索")
            return {"results": [hit(name="别的歌")]}

        self._bench_unsupported(201, "tx", streak=5, noted_ago=481)
        with patch.object(R.pool, "call", fake):
            await R._search_identity(
                req(), srcs, caps, ["kw", "tx"], 5.0,
                background=True)
        self.assertNotIn(201, calls)
        # Aged past the stretched interval: one probe round
        # (search + musicSearch spellings), then re-benched.
        self._bench_unsupported(201, "tx", streak=5, noted_ago=961)
        calls.clear()
        with patch.object(R.pool, "call", fake):
            await R._search_identity(
                req("稻香"), srcs, caps, ["kw", "tx"], 5.0,
                background=True)
        self.assertEqual(calls.count(201), 2)
        self.assertEqual(
            R._search_unsupported_streak[
                (201, "h201", "tx", "search")], 6)

    async def test_proven_unsupported_probe_single_flight_foreground(self):
        # Two concurrent taps, pool below the floor, aged
        # streak-5 bench: foreground used to bypass the probe
        # claim, so both taps probed the same bench at once.
        self._bench_unsupported(201, "tx", streak=5, noted_ago=961)
        caps = {101: {"kw": {"actions": ["search"]}},
                201: {"tx": {"actions": ["search"]}}}
        srcs = [{"id": i, "name": f"s{i}", "script_hash": f"h{i}"}
                for i in (101, 201)]
        calls = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls.append(source["id"])
            if platform == "tx":
                await asyncio.sleep(0.2)
                raise lx_runtime.LXError("不支持搜索")
            # Answer after both probe spellings land, or the
            # keyword loop's unsupported early-cut cancels the
            # probe mid-verdict.
            await asyncio.sleep(0.5)
            return {"results": [hit(name="别的歌")]}

        with patch.object(R.pool, "call", fake):
            await asyncio.gather(
                R._search_identity(req("晴天"), srcs, caps,
                                   ["kw", "tx"], 5.0,
                                   background=False),
                R._search_identity(req("稻香"), srcs, caps,
                                   ["kw", "tx"], 5.0,
                                   background=False))
        # One probe round = 2 spelling calls, not two rounds.
        self.assertEqual(calls.count(201), 2)

    async def test_low_streak_unsupported_still_probes_beyond_floor(self):
        # Recovery path preserved: a first/second-offence bench
        # (may be a misread refusal) still probes back for an
        # uncovered platform even with the pool at the floor.
        self._bench_unsupported(201, "tx", streak=2, noted_ago=121)
        caps = {101: {"kw": {"actions": ["search"]}},
                102: {"kw": {"actions": ["search"]}},
                201: {"tx": {"actions": ["search"]}}}
        srcs = [{"id": i, "name": f"s{i}", "script_hash": f"h{i}"}
                for i in (101, 102, 201)]
        calls = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls.append(source["id"])
            if platform == "tx":
                return {"results": [hit(song_id="tx1")]}
            return {"results": [hit(name="别的歌")]}

        with patch.object(R.pool, "call", fake):
            pick = await R._search_identity(
                req(), srcs, caps, ["kw", "tx"], 5.0,
                background=True)
        self.assertEqual(pick["id"], "tx1")
        self.assertIn(201, calls)
        # Answering cleared the bench/streak for that spelling.
        self.assertNotIn((201, "h201", "tx", "search"),
                         R._search_unsupported_streak)


if __name__ == "__main__":
    unittest.main()
