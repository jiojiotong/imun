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
