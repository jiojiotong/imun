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
    def test_parses_result_groups_and_paginates(self):
        bodies = [
            {"result_groups": [{"data": [track(1, "晴天")],
                                "has_more": True, "next_cursor": "20"}]},
            {"result_groups": [{"data": [track(2, "晴天娃娃")],
                                "has_more": False, "next_cursor": ""}]},
        ]
        account = QishuiAccount()
        account._logged_in = True
        calls = []

        class Page:
            async def evaluate(self, script, address):
                calls.append(address)
                return {"status": 200, "text": json.dumps(bodies[len(calls) - 1])}

        async def ensure():
            account.page = Page()

        account._ensure_page = ensure
        rows = asyncio.run(account.search_songs("晴天", 30, 0))
        self.assertEqual([x.title for x in rows], ["晴天", "晴天娃娃"])
        self.assertTrue(all(x.provider == "qishui" for x in rows))
        self.assertIn("/luna/pc/search/track?", calls[0])
        self.assertIn("cursor=20", calls[1])

    def test_logged_out_returns_none(self):
        account = QishuiAccount()
        self.assertIsNone(asyncio.run(account.search_songs("晴天", 30)))


if __name__ == "__main__":
    unittest.main()
