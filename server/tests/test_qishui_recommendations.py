"""Qishui recommendations: discover/mix inner_block parsing + reroll fill.

Regression for 2026-12-18 03:16: admin test showed 推荐 0 项 right after a
successful QR login. Upstream discover/mix returns
inner_block[].resources[].entity.playlist (~8-10 per call); the account
code parsed a playlists/items list that never exists, and the public
shelf took a single page so the IPA showed only 8 Qishui playlists.
"""
import asyncio
import json
import unittest

from app.account_qishui import QishuiAccount
from app.provider_qishui import QishuiCatalog
from app.provider_qishui_data import discover_playlists


def page(ids):
    return {"status_info": {}, "has_more": True, "inner_block": [
        {"type": "discover_playlist", "resources": [
            {"type": "playlist", "entity": {"playlist": {
                "id": str(i), "public_title": f"歌单{i}", "privacy": 0}}}
            for i in ids]}]}


class ParseTest(unittest.TestCase):
    def test_inner_block_shape(self):
        items = discover_playlists(page([11, 22]))
        self.assertEqual([x.id for x in items], ["11", "22"])
        self.assertTrue(all(x.provider == "qishui" and x.kind == "playlist"
                            for x in items))

    def test_old_shape_is_empty(self):
        # The shape the old account code looked for does not exist upstream.
        self.assertEqual(discover_playlists({"playlists": [], "items": []}), [])


class FakeResponse:
    def __init__(self, payload):
        self.status = 200
        self._payload = payload

    async def json(self):
        return self._payload


class AccountRecommendationsTest(unittest.TestCase):
    def test_rerolls_until_count_and_sends_json(self):
        pages = [page(range(1, 9)), page(range(9, 19)), page(range(19, 29)),
                 page(range(29, 39))]
        calls = []

        class Request:
            async def post(self, url, params=None, headers=None, data=None, **_kw):
                calls.append((url, params, headers, data))
                return FakeResponse(pages[len(calls) - 1])

        class Context:
            request = Request()

        account = QishuiAccount()
        account._logged_in = True
        account.context = Context()
        rows = asyncio.run(account.recommendations(30))
        self.assertEqual(len(rows), 30)
        self.assertEqual(len({x.id for x in rows}), 30)
        url, params, headers, data = calls[0]
        self.assertTrue(url.endswith("/luna/discover/mix"))
        self.assertEqual(json.loads(data), {"count": 30})
        self.assertIn("application/json", headers["Content-Type"])

    def test_logged_out_returns_none(self):
        account = QishuiAccount()
        self.assertIsNone(asyncio.run(account.recommendations(30)))


class PublicShelfTest(unittest.TestCase):
    def test_rerolls_until_limit(self):
        pages = [page(range(1, 9)), page(range(5, 15)), page(range(15, 25)),
                 page(range(25, 35))]
        catalog = QishuiCatalog()
        calls = []

        async def fake_read(url, **options):
            calls.append((url, options))
            return pages[len(calls) - 1]

        catalog._read = fake_read
        rows = asyncio.run(catalog.playlists(30))
        self.assertEqual(len(rows), 30)
        self.assertEqual(len({x.id for x in rows}), 30)
        self.assertGreaterEqual(len(calls), 3)


if __name__ == "__main__":
    unittest.main()
