"""Dig 81-90: search/recommend/explore/radio/shelf/catalog.

Format-char queries, licensed token search, corpus token order,
shelf/feed kind filtering, radio cover merge, account-search
partial-page snapshot + cursor/group handling, music-index
despaced/fullwidth relevance, schema id/metadata bounds, cover
chain, modes sanitizing.
"""
import asyncio
import json
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

from fastapi import Response
from pydantic import ValidationError

from app import account_netease, account_qishui, catalog as catalog_module
from app.account_qishui import QishuiAccount
from app.licensed import Export, LicensedCatalog
from app.provider_base import cover_url, image_url, string
from app.provider_netease import NeteaseCatalog
from app.provider_netease import _song as netease_song
from app.provider_qishui import QishuiCatalog, _term
from app.provider_qishui_data import cursor_text, qishui_song
from app.schemas import CatalogDetail, CatalogItem


def song(i, provider="qishui", title=None, subtitle="周杰伦"):
    return CatalogItem(id=str(i), provider=provider, kind="song",
                       title=title or f"歌{i}", subtitle=subtitle,
                       duration_ms=200000,
                       metadata={"album": "叶惠美", "artist": subtitle})


def playlist(i, provider="qishui", title=None):
    return CatalogItem(id=str(i), provider=provider, kind="playlist",
                       title=title or f"单{i}", subtitle="x")


class SearchTextTest(unittest.TestCase):
    def test_format_chars_cleaned(self):
        self.assertEqual(catalog_module._clean_search_text(
            "\u200b\u200b"), "")
        self.assertEqual(catalog_module._clean_search_text(
            "晴\u200b天"), "晴天")
        self.assertEqual(catalog_module._clean_search_text(
            "\ufeff晴天 "), "晴天")


class SchemaBoundsTest(unittest.TestCase):
    def test_overlong_id_rejected_not_truncated(self):
        with self.assertRaises(ValidationError):
            CatalogItem(id="1" * 300, provider="qishui",
                        kind="song", title="t")
        item = CatalogItem(id="1" * 256, provider="qishui",
                           kind="song", title="t")
        self.assertEqual(len(item.id), 256)

    def test_metadata_capped(self):
        item = CatalogItem(
            id="1", provider="qishui", kind="song", title="t",
            metadata={f"k{i}": "v" * 2000 for i in range(500)})
        self.assertLessEqual(len(item.metadata), 32)
        self.assertTrue(all(len(v) <= 1024
                            for v in item.metadata.values()))


class CoverChainTest(unittest.TestCase):
    def test_unusable_first_candidate_does_not_shadow(self):
        self.assertEqual(
            cover_url("https://x/y z.jpg", "https://x/good.jpg"),
            "https://x/good.jpg")
        self.assertEqual(
            image_url(["http://bad/y.jpg", "https://x/z.jpg"]),
            "https://x/z.jpg")
        self.assertEqual(
            image_url({"url": "http://bad/y.jpg",
                       "picUrl": "https://x/z.jpg"}),
            "https://x/z.jpg")
        self.assertEqual(image_url("HTTPS://x/y.jpg"),
                         "https://x/y.jpg")
        self.assertEqual(image_url("//x/y.jpg"), "https://x/y.jpg")
        self.assertEqual(image_url("https://x\\y.jpg"), "")

    def test_format_only_text_is_empty(self):
        self.assertEqual(string("\u200b\u202e"), "")
        self.assertIsNone(qishui_song(
            {"id": "1", "name": "\u200b"}))


class SongParseTest(unittest.TestCase):
    def test_qishui_artists_joined_and_deduped_album_string(self):
        item = qishui_song({
            "id": "1", "name": "t", "album": "专辑名",
            "artists": [{"name": "甲"}, {"name": "乙"},
                        {"name": "甲"}]})
        self.assertEqual(item.subtitle, "甲 / 乙")
        self.assertEqual(item.metadata["artists"], "甲 / 乙")
        self.assertEqual(item.metadata["album"], "专辑名")

    def test_netease_dup_artists_album_string(self):
        item = netease_song({
            "id": 1, "name": "t", "al": "专辑名",
            "ar": [{"name": "甲"}, {"name": "甲"}]})
        self.assertEqual(item.subtitle, "甲")
        self.assertEqual(item.metadata["album"], "专辑名")


class LicensedTest(unittest.TestCase):
    def _licensed(self):
        export = Export(
            provider="qishui",
            expires=datetime.now(timezone.utc) + timedelta(days=1),
            reference="r",
            playlists=[CatalogDetail(
                id="1", provider="qishui", kind="playlist",
                title="单", items=[song(1, title="晴天"),
                                   song(1, title="晴天"),
                                   song(2, title="ＡＢＣ")])])
        return LicensedCatalog("qishui", export)


    def test_search_token_and_fullwidth_empty(self):
        lic = self._licensed()
        run = lambda q: [s.id for s in
                         asyncio.run(lic.search_songs(q, 30, 0))]
        self.assertEqual(run("周杰伦 晴天"), ["1"])
        self.assertEqual(run("abc"), ["2"])
        self.assertEqual(run(""), [])


class ShelfFilterTest(unittest.TestCase):
    def test_qishui_shelf_filters_and_falls_back(self):
        catalog = QishuiCatalog()
        rows = [playlist(1, provider="netease"), song(2),
                playlist(3)]
        with patch.object(account_qishui, "recommendations",
                          new=AsyncMock(return_value=rows)):
            got, degraded = asyncio.run(
                catalog.playlists_with_status(3))
        self.assertEqual([r.id for r in got], ["3"])
        self.assertTrue(degraded)  # short shelf

    def test_netease_shelf_filters(self):
        catalog = NeteaseCatalog()
        rows = [playlist(1, provider="qishui"),
                song(2, provider="netease"),
                playlist(3, provider="netease")]
        with patch.object(account_netease, "personalized_playlists",
                          new=AsyncMock(return_value=rows)):
            got, degraded = asyncio.run(
                catalog.playlists_with_status(3))
        self.assertEqual([r.id for r in got], ["3"])
        self.assertTrue(degraded)


class RadioModesTest(unittest.TestCase):
    def test_radio_cover_merges_from_repeat(self):
        catalog = QishuiCatalog()
        stations = catalog._parse_radios({"inner_block": [{
            "resources": [
                {"type": "radio", "resource_id": "123",
                 "style": {"title": "台1", "cover_url_list": [],
                           "link": "https://x/?flow_type=7"}},
                {"type": "radio", "resource_id": "123",
                 "style": {"title": "台1",
                           "cover_url_list": [
                               {"urls": ["https://x/c.jpg"]}],
                           "link": ""}},
            ]}]})
        self.assertEqual(stations["123"].cover_url,
                         "https://x/c.jpg")
        self.assertEqual(catalog._radio_meta["123"]["flow_type"], 7)

    def test_modes_sanitized(self):
        async def fake_cached(key, seconds, fetch, refresh=False,
                              timeout=18):
            return ([{"id": "familiar", "title": "熟悉", "scene": ""},
                     {"id": "familiar", "title": "重复", "scene": ""},
                     {"id": "bad id!", "title": "坏", "scene": ""},
                     {"id": "scene_a", "title": "", "scene": "1"},
                     {"id": "scene_b", "title": "场景", "scene": "2"}],
                    False)
        with patch.object(catalog_module, "_cached", fake_cached), \
             patch.object(catalog_module, "public_feeds",
                          return_value=object()):
            rows = asyncio.run(catalog_module.modes(Response()))
        self.assertEqual([r["id"] for r in rows],
                         ["familiar", "scene_b"])


class FeedFilterTest(unittest.TestCase):
    def test_mode_feed_skips_wrong_kind(self):
        catalog = QishuiCatalog()
        pages = [[song(1), playlist(2), song(3)]]

        async def account_page(mode, payload, timeout=8):
            if pages:
                return pages.pop(0)
            return [song(10 + i) for i in range(6)]

        catalog.account_feed_page = account_page
        rows, _ = asyncio.run(catalog.feed_with_status(
            mode={"id": "familiar", "scene": ""}))
        self.assertTrue(all(r.kind == "song" for r in rows))
        self.assertNotIn("2", [r.id for r in rows])

    def test_corpus_token_order(self):
        catalog = QishuiCatalog()
        now = time.monotonic()
        item = song(1, title="晴天")
        catalog._songs["1"] = (
            now, item, _term(" ".join((item.title, item.subtitle))))
        catalog._seeded = now
        rows, _ = asyncio.run(
            catalog.search_songs_with_status("周杰伦 晴天", 10, 0))
        self.assertEqual([r.id for r in rows], ["1"])


class CursorTest(unittest.TestCase):
    def test_cursor_text(self):
        self.assertEqual(cursor_text(12345.0), "12345")
        self.assertEqual(cursor_text("123.0"), "123")
        self.assertEqual(cursor_text("x" * 600), "")
        self.assertEqual(cursor_text(True), "")
        self.assertEqual(cursor_text(-5), "-5")


class _Resp:
    def __init__(self, body, status=200):
        self._body, self.status = body, status

    async def text(self):
        return json.dumps(self._body)


class _Ctx:
    def __init__(self, pages):
        self.pages = pages
        self.calls = []
        outer = self

        class Req:
            async def get(self, url, headers=None, timeout=None):
                outer.calls.append(url)
                value = outer.pages.pop(0)
                return value if isinstance(value, _Resp) \
                    else _Resp(value)
        self.request = Req()

    async def cookies(self):
        return [{"name": "a", "value": "b"}]


def _search_page(ids, cursor=None, has_more=True):
    return {"result_groups": [{
        "has_more": has_more, "next_cursor": cursor,
        "data": [{"entity": {"track": {
            "id": str(i), "name": f"歌{i}",
            "artists": [{"name": "周杰伦"}]}}} for i in ids]}]}


def _account(pages):
    acct = QishuiAccount.__new__(QishuiAccount)
    acct._logged_in = True
    acct._search_cache = {}
    acct.device_id = "d"
    acct.install_id = "i"
    acct.context = _Ctx(pages)
    acct._sign = AsyncMock(
        return_value={"x-helios": "h", "x-medusa": "m"})
    acct._persist_throttled = AsyncMock()
    return acct


class AccountSearchTest(unittest.TestCase):
    def test_partial_failure_keeps_resumable_snapshot(self):
        acct = _account([_search_page(range(1, 21), cursor="c2"),
                         _Resp({}, status=500),
                         _search_page(range(21, 41), cursor="c3")])
        self.assertIsNone(asyncio.run(
            acct.search_songs("晴天", 30, 0)))
        # Snapshot kept page 1 + the failed page's cursor; the
        # retry resumes instead of re-drawing page 1.
        rows = asyncio.run(acct.search_songs("晴天", 30, 0))
        self.assertEqual(len(rows), 30)
        self.assertIn("cursor=c2", acct.context.calls[2])

    def test_float_cursor_pages(self):
        acct = _account([_search_page(range(1, 21), cursor=12345.0),
                         _search_page(range(21, 41), cursor="c3")])
        rows = asyncio.run(acct.search_songs("晴天", 30, 0))
        self.assertEqual(len(rows), 30)
        self.assertIn("cursor=12345", acct.context.calls[1])

    def test_long_cursor_not_truncated(self):
        acct = _account([_search_page(range(1, 21),
                                      cursor="x" * 600)])
        rows = asyncio.run(acct.search_songs("晴天", 30, 0))
        self.assertEqual(len(rows), 20)
        self.assertEqual(len(acct.context.calls), 1)

    def test_track_group_cursor_wins(self):
        body = {"result_groups": [
            {"has_more": True, "next_cursor": "artist-cur",
             "data": [{"entity": {"artist": {"id": "9",
                                             "name": "周杰伦"}}}]},
            {"has_more": True, "next_cursor": "track-cur",
             "data": [{"entity": {"track": {
                 "id": str(i), "name": f"歌{i}"}}}
                 for i in range(1, 21)]}]}
        acct = _account([body,
                         _search_page(range(21, 41), cursor="c3")])
        rows = asyncio.run(acct.search_songs("晴天", 30, 0))
        self.assertEqual(len(rows), 30)
        self.assertIn("cursor=track-cur", acct.context.calls[1])

    def test_fullwidth_cache_key(self):
        acct = _account([_search_page(range(1, 21),
                                      has_more=False)])
        asyncio.run(acct.search_songs("ＡＢＣ", 20, 0))
        rows = asyncio.run(acct.search_songs("abc", 20, 0))
        self.assertEqual(len(rows), 20)
        self.assertEqual(len(acct.context.calls), 1)


class MusicIndexTest(unittest.TestCase):
    def test_despaced_fullwidth_and_clamps(self):
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from app import music_index
        from app.db import Base
        engine = create_engine("sqlite://")
        Base.metadata.create_all(engine, tables=[
            music_index.Entry.__table__,
            music_index.Snapshot.__table__])
        maker = sessionmaker(bind=engine)
        with patch.object(music_index, "SessionLocal", maker):
            music_index.store("netease", "songs", [
                song(1, "netease", title="晴 天"),
                song(2, "netease", title="ＡＢＣ", subtitle="别人"),
                song(3, "netease", title="abc娃娃", subtitle="别人"),
            ])
            self.assertEqual(
                [r.id for r in music_index.matches(
                    "netease", "song", "晴天", 10, 0)], ["1"])
            # Exact fullwidth title ranks before the partial hit.
            self.assertEqual(
                [r.id for r in music_index.matches(
                    "netease", "song", "abc", 10, 0)], ["2", "3"])
            # Negative limit is a page, not the whole index.
            self.assertEqual(len(music_index.matches(
                "netease", "song", "a", -1, 0)), 1)
            detail = CatalogDetail(
                id="7", provider="netease", kind="playlist",
                title="单7", track_count=3,
                items=[song(1, "netease"), song(1, "netease"),
                       song(2, "netease")])
            music_index.store("netease", "detail", detail)
            read = music_index.read("netease", "7", 0)
            # Duplicate membership is preserved, like live detail.
            self.assertEqual([i.id for i in read.items],
                             ["1", "1", "2"])


if __name__ == "__main__":
    unittest.main()
