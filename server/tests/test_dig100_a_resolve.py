"""dig100-a deep dig passes 1-13: resolve/identity/race/quality."""
import asyncio
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
_tmp = tempfile.mkdtemp(prefix="imun-dig100a-test-")
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_tmp}/t.db")
os.environ.setdefault("JWT_SECRET", "x" * 44)
os.environ.setdefault("SONG_CACHE_DIR", f"{_tmp}/cache")
os.environ.setdefault("SONG_CACHE_NAS_DIR", f"{_tmp}/nas")

from app import audio_sources  # noqa: E402
from app import resolve as R  # noqa: E402


def req(title="晴天", artists=("周杰伦",), dur=240000, **kw):
    return R.ResolveRequest(title=title, artists=list(artists),
                            duration_ms=dur, **kw)


class StateMixin(unittest.TestCase):
    def setUp(self):
        self._saved = (dict(R._health), R._health_loaded,
                       R._identity_loaded, dict(R._identity_cache),
                       dict(R._identity_miss_cache),
                       dict(R._identity_inflight), dict(R._inflight),
                       dict(R._inflight_durations),
                       dict(R._search_slow_until),
                       dict(R._search_error_until),
                       dict(R._search_error_streak),
                       dict(R._search_unsupported_until))
        R._health.clear()
        R._health_loaded = True
        R._identity_loaded = True
        R._identity_cache.clear()
        R._identity_miss_cache.clear()
        R._identity_inflight.clear()
        R._inflight.clear()
        R._inflight_durations.clear()
        R._search_slow_until.clear()
        R._search_error_until.clear()
        R._search_error_streak.clear()
        R._search_unsupported_until.clear()

    def tearDown(self):
        for timer in (R._health_timer, R._identity_timer):
            if timer is not None:
                timer.cancel()
        (health, loaded, id_loaded, identity, miss, id_inflight,
         inflight, durations, slow, error_until, error_streak,
         unsupported) = self._saved
        R._health.clear(); R._health.update(health)
        R._health_loaded = loaded
        R._identity_loaded = id_loaded
        R._identity_cache.clear(); R._identity_cache.update(identity)
        R._identity_miss_cache.clear()
        R._identity_miss_cache.update(miss)
        R._identity_inflight.clear()
        R._identity_inflight.update(id_inflight)
        R._inflight.clear(); R._inflight.update(inflight)
        R._inflight_durations.clear()
        R._inflight_durations.update(durations)
        R._search_slow_until.clear()
        R._search_slow_until.update(slow)
        R._search_error_until.clear()
        R._search_error_until.update(error_until)
        R._search_error_streak.clear()
        R._search_error_streak.update(error_streak)
        R._search_unsupported_until.clear()
        R._search_unsupported_until.update(unsupported)


class Pass1TitleVersionTest(StateMixin):
    def test_english_ban_suffix_unifies_with_parenthetical(self):
        want = R._identity_key(req("晴天 (Live)"),
                               include_duration=False)
        for title in ("晴天 Live版", "晴天Live版", "晴天 - Live版",
                      "晴天（Live版）", "Live版 晴天"):
            self.assertEqual(
                R._identity_key(req(title), include_duration=False),
                want, title)
            self.assertEqual(
                R._identity_cache_key(req(title), ["tx"]),
                R._identity_cache_key(req("晴天 (Live)"), ["tx"]),
                title)

    def test_english_ban_other_markers_and_alive_kept(self):
        for title, tag in (("晴天Remix版", "remix"),
                           ("晴天 Piano版", "piano"),
                           ("晴天KTV版", "ktv")):
            self.assertEqual(R._title_core_raw(title), "晴天", title)
            self.assertEqual(R._version_tag(title), tag, title)
        self.assertEqual(R._title_core_raw("Alive版"), "Alive版")
        self.assertEqual(R._version_tag("Alive"), "")


class Pass2GuestTest(StateMixin):
    def test_feat_tail_live_ban_not_guest_name(self):
        self.assertEqual(
            R._title_feat_artists("晴天 feat. 蔡依林 Live版"),
            ["蔡依林"])

    def test_with_and_choir_guest_spellings(self):
        for title in ("晴天 (with 蔡依林)",
                      "晴天 (duet with 蔡依林)",
                      "晴天 (合唱：蔡依林)"):
            self.assertEqual(R._title_feat_artists(title),
                             ["蔡依林"], title)
        # With-guest take no longer shares the studio identity,
        # and two different choir guests no longer merge.
        self.assertNotEqual(
            R._identity_key(req("晴天 (with 蔡依林)"),
                            include_duration=False),
            R._identity_key(req(), include_duration=False))
        self.assertNotEqual(
            R._identity_key(req("晴天 (合唱：蔡依林)"),
                            include_duration=False),
            R._identity_key(req("晴天 (合唱：林俊杰)"),
                            include_duration=False))
        # Bare "with" is title words, not billing.
        self.assertEqual(
            R._title_feat_artists("Song with No Name"), [])


class Pass3DurationTest(StateMixin):
    def test_chinese_interval(self):
        self.assertEqual(
            R._hit_duration_ms({"interval": "4分29秒"}), 269000)
        self.assertEqual(
            R._hit_duration_ms({"interval": "4分29"}), 269000)
        self.assertEqual(
            R._hit_duration_ms({"interval": "29秒"}), 29000)
        self.assertEqual(
            R._hit_duration_ms({"interval": "4分75秒"}), 0)

    def test_bare_milliseconds_short_track(self):
        self.assertEqual(R._hit_duration_ms({"interval": 15000}),
                         15000)
        self.assertEqual(R._hit_duration_ms({"interval": 269}),
                         269000)
        self.assertEqual(R._hit_duration_ms({"interval": 269000}),
                         269000)


class Pass4BucketsTest(StateMixin):
    def test_explicit_ceiling_and_wave(self):
        src = {"id": 1, "name": "s1", "script_hash": "h1"}
        caps = {1: {"tx": {"actions": ["musicUrl"],
                           "qualitys": ["flac24bit"]}}}
        # Explicit flac never races a flac24bit-only source
        # above its ceiling; auto and flac24bit do.
        self.assertEqual(
            R._build_buckets(req(quality="flac"), [src], caps,
                             {"tx": "mid"}), {})
        auto = R._build_buckets(req(), [src], caps, {"tx": "mid"})
        self.assertEqual(
            [c.token for cs in auto.values() for c in cs],
            ["flac24bit"])
        self.assertEqual(auto[1][0].delay, 0.0)  # best tier present


class Pass5RaceTest(StateMixin, unittest.IsolatedAsyncioTestCase):
    async def test_fallback_budget_end_no_duplicate_rows(self):
        c_low = R._Candidate(
            {"id": 1, "name": "s1", "script_hash": "h1"},
            "tx", "320k", {}, rank=2)
        c_high = R._Candidate(
            {"id": 2, "name": "s2", "script_hash": "h2"},
            "tx", "flac", {}, rank=0)

        async def fake_run(candidate, req_, deadline_at,
                           background=False):
            candidate.called = True
            candidate.called_at = time.monotonic()
            if candidate.token == "320k":
                return ("unreachable", "http://x/a.mp3",
                        "网络错误", 10)
            await asyncio.sleep(5)
            return ("live", "http://x/a.flac", "", 5000)

        attempts = []
        with patch.object(R, "_run_candidate", fake_run):
            outcome = await R._race_buckets(
                {2: [c_low], 0: [c_high]}, req(),
                time.monotonic() + 0.3, attempts)
        self.assertEqual(outcome[0].token, "320k")
        rows = [(a["source_name"], a["reason"]) for a in attempts]
        self.assertEqual(rows, [("s2", "超时未响应")])


class Pass6SearchSortTest(StateMixin,
                          unittest.IsolatedAsyncioTestCase):
    async def test_raceable_platform_beats_unraceable_exact(self):
        sources = [{"id": 1, "name": "tx-search",
                    "script_hash": "h1"},
                   {"id": 2, "name": "kw-race",
                    "script_hash": "h2"}]
        caps = {
            1: {"tx": {"actions": ["search"],
                       "qualitys": ["flac"]}},
            2: {"kw": {"actions": ["search", "musicUrl"],
                       "qualitys": ["flac"]}},
        }

        async def fake_call(source, platform, action, info,
                            timeout=None, background=False,
                            yield_wait=True):
            if platform == "tx":
                return {"results": [{
                    "name": "晴天", "singer": "周杰伦",
                    "id": "tx1", "interval": "04:00"}]}
            return {"results": [{
                "name": "晴天", "singer": "周杰伦",
                "id": "kw1", "interval": "05:00"}]}

        with patch.object(R.pool, "call", fake_call):
            pick = await R._search_identity_inner(
                req(), sources, caps, ["tx", "kw"], 5.0, False, {})
        self.assertIsNotNone(pick)
        self.assertEqual(pick["platform"], "kw")


class Pass7PickEvictTest(StateMixin):
    def test_non_verdict_race_keeps_pick(self):
        for reason in ("音源繁忙", "音源请求超时", "超时未响应",
                       "高档等待超时", "网络错误"):
            self.assertFalse(R._identity_pick_proven_dead(
                [{"reason": reason}]), reason)
        self.assertFalse(R._identity_pick_proven_dead([]))
        self.assertTrue(R._identity_pick_proven_dead(
            [{"reason": "音源繁忙"},
             {"reason": "播放地址已失效（HTTP 404）"}]))


class Pass8ProbeQualityTest(StateMixin):
    def test_wav_aiff_24bit_and_ape_wma(self):
        wav24 = (b"RIFF" + (100).to_bytes(4, "little")
                 + b"WAVEfmt " + (16).to_bytes(4, "little")
                 + (1).to_bytes(2, "little")
                 + (2).to_bytes(2, "little")
                 + (48000).to_bytes(4, "little")
                 + (288000).to_bytes(4, "little")
                 + (6).to_bytes(2, "little")
                 + (24).to_bytes(2, "little"))
        self.assertEqual(
            audio_sources.probe_actual_quality(
                wav24, 60_000_000, 240000), "flac24bit")
        wav16 = wav24[:-2] + (16).to_bytes(2, "little")
        self.assertEqual(
            audio_sources.probe_actual_quality(
                wav16, 40_000_000, 240000), "flac")
        aiff24 = (b"FORM" + (100).to_bytes(4, "big") + b"AIFF"
                  + b"COMM" + (18).to_bytes(4, "big")
                  + (2).to_bytes(2, "big")
                  + (1000).to_bytes(4, "big")
                  + (24).to_bytes(2, "big") + b"\x00" * 10)
        self.assertEqual(
            audio_sources.probe_actual_quality(
                aiff24, 60_000_000, 240000), "flac24bit")
        self.assertEqual(
            audio_sources.probe_actual_quality(
                b"MAC \x00\x00\x00\x00", 30_000_000, 240000),
            "flac")
        self.assertEqual(
            audio_sources.probe_actual_quality(
                audio_sources._ASF_GUID + b"\x00" * 8,
                3_840_000, 240000), "128k")


class Pass9UnwrapTest(StateMixin,
                        unittest.IsolatedAsyncioTestCase):
    async def test_head_redirect_to_json_envelope(self):
        calls = []

        def fake_fetch(url, method="GET", headers=None,
                       max_bytes=0, timeout=None):
            calls.append(method)
            if method == "HEAD":
                return {"status": 200,
                        "headers": {
                            "content-type": "application/json"},
                        "body": b"",
                        "url": "https://api2.example.com/api/play"
                               "?type=url",
                        "truncated": False}
            return {"status": 200,
                    "headers": {"content-type": "application/json"},
                    "body": b'{"data": [{"play_url": '
                            b'"https://cdn.example.com/a.flac"}]}',
                    "url": "https://api2.example.com/api/play"
                           "?type=url",
                    "truncated": False}

        with patch.object(audio_sources, "fetch_public",
                          fake_fetch):
            out = await R._unwrap_endpoint(
                "https://api.example.com/api/play?type=url", 2.0)
        self.assertEqual(out, "https://cdn.example.com/a.flac")
        self.assertEqual(calls, ["HEAD", "GET"])


class Pass10SearchHealthTest(StateMixin,
                             unittest.IsolatedAsyncioTestCase):
    async def test_garbage_reply_does_not_clear_benches(self):
        source = {"id": 7, "name": "bad", "script_hash": "h7"}
        caps = {7: {"kw": {"actions": ["search"],
                           "qualitys": ["flac"]}}}
        key = (7, "h7", "kw")
        R._search_error_streak[key] = 1
        R._search_slow_until[key] = time.monotonic() + 600

        async def fake_call(*args, **kwargs):
            return {"results": "not-a-list"}

        with patch.object(R.pool, "call", fake_call):
            pick = await R._search_identity_inner(
                req(), [source], caps, ["kw"], 5.0, False, {})
        self.assertIsNone(pick)
        # Streak reached the bench threshold instead of being
        # reset by the garbage reply; slow bench survived.
        self.assertGreaterEqual(R._search_error_streak.get(key, 0),
                                2)
        self.assertIn(key, R._search_error_until)
        self.assertIn(key, R._search_slow_until)


class Pass11DedupeTest(StateMixin,
                       unittest.IsolatedAsyncioTestCase):
    async def test_follower_carried_id_retries_after_leader_fail(
            self):
        calls = []

        async def fake_inner(req_, user_id, background=False,
                             upgrade=False, budget_seconds=None):
            calls.append((req_.platform, req_.platform_id))
            await asyncio.sleep(0.2)
            if req_.platform == "tx":
                return 200, {"url": "http://x/a.flac",
                             "quality": "flac", "attempts": []}
            return 404, {"detail": "fail", "attempts": []}

        with patch.object(R, "_resolve_track_inner", fake_inner):
            leader = asyncio.create_task(R._resolve_track(
                req(platform="qs", platform_id="qs1"), 1))
            await asyncio.sleep(0.05)
            follower = asyncio.create_task(R._resolve_track(
                req(platform="tx", platform_id="tx1"), 1))
            self.assertEqual((await leader)[0], 404)
            self.assertEqual((await follower)[0], 200)
        self.assertEqual(calls, [("qs", "qs1"), ("tx", "tx1")])

    async def test_identity_follower_duration_retries(self):
        calls = []

        async def fake_inner(req_, sources, caps, platforms,
                             timeout, background, outcomes,
                             entry=None):
            calls.append(req_.duration_ms)
            await asyncio.sleep(0.2)
            if abs(req_.duration_ms - 200000) <= 15000:
                return {"platform": "tx", "id": "1", "name": "晴天",
                        "singer": "", "duration_ms": 200000,
                        "extra": {}}
            return None

        with patch.object(R, "_search_identity_inner", fake_inner):
            leader = asyncio.create_task(R._search_identity(
                req(dur=240000), [], {}, ["tx"], 5.0, False))
            await asyncio.sleep(0.05)
            follower = asyncio.create_task(R._search_identity(
                req(dur=205000), [], {}, ["tx"], 5.0, False))
            self.assertIsNone(await leader)
            pick = await follower
        self.assertIsNotNone(pick)
        self.assertEqual(calls, [240000, 205000])


class Pass12UpgradeTest(StateMixin):
    def test_backend_http_error_inconclusive(self):
        for reason in ("后端错误（HTTP 503）",
                       "后端错误（HTTP 429）",
                       "后端错误（HTTP 403）"):
            body = {"quality": "320k", "attempts": [
                {"quality": "flac", "result": "fail",
                 "reason": reason}]}
            self.assertTrue(
                R._upgrade_inconclusive(req(), body), reason)
        body = {"quality": "320k", "attempts": [
            {"quality": "flac", "result": "fail",
             "reason": "播放地址已失效（HTTP 404）"}]}
        self.assertFalse(R._upgrade_inconclusive(req(), body))


class Pass13MusicInfoTest(StateMixin):
    def test_identity_pick_does_not_borrow_carried_handles(self):
        r = req(platform="tx", platform_id="111", qq_mid="midOLD",
                qq_media_mid="mediaOLD")
        info = R._music_info(r, "tx", "midNEW", {})
        self.assertEqual(info["songmid"], "midNEW")
        self.assertEqual(info["strMediaMid"], "midNEW")
        self.assertEqual(info["songId"], 0)
        own = R._music_info(r, "tx", "midOLD", {})
        self.assertEqual(own["strMediaMid"], "mediaOLD")
        self.assertEqual(own["songId"], 111)

        r2 = req(platform="kg", platform_id="x",
                 kugou_hash="HASHOLD",
                 kugou_album_audio_id="albumOLD")
        info2 = R._music_info(r2, "kg", "HASHNEW", {})
        self.assertEqual(info2["hash"], "HASHNEW")
        self.assertEqual(info2["songmid"], "HASHNEW")
        self.assertEqual(info2["albumAudioId"], "")
        own2 = R._music_info(r2, "kg", "hashold", {})
        self.assertEqual(own2["albumAudioId"], "albumOLD")
        # Non-string extra hash no longer crashes the candidate.
        info3 = R._music_info(r2, "kg", "H", {"hash": 12345})
        self.assertEqual(info3["hash"], "12345")

    def test_null_duration_and_artists_are_absent(self):
        r = R.ResolveRequest(title="晴天", duration_ms=None,
                             artists=None)
        self.assertEqual(r.duration_ms, 0)
        self.assertEqual(r.artists, [])


if __name__ == "__main__":
    unittest.main()
