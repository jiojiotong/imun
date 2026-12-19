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

from app import resolve as R  # noqa: E402

REQ = R.ResolveRequest(title="tier-song", artists=["a"],
                       duration_ms=240000, platform="kw",
                       platform_id="1")


class TierGraceTest(unittest.TestCase):
    def setUp(self):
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
        R.pool = self.real_pool
        R._probe = self.real_probe
        R._unwrap_endpoint = self.real_unwrap
        R._record_health = self.real_health

    def race(self, **kw):
        buckets = {}
        for rank, token, delay in [(0, "flac", 0.0),
                                   (2, "320k", 0.1)]:
            cand = R._Candidate({"id": rank + 1, "name": f"s{rank}"},
                                "kw", token, {}, rank)
            cand.delay = delay
            buckets[rank] = [cand]
        return asyncio.run(R._race_buckets(
            buckets, REQ, time.monotonic() + 9, [], **kw))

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
        # Beyond even the background grace (320k live 0.2s +
        # 1.2s = 1.4s), inside the upgrade grace.
        self.lat.update({"flac": 1.6, "320k": 0.1})
        outcome = self.race(background=True)
        self.assertEqual(outcome[0].token, "320k")
        outcome = self.race(
            background=True,
            tier_grace=R.UPGRADE_HIGHER_TIER_GRACE,
            prefer_tier_over_confirmed=True)
        self.assertEqual(outcome[0].token, "flac")

    def test_upgrade_prefers_unconfirmed_flac_over_confirmed_320k(self):
        self.lat.update({"flac": 0.05, "320k": 0.1})
        self.verdicts["flac"] = {"ok": False, "kind": "timeout"}
        outcome = self.race(background=True)
        self.assertEqual(outcome[0].token, "320k")
        self.assertTrue(outcome[2])
        outcome = self.race(
            background=True,
            tier_grace=R.UPGRADE_HIGHER_TIER_GRACE,
            prefer_tier_over_confirmed=True)
        self.assertEqual(outcome[0].token, "flac")
        self.assertFalse(outcome[2])


if __name__ == "__main__":
    unittest.main()
