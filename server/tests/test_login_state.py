"""Login-state audit regressions (2026-12-19).

Same class as 熟悉模式匿名 feed: endpoints that only personalize (or
only return real results) for a request upstream can attribute to the
account were called anonymously, and expired sessions silently
degraded to generic content because upstream answers code 200 either
way. Measured against production before fixing:

- NetEase anonymous /search/get: 10 generic unrelated songs;
  cloudsearch/logged: the real 30.
- NetEase daily/personalized with a bogus MUSIC_U: code 200 with
  31/30 generic rows; only the profile check tells them apart.
- Qishui account cookie on beta-luna.douyin.com discover/mix:
  status_code 1000006, zero playlists; api.qishui.com shape works.
- Qishui radio/tracks anonymous: 0/16 recently-played-artist songs
  vs 3/18 with the account cookie.
"""
import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from app import account_netease, account_qishui
from app.provider_netease import NeteaseCatalog
from app.provider_qishui import QishuiCatalog
from app.schemas import CatalogItem


def item(i, provider="qishui", kind="playlist"):
    return CatalogItem(id=str(i), provider=provider, kind=kind,
                       title=f"项{i}")


class NeteaseVerifiedAccountTest(unittest.IsolatedAsyncioTestCase):
    async def test_expired_session_daily_is_none_not_generic(self):
        # Profile fails -> None, even though the daily endpoint would
        # have answered code 200 with generic songs.
        with patch.object(account_netease, "_read",
                          return_value={"cookies": {"MUSIC_U": "bogus"},
                                        "user_id": 42}), \
             patch.object(account_netease, "_profile",
                          new=AsyncMock(return_value=None)), \
             patch.object(account_netease, "_post",
                          new=AsyncMock()) as post:
            self.assertIsNone(await account_netease.recommendations(30))
            self.assertIsNone(
                await account_netease.personalized_playlists(30))
            post.assert_not_awaited()

    async def test_personalized_playlists_parse(self):
        profile = AsyncMock(return_value={"userId": 42})
        post = AsyncMock(return_value={"code": 200, "result": [
            {"id": 7, "name": "我的推荐", "coverImgUrl": "http://p2.music.126.net/a.jpg",
             "playCount": 5, "trackCount": 9, "creator": {"nickname": "x"}},
            {"id": 8, "name": "私密", "privacy": 10}]})
        with patch.object(account_netease, "_read",
                          return_value={"cookies": {}, "user_id": 42}), \
             patch.object(account_netease, "_profile", new=profile), \
             patch.object(account_netease, "_post", new=post):
            rows = await account_netease.personalized_playlists(30)
        self.assertEqual([r.id for r in rows], ["7"])
        self.assertEqual(rows[0].cover_url, "https://p2.music.126.net/a.jpg")
        self.assertEqual(post.await_args.args[1], "/personalized/playlist")


class NeteaseShelfSearchTest(unittest.IsolatedAsyncioTestCase):
    async def test_shelf_prefers_account_personalized(self):
        catalog = NeteaseCatalog()
        with patch.object(account_netease, "personalized_playlists",
                          new=AsyncMock(return_value=[item(1, "netease")])):
            rows = await catalog.playlists(30)
        self.assertEqual([r.id for r in rows], ["1"])

    async def test_search_sends_saved_cookies_to_cloudsearch(self):
        catalog = NeteaseCatalog()
        calls = []

        async def fake_request(client, provider, method, url, **kw):
            calls.append((method, url, kw.get("headers", {}), kw))
            return {"code": 200, "result": {"songs": [
                {"id": 8, "name": "晴天", "ar": [{"id": 4, "name": "B"}],
                 "al": {"id": 9, "name": "A",
                        "picUrl": "https://p2.music.126.net/x.jpg"}}]}}

        with patch("app.provider_netease.request_json", fake_request), \
             patch.object(account_netease, "saved_cookies",
                          return_value={"MUSIC_U": "secret"}):
            rows = await catalog.search_songs("晴天", 30, 0)
        self.assertEqual([r.title for r in rows], ["晴天"])
        method, url, headers, _ = calls[0]
        self.assertEqual((method, url),
                         ("POST", "https://music.163.com/api/cloudsearch/pc"))
        # Shared keep-alive client: account cookies ride as a header.
        self.assertIn("MUSIC_U=secret", headers.get("Cookie", ""))


class QishuiAccountFirstTest(unittest.IsolatedAsyncioTestCase):
    async def test_shelf_prefers_account_recommendations(self):
        catalog = QishuiCatalog()
        with patch.object(account_qishui, "recommendations",
                          new=AsyncMock(return_value=[item(1)])):
            rows = await catalog.playlists(30)
        self.assertEqual([r.id for r in rows], ["1"])

    async def test_radios_prefer_account_discover_mix(self):
        catalog = QishuiCatalog()
        body = {"inner_block": [{"resources": [
            {"type": "radio", "resource_id": "123",
             "style": {"title": "电台", "cover_url_list": []}}]}]}
        with patch.object(account_qishui, "discover_mix",
                          new=AsyncMock(return_value=body)) as mix:
            rows = await catalog.radios()
        mix.assert_awaited_once_with(-2)
        self.assertEqual([(r.id, r.kind) for r in rows], [("123", "radio")])

    async def test_radio_tracks_prefer_account_page(self):
        catalog = QishuiCatalog()
        catalog._radio_meta["123"] = {"flow_type": 2, "trigger_info": ""}
        song = item(9, kind="song")
        with patch.object(account_qishui, "radio_feed_page_full",
                          new=AsyncMock(return_value=([song], "", False))) as page:
            rows = await catalog.feed(radio="123")
        self.assertEqual(rows, [song])
        self.assertEqual(page.await_args.args[0]["radio_id"], "123")

    async def test_recommendations_facade_restores_session(self):
        # After a restart _default is None; the facade must restore
        # instead of silently returning None.
        account = AsyncMock()
        account.recommendations = AsyncMock(return_value=[item(3)])
        with patch.object(account_qishui, "_ensure_account",
                          new=AsyncMock(return_value=account)):
            rows = await account_qishui.recommendations(30)
        self.assertEqual([r.id for r in rows], ["3"])


if __name__ == "__main__":
    unittest.main()
