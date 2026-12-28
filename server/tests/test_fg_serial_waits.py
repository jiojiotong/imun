"""Foreground new-song serial waits (route 3).

Two pure waits removed from the cold foreground resolve chain,
each reproduced at production constants before the fix:

- Tier stagger / second-wave launch delay was a fixed sleep.
  When every earlier-delay candidate had already finished, the
  delayed candidate still slept out the remainder (foreground
  wave 1.0s: first wave dead at 0.2s, winner asleep until
  1.0s, its call+probe serial after that -- 1.35s race for a
  0.35s winner pipeline). The race now releases a delayed
  candidate once its head-start field is gone; with a live
  winner in hand only a higher tier is released (it is what
  the 0.3s grace is judging, and a second-wave higher tier
  used to sleep through the whole grace).

- Owner decision 2026-12-27 reversed the qs exception: qs
  direct races FIRST (the catalog is Qishui itself), so a
  qs-only carried race gets the IDENTITY_PHASE_DELAY head
  start over the identity search like any other carried
  platform, accepting that a qs 320k win can pre-empt a
  cross-platform flac.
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
_tmp = tempfile.mkdtemp(prefix="imun-fgserial-test-")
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


def cand(i, token="flac", rank=0, delay=0.0, platform="kw"):
    candidate = R._Candidate(src(i), platform, token,
                             {"songmid": "x"}, rank)
    candidate.delay = delay
    return candidate


class StateMixin(unittest.TestCase):
    def setUp(self):
        self._saved = (dict(R._health), R._health_loaded,
                       R._bench_loaded, R._identity_loaded,
                       dict(R._identity_cache),
                       dict(R._resolved_cache))
        R._health.clear()
        R._health_loaded = True
        R._bench_loaded = True
        R._identity_loaded = True
        R._identity_cache.clear()
        R._resolved_cache.clear()

    def tearDown(self):
        for timer in (R._health_timer, R._identity_timer,
                      R._bench_timer):
            if timer is not None:
                timer.cancel()
        (health, loaded, bench, id_loaded, identity,
         resolved) = self._saved
        R._health.clear(); R._health.update(health)
        R._health_loaded = loaded
        R._bench_loaded = bench
        R._identity_loaded = id_loaded
        R._identity_cache.clear(); R._identity_cache.update(identity)
        R._resolved_cache.clear(); R._resolved_cache.update(resolved)


def fake_pool(behaviour):
    """behaviour(source_id, token) -> (sleep, url-or-None-dead)."""
    async def call(source, platform, action, info, timeout=None,
                   background=False):
        sleep, url = behaviour(source["id"], info["type"])
        await asyncio.sleep(sleep)
        if url is None:
            raise R.LXError("dead")
        return {"url": url}
    return call


async def ok_probe(url, duration_ms, timeout):
    await asyncio.sleep(0.05)
    return {"ok": True,
            "actual_quality": "flac" if url.endswith(".flac")
            else "320k"}


class EarlyLaunchTests(StateMixin):
    def race(self, buckets, behaviour):
        async def run():
            t0 = time.monotonic()
            with patch.object(R.pool, "call",
                              fake_pool(behaviour)), \
                    patch.object(R, "_probe", ok_probe):
                outcome = await R._race_buckets(
                    buckets, req(), t0 + 9, [])
            return outcome, time.monotonic() - t0
        return asyncio.run(run())

    def test_second_wave_launches_when_first_wave_dead(self):
        # First wave dead at 0.2s; second wave (WAVE_DELAY=1.0)
        # winner pipeline 0.3 call + 0.05 probe. Was 1.35s.
        buckets = {0: [cand(1, delay=0.0),
                       cand(2, delay=R.WAVE_DELAY)]}
        outcome, elapsed = self.race(
            buckets,
            lambda i, t: (0.2, None) if i == 1
            else (0.3, "https://cdn.example/x.flac"))
        self.assertEqual(outcome[0].source["id"], 2)
        self.assertLess(elapsed, 0.95, elapsed)

    def test_tier_stagger_launches_when_higher_tier_dead(self):
        # flac dead at 0.1s; 320k stagger 0.35, pipeline 0.35.
        # Was 0.70s.
        buckets = {0: [cand(1, "flac", 0, 0.0)],
                   2: [cand(1, "320k", 2, R.TIER_LAUNCH_DELAYS[2])]}
        outcome, elapsed = self.race(
            buckets,
            lambda i, t: (0.1, None) if t == "flac"
            else (0.3, "https://cdn.example/x.mp3"))
        self.assertEqual(outcome[0].token, "320k")
        self.assertLess(elapsed, 0.6, elapsed)

    def test_higher_tier_released_inside_live_grace(self):
        # 320k live at ~0.15s; the only flac is second-wave
        # (delay 1.0). It used to sleep through the whole 0.3s
        # grace and 320k won at ~0.45s; released at the 320k
        # win, its 0.1 call + 0.05 probe lands inside grace.
        buckets = {0: [cand(2, "flac", 0, R.WAVE_DELAY)],
                   2: [cand(1, "320k", 2, 0.0)]}
        outcome, elapsed = self.race(
            buckets,
            lambda i, t: (0.1, "https://cdn.example/x.mp3")
            if t == "320k"
            else (0.1, "https://cdn.example/x.flac"))
        self.assertEqual(outcome[0].token, "flac")
        self.assertLess(elapsed, 0.6, elapsed)

    def test_delayed_not_released_while_earlier_pending(self):
        # First wave still running: the second wave keeps its
        # head-start sleep, and the live first-wave win ends
        # the race without ever calling it.
        called = []

        def behaviour(i, t):
            called.append(i)
            return (0.3, "https://cdn.example/x.flac")
        buckets = {0: [cand(1, delay=0.0),
                       cand(2, delay=R.WAVE_DELAY)]}
        outcome, elapsed = self.race(buckets, behaviour)
        self.assertEqual(outcome[0].source["id"], 1)
        self.assertEqual(called, [1])
        self.assertLess(elapsed, 0.8, elapsed)

    def test_lower_tier_not_released_under_live_winner(self):
        called = []

        def behaviour(i, t):
            called.append(t)
            return (0.1, "https://cdn.example/x.flac")
        buckets = {0: [cand(1, "flac", 0, 0.0)],
                   2: [cand(1, "320k", 2, R.TIER_LAUNCH_DELAYS[2])]}
        outcome, _elapsed = self.race(buckets, behaviour)
        self.assertEqual(outcome[0].token, "flac")
        self.assertEqual(called, ["flac"])


class QsFirstTests(StateMixin):
    """qs direct races first (owner decision 2026-12-27)."""

    def test_qs_real_tiers_launch_at_zero_delay(self):
        # One qs call = one backend request (Molan measured
        # 1.2-1.9s per tier, flac24bit slowest and fake), so
        # only the real tiers fire at once; 128k/flac24bit
        # wait for release_delayed / the 1.2s mark.
        sources = [{"id": 1, "name": "molan", "script_hash": "h1",
                    "capabilities": {"qs": {
                        "actions": ["musicUrl"],
                        "qualitys": ["128k", "320k", "flac",
                                     "flac24bit"]}}}]
        caps = {1: sources[0]["capabilities"]}
        buckets = R._build_buckets(
            req(platform="qs", platform_id="q1"), sources, caps,
            {"qs": "q1"})
        delays = {c.token: c.delay
                  for bucket in buckets.values() for c in bucket}
        self.assertEqual(delays, {"flac": 0.0, "320k": 0.0,
                                  "128k": 1.2, "flac24bit": 1.2})

    def test_qs_128k_only_source_not_delayed(self):
        sources = [{"id": 1, "name": "feichangdao",
                    "script_hash": "h1",
                    "capabilities": {"qs": {
                        "actions": ["musicUrl"],
                        "qualitys": ["128k"]}}}]
        caps = {1: sources[0]["capabilities"]}
        buckets = R._build_buckets(
            req(platform="qs", platform_id="q1"), sources, caps,
            {"qs": "q1"})
        delays = [c.delay for bucket in buckets.values()
                  for c in bucket]
        self.assertEqual(delays, [0.0])

    def test_probe_client_keepalive_covers_song_gap(self):
        # httpx default keepalive_expiry is 5s; measured first
        # probe to the Qishui CDN 2.48s vs 0.26s on reuse.
        from app import audio_sources
        captured = {}
        real = audio_sources._pinned_transport

        def factory(**kwargs):
            captured.update(kwargs)
            return real(**kwargs)

        saved = audio_sources._shared_probe_client
        audio_sources._shared_probe_client = None
        try:
            with patch.object(audio_sources, "_pinned_transport",
                              factory):
                audio_sources._probe_http_client()
            self.assertGreaterEqual(
                captured["limits"].keepalive_expiry, 120)
        finally:
            client = audio_sources._shared_probe_client
            audio_sources._shared_probe_client = saved
            if client is not None and client is not saved:
                client.close()

    def test_qs_low_win_waits_short_grace_for_higher_tier(self):
        # qs 320k live at ~0.15s; a cross-platform flac lands
        # at ~0.5s. The qs win no longer breaks outright over
        # a pending higher tier: the short background grace
        # (1.2s, no 4.5s exposure floor) lets the flac win.
        async def run(flac_sleep):
            t0 = time.monotonic()
            buckets = {
                0: [cand(2, "flac", 0, 0.0, platform="kw")],
                2: [cand(1, "320k", 2, 0.0, platform="qs")]}
            behaviour = lambda i, t: (  # noqa: E731
                (0.1, "https://cdn.example/x.mp3") if t == "320k"
                else (flac_sleep, "https://cdn.example/x.flac"))
            with patch.object(R.pool, "call",
                              fake_pool(behaviour)), \
                    patch.object(R, "_probe", ok_probe):
                outcome = await R._race_buckets(
                    buckets, req(), t0 + 9, [], background=True)
            return outcome, time.monotonic() - t0
        outcome, elapsed = asyncio.run(run(0.45))
        self.assertEqual(outcome[0].platform, "kw")
        self.assertEqual(outcome[0].token, "flac")
        self.assertLess(elapsed, 1.0, elapsed)
        # Flac slower than the short grace: qs settles at the
        # grace, far inside the 4.5s exposure floor a non-qs
        # low win would have held.
        outcome, elapsed = asyncio.run(run(3.0))
        self.assertEqual(outcome[0].platform, "qs")
        self.assertEqual(outcome[0].token, "320k")
        self.assertLess(elapsed, 2.0, elapsed)
        self.assertGreaterEqual(
            elapsed, R.QS_BACKGROUND_HIGHER_TIER_GRACE)


class QsPhaseDelayTests(StateMixin):
    def resolve_qs_or_wy(self, carried_platform):
        sources = [{"id": 1, "name": "s1", "script_hash": "h1",
                    "capabilities": {
                        carried_platform: {
                            "actions": ["musicUrl"],
                            "qualitys": ["flac"]},
                        "kw": {"actions": ["musicUrl", "search"],
                               "qualitys": ["flac"]}}}]
        starts = {}

        async def search(req_, sources_, caps, platforms, timeout,
                         background=False):
            starts["search"] = time.monotonic()
            await asyncio.sleep(0.05)
            return {"platform": "kw", "id": "kw1", "extra": {}}

        async def race(buckets, req_, budget_end, attempts,
                       background=False, **kw):
            plats = {c.platform for b in buckets.values()
                     for c in b}
            if carried_platform in plats:
                await asyncio.sleep(30)  # carried never wins
                return None
            await asyncio.sleep(0.05)
            return (cand(1, "flac", 0, platform="kw"),
                    "https://cdn.example/x.flac", True, 50)

        async def nothing(*args, **kwargs):
            return None

        async def run():
            t0 = time.monotonic()
            with patch.object(R, "_lookup_file", nothing), \
                    patch.object(R, "_resolved_cache_hit", nothing), \
                    patch.object(R, "_load_sources",
                                 lambda: sources), \
                    patch.object(R.pool, "worker_for", nothing), \
                    patch.object(R.pool, "peek",
                                 lambda sid: None), \
                    patch.object(R, "_search_identity", search), \
                    patch.object(R, "_race_buckets", race), \
                    patch.object(R.song_cache, "schedule_download",
                                 lambda *a, **k: None):
                status, _body = await R._resolve_track_inner(
                    req(platform=carried_platform,
                        platform_id="carried1"), user_id=1)
            return status, starts["search"] - t0
        return asyncio.run(run())

    def test_qs_only_carried_gets_head_start(self):
        # qs direct first (2026-12-27): identity search waits
        # out the head start behind the qs carried race.
        status, search_start = self.resolve_qs_or_wy("qs")
        self.assertEqual(status, 200)
        self.assertGreaterEqual(
            search_start, R.IDENTITY_PHASE_DELAY - 0.05)

    def test_wy_carried_keeps_head_start(self):
        status, search_start = self.resolve_qs_or_wy("wy")
        self.assertEqual(status, 200)
        self.assertGreaterEqual(
            search_start, R.IDENTITY_PHASE_DELAY - 0.05)


if __name__ == "__main__":
    unittest.main()
