"""Qishui catalog: playlist detail null page, cover uri, account search.

Regression for 2026-12-18 03:18: opening a Qishui playlist showed a
Cloudflare 502 page. Upstream page 2 answers media_resources=null; the
server raised 'Incomplete playlist' instead of returning page 1 songs
like the Swift client. Search found no Qishui songs because the public
provider only searches inside public playlists.
"""
import asyncio
import json
import unittest

from app.account_qishui import QishuiAccount
from app.provider_qishui import QishuiCatalog
from app.provider_qishui_data import _cover


def track(i, name):
    return {"id": str(i), "type": "track", "entity": {"track_wrapper": {
        "track": {"id": str(i), "name": name, "duration": 200000,
                  "artists": [{"id": "9", "name": "周杰伦"}],
                  "album": {"id": "8", "name": "叶惠美"}}}}}


class DetailTest(unittest.TestCase):
    def test_null_second_page_returns_first_page_songs(self):
        pages = [
            {"playlist": {"id": "7103425966566819854", "public_title": "经典",
                          "count_tracks": 3, "privacy": 0},
             "media_resources": [track(1, "晴天"), track(2, "七里香")],
             "has_more": True, "next_cursor": "50"},
            {"playlist": {"id": "7103425966566819854", "public_title": "经典",
                          "count_tracks": 3, "privacy": 0},
             "media_resources": None, "next_cursor": "97"},
        ]
        catalog = QishuiCatalog()
        calls = []

        async def fake_read(url, **options):
            calls.append(options.get("params"))
            return pages[len(calls) - 1]

        catalog._read = fake_read
        detail = asyncio.run(catalog.playlist("7103425966566819854"))
        self.assertEqual([x.title for x in detail.items], ["晴天", "七里香"])
        self.assertEqual(calls[0]["app_name"], "luna_pc")


class CoverTest(unittest.TestCase):
    def test_uri_with_dot_and_broken_urls(self):
        cover = _cover({"uri": "ies-music/abc-def.jpg",
                        "urls": ["https://p3-luna.douyinpic.com/img/"],
                        "template_prefix": "tplv-b829550vbb"})
        self.assertEqual(
            cover,
            "https://p3-luna.douyinpic.com/img/ies-music/abc-def.jpg"
            "~tplv-b829550vbb-resize:480:480.png")


class AccountSearchTest(unittest.TestCase):
    """Logged-in search needs x-helios/x-medusa app signature; web
    a_bogus alone answers empty (measured 2026-12-18)."""

    def _account(self, bodies, sign_error=False):
        account = QishuiAccount()
        account._logged_in = True
        calls = []

        class Response:
            status = 200
            def __init__(self, body): self._body = body
            async def text(self): return json.dumps(self._body)

        class Request:
            async def get(self, url, headers=None, **_kw):
                calls.append((url, headers or {}))
                return Response(bodies[len(calls) - 1])

        class Context:
            request = Request()
            async def cookies(self):
                return [{"name": "sessionid", "value": "x"}]

        account.context = Context()

        async def fake_sign(url, headers):
            if sign_error:
                raise RuntimeError("signer down")
            assert headers["Cookie"] == "sessionid=x"
            assert "device_id=" in url and "version_name=3.7.0" in url
            return {"x-helios": "h", "x-medusa": "m"}

        account._sign = fake_sign
        return account, calls

    def test_signed_search_parses_and_paginates(self):
        bodies = [
            {"result_groups": [{"data": [track(1, "晴天")],
                                "has_more": True, "next_cursor": "20"}]},
            {"result_groups": [{"data": [track(2, "晴天娃娃")],
                                "has_more": False, "next_cursor": ""}]},
        ]
        account, calls = self._account(bodies)
        rows = asyncio.run(account.search_songs("晴天", 30, 0))
        self.assertEqual([x.title for x in rows], ["晴天", "晴天娃娃"])
        self.assertTrue(all(x.provider == "qishui" for x in rows))
        self.assertIn("/luna/pc/search/track?", calls[0][0])
        self.assertIn("cursor=20", calls[1][0])
        self.assertEqual(calls[0][1]["x-helios"], "h")
        self.assertNotIn("Cookie", calls[0][1])

    def test_signer_down_returns_none_for_corpus_fallback(self):
        account, _ = self._account([], sign_error=True)
        self.assertIsNone(asyncio.run(account.search_songs("晴天", 30)))

    def test_logged_out_returns_none(self):
        account = QishuiAccount()
        self.assertIsNone(asyncio.run(account.search_songs("晴天", 30)))


class AccountModeFeedTest(unittest.TestCase):
    """熟悉模式 page: signed POST /luna/pc/feed/song-tab with the
    account cookie (Swift signedPCPost shape). The anonymous request
    cannot personalize preference_mode=familiar (measured 2026-12-19:
    0/29 vs 9/29 recently-played-artist songs)."""

    def _account(self, sign_error=False):
        account = QishuiAccount()
        account._logged_in = True

        class Context:
            async def cookies(self):
                return [{"name": "sessionid", "value": "x"}]

        account.context = Context()
        sign_calls = []

        async def fake_sign(url, headers, method="GET", body=""):
            if sign_error:
                raise RuntimeError("signer down")
            sign_calls.append((url, headers, method, body))
            return {"x-helios": "h", "x-medusa": "m", "_ms_token": "tok"}

        account._sign = fake_sign
        return account, sign_calls

    def test_signed_cookie_familiar_page(self):
        import hashlib
        from unittest.mock import patch
        import httpx

        account, sign_calls = self._account()
        payload = {"is_first_request": True, "played_media": [],
                   "feed_preference": {"preference_mode": "familiar"}}
        requests = []

        def handler(request):
            requests.append(request)
            return httpx.Response(200, json={"items": [track(1, "晴天")],
                                             "has_more": True})

        real_client = httpx.AsyncClient
        with patch.object(httpx, "AsyncClient",
                          lambda **kw: real_client(
                              transport=httpx.MockTransport(handler))):
            rows = asyncio.run(account.mode_feed_page(payload))

        self.assertEqual([x.title for x in rows], ["晴天"])
        url, headers, method, body = sign_calls[0]
        self.assertEqual(method, "POST")
        self.assertIn("/luna/pc/feed/song-tab?", url)
        self.assertIn("device_id=", url)
        self.assertIn("version_name=3.3.0", url)
        self.assertEqual(headers["Cookie"], "sessionid=x")
        self.assertEqual(json.loads(body), payload)
        self.assertEqual(headers["X-SS-STUB"],
                         hashlib.md5(body.encode()).hexdigest().upper())
        sent = requests[0]
        self.assertEqual(sent.headers["x-helios"], "h")
        self.assertEqual(sent.headers["cookie"], "sessionid=x")
        self.assertIn("msToken=tok", str(sent.url))

    def test_signer_down_returns_none_for_anonymous_fallback(self):
        account, _ = self._account(sign_error=True)
        self.assertIsNone(asyncio.run(account.mode_feed_page(
            {"feed_preference": {"preference_mode": "familiar"}})))

    def test_logged_out_returns_none(self):
        account = QishuiAccount()
        self.assertIsNone(asyncio.run(account.mode_feed_page({})))

if __name__ == "__main__":
    unittest.main()
