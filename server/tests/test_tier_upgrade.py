"""Tier selection: background/upgrade grace and unconfirmed-tier
preference in _race_buckets.

Production shape: 320k launches at +0.35s and confirms at ~0.75s;
with the old shared 0.3s grace any flac candidate slower than
~1.05s total lost, in prefetch and in the tier-upgrade race alike,
so songs settled at 320k/128k and the upgrade race replayed the
same outcome. Foreground keeps the short grace (listener waiting);
background and upgrade races wait longer for the higher tier.
"""
import asyncio
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
_tmp = tempfile.mkdtemp(prefix="imun-tier-test-")
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_tmp}/test.db")
os.environ.setdefault("JWT_SECRET", "x" * 44)
os.environ.setdefault("SONG_CACHE_DIR", f"{_tmp}/cache")
os.environ.setdefault("SONG_CACHE_NAS_DIR", f"{_tmp}/nas")

from unittest.mock import patch  # noqa: E402

from app import resolve as R  # noqa: E402
from app import song_cache  # noqa: E402

REQ = R.ResolveRequest(title="tier-song", artists=["a"],
                       duration_ms=240000, platform="kw",
                       platform_id="1")


class TierGraceTest(unittest.TestCase):
    def setUp(self):
        R._fake_tier.clear()
        self.lat = {}
        self.verdicts = {}
        self.real_pool = R.pool
        self.real_probe = R._probe
        self.real_unwrap = R._unwrap_endpoint
        self.real_health = R._record_health
        lat, verdicts = self.lat, self.verdicts

        async def fake_call(source, platform, action, info,
                            timeout=None, background=False, **_kw):
            await asyncio.sleep(lat[info["type"]])
            return {"url": f"https://cdn.example/{info['type']}.audio"}

        async def fake_probe(url, duration_ms, timeout):
            token = url.rsplit("/", 1)[-1].split(".")[0]
            return verdicts.get(token, {"ok": True})

        R.pool = type("P", (), {"call": staticmethod(fake_call)})()
        R._probe = fake_probe
        R._unwrap_endpoint = lambda url, timeout, **_kw: \
            asyncio.sleep(0, result=url)
        R._record_health = lambda *a, **_kw: None

    def tearDown(self):
        R._fake_tier.clear()
        R.pool = self.real_pool
        R._probe = self.real_probe
        R._unwrap_endpoint = self.real_unwrap
        R._record_health = self.real_health

    def race(self, attempts=None, **kw):
        buckets = {}
        for rank, token, delay in [(0, "flac", 0.0),
                                   (2, "320k", 0.1)]:
            cand = R._Candidate({"id": rank + 1, "name": f"s{rank}"},
                                "kw", token, {}, rank)
            cand.delay = delay
            buckets[rank] = [cand]
        return asyncio.run(R._race_buckets(
            buckets, REQ, time.monotonic() + 9,
            [] if attempts is None else attempts, **kw))

    def test_foreground_grace_still_cuts_slow_flac(self):
        # 320k live at 0.2s, grace ends 0.5s, flac lands 0.55s.
        self.lat.update({"flac": 0.55, "320k": 0.1})
        outcome = self.race()
        self.assertEqual(outcome[0].token, "320k")

    def test_background_grace_lets_flac_win(self):
        self.lat.update({"flac": 0.55, "320k": 0.1})
        outcome = self.race(background=True)
        self.assertEqual(outcome[0].token, "flac")
        self.assertTrue(outcome[2])

    def test_upgrade_grace_waits_longer_still(self):
        # Beyond the background grace (320k live 0.2s + 1.2s =
        # 1.4s) but inside the background exposure floor (3s
        # from the flac candidate's own call): prefetch no
        # longer cuts it there. With the floor patched away
        # the old grace cut returns, and the upgrade grace
        # still out-waits both.
        self.lat.update({"flac": 1.6, "320k": 0.1})
        outcome = self.race(background=True)
        self.assertEqual(outcome[0].token, "flac")
        saved = R.BACKGROUND_MIN_HIGHER_EXPOSURE
        R.BACKGROUND_MIN_HIGHER_EXPOSURE = 0.0
        try:
            outcome = self.race(background=True)
        finally:
            R.BACKGROUND_MIN_HIGHER_EXPOSURE = saved
        self.assertEqual(outcome[0].token, "320k")
        outcome = self.race(
            background=True,
            tier_grace=R.UPGRADE_HIGHER_TIER_GRACE,
            prefer_tier_over_confirmed=True,
            min_higher_exposure=R.UPGRADE_MIN_HIGHER_EXPOSURE)
        self.assertEqual(outcome[0].token, "flac")

    def test_background_exposure_floor_saves_flac24bit(self):
        # Production shape: explicit flac24bit, genuine flac
        # confirms fast, flac24bit candidate needs longer
        # than win+grace (0.2+1.2) for call+probe. The floor
        # (patched to 1.6s for test speed) holds the race.
        self.lat.update({"flac": 1.45, "320k": 0.1})
        saved = R.BACKGROUND_MIN_HIGHER_EXPOSURE
        R.BACKGROUND_MIN_HIGHER_EXPOSURE = 1.6
        try:
            outcome = self.race(background=True)
        finally:
            R.BACKGROUND_MIN_HIGHER_EXPOSURE = saved
        self.assertEqual(outcome[0].token, "flac")

    def test_fake_flac_demoted_to_actual_tier(self):
        # Claimed flac, probed bytes are 320k MP3: the winner
        # must carry the true tier so caches, download and
        # upgrade scheduling all see 320k, not lossless.
        self.lat.update({"flac": 0.05, "320k": 0.1})
        self.verdicts["flac"] = {"ok": True,
                                 "actual_quality": "320k"}
        outcome = self.race(background=True)
        self.assertEqual(outcome[0].token, "320k")
        self.assertEqual(outcome[0].rank, 2)
        self.assertTrue(R._below_desired(REQ, outcome[0].token))

    def test_fake_tier_benched_after_distinct_songs(self):
        # Production: one source claimed flac24bit and
        # delivered 320k song after song, keeping its
        # first-wave flac24bit slot every time. Two proven
        # fakes on DISTINCT songs bench that claimed tier;
        # the same song re-raced is one strike, and every
        # other tier it serves still races -- including
        # flac, which this source genuinely delivers while
        # faking flac24bit (2026-12-21: the old cap model
        # benched flac too, then a genuine flac delivery
        # cleared the whole bench and the fake flac24bit
        # candidate re-entered the first wave, five fresh
        # benches in 111s).
        source = {"id": 9001, "name": "fake24",
                  "script_hash": "h9001"}
        caps = {9001: {"kw": {"actions": ["musicUrl"],
                              "qualitys": ["flac24bit", "flac",
                                           "320k"]}}}
        req = R.ResolveRequest(title="song-a", artists=["a"],
                               duration_ms=240000, platform="kw",
                               platform_id="1",
                               quality="flac24bit")

        def raced_tokens():
            buckets = R._build_buckets(req, [source], caps,
                                       {"kw": "1"})
            return {c.token for b in buckets.values() for c in b}

        R._note_fake_tier(source, "kw", "flac24bit", "320k",
                          "song-a")
        R._note_fake_tier(source, "kw", "flac24bit", "320k",
                          "song-a")
        self.assertIn("flac24bit", raced_tokens())
        R._note_fake_tier(source, "kw", "flac24bit", "320k",
                          "song-b")
        self.assertEqual(raced_tokens(), {"flac", "320k"})
        # A genuine delivery below the faked tier clears
        # nothing above itself; only a genuine flac24bit
        # delivery clears the flac24bit bench.
        R._clear_fake_tier(source, "kw", "320k")
        self.assertEqual(raced_tokens(), {"flac", "320k"})
        R._clear_fake_tier(source, "kw", "flac")
        self.assertEqual(raced_tokens(), {"flac", "320k"})
        R._clear_fake_tier(source, "kw", "flac24bit")
        self.assertIn("flac24bit", raced_tokens())
        # Repeat fake after a bench expires re-benches at once
        # (strikes kept), without needing two fresh songs.
        R._note_fake_tier(source, "kw", "flac24bit", "320k",
                          "song-c")
        R._note_fake_tier(source, "kw", "flac24bit", "320k",
                          "song-d")
        self.assertEqual(raced_tokens(), {"flac", "320k"})
        entry = R._fake_tier[(9001, "h9001", "kw")]["flac24bit"]
        entry["until"] = time.monotonic() - 1
        self.assertIn("flac24bit", raced_tokens())
        R._note_fake_tier(source, "kw", "flac24bit", "320k",
                          "song-e")
        self.assertEqual(raced_tokens(), {"flac", "320k"})

    def test_fake_winner_earns_no_health_credit(self):
        # The demoted fake win is playable (no failure), but
        # crediting it let the source climb the health order
        # and hold the first-wave slot of the tier it fakes.
        records = []
        R._record_health = lambda sid, ok, **_kw: records.append(
            (sid, ok))
        self.lat.update({"flac": 0.05, "320k": 0.2})
        self.verdicts["flac"] = {"ok": True,
                                 "actual_quality": "320k"}
        outcome = self.race(background=True)
        self.assertEqual(outcome[0].token, "320k")
        self.assertEqual(outcome[0].claimed_token, "flac")
        self.assertEqual(records, [])
        # A genuine win still earns its credit.
        self.verdicts.clear()
        self.lat.update({"flac": 0.05, "320k": 0.2})
        outcome = self.race(background=True)
        self.assertEqual(outcome[0].token, "flac")
        self.assertEqual(records, [(1, True)])

    def test_exposure_floor_covers_second_wave_flac24bit(self):
        # Explicit flac24bit background shape, scaled down:
        # genuine flac confirms at 0.1s, a fake flac24bit
        # demotes to 320k at 0.15s, and the genuine flac24bit
        # is second-wave (starts 0.3s, lands 1.1s). The old
        # earliest-start floor (0 + 0.9s) cut it; its own
        # floor is 0.3 + 0.9s, which saves it.
        self.assertGreaterEqual(
            R.BACKGROUND_MIN_HIGHER_EXPOSURE, 4.5)
        lat = {9101: 0.1, 9102: 0.15, 9103: 0.8}

        async def fake_call(source, platform, action, info,
                            timeout=None, background=False, **_kw):
            await asyncio.sleep(lat[source["id"]])
            return {"url": "https://cdn.example/"
                           f"{source['id']}.audio"}

        async def fake_probe(url, duration_ms, timeout):
            if "/9102." in url:
                return {"ok": True, "actual_quality": "320k"}
            return {"ok": True}

        R.pool = type("P", (), {"call": staticmethod(fake_call)})()
        R._probe = fake_probe
        req = R.ResolveRequest(title="floor-song", artists=["a"],
                               duration_ms=240000, platform="kw",
                               platform_id="1",
                               quality="flac24bit")
        buckets = {}
        for rank, token, delay, sid in [
                (1, "flac", 0.0, 9101),
                (0, "flac24bit", 0.0, 9102),
                (0, "flac24bit", 0.3, 9103)]:
            cand = R._Candidate({"id": sid, "name": f"s{sid}"},
                                "kw", token, {}, rank)
            cand.delay = delay
            buckets.setdefault(rank, []).append(cand)
        outcome = asyncio.run(R._race_buckets(
            buckets, req, time.monotonic() + 9, [],
            background=True, tier_grace=0.2,
            min_higher_exposure=0.9))
        self.assertEqual(outcome[0].source["id"], 9103)
        self.assertEqual(outcome[0].token, "flac24bit")

    def race_custom(self, spec, dead_ids=(), **kw):
        # spec: (rank, token, delay, source_id, latency)
        lat = {sid: latency for *_x, sid, latency in spec}

        async def fake_call(source, platform, action, info,
                            timeout=None, background=False, **_kw):
            await asyncio.sleep(lat[source["id"]])
            return {"url": "https://cdn.example/"
                           f"{source['id']}.audio"}

        async def fake_probe(url, duration_ms, timeout):
            sid = int(url.rsplit("/", 1)[-1].split(".")[0])
            if sid in dead_ids:
                return {"ok": False, "kind": "dead",
                        "message": "404"}
            return {"ok": True}

        R.pool = type("P", (), {"call": staticmethod(fake_call)})()
        R._probe = fake_probe
        req = R.ResolveRequest(title="floor-song", artists=["a"],
                               duration_ms=240000, platform="kw",
                               platform_id="1",
                               quality="flac24bit")
        buckets = {}
        for rank, token, delay, sid, _latency in spec:
            cand = R._Candidate({"id": sid, "name": f"s{sid}"},
                                "kw", token, {}, rank)
            cand.delay = delay
            buckets.setdefault(rank, []).append(cand)
        started = time.monotonic()
        outcome = asyncio.run(R._race_buckets(
            buckets, req, time.monotonic() + 9, [], **kw))
        return outcome, time.monotonic() - started

    def test_exposure_floor_is_tier_level_not_latest_wave(self):
        # Production waited=4.9s shape, scaled: flac in hand
        # at 0.1s, first-wave flac24bit called at 0, second
        # wave at 0.3, neither lands. The tier has had its
        # full 0.9s exposure from the first call; the latest
        # wave must not extend the race to 0.3 + 0.9 = 1.2s
        # (production: 0.35 wave + 4.5 floor = 4.85s holding
        # a prefetch slot for a tier already exposed 4.5s).
        outcome, elapsed = self.race_custom(
            [(1, "flac", 0.0, 9201, 0.1),
             (0, "flac24bit", 0.0, 9202, 5.0),
             (0, "flac24bit", 0.3, 9203, 5.0)],
            background=True, tier_grace=0.2,
            min_higher_exposure=0.9)
        self.assertEqual(outcome[0].token, "flac")
        self.assertLess(elapsed, 1.05)

    def test_exposure_floor_promoted_when_first_wave_fails(self):
        # Tier-level floor must not short-change the genuine
        # second-wave candidate once the first wave is gone:
        # first-wave flac24bit proves dead at 0.2s, so the
        # second wave (called 0.3s, lands 1.1s) is owed its
        # own floor (0.3 + 0.9 = 1.2s) and wins.
        outcome, _elapsed = self.race_custom(
            [(1, "flac", 0.0, 9211, 0.1),
             (0, "flac24bit", 0.0, 9212, 0.2),
             (0, "flac24bit", 0.3, 9213, 0.8)],
            dead_ids={9212},
            background=True, tier_grace=0.2,
            min_higher_exposure=0.9)
        self.assertEqual(outcome[0].source["id"], 9213)
        self.assertEqual(outcome[0].token, "flac24bit")

    def test_grace_rearm_does_not_stack_beyond_floor(self):
        # 320k wins at 0.05s arming grace 0.5 / floor 0.9
        # (deadline 0.9s); flac landing at 0.75s used to
        # re-arm a full grace on top (0.75 + 0.5 = 1.25s),
        # stacking past the exposure the flac24bit candidate
        # was already owed and had nearly had. Production:
        # flac at ~3.7s + 1.2s grace = waited 4.9s despite
        # the 4.5s floor; upgrade grace 4s stacked worse.
        outcome, elapsed = self.race_custom(
            [(2, "320k", 0.0, 9221, 0.05),
             (1, "flac", 0.0, 9222, 0.75),
             (0, "flac24bit", 0.0, 9223, 5.0)],
            background=True, tier_grace=0.5,
            min_higher_exposure=0.9)
        self.assertEqual(outcome[0].token, "flac")
        self.assertLess(elapsed, 1.07)

    def test_probe_actual_quality_classification(self):
        from app import audio_sources
        mp3 = b"ID3" + b"\x00" * 61
        # 320k bytes over 20s; 128k bytes over 20s.
        self.assertEqual(audio_sources.probe_actual_quality(
            mp3, 320000 * 20 // 8, 20000), "320k")
        self.assertEqual(audio_sources.probe_actual_quality(
            mp3, 128000 * 20 // 8, 20000), "128k")
        # Unknown bitrate still caps a lossy container.
        self.assertEqual(audio_sources.probe_actual_quality(
            mp3, None, 20000), "320k")
        # Real STREAMINFO: 44.1kHz/2ch, bps in bytes 20/21.
        # (The old fixture wrote the bps bits into the sample-
        # rate bytes 18/19, matching a parser that read them
        # from there: 44.1k/24-bit parsed as 13, 48k/16-bit
        # as 28.)
        def flac_head(bps, sample_rate=44100):
            packed = (sample_rate << 44) | (1 << 41) | ((bps - 1) << 36)
            return (b"fLaC" + bytes([0x80, 0, 0, 34]) + b"\x00" * 10
                    + packed.to_bytes(8, "big") + b"\x00" * 22)
        self.assertEqual(audio_sources.flac_bits_per_sample(
            flac_head(24)), 24)
        self.assertEqual(audio_sources.flac_bits_per_sample(
            flac_head(16, 48000)), 16)
        self.assertEqual(audio_sources.probe_actual_quality(
            flac_head(24), 1000000, 20000), "flac24bit")
        self.assertEqual(audio_sources.probe_actual_quality(
            flac_head(16, 48000), 1000000, 20000), "flac")
        self.assertEqual(audio_sources.probe_actual_quality(
            b"fLaC" + b"\x00" * 60, 1000000, 20000), "flac")
        m4a = b"\x00\x00\x00\x18ftypM4A " + b"\x00" * 52
        # AAC vs ALAC cannot split on the head alone.
        self.assertIsNone(audio_sources.probe_actual_quality(
            m4a, None, 20000))
        self.assertEqual(audio_sources.probe_actual_quality(
            m4a, 800000 * 20 // 8, 20000), "flac")  # ALAC
        self.assertEqual(audio_sources.probe_actual_quality(
            m4a, 256000 * 20 // 8, 20000), "320k")  # AAC
        # Download landing agrees on ALAC.
        self.assertEqual(song_cache._actual_quality(
            "flac", "m4a", m4a, 800000 * 20 // 8, 20000), "flac")

    def test_upgrade_delays_keyed_to_desired_tier(self):
        # Explicit flac24bit upgrade: below-desired flac must
        # launch late (1.2s), not at the auto-designed +0.15s
        # rank-distance stagger that started the grace clock.
        req = R.ResolveRequest(title="tier-song", artists=["a"],
                               duration_ms=240000, platform="kw",
                               platform_id="1",
                               quality="flac24bit")
        sources = [{"id": i, "name": f"s{i}",
                    "script_hash": f"h{i}"} for i in range(1, 4)]
        caps = {i: {"kw": {"actions": ["musicUrl"],
                           "qualitys": ["flac24bit", "flac",
                                        "320k"]}}
                for i in range(1, 4)}
        buckets = R._build_buckets(
            req, sources, caps, {"kw": "1"},
            wave_delay=R.BACKGROUND_WAVE_DELAY,
            tier_delays=R.UPGRADE_TIER_LAUNCH_DELAYS)
        by_token = {}
        for bucket in buckets.values():
            by_token.setdefault(bucket[0].token, []).extend(
                c.delay for c in bucket)
        self.assertEqual(min(by_token["flac24bit"]), 0.0)
        self.assertTrue(all(d >= 1.2 for d in by_token["flac"]))
        self.assertTrue(all(d >= 1.6 for d in by_token["320k"]))

    def test_upgrade_prefers_unconfirmed_flac_over_confirmed_320k(self):
        self.lat.update({"flac": 0.05, "320k": 0.1})
        # Probe saw a flac content-type but timed out on size:
        # container evidence, so the unconfirmed flac keeps its
        # tier (a bare .flac suffix no longer counts, round 7).
        self.verdicts["flac"] = {"ok": False, "kind": "timeout",
                                 "content_type": "audio/flac"}
        outcome = self.race(background=True)
        self.assertEqual(outcome[0].token, "320k")
        self.assertTrue(outcome[2])
        outcome = self.race(
            background=True,
            tier_grace=R.UPGRADE_HIGHER_TIER_GRACE,
            prefer_tier_over_confirmed=True)
        self.assertEqual(outcome[0].token, "flac")
        self.assertFalse(outcome[2])

    def test_unconfirmed_low_fallback_does_not_cut_flac(self):
        # 320k probe-times-out first (fallback in hand ~0.15s);
        # the old 0.7s fallback clock ended the background race
        # at ~0.85s, cutting the flac confirming at 1.0s despite
        # the 1.2s tier grace.
        self.lat.update({"flac": 1.0, "320k": 0.05})
        self.verdicts["320k"] = {"ok": False, "kind": "timeout"}
        outcome = self.race(background=True)
        self.assertEqual(outcome[0].token, "flac")
        self.assertTrue(outcome[2])

    def test_grace_cut_flac_leaves_attempt_row(self):
        self.lat.update({"flac": 0.55, "320k": 0.1})
        attempts = []
        outcome = self.race(attempts=attempts)
        self.assertEqual(outcome[0].token, "320k")
        cut = [a for a in attempts if a["quality"] == "flac"]
        self.assertEqual([a["reason"] for a in cut], ["高档等待超时"])

    def test_upgrade_inconclusive_spell_shortened(self):
        # Upgrade lands 320k with flac grace-cut: not proof flac
        # is absent, so the 6h spell must not burn.
        self.assertTrue(R._upgrade_inconclusive(REQ, {
            "quality": "320k",
            "attempts": [{"quality": "flac", "result": "fail",
                          "reason": "高档等待超时"}]}))
        # No higher-tier row at all: identity platform has no flac.
        self.assertTrue(R._upgrade_inconclusive(REQ, {
            "quality": "320k", "attempts": []}))
        # Every flac candidate definitively dead: long spell earned.
        self.assertFalse(R._upgrade_inconclusive(REQ, {
            "quality": "320k",
            "attempts": [{"quality": "flac", "result": "fail",
                          "reason": "404"}]}))
        # A probe-timeout higher-tier loser carries its verdict
        # message, not 验活未确认: still a non-verdict.
        self.assertTrue(R._upgrade_inconclusive(REQ, {
            "quality": "320k",
            "attempts": [{"quality": "flac", "result": "fail",
                          "reason": "后端无响应（超时）"}]}))

        async def run_case(body):
            R._upgrade_attempts.clear()
            R._upgrade_inflight.clear()

            async def fake_resolve(req, user_id, log=True,
                                   background=False, upgrade=False):
                return 200, body

            with patch.object(R, "_resolve_track", fake_resolve):
                self.assertTrue(R._schedule_upgrade(
                    REQ, 1, "digest-x",
                    retry_seconds=R.UPGRADE_RETRY_SECONDS_320K,
                    delay_seconds=0))
                await asyncio.sleep(0.05)
            # Round 7: spell key is the unified no-duration
            # digest, not the caller's spelling.
            return R._upgrade_attempts[R._upgrade_digest(REQ)][1]

        spell = asyncio.run(run_case({
            "quality": "320k",
            "attempts": [{"quality": "flac", "result": "fail",
                          "reason": "音源繁忙"}]}))
        self.assertEqual(spell, R.UPGRADE_INCONCLUSIVE_RETRY_SECONDS)
        spell = asyncio.run(run_case({
            "quality": "320k",
            "attempts": [{"quality": "flac", "result": "fail",
                          "reason": "404"}]}))
        self.assertEqual(spell, R.UPGRADE_RETRY_SECONDS_320K)
        R._upgrade_attempts.clear()
        R._upgrade_inflight.clear()

    def test_build_buckets_background_wave_and_upgrade_delays(self):
        sources = [{"id": i, "name": f"s{i}", "script_hash": f"h{i}"}
                   for i in range(1, 7)]
        caps = {i: {"kw": {"actions": ["musicUrl"],
                           "qualitys": ["flac", "320k"]}}
                for i in range(1, 7)}
        buckets = R._build_buckets(
            REQ, sources, caps, {"kw": "1"},
            wave_delay=R.BACKGROUND_WAVE_DELAY,
            tier_delays=R.UPGRADE_TIER_LAUNCH_DELAYS)
        flac_delays = sorted(c.delay for c in buckets[0])
        # First wave immediate; second wave at the short delay.
        self.assertEqual(flac_delays[:4], [0.0] * 4)
        self.assertEqual(flac_delays[4:],
                         [R.BACKGROUND_WAVE_DELAY] * 2)
        # Low tier launches late in an upgrade race so its win
        # cannot start the grace clock early.
        self.assertTrue(all(
            c.delay >= 1.2 for c in buckets[2]))

    def test_cross_phase_background_waits_for_identity_flac(self):
        # Carried phase confirms 320k at once; identity phase
        # confirms flac 0.3s later. Foreground keeps latency
        # (320k), background waits the tier grace (flac).
        req = R.ResolveRequest(title="cross-phase-song",
                               artists=["a"], duration_ms=240000,
                               platform="wy", platform_id="1")
        sources = [{"id": 501, "name": "s501", "script_hash": "h501",
                    "capabilities": {
                        "wy": {"actions": ["musicUrl"],
                               "qualitys": ["320k"]},
                        "tx": {"actions": ["musicUrl"],
                               "qualitys": ["flac"]}}}]

        async def fake_search(req_, sources_, caps, platforms,
                              timeout, background=False):
            return {"platform": "tx", "id": "tx1", "extra": {}}

        async def fake_race(buckets, req_, budget_end, attempts,
                            background=False, **kw):
            cands = [c for b in buckets.values() for c in b]
            cand = min(cands, key=lambda c: c.rank)
            if cand.token == "flac":
                await asyncio.sleep(0.3)
            return cand, f"https://cdn.example/{cand.token}", True, 10

        async def fake_warm(source):
            return None

        pool = type("P", (), {
            "peek": staticmethod(lambda sid: None),
            "worker_for": staticmethod(fake_warm)})()
        with patch.object(R, "_load_sources", lambda: sources), \
                patch.object(R, "_search_identity", fake_search), \
                patch.object(R, "_race_buckets", fake_race), \
                patch.object(R, "pool", pool), \
                patch.object(R, "_schedule_upgrade",
                             lambda *a, **kw: False), \
                patch.object(R, "_set_last_winner",
                             lambda *a, **kw: None), \
                patch.object(song_cache, "schedule_download",
                             lambda *a, **kw: False):
            R._resolved_cache.clear()
            status, body = asyncio.run(R._resolve_track_inner(
                req, 1, background=False))
            self.assertEqual((status, body["quality"]), (200, "320k"))
            R._resolved_cache.clear()
            status, body = asyncio.run(R._resolve_track_inner(
                req, 1, background=True))
            self.assertEqual((status, body["quality"]), (200, "flac"))
        R._resolved_cache.clear()

    def test_upgrade_identity_platform_without_flac_researches(self):
        # Identity pick lands on kg (320k only); upgrade must
        # search the remaining platforms and race kw flac.
        req = R.ResolveRequest(title="no-flac-platform-song",
                               artists=["a"], duration_ms=240000,
                               platform="qs", platform_id="1")
        sources = [{"id": 601, "name": "s601", "script_hash": "h601",
                    "capabilities": {
                        "kg": {"actions": ["musicUrl"],
                               "qualitys": ["320k"]},
                        "kw": {"actions": ["musicUrl"],
                               "qualitys": ["flac"]}}}]
        searches = []

        async def fake_search(req_, sources_, caps, platforms,
                              timeout, background=False):
            searches.append(list(platforms))
            if len(searches) == 1:
                return {"platform": "kg", "id": "kg1", "extra": {}}
            return {"platform": "kw", "id": "kw1", "extra": {}}

        async def fake_race(buckets, req_, budget_end, attempts,
                            background=False, **kw):
            cands = [c for b in buckets.values() for c in b]
            cand = min(cands, key=lambda c: c.rank)
            return cand, f"https://cdn.example/{cand.token}", True, 10

        async def fake_warm(source):
            return None

        pool = type("P", (), {
            "peek": staticmethod(lambda sid: None),
            "worker_for": staticmethod(fake_warm)})()
        with patch.object(R, "_load_sources", lambda: sources), \
                patch.object(R, "_search_identity", fake_search), \
                patch.object(R, "_race_buckets", fake_race), \
                patch.object(R, "pool", pool), \
                patch.object(R, "_set_last_winner",
                             lambda *a, **kw: None), \
                patch.object(song_cache, "schedule_download",
                             lambda *a, **kw: False):
            R._resolved_cache.clear()
            status, body = asyncio.run(R._resolve_track_inner(
                req, 1, background=True, upgrade=True))
        self.assertEqual((status, body["quality"]), (200, "flac"))
        self.assertEqual(len(searches), 2)
        self.assertNotIn("kg", searches[1])
        R._resolved_cache.clear()

    def test_prefetch_one_no_duplicate_cached_scan_in_slot(self):
        req = R.ResolveRequest(title="cold-prefetch-song",
                               artists=["a"], duration_ms=240000,
                               platform="qs", platform_id="9")
        cached_calls = []
        resolve_calls = []

        async def fake_cached(r):
            cached_calls.append(r.title)
            return False

        async def fake_resolve(r, user_id, log=True, background=False):
            resolve_calls.append(r.title)
            return 200, {}

        R._resolved_cache.clear()
        R._prefetch_inflight.add(R._prefetch_key(req, 7))
        with patch.object(R, "_already_cached", fake_cached), \
                patch.object(R, "_resolve_track", fake_resolve):
            asyncio.run(R._prefetch_one(req, 7, 0))
        self.assertEqual(cached_calls, [])
        self.assertEqual(resolve_calls, ["cold-prefetch-song"])

    def test_cancel_queued_downloads_keeps_upgrade(self):
        class FakeFuture:
            def __init__(self):
                self.cancelled = False

            def cancel(self):
                self.cancelled = True
                return True

            def done(self):
                return False

        normal = FakeFuture()
        upgrade = FakeFuture()
        saved = dict(song_cache._download_futures)
        saved_inflight = set(song_cache._inflight)
        try:
            song_cache._download_futures.clear()
            song_cache._download_futures[("_download", "a" * 16)] = (
                normal, time.monotonic(),
                song_cache.DOWNLOAD_PRIORITY_NORMAL)
            song_cache._download_futures[("_download", "b" * 16)] = (
                upgrade, time.monotonic(),
                song_cache.DOWNLOAD_PRIORITY_UPGRADE)
            cancelled = song_cache.cancel_queued_downloads(set())
        finally:
            song_cache._download_futures.clear()
            song_cache._download_futures.update(saved)
            song_cache._inflight.clear()
            song_cache._inflight.update(saved_inflight)
        self.assertEqual(cancelled, 1)
        self.assertTrue(normal.cancelled)
        self.assertFalse(upgrade.cancelled)

    def test_resolved_peek_better_than_320k_file(self):
        req = R.ResolveRequest(title="peek-better-song",
                               artists=["a"], duration_ms=240000,
                               platform="qs", platform_id="3")
        R._resolved_cache.clear()
        self.assertFalse(R._resolved_peek_better(req, "320k"))
        cand = R._Candidate({"id": 701, "name": "s701"}, "kw",
                            "flac", {"songmid": "kw1"})
        R._store_resolved(req, cand, "https://cdn.example/x.flac",
                          confirmed=True)
        self.assertTrue(R._resolved_peek_better(req, "320k"))
        self.assertFalse(R._resolved_peek_better(req, "flac"))
        R._resolved_cache.clear()


if __name__ == "__main__":
    unittest.main()
