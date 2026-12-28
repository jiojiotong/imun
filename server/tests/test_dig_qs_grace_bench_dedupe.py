"""Deep-dig batch: qs grace/probe, long benches, dedupe keys.

- qs low confirmed win waits a short grace for a pending
  higher tier (race + cross-phase); desired-tier qs wins now.
- explicit flac24bit qs launches flac at t=0, not 320k;
  upgrade qs launches only the desired real tier at t=0.
- qs foreground probe timeout is 1.8s, others unchanged.
- proven unsupported streak >= 10 benches 7 days, no
  half-open probe inside it; other searchers unaffected.
- auto/explicit-flac dedupe+prefetch keys merge, explicit
  low tiers stay separate, qs-ID identity ignores artist/tag
  spelling forks; explicit follower never served above its
  ceiling by an auto leader.
- fake-tier bench 24h, strike memory 7d; a quality-refusal
  error strikes the claimed tier like fake bytes do.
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
_tmp = tempfile.mkdtemp(prefix="imun-digqs-test-")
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
    TABLES = ("_health", "_fake_tier", "_search_unsupported_until",
              "_search_unsupported_streak", "_search_bench_noted_at",
              "_search_error_until", "_search_error_streak",
              "_search_slow_until", "_search_slow_streak",
              "_resolved_cache", "_identity_cache", "_inflight",
              "_inflight_durations", "_prefetch_inflight",
              "_prefetch_inflight_owners",
              "_prefetch_song_inflight", "_prefetch_satisfied")

    def setUp(self):
        self._saved = {name: (set(getattr(R, name))
                              if isinstance(getattr(R, name), set)
                              else dict(getattr(R, name)))
                       for name in self.TABLES}
        self._flags = (R._health_loaded, R._bench_loaded,
                       R._identity_loaded)
        for name in self.TABLES:
            getattr(R, name).clear()
        R._health_loaded = True
        R._bench_loaded = True
        R._identity_loaded = True

    def tearDown(self):
        for timer in (R._health_timer, R._identity_timer,
                      R._bench_timer):
            if timer is not None:
                timer.cancel()
        for name, saved in self._saved.items():
            table = getattr(R, name)
            table.clear()
            table.update(saved)
        (R._health_loaded, R._bench_loaded,
         R._identity_loaded) = self._flags


def fake_pool(behaviour):
    async def call(source, platform, action, info, timeout=None,
                   background=False):
        sleep, url = behaviour(source["id"], info["type"])
        await asyncio.sleep(sleep)
        if url is None:
            raise R.LXError("dead")
        return {"url": url}
    return call


async def ok_probe(url, duration_ms, timeout):
    await asyncio.sleep(0.02)
    return {"ok": True,
            "actual_quality": "flac" if url.endswith(".flac")
            else "320k" if url.endswith(".mp3") else "128k"}


class QsGraceRaceTests(StateMixin):
    def race(self, buckets, behaviour, background=False, request=None):
        async def run():
            t0 = time.monotonic()
            with patch.object(R.pool, "call",
                              fake_pool(behaviour)), \
                    patch.object(R, "_probe", ok_probe):
                outcome = await R._race_buckets(
                    buckets, request or req(), t0 + 9, [],
                    background=background)
            return outcome, time.monotonic() - t0
        return asyncio.run(run())

    def test_qs_128k_waits_fg_grace_for_flac(self):
        # 128k-only qs confirms first; genuine flac in flight
        # confirms inside the 0.5s foreground grace and wins.
        buckets = {0: [cand(2, "flac", 0, 0.0, "kw")],
                   3: [cand(1, "128k", 3, 0.0, "qs")]}
        outcome, elapsed = self.race(
            buckets,
            lambda i, t: (0.05, "https://cdn.example/x.aac")
            if t == "128k"
            else (0.35, "https://cdn.example/x.flac"))
        self.assertEqual(outcome[0].token, "flac")
        self.assertLess(elapsed, 0.9, elapsed)

    def test_qs_low_settles_after_fg_grace(self):
        buckets = {0: [cand(2, "flac", 0, 0.0, "kw")],
                   3: [cand(1, "128k", 3, 0.0, "qs")]}
        outcome, elapsed = self.race(
            buckets,
            lambda i, t: (0.05, "https://cdn.example/x.aac")
            if t == "128k"
            else (2.0, "https://cdn.example/x.flac"))
        self.assertEqual(outcome[0].platform, "qs")
        self.assertGreaterEqual(elapsed, R.QS_HIGHER_TIER_GRACE)
        self.assertLess(elapsed, 1.2, elapsed)

    def test_qs_desired_tier_wins_at_once(self):
        # qs flac (auto desired, best pending rank) does not
        # wait for a pending flac24bit.
        buckets = {0: [cand(1, "flac", 0, 0.0, "qs")],
                   1: [cand(2, "flac24bit", 1, 0.0, "kw")]}
        outcome, elapsed = self.race(
            buckets,
            lambda i, t: (0.05, "https://cdn.example/x.flac")
            if t == "flac"
            else (0.4, "https://cdn.example/x.flac"))
        self.assertEqual(outcome[0].platform, "qs")
        self.assertLess(elapsed, 0.35, elapsed)

    def test_delayed_higher_released_inside_qs_grace(self):
        # Second-wave flac (delay 1.0) is released when the qs
        # low win starts the short grace, not left asleep.
        buckets = {0: [cand(2, "flac", 0, R.WAVE_DELAY, "kw")],
                   2: [cand(1, "320k", 2, 0.0, "qs")]}
        outcome, elapsed = self.race(
            buckets,
            lambda i, t: (0.05, "https://cdn.example/x.mp3")
            if t == "320k"
            else (0.1, "https://cdn.example/x.flac"))
        self.assertEqual(outcome[0].token, "flac")
        self.assertLess(elapsed, 0.9, elapsed)


class QsCrossPhaseTests(StateMixin):
    def resolve(self, identity_sleep):
        sources = [{"id": 1, "name": "s1", "script_hash": "h1",
                    "capabilities": {
                        "qs": {"actions": ["musicUrl"],
                               "qualitys": ["320k"]},
                        "kw": {"actions": ["musicUrl", "search"],
                               "qualitys": ["flac"]}}}]

        async def search(req_, sources_, caps, platforms,
                         timeout, background=False):
            return {"platform": "kw", "id": "kw1", "extra": {}}

        async def race(buckets, req_, budget_end, attempts,
                       background=False, **kw):
            plats = {c.platform for b in buckets.values()
                     for c in b}
            if "qs" in plats:
                await asyncio.sleep(0.05)
                return (cand(1, "320k", 2, 0.0, "qs"),
                        "https://cdn.example/x.mp3", True, 50)
            await asyncio.sleep(identity_sleep)
            return (cand(1, "flac", 0, 0.0, "kw"),
                    "https://cdn.example/x.flac", True, 50)

        async def nothing(*args, **kwargs):
            return None

        async def run():
            t0 = time.monotonic()
            with patch.object(R, "_lookup_file", nothing), \
                    patch.object(R, "_resolved_cache_hit",
                                 nothing), \
                    patch.object(R, "_load_sources",
                                 lambda: sources), \
                    patch.object(R.pool, "worker_for", nothing), \
                    patch.object(R.pool, "peek",
                                 lambda sid: None), \
                    patch.object(R, "_search_identity", search), \
                    patch.object(R, "_race_buckets", race), \
                    patch.object(R, "_schedule_upgrade",
                                 lambda *a, **k: False), \
                    patch.object(R.song_cache,
                                 "schedule_download",
                                 lambda *a, **k: None):
                status, body = await R._resolve_track_inner(
                    req(platform="qs", platform_id="q1"),
                    user_id=1)
            return status, body, time.monotonic() - t0
        return asyncio.run(run())

    def test_identity_flac_inside_qs_grace_wins(self):
        status, body, _elapsed = self.resolve(0.1)
        self.assertEqual(status, 200)
        self.assertEqual(body["quality"], "flac")

    def test_qs_settles_after_cross_phase_grace(self):
        status, body, elapsed = self.resolve(2.0)
        self.assertEqual(status, 200)
        self.assertEqual(body["quality"], "320k")
        self.assertLess(elapsed, 1.2, elapsed)


class QsDelayTests(StateMixin):
    def delays(self, request, tier_delays=None):
        sources = [{"id": 1, "name": "molan", "script_hash": "h1",
                    "capabilities": {"qs": {
                        "actions": ["musicUrl"],
                        "qualitys": ["128k", "320k", "flac",
                                     "flac24bit"]}}}]
        caps = {1: sources[0]["capabilities"]}
        kwargs = {}
        if tier_delays is not None:
            kwargs["tier_delays"] = tier_delays
            kwargs["wave_delay"] = R.BACKGROUND_WAVE_DELAY
        buckets = R._build_buckets(
            request, sources, caps, {"qs": "q1"}, **kwargs)
        return {c.token: c.delay
                for bucket in buckets.values() for c in bucket}

    def test_explicit_flac24bit_launches_flac_not_320k(self):
        delays = self.delays(req(platform="qs", platform_id="q1",
                                 quality="flac24bit"))
        self.assertEqual(delays["flac24bit"], 0.0)
        self.assertEqual(delays["flac"], 0.0)
        self.assertEqual(delays["320k"], 1.2)
        self.assertEqual(delays["128k"], 1.2)

    def test_upgrade_qs_only_desired_real_tier_at_zero(self):
        delays = self.delays(
            req(platform="qs", platform_id="q1"),
            tier_delays=R.UPGRADE_TIER_LAUNCH_DELAYS)
        self.assertEqual(delays, {"flac": 0.0, "flac24bit": 1.2,
                                  "320k": 1.2, "128k": 1.2})
        delays = self.delays(
            req(platform="qs", platform_id="q1",
                quality="flac24bit"),
            tier_delays=R.UPGRADE_TIER_LAUNCH_DELAYS)
        self.assertEqual(delays["flac24bit"], 0.0)
        self.assertEqual(delays["flac"], 1.2)
        self.assertEqual(delays["320k"], 1.2)


class QsProbeTests(StateMixin):
    def test_qs_fg_probe_timeout_widened(self):
        seen = []

        async def capture(url, duration_ms, timeout):
            seen.append(timeout)
            return {"ok": True, "actual_quality": "flac"}

        async def url_call(source, platform, action, info,
                           timeout=None, background=False):
            return {"url": "https://cdn.example/x.flac"}

        async def run():
            with patch.object(R.pool, "call", url_call), \
                    patch.object(R, "_probe", capture):
                for platform, background in (
                        ("qs", False), ("kw", False),
                        ("qs", True)):
                    await R._run_candidate(
                        cand(1, "flac", 0, 0.0, platform), req(),
                        time.monotonic() + 9,
                        background=background)
        asyncio.run(run())
        self.assertEqual(seen, [R.QS_PROBE_TIMEOUT,
                                R.PROBE_TIMEOUT,
                                R.BACKGROUND_PROBE_TIMEOUT])
        self.assertEqual(R.QS_PROBE_TIMEOUT, 1.8)


class UnsupportedLongBenchTests(StateMixin):
    def test_streak_10_benches_seven_days_no_half_open(self):
        source = src(7)
        for _ in range(R.SEARCH_UNSUPPORTED_LONG_STREAK):
            R._note_search_unsupported(source, "kw", "search")
        key = (7, "h7", "kw", "search")
        remaining = R._search_unsupported_until[key] \
            - time.monotonic()
        self.assertGreater(
            remaining,
            R.SEARCH_UNSUPPORTED_LONG_COOLDOWN_SECONDS - 60)
        self.assertTrue(
            R._search_unsupported_benched(source, "kw", "search"))
        # No half-open probe inside the long bench, even aged
        # past the old 1800s bench.
        self.assertEqual(
            R._bench_probe_after(source, "kw", "unsupported",
                                 "search"),
            R.SEARCH_UNSUPPORTED_LONG_COOLDOWN_SECONDS)
        noted = R._search_bench_noted_at[key + ("unsupported",)]
        self.assertFalse(R._bench_probe_aged(
            source, "kw", "unsupported", "search",
            now=noted + R.SEARCH_UNSUPPORTED_COOLDOWN_SECONDS + 1))
        # Script-hash change is a fresh key: not benched.
        changed = dict(source, script_hash="h7b")
        self.assertFalse(
            R._search_unsupported_benched(changed, "kw", "search"))
        # Another searcher / spelling is unaffected.
        self.assertFalse(R._search_unsupported_benched(
            src(8), "kw", "search"))
        self.assertFalse(R._search_unsupported_benched(
            source, "kw", "musicSearch"))

    def test_existing_long_streak_extended_without_new_probe(self):
        # Production shape: streak 55 noted under the old
        # 1800s bench. The effective bench extends from the
        # note; no extra probe is paid to learn it.
        source = src(9)
        key = (9, "h9", "kw", "search")
        now = time.monotonic()
        R._search_unsupported_streak[key] = 55
        R._search_unsupported_until[key] = now - 1  # old expiry
        R._search_bench_noted_at[key + ("unsupported",)] = \
            now - R.SEARCH_UNSUPPORTED_COOLDOWN_SECONDS
        self.assertTrue(
            R._search_unsupported_benched(source, "kw", "search"))
        # Snapshot persists the effective (long) expiry.
        rows = R._bench_snapshot()["unsupported"]
        row = [r for r in rows if r[0] == 9][0]
        self.assertGreater(
            row[4] - time.time(),
            R.SEARCH_UNSUPPORTED_LONG_COOLDOWN_SECONDS
            - R.SEARCH_UNSUPPORTED_COOLDOWN_SECONDS - 60)

    def test_short_streak_keeps_graduated_bench(self):
        source = src(10)
        R._note_search_unsupported(source, "kw", "search")
        key = (10, "h10", "kw", "search")
        self.assertLessEqual(
            R._search_unsupported_until[key] - time.monotonic(),
            R.SEARCH_UNSUPPORTED_FIRST_COOLDOWN_SECONDS + 1)
        R._note_search_unsupported(source, "kw", "search")
        self.assertLessEqual(
            R._search_unsupported_until[key] - time.monotonic(),
            R.SEARCH_UNSUPPORTED_COOLDOWN_SECONDS + 1)


class DedupeKeyTests(StateMixin):
    def test_auto_and_explicit_flac_merge_low_tiers_separate(self):
        warm = req(platform="qs", platform_id="q1")
        client = req(platform="qs", platform_id="q1",
                     quality="flac")
        self.assertEqual(R._dedupe_key(warm), R._dedupe_key(client))
        self.assertEqual(R._prefetch_key(warm, 0),
                         R._prefetch_key(client, 0))
        self.assertEqual(R._prefetch_satisfied_key(warm),
                         R._prefetch_satisfied_key(client))
        for quality in ("320k", "128k", "flac24bit"):
            other = req(platform="qs", platform_id="q1",
                        quality=quality)
            self.assertNotEqual(R._dedupe_key(warm),
                                R._dedupe_key(other), quality)
            self.assertNotEqual(R._prefetch_key(warm, 1),
                                R._prefetch_key(other, 1), quality)
        # Upgrade races still separate from plain resolves.
        self.assertNotEqual(R._dedupe_key(warm),
                            R._dedupe_key(warm, upgrade=True))

    def test_qs_id_ignores_artist_and_tag_forks(self):
        warm = req(title="晴天", artists=[],
                   platform="qs", platform_id="q1")
        client = req(title="晴天 (Live)", artists=["周杰伦"],
                     platform="qs", platform_id="q1",
                     quality="flac")
        self.assertEqual(R._dedupe_key(warm), R._dedupe_key(client))
        # Different qs recording, same title: never merges.
        other = req(title="晴天", artists=["别人"],
                    platform="qs", platform_id="q2")
        self.assertNotEqual(R._dedupe_key(warm),
                            R._dedupe_key(other))
        # Non-qs same title, different artist: never merges.
        a = req(platform="wy", platform_id="w1")
        b = req(artists=["别人"], platform="wy", platform_id="w1")
        self.assertNotEqual(R._dedupe_key(a), R._dedupe_key(b))

    def test_explicit_follower_not_served_above_ceiling(self):
        # Auto leader lands flac24bit; explicit flac follower
        # races its own resolve and is served at/below flac.
        follower = req(platform="qs", platform_id="q1",
                       quality="flac")

        async def run():
            leader_task = asyncio.create_task(asyncio.sleep(0.01))
            await leader_task

            async def done_leader():
                return 200, {"url": "https://cdn.example/x.flac",
                             "quality": "flac24bit",
                             "attempts": []}
            task = asyncio.create_task(done_leader())
            R._inflight[R._dedupe_key(follower)] = (
                task, True, time.monotonic(), {"qs": "q1"})
            R._inflight_durations[R._dedupe_key(follower)] = \
                follower.duration_ms

            async def own_inner(req_, user_id, background=False,
                                upgrade=False, budget_seconds=None):
                return 200, {"url": "https://cdn.example/y.flac",
                             "quality": "flac", "attempts": []}
            with patch.object(R, "_resolve_track_inner",
                              own_inner):
                return await R._resolve_track(
                    follower, 1, log=False)
        status, body = asyncio.run(run())
        self.assertEqual(status, 200)
        self.assertEqual(body["quality"], "flac")


class FakeTierTests(StateMixin):
    def test_bench_24h_and_strike_memory_7d(self):
        self.assertEqual(R.FAKE_TIER_BENCH_SECONDS, 24 * 3600)
        self.assertEqual(R.FAKE_TIER_STRIKE_MEMORY_SECONDS,
                         7 * 86400)
        source = src(3)
        for title in ("A", "B"):
            R._note_fake_tier(source, "qs", "flac24bit", "320k",
                              title)
        entry = R._fake_tier[(3, "h3", "qs")]["flac24bit"]
        self.assertGreater(entry["until"] - time.monotonic(),
                           R.FAKE_TIER_BENCH_SECONDS - 60)
        self.assertTrue(
            R._fake_tier_benched(source, "qs", "flac24bit"))
        # Other tiers still race.
        self.assertFalse(R._fake_tier_benched(source, "qs", "flac"))

    def test_quality_refusal_strikes_claimed_tier(self):
        async def run(title, message):
            candidate = cand(4, "flac", 0, 0.0, "kw")

            async def refuse(source, platform, action, info,
                             timeout=None, background=False):
                raise R.LXError(message)
            with patch.object(R.pool, "call", refuse):
                return await R._run_candidate(
                    candidate, req(title=title),
                    time.monotonic() + 9)
        # Two distinct songs refusing flac by name bench it,
        # exactly like delivering fake flac bytes twice.
        asyncio.run(run("歌一", "不支持该音质"))
        asyncio.run(run("歌二", "该音质不可用"))
        self.assertTrue(R._fake_tier_benched(src(4), "kw", "flac"))
        # Song/region refusals are not tier verdicts.
        asyncio.run(run("歌三", "该歌曲不支持播放"))
        asyncio.run(run("歌四", "地区不支持"))
        entry = R._fake_tier[(4, "h4", "kw")]["flac"]
        self.assertEqual(entry["strikes"], 2)


if __name__ == "__main__":
    unittest.main()
