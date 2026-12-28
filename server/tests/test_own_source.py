"""Own LX source backend: token auth, rate limit, stream picking,
preview/encrypted refusal, track_v2 parsing. No network: the account
facade is stubbed."""
import asyncio
import os
import secrets
import sys
import tempfile
import unittest

_root = tempfile.mkdtemp(prefix="imun-own-source-")
os.environ["DATABASE_URL"] = f"sqlite:///{_root}/t.db"
os.environ.setdefault("JWT_SECRET", secrets.token_urlsafe(44))
os.environ["IMUN_OWN_SOURCE_TOKEN"] = "test-token-0123456789abcdef"
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import account_qishui, own_source
from app.account_qishui import parse_track_streams

PLAIN = [
    {"url": "https://v.douyinvod.com/a.m4a", "bitrate": 132000,
     "quality": "medium", "format": "m4a", "size": 1,
     "duration_ms": 240000, "encrypted": False},
    {"url": "https://v.douyinvod.com/b.m4a", "bitrate": 262000,
     "quality": "higher", "format": "m4a", "size": 2,
     "duration_ms": 240000, "encrypted": False},
]
ENC = [dict(PLAIN[1], encrypted=True)]


def _client(streams):
    async def fake(track_id):
        return streams
    account_qishui.track_streams = fake
    own_source._cache.clear()
    own_source._hits.clear()
    own_source._auth_fail_logged.clear()
    app = FastAPI()
    app.include_router(own_source.router)
    return TestClient(app)


AUTH = {"Authorization": "Bearer test-token-0123456789abcdef"}


class OwnSourceTest(unittest.TestCase):
    def test_no_token_401(self):
        r = _client(PLAIN).post("/source/qs/music-url",
                                json={"track_id": "123"})
        self.assertEqual(r.status_code, 401)

    def test_wrong_token_401(self):
        r = _client(PLAIN).post(
            "/source/qs/music-url", json={"track_id": "123"},
            headers={"Authorization": "Bearer nope"})
        self.assertEqual(r.status_code, 401)

    def test_ok_picks_requested_tier(self):
        c = _client(PLAIN)
        r = c.post("/source/qs/music-url",
                   json={"track_id": "123", "quality": "128k"}, headers=AUTH)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["quality"], "128k")
        r = c.post("/source/qs/music-url",
                   json={"track_id": "123", "quality": "320k"}, headers=AUTH)
        self.assertEqual(r.json()["quality"], "320k")
        self.assertTrue(r.json()["url"].endswith("b.m4a"))

    def test_flac_request_reports_real_tier(self):
        r = _client(PLAIN).post(
            "/source/qs/music-url",
            json={"track_id": "123", "quality": "flac"}, headers=AUTH)
        self.assertEqual(r.json()["quality"], "320k")

    def test_encrypted_only_refused(self):
        r = _client(ENC).post("/source/qs/music-url",
                              json={"track_id": "123"}, headers=AUTH)
        self.assertEqual(r.status_code, 502)
        self.assertIn("encrypted", r.json()["error"])

    def test_no_stream_refused(self):
        r = _client([]).post("/source/qs/music-url",
                             json={"track_id": "123"}, headers=AUTH)
        self.assertEqual(r.status_code, 502)

    def test_bad_track_id(self):
        r = _client(PLAIN).post("/source/qs/music-url",
                                json={"track_id": "abc"}, headers=AUTH)
        self.assertEqual(r.status_code, 400)

    def test_rate_limit(self):
        c = _client(PLAIN)
        for _ in range(120):
            r = c.post("/source/qs/music-url",
                       json={"track_id": "123"}, headers=AUTH)
            self.assertEqual(r.status_code, 200)
        r = c.post("/source/qs/music-url",
                   json={"track_id": "123"}, headers=AUTH)
        self.assertEqual(r.status_code, 429)


class AuthLogAndPruneTest(unittest.TestCase):
    def test_auth_failure_logged_without_token(self):
        c = _client(PLAIN)
        with self.assertLogs("imun.own_source", level="WARNING") \
                as logs:
            r = c.post("/source/qs/music-url",
                       json={"track_id": "123"},
                       headers={"Authorization":
                                "Bearer wrong-secret-value"})
        self.assertEqual(r.status_code, 401)
        joined = "\n".join(logs.output)
        self.assertIn("auth failed", joined)
        self.assertIn("mismatch", joined)
        self.assertNotIn("wrong-secret-value", joined)
        # Throttled: a second failure within a minute from the
        # same client adds no line.
        with self.assertNoLogs("imun.own_source", level="WARNING"):
            c.post("/source/qs/music-url",
                   json={"track_id": "123"},
                   headers={"Authorization": "Bearer nope-again"})

    def test_rate_table_prunes_expired_ips(self):
        own_source._hits.clear()
        own_source._auth_fail_logged.clear()
        import time as _time
        stale = _time.monotonic() - 3600
        for i in range(600):
            own_source._hits[f"ok:10.0.0.{i}"].append(stale)
        self.assertTrue(own_source._rate_ok("ok:192.0.2.1", 120))
        # Sweep dropped every expired bucket.
        self.assertEqual(list(own_source._hits), ["ok:192.0.2.1"])


class TokenRaceTest(unittest.TestCase):
    def setUp(self):
        self._saved_path = own_source.TOKEN_PATH
        self._saved_cache = own_source._token_cache
        self._saved_env = os.environ.pop("IMUN_OWN_SOURCE_TOKEN",
                                         None)
        self.tmp = tempfile.mkdtemp(prefix="imun-own-token-")
        from pathlib import Path
        own_source.TOKEN_PATH = Path(self.tmp) / "own-source-token"
        own_source._token_cache = None

    def tearDown(self):
        own_source.TOKEN_PATH = self._saved_path
        own_source._token_cache = self._saved_cache
        if self._saved_env is not None:
            os.environ["IMUN_OWN_SOURCE_TOKEN"] = self._saved_env

    def test_concurrent_first_use_one_token(self):
        import threading
        results = []
        threads = [threading.Thread(
            target=lambda: results.append(own_source.own_token()))
            for _ in range(16)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(set(results)), 1)
        token = results[0]
        self.assertGreaterEqual(len(token), 24)
        self.assertEqual(
            own_source.TOKEN_PATH.read_text().strip(), token)
        self.assertEqual(
            own_source.TOKEN_PATH.stat().st_mode & 0o777, 0o600)

    def test_existing_valid_token_kept_corrupt_replaced(self):
        own_source.TOKEN_PATH.write_text("x" * 40 + "\n")
        self.assertEqual(own_source.own_token(), "x" * 40)
        own_source._token_cache = None
        own_source.TOKEN_PATH.write_text("short\n")
        token = own_source.own_token()
        self.assertGreaterEqual(len(token), 24)
        self.assertEqual(
            own_source.TOKEN_PATH.read_text().strip(), token)
        self.assertEqual(
            own_source.TOKEN_PATH.stat().st_mode & 0o777, 0o600)


class ParseTest(unittest.TestCase):
    def _body(self, entries, duration=240000, rng=None):
        track = {"duration": duration}
        if rng:
            track["playable_range"] = rng
        return {"track": track,
                "track_player": {"video_model": entries}}

    def test_preview_excluded(self):
        body = self._body([{"MainPlayUrl": "https://v.douyinvod.com/p.m4a",
                            "Bitrate": 132000, "Duration": 60,
                            "PlayAuth": "x"}])
        self.assertEqual(parse_track_streams(body), [])

    def test_restricted_range_excluded(self):
        body = self._body(
            [{"main_url": "https://v.douyinvod.com/f.m4a",
              "bitrate": 262000, "video_duration": 240}],
            rng={"start": 0, "duration": 60000})
        self.assertEqual(parse_track_streams(body), [])

    def test_full_plain_and_encrypted_flag(self):
        body = self._body([
            {"main_url": "https://v.douyinvod.com/f.m4a",
             "bitrate": 262000, "video_duration": 240},
            {"main_url": "https://v.douyinvod.com/e.m4a",
             "bitrate": 132000, "video_duration": 240, "spade_a": "k"},
            {"main_url": "https://evil.example.com/x.m4a",
             "bitrate": 999000, "video_duration": 240},
        ])
        streams = parse_track_streams(body)
        self.assertEqual(len(streams), 2)
        self.assertFalse(streams[0]["encrypted"])
        self.assertTrue(streams[1]["encrypted"])


if __name__ == "__main__":
    unittest.main()
