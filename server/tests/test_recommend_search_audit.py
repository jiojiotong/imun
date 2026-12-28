"""Recommend/search audit regressions (2026-12-19).

Radio refills redrew page 1 (cursor/played_media/flow_type discarded),
account search treated a legitimate empty page as failure and
resurrected corpus matches, local search fill forged hasMore, and
degraded answers were cached for the full TTL.
"""
import asyncio
import copy
import json
import time
import unittest
from unittest.mock import AsyncMock, patch

from app import account_netease, account_qishui, catalog as catalog_module
from app.account_qishui import QishuiAccount
from app.provider_netease import NeteaseCatalog
from app.provider_qishui import QishuiCatalog
from app.schemas import CatalogItem


def song(i, provider="qishui", title=None, subtitle="歌手"):
    return CatalogItem(id=str(i), provider=provider, kind="song",
                       title=title or f"歌{i}", subtitle=subtitle,
                       duration_ms=200000)


def track(i, name):
    return {"id": str(i), "type": "track", "entity": {"track_wrapper": {
        "track": {"id": str(i), "name": name, "duration": 200000,
                  "artists": [{"id": "9", "name": "周杰伦"}],
                  "album": {"id": "8", "name": "叶惠美"}}}}}


class RadioSessionTest(unittest.TestCase):
    def test_refill_threads_cursor_played_and_radio_meta(self):
        catalog = QishuiCatalog()
        catalog._radio_meta["123"] = {"flow_type": 7, "trigger_info": "abc"}
        pages = [([song(i) for i in range(1, 31)], "c2", True),
                 ([song(i) for i in range(1, 31)], "c3", True),
                 ([song(i) for i in range(31, 61)], "", False)]
        payloads = []

        async def account_page(payload):
            payloads.append(copy.deepcopy(payload))
            return pages.pop(0)

        async def main():
            with patch.object(account_qishui, "radio_feed_page_full",
                              new=account_page):
                first = await catalog.feed(radio="123")
                second = await catalog.feed(radio="123")
            return first, second

        first, second = asyncio.run(main())
        self.assertEqual([x.id for x in first],
                         [str(i) for i in range(1, 31)])
        # Repeat page paged past via cursor, never replayed.
        self.assertEqual([x.id for x in second],
                         [str(i) for i in range(31, 61)])
        self.assertEqual(payloads[0]["cursor"], "")
        self.assertEqual(payloads[0]["flow_type"], 7)
        self.assertEqual(payloads[0]["trigger_info"], "abc")
        self.assertEqual(payloads[1]["cursor"], "c2")
        self.assertEqual(payloads[2]["cursor"], "c3")
        self.assertEqual(payloads[1]["played_media"][0]["media_id"], "30")

    def test_account_shell_radios_fall_back_anonymous(self):
        catalog = QishuiCatalog()
        shell = {"inner_block": [{"resources": []}]}
        real = {"inner_block": [{"resources": [
            {"type": "radio", "resource_id": "123",
             "style": {"title": "电台", "cover_url_list": [],
                       "link": "https://x/?flow_type=5&trigger_info=t1"}}]}]}

        async def fake_read(url, **options):
            return real

        catalog._read = fake_read
        with patch.object(account_qishui, "discover_mix",
                          new=AsyncMock(return_value=shell)):
            rows = asyncio.run(catalog.radios())
        self.assertEqual([r.id for r in rows], ["123"])
        self.assertTrue(catalog.degraded_radios)
        self.assertEqual(catalog._radio_meta["123"],
                         {"flow_type": 5, "trigger_info": "t1"})


class ShelfNoveltyTest(unittest.TestCase):
    def test_refresh_prefers_unseen_playlists(self):
        catalog = QishuiCatalog()
        catalog._last_shelf_ids = {"1", "2"}
        pool = [CatalogItem(id=str(i), provider="qishui", kind="playlist",
                            title=f"单{i}") for i in (1, 2, 3, 4)]
        with patch.object(account_qishui, "recommendations",
                          new=AsyncMock(return_value=pool)) as rec:
            rows = asyncio.run(catalog.playlists(2))
        self.assertEqual([r.id for r in rows], ["3", "4"])
        # Wider pool drawn because a previous shelf exists.
        self.assertEqual(rec.await_args.args[0], 4)


class ModesTest(unittest.TestCase):
    def test_scene_key_cannot_overwrite_builtin_and_degraded_flag(self):
        catalog = QishuiCatalog()
        body = {"feed_mode_block": [{"feed_mode": [
            {"text": "冒充熟悉", "entity": {"feed_scene_mode": {
                "sub_queue_type": "familiar", "scene_mode_id": "9"}}},
            {"text": "夜晚", "entity": {"feed_scene_mode": {
                "sub_queue_type": "night", "scene_mode_id": "10"}}},
        ]}]}

        async def fake_read(url, **options):
            return body

        catalog._read = fake_read
        modes = asyncio.run(catalog.modes())
        by_id = {m["id"]: m for m in modes}
        self.assertEqual(by_id["familiar"]["scene"], "")
        self.assertEqual(by_id["night"]["scene"], "10")
        # Dig round 7 partial-shell floor: a single scene is a
        # degraded draw, cached only briefly.
        self.assertTrue(catalog.degraded_modes)

        async def empty_read(url, **options):
            return {"feed_mode_block": []}

        catalog._read = empty_read
        modes = asyncio.run(catalog.modes())
        self.assertEqual(len(modes), 3)
        self.assertTrue(catalog.degraded_modes)


class QishuiPlaylistPartialTest(unittest.TestCase):
    def test_stalled_cursor_returns_collected_songs(self):
        pages = [
            {"playlist": {"id": "7103425966566819854", "public_title": "经典",
                          "count_tracks": 99, "privacy": 0},
             "media_resources": [track(1, "晴天"), track(2, "七里香")],
             "has_more": True, "next_cursor": "50"},
            {"playlist": {"id": "7103425966566819854", "public_title": "经典",
                          "count_tracks": 99, "privacy": 0},
             "media_resources": [track(3, "稻香")],
             "has_more": True, "next_cursor": "50"},
        ]
        catalog = QishuiCatalog()
        calls = []

        async def fake_read(url, **options):
            calls.append(1)
            return pages[len(calls) - 1]

        catalog._read = fake_read
        detail = asyncio.run(catalog.playlist("7103425966566819854"))
        self.assertEqual([x.title for x in detail.items],
                         ["晴天", "七里香", "稻香"])
        # Header count describes the served list, not upstream total.
        self.assertEqual(detail.track_count, 3)


class AccountSearchEmptyTest(unittest.TestCase):
    def _account(self, bodies):
        account = QishuiAccount()
        account._logged_in = True
        calls = []

        class Response:
            status = 200
            def __init__(self, body): self._body = body
            async def text(self): return json.dumps(self._body)

        class Request:
            async def get(self, url, headers=None, **_kw):
                calls.append(url)
                return Response(bodies[len(calls) - 1])

        class Context:
            request = Request()
            async def cookies(self):
                return [{"name": "sessionid", "value": "x"}]

        account.context = Context()

        async def fake_sign(url, headers):
            return {"x-helios": "h", "x-medusa": "m"}

        account._sign = fake_sign
        return account, calls

    def test_legit_empty_is_empty_not_none(self):
        account, _ = self._account(
            [{"result_groups": [{"data": [], "has_more": False}]}])
        self.assertEqual(
            asyncio.run(account.search_songs("不存在的歌", 30)), [])

    def test_status_code_empty_is_failure(self):
        account, _ = self._account(
            [{"status_code": 1000006, "result_groups": []}])
        self.assertIsNone(asyncio.run(account.search_songs("晴天", 30)))

    def test_deeper_page_resumes_snapshot_cursor(self):
        bodies = [
            {"result_groups": [{"data": [track(1, "晴天")],
                                "has_more": True, "next_cursor": "20"}]},
            {"result_groups": [{"data": [track(2, "七里香")],
                                "has_more": False, "next_cursor": ""}]},
        ]
        account, calls = self._account(bodies)

        async def main():
            first = await account.search_songs("晴天", 1, 0)
            second = await account.search_songs("晴天", 1, 1)
            return first, second

        first, second = asyncio.run(main())
        self.assertEqual([x.id for x in first], ["1"])
        self.assertEqual([x.id for x in second], ["2"])
        # Page 2 resumed at cursor=20 instead of redrawing page 1,
        # and both pages share one search_id.
        self.assertIn("cursor=20", calls[1])
        ids = [c.split("search_id=")[1].split("&")[0] for c in calls]
        self.assertEqual(ids[0], ids[1])


class CatalogSearchFillTest(unittest.IsolatedAsyncioTestCase):
    async def _search(self, upstream_rows, local_rows):
        from fastapi import Response
        adapter = catalog_module.PROVIDERS["netease"]
        response = Response()
        with patch.object(adapter, "search_songs",
                          new=AsyncMock(return_value=upstream_rows)), \
             patch.object(catalog_module.library, "run",
                          new=AsyncMock(return_value=local_rows)), \
             patch.object(catalog_module, "_store_later", lambda *a: None):
            catalog_module._cache.clear()
            rows = await catalog_module.search(
                response, q="晴天", provider="netease", limit=3, offset=0)
        return rows, response.headers.get("x-imun-more")

    async def test_fill_does_not_forge_has_more(self):
        rows, more = await self._search(
            [song(1, "netease"), song(2, "netease")],
            [song(3, "netease"), song(4, "netease")])
        self.assertEqual([r.id for r in rows], ["1", "2", "3"])
        self.assertEqual(more, "0")

    async def test_healthy_empty_not_resurrected_by_index(self):
        rows, more = await self._search([], [song(3, "netease")])
        self.assertEqual(rows, [])
        self.assertEqual(more, "0")


class DegradedTtlTest(unittest.IsolatedAsyncioTestCase):
    async def test_callable_ttl(self):
        catalog_module._cache.clear()
        calls = []

        async def fetch():
            calls.append(1)
            return ["x"]

        await catalog_module._cached(
            ("t",), lambda rows: 0, fetch)
        await catalog_module._cached(
            ("t",), lambda rows: 0, fetch)
        self.assertEqual(len(calls), 2)
        catalog_module._cache.clear()


class ModeDeadlineTest(unittest.TestCase):
    def test_slow_later_page_returns_collected(self):
        catalog = QishuiCatalog()
        catalog._FEED_DEADLINE = 1.2
        state = {"calls": 0}

        async def account_page(mode, payload, timeout=8):
            state["calls"] += 1
            if state["calls"] == 1:
                return [song(i) for i in range(1, 11)]
            return None

        async def slow_read(url, **options):
            await asyncio.sleep(5)
            return {"items": []}

        catalog.account_feed_page = account_page
        catalog._read = slow_read
        mode = {"id": "familiar", "title": "熟悉模式", "scene": ""}
        served = asyncio.run(catalog.feed(mode=mode))
        self.assertEqual([x.id for x in served],
                         [str(i) for i in range(1, 11)])


class NeteasePartialTest(unittest.IsolatedAsyncioTestCase):
    async def test_playlist_with_deleted_song_serves_rest(self):
        catalog = NeteaseCatalog()
        row = {"id": 7, "name": "P", "trackCount": 3,
               "trackIds": [{"id": 1}, {"id": 0}, {"id": 2}],
               "tracks": [{"id": 1, "name": "A", "dt": 123}]}
        responses = [{"code": 200, "playlist": row},
                     {"code": 200, "songs": [{"id": 2, "name": "B"}]}]

        async def fake_get(path, cookies=None, **params):
            return responses.pop(0)

        catalog._get = fake_get
        detail = await catalog.playlist("7")
        self.assertEqual([i.id for i in detail.items], ["1", "2"])
        self.assertEqual(detail.track_count, 2)

    async def test_daily_dedupes_and_drops_invalid_before_slice(self):
        daily = {"code": 200, "data": {"dailySongs": [
            {"id": "bad", "name": "坏"},
            {"id": 1, "name": "一", "ar": [{"id": 5, "name": "甲"},
                                           {"id": 6, "name": "乙"}],
             "al": {"id": 9, "name": "专"}},
            {"id": 1, "name": "一"},
            {"id": 2, "name": "二"},
        ]}}
        with patch.object(account_netease, "_read",
                          return_value={"cookies": {}, "user_id": 42}), \
             patch.object(account_netease, "_profile",
                          new=AsyncMock(return_value={"userId": 42})), \
             patch.object(account_netease, "_post",
                          new=AsyncMock(return_value=daily)):
            rows = await account_netease.recommendations(2)
        self.assertEqual([r.id for r in rows], ["1", "2"])
        self.assertEqual(rows[0].metadata["artist"], "甲")
        self.assertEqual(rows[0].metadata["artists"], "甲 / 乙")


class MusicIndexTest(unittest.TestCase):
    def test_token_and_relevance_and_cover_merge(self):
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from app import music_index
        from app.db import Base
        engine = create_engine("sqlite://")
        Base.metadata.create_all(engine, tables=[
            music_index.Entry.__table__, music_index.Snapshot.__table__])
        maker = sessionmaker(bind=engine)
        with patch.object(music_index, "SessionLocal", maker):
            rich = song(1, "netease", title="晴天", subtitle="周杰伦")
            rich.cover_url = "https://p2.music.126.net/x.jpg"
            other = song(2, "netease", title="晴天娃娃", subtitle="别人")
            music_index.store("netease", "songs", [other, rich])
            # Poorer sighting without cover must not erase it.
            poor = song(1, "netease", title="晴天", subtitle="周杰伦")
            music_index.store("netease", "songs", [poor])
            rows = music_index.matches("netease", "song", "周杰伦 晴天", 10, 0)
        self.assertEqual([r.id for r in rows], ["1"])
        self.assertEqual(rows[0].cover_url, "https://p2.music.126.net/x.jpg")


if __name__ == "__main__":
    unittest.main()
