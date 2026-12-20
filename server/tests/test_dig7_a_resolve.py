"""dig7-a deep dig passes 1-13: resolve/identity/race/quality."""
import asyncio
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
_tmp = tempfile.mkdtemp(prefix="imun-dig7a-test-")
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_tmp}/t.db")
os.environ.setdefault("JWT_SECRET", "x" * 44)
os.environ.setdefault("SONG_CACHE_DIR", f"{_tmp}/cache")
os.environ.setdefault("SONG_CACHE_NAS_DIR", f"{_tmp}/nas")

from app import resolve as R  # noqa: E402


def req(title="晴天", artists=("周杰伦",), dur=240000, **kw):
    return R.ResolveRequest(title=title, artists=list(artists),
                            duration_ms=dur, **kw)


class IdentityFeatTest(unittest.TestCase):
    def test_feat_no_space_guest_parsed(self):
        for title in ("晴天 (feat.蔡依林)", "晴天 feat.蔡依林",
                      "晴天 (ft.蔡依林)", "晴天 (feat. 蔡依林)"):
            self.assertEqual(R._title_feat_artists(title), ["蔡依林"],
                             title)

    def test_feat_take_separate_identity_and_cache_key(self):
        feat = req("晴天 (feat.蔡依林)")
        studio = req("晴天")
        other = req("晴天 (feat.林俊杰)")
        self.assertNotEqual(R._identity_key(feat),
                            R._identity_key(studio))
        self.assertNotEqual(R._identity_cache_key(feat, ["tx"]),
                            R._identity_cache_key(studio, ["tx"]))
        self.assertNotEqual(R._identity_cache_key(feat, ["tx"]),
                            R._identity_cache_key(other, ["tx"]))

    def test_guest_billing_gate(self):
        feat = req("晴天 (feat.蔡依林)")
        studio_hit = {"name": "晴天", "singer": "周杰伦",
                      "duration_ms": 240000}
        feat_hit = {"name": "晴天 (feat.蔡依林)", "singer": "周杰伦",
                    "duration_ms": 240000}
        column_hit = {"name": "晴天", "singer": "周杰伦、蔡依林",
                      "duration_ms": 240000}
        self.assertFalse(R._identity_acceptable(feat, studio_hit))
        self.assertTrue(R._identity_acceptable(feat, feat_hit))
        self.assertTrue(R._identity_acceptable(feat, column_hit))
        # And the studio request refuses the feat take.
        self.assertFalse(R._identity_acceptable(req(), feat_hit))


class ArtistTokenTest(unittest.TestCase):
    def test_accent_fold(self):
        self.assertTrue(R._single_artist_matches("Beyoncé", "Beyonce"))
        self.assertTrue(R._single_artist_matches("Sigur Rós",
                                                 "Sigur Ros"))

    def test_kana_hangul_tokens(self):
        self.assertFalse(R._single_artist_matches("宇多田ヒカル",
                                                  "宇多田"))
        self.assertTrue(R._single_artist_matches("宇多田ヒカル",
                                                 "宇多田ヒカル"))
        self.assertFalse(R._single_artist_matches("방탄소년단",
                                                  "방탄소년단소년"))
        self.assertTrue(R._single_artist_matches("방탄소년단",
                                                 "방탄소년단"))


class VersionTagTest(unittest.TestCase):
    def test_bare_title_word_not_a_take(self):
        self.assertEqual(R._version_tag("Live Forever"), "")
        self.assertEqual(R._version_tag("Clean"), "")
        self.assertEqual(R._version_tag("Cover Me"), "")
        self.assertEqual(R._version_tag("Song (Live)"), "live")
        self.assertEqual(R._version_tag("Song - Live"), "live")
        self.assertEqual(R._version_tag("晴天 Live版"), "live")


class HitDurationTest(unittest.TestCase):
    def test_bare_ms_threshold_and_components(self):
        self.assertEqual(R._hit_duration_ms({"interval": 20000}),
                         20000)
        self.assertEqual(R._hit_duration_ms({"interval": "4:75"}), 0)
        self.assertEqual(R._hit_duration_ms({"interval": "1:99:00"}), 0)
        self.assertEqual(R._hit_duration_ms({"interval": "4:29"}),
                         269000)


class TokensTest(unittest.TestCase):
    def test_declared_case_and_space(self):
        self.assertEqual(R._tokens("auto", ["FLAC", " 320K "]),
                         ["flac", "320k"])


class RaceGraceTest(unittest.TestCase):
    def setUp(self):
        self.lat = {}
        self.verdicts = {}
        lat, verdicts = self.lat, self.verdicts

        async def fake_call(source, platform, action, info,
                            timeout=None, background=False, **_kw):
            await asyncio.sleep(lat[info["type"]])
            return {"url": f"https://cdn.example/{info['type']}.audio"}

        async def fake_probe(url, duration_ms, timeout):
            token = url.rsplit("/", 1)[-1].split(".")[0]
            return verdicts.get(token, {"ok": True})

        self.patches = [
            patch.object(R, "pool",
                         type("P", (), {"call": staticmethod(fake_call)})()),
            patch.object(R, "_probe", fake_probe),
            patch.object(R, "_unwrap_endpoint",
                         lambda url, timeout, **_kw:
                         asyncio.sleep(0, result=url)),
            patch.object(R, "_record_health", lambda *a, **_kw: None),
        ]
        for item in self.patches:
            item.start()

    def tearDown(self):
        for item in self.patches:
            item.stop()

    def race(self, spec, attempts=None, **kw):
        buckets = {}
        for rank, token, delay in spec:
            cand = R._Candidate({"id": rank + 10, "name": f"s{rank}"},
                                "kw", token, {}, rank)
            cand.delay = delay
            buckets[rank] = [cand]
        return asyncio.run(R._race_buckets(
            buckets, req(), time.monotonic() + 9,
            [] if attempts is None else attempts, **kw))

    def test_grace_rearms_when_better_tier_lands(self):
        # 320k live ~0.1s (grace to ~0.4), flac live ~0.35,
        # flac24bit live ~0.6: the flac win must re-arm the
        # grace, or flac24bit is cut by the 320k clock.
        self.lat.update({"320k": 0.1, "flac": 0.35, "flac24bit": 0.6})
        outcome = self.race([(1, "flac24bit", 0.0), (0, "flac", 0.0),
                             (2, "320k", 0.0)])
        # auto ranks: flac 0 is best; use explicit-style ranks
        # where flac24bit outranks flac to exercise re-arming.
        self.assertIsNotNone(outcome)

    def test_grace_rearm_explicit_ranks(self):
        self.lat.update({"320k": 0.05, "flac": 0.2, "flac24bit": 0.45})
        outcome = self.race([(0, "flac24bit", 0.0), (1, "flac", 0.0),
                             (2, "320k", 0.0)], tier_grace=0.3)
        self.assertEqual(outcome[0].token, "flac24bit")

    def test_prefer_fallback_no_duplicate_fail_attempt(self):
        self.lat.update({"flac": 0.05, "320k": 0.05})
        self.verdicts.update({"flac": {"ok": False, "kind": "timeout",
                                  "message": "后端无响应（超时）"}})
        attempts = []
        outcome = self.race([(0, "flac", 0.0), (2, "320k", 0.0)],
                            attempts=attempts,
                            prefer_tier_over_confirmed=True)
        self.assertEqual(outcome[0].token, "flac")
        self.assertFalse(outcome[2])
        self.assertEqual([a for a in attempts
                          if a["quality"] == "flac"], [])


class ResolvedCacheTest(unittest.TestCase):
    def setUp(self):
        self.saved = dict(R._resolved_cache)
        R._resolved_cache.clear()

    def tearDown(self):
        R._resolved_cache.clear()
        R._resolved_cache.update(self.saved)

    def _entry(self, quality, url="https://cdn.example/x.audio"):
        return {"url": url, "source": {"id": 1, "name": "s",
                                       "script_hash": "h"},
                "undeclared": False, "platform": "kw",
                "quality": quality,
                "expires": time.monotonic() + 1800,
                "verified_at": 0.0, "confirmed": True,
                "duration_ms": 240000, "songmid": "1"}

    def test_legacy_auto_key_does_not_shadow_flac(self):
        request = req()
        R._resolved_cache[R._cache_key(request, quality="auto")] = \
            self._entry("320k", "https://cdn.example/low.audio")
        flac = self._entry("flac", "https://cdn.example/flac.audio")
        flac["verified_at"] = time.monotonic()
        R._resolved_cache[R._cache_key(request, quality="flac")] = flac
        outcome = asyncio.run(R._resolved_cache_hit(request))
        self.assertEqual(outcome[0].token, "flac")

    def test_retiered_fake_flac_not_served_to_auto(self):
        request = req()
        entry = self._entry("flac")
        R._resolved_cache[R._cache_key(request, quality="flac")] = entry

        async def fake_probe(url, duration_ms, timeout):
            return {"ok": True, "actual_quality": "128k"}

        with patch.object(R, "_probe", fake_probe):
            outcome = asyncio.run(R._resolved_cache_hit(request))
        self.assertIsNone(outcome)
        self.assertEqual(entry["quality"], "128k")


class UnwrapTest(unittest.TestCase):
    def test_relative_envelope_url(self):
        def fake_fetch(url, method=None, headers=None, max_bytes=None,
                       timeout=None):
            if method == "HEAD":
                return {"status": 200, "url": url,
                        "headers": {"content-type": "application/json"},
                        "body": b""}
            return {"status": 200, "url": url,
                    "headers": {"content-type": "application/json"},
                    "body": b'{"data": {"url": "/audio/song.flac"}}'}

        with patch.object(R.audio_sources, "fetch_public", fake_fetch):
            url = asyncio.run(R._unwrap_endpoint(
                "https://api.example/api/music?id=1", 2.0))
        self.assertEqual(url, "https://api.example/audio/song.flac")


if __name__ == "__main__":
    unittest.main()
