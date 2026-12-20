"""Dig 401-450: search/catalog cleaning, paging state, tokenization.

Probe evidence (50 passes, /tmp/probe500i.py): 25/50 passed before
the fix, 50/50 after. This file locks the fixed behaviours.
"""
import asyncio
import time
import unittest
from unittest.mock import patch

from fastapi import HTTPException, Response

from app import catalog, music_index
from app.schemas import CatalogDetail, CatalogItem


def song(i, provider="netease", title=None, subtitle="周杰伦",
         cover="", kind="song"):
    return CatalogItem(id=str(i), provider=provider, kind=kind,
                       title=title if title is not None else f"歌{i}",
                       subtitle=subtitle, cover_url=cover)


def index_db():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.db import Base
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine, tables=[
        music_index.Entry.__table__, music_index.Snapshot.__table__])
    return sessionmaker(bind=engine)


class CleanTextTest(unittest.TestCase):
    def test_other_spaces_and_line_separators_fold(self):
        for ch in "\u2000\u202f\u205f\u1680\u0085\u2028\u2029":
            self.assertEqual(
                catalog._clean_search_text(f"a{ch}b"), "a b", hex(ord(ch)))

    def test_invisible_only_query_is_blank(self):
        for text in ["\U000e0061\U000e0062", "\ufe0f", "\u206a",
                     "\ufff9\ufffa"]:
            self.assertEqual(catalog._clean_search_text(text), "", repr(text))
        self.assertEqual(catalog._clean_search_text("a\U000e0061b"), "ab")

    def test_truncation_drops_dangling_flag_half(self):
        text = catalog._clean_search_text(
            "x" * 198 + " \U0001f1e6\U0001f1e7" + "y" * 50)
        self.assertLessEqual(len(text), 200)
        self.assertFalse(text.endswith(("\U0001f1e6", " ")))

    def test_schema_strips_tag_chars(self):
        item = CatalogItem(id="1\U000e0061", provider="netease",
                           kind="song", title="\U000e0061")
        self.assertEqual(item.id, "1")
        self.assertEqual(item.title, "")


class SearchRowsTest(unittest.TestCase):
    def tearDown(self):
        catalog._cache.clear()
        catalog._search_missing.clear()
        catalog._qishui_search_failed_at = -3600.0

    def _search(self, fake, **kw):
        async def go():
            with patch.object(catalog, "backend", lambda name: fake), \
                    patch.object(catalog, "PROVIDERS",
                                 {"netease": object()}):
                resp = Response()
                rows = await catalog.search(
                    resp, q="晴天", provider="netease",
                    limit=kw.get("limit", 24), offset=kw.get("offset", 0))
                return rows, resp.headers
        return asyncio.run(go())

    def test_blank_zero_first_wins_overflow_leading_zero(self):
        class Fake:
            name = "netease"
            async def search_page(self, text, count, offset):
                return ([song("", title="blank"), song("0", title="zero"),
                         song(1, cover="https://x/1.jpg"),
                         song(1, title="poor"), song("0123"), song("123")]
                        + [song(i) for i in range(10, 60)]), False, True
        rows, headers = self._search(Fake())
        self.assertEqual(len(rows), 24)
        self.assertEqual(rows[0].id, "1")
        self.assertEqual(rows[0].cover_url, "https://x/1.jpg")
        self.assertEqual([r.id for r in rows].count("123"), 1)
        self.assertNotIn("", [r.id for r in rows])
        self.assertNotIn("0", [r.id for r in rows])

    def test_direct_offset_clamped(self):
        seen = {}
        class Fake:
            name = "netease"
            async def search_page(self, text, count, offset):
                seen.update(count=count, offset=offset)
                return [song(1)], False, False
        self._search(Fake(), limit=True, offset=-5)
        self.assertEqual(seen, {"count": 30, "offset": 0})

    def test_disabled_provider_is_not_partial(self):
        def avail(name):
            if name == "qishui":
                raise HTTPException(503, "paused")
        class Fake:
            def __init__(self, name):
                self.name = name
            async def search_page(self, text, count, offset):
                return [song(1, provider=self.name)], False, False
        async def go():
            with patch.object(catalog, "backend", lambda n: Fake(n)), \
                    patch.object(catalog.runtime, "available", avail):
                resp = Response()
                rows = await catalog.search(resp, q="晴天", limit=24,
                                            offset=0)
                return rows, resp.headers
        rows, headers = asyncio.run(go())
        self.assertEqual([r.provider for r in rows], ["netease"])
        self.assertNotIn("x-imun-unavailable", headers)

    def test_reset_search_state_clears_missing_and_cooldown(self):
        catalog._note_search_missing("qishui", "晴天", 24, 0)
        catalog._note_search_missing("netease", "晴天", 24, 0)
        catalog._qishui_search_failed_at = time.monotonic()
        catalog.reset_search_state("qishui")
        self.assertIsNone(
            catalog._search_missing_offset("qishui", "晴天", 24, 24))
        self.assertEqual(
            catalog._search_missing_offset("netease", "晴天", 24, 24), 0)
        self.assertGreaterEqual(
            time.monotonic() - catalog._qishui_search_failed_at, 60)


class CatalogRowsTest(unittest.TestCase):
    def tearDown(self):
        catalog._cache.clear()

    def test_shelf_sanitized_and_capped(self):
        class Fake:
            name = "netease"
            async def playlists_with_status(self, count):
                return [song(1, kind="song", title="歌"),
                        song(2, provider="qishui", kind="playlist",
                             title="错平台"),
                        song("", kind="playlist", title="无id"),
                        song(3, kind="playlist", title=""),
                        song(4, kind="playlist", title="好"),
                        song(4, kind="playlist", title="dup"),
                        song(5, kind="playlist", title="好2"),
                        song(6, kind="playlist", title="好3")], False
        async def go():
            with patch.object(catalog, "backend", lambda n: Fake()), \
                    patch.object(catalog, "PROVIDERS",
                                 {"netease": object()}):
                return await catalog.playlists(
                    Response(), provider="netease", limit=2)
        rows = asyncio.run(go())
        self.assertEqual([(r.id, r.kind) for r in rows],
                         [("4", "playlist"), ("5", "playlist")])

    def test_detail_items_sanitized_identity_checked(self):
        class Fake:
            name = "netease"
            async def playlist_with_status(self, remote_id):
                return CatalogDetail(
                    id=remote_id, provider="netease", kind="playlist",
                    title="单", track_count=4,
                    items=[song(1), song(1), song(2, provider="qishui"),
                           song("", title="无id")]), False
        async def go():
            with patch.object(catalog, "backend", lambda n: Fake()), \
                    patch.object(catalog, "PROVIDERS",
                                 {"netease": object()}):
                return await catalog.playlist(
                    Response(), "netease", "555")
        detail = asyncio.run(go())
        # Duplicate tracks stay; wrong-provider/blank rows go.
        self.assertEqual([i.id for i in detail.items], ["1", "1"])
        self.assertEqual(detail.track_count, 2)

    def test_radios_and_radio_detail_sanitized(self):
        class Fake:
            name = "qishui"
            async def radios_with_status(self, count):
                return [song(1, "qishui", kind="song", title="歌"),
                        song(2, "qishui", kind="radio", title="台"),
                        song(2, "qishui", kind="radio", title="dup"),
                        song(3, "qishui", kind="radio", title="台2")], False
            async def feed_with_status(self, radio=None, mode=None):
                return [song(1, "qishui"), song(1, "qishui", title="dup"),
                        song(2, "netease"), song("", "qishui",
                                                 title="无id")], False
        async def go():
            with patch.object(catalog, "public_feeds", lambda: Fake()):
                rows = await catalog.radios(Response(), limit=2)
                detail = await catalog.radio(Response(), "123")
                return rows, detail
        rows, detail = asyncio.run(go())
        self.assertEqual([r.id for r in rows], ["2", "3"])
        self.assertEqual([i.id for i in detail.items], ["1"])
        self.assertEqual(detail.track_count, 1)

    def test_modes_non_list_falls_back_to_builtin(self):
        class Fake:
            name = "qishui"
            async def modes_with_status(self):
                return None, False
        with patch.object(catalog, "public_feeds", lambda: Fake()):
            rows = asyncio.run(catalog.modes())
        self.assertEqual([r["id"] for r in rows],
                         ["default", "familiar", "fresh"])

    def test_mode_feed_invalid_id_skips_upstream(self):
        calls = []
        class Fake:
            name = "qishui"
            async def modes_with_status(self):
                calls.append("modes")
                return [{"id": "scene1", "title": "场景",
                         "scene": "678"}], False
        async def go():
            with patch.object(catalog, "public_feeds", lambda: Fake()):
                with self.assertRaises(HTTPException) as ctx:
                    await catalog.mode_feed(Response(), "bad id!")
                return ctx.exception.status_code
        self.assertEqual(asyncio.run(go()), 404)
        self.assertEqual(calls, [])


class TokenizationTest(unittest.TestCase):
    QUERIES = ["周杰伦、晴天", "周杰伦，晴天", "周杰伦：晴天",
               "周杰伦_晴天"]

    def test_corpus_and_licensed_separators(self):
        from app.licensed import LicensedCatalog
        from app.provider_qishui import QishuiCatalog, _term
        qc = QishuiCatalog()
        now = time.monotonic()
        s = song(1, "qishui", title="晴天")
        qc._songs[s.id] = (now, s, _term(s.title + s.subtitle))
        qc._seeded = now
        lc = object.__new__(LicensedCatalog)
        lc.name = "netease"
        lc.playlist_map = {}
        lc.songs = {"1": song(1, title="晴天")}
        for q in self.QUERIES:
            self.assertEqual(
                len(asyncio.run(qc.search_page(q, 10, 0))[0]), 1, q)
            self.assertEqual(
                len(asyncio.run(lc.search_page(q, 10, 0))[0]), 1, q)

    def test_index_separators_and_token_prefix_ranking(self):
        maker = index_db()
        with patch.object(music_index, "SessionLocal", maker):
            music_index.store("netease", "songs",
                              [song(1, title="晴天")])
            for q in self.QUERIES:
                self.assertEqual(
                    len(music_index.matches(
                        "netease", "song", q, 10, 0)), 1, q)
            music_index.store("netease", "songs",
                              [song(2, title="夜曲晴")])
            with maker.begin() as db:
                db.get(music_index.Entry,
                       ("netease", "song", "2")).updated += 100
            rows = music_index.matches(
                "netease", "song", "周杰伦 晴", 10, 0)
        self.assertEqual([r.id for r in rows], ["1", "2"])

    def test_seventeenth_token_filters_everywhere(self):
        from app.licensed import LicensedCatalog
        from app.provider_qishui import QishuiCatalog, _term
        query = " ".join([f"w{i}" for i in range(16)] + ["不存在词"])
        subtitle = " ".join(f"w{i}" for i in range(20))
        qc = QishuiCatalog()
        now = time.monotonic()
        s = song(2, "qishui", title="甲", subtitle=subtitle)
        qc._songs[s.id] = (now, s, _term(s.title + s.subtitle))
        qc._seeded = now
        self.assertEqual(
            asyncio.run(qc.search_page(query, 10, 0))[0], [])
        lc = object.__new__(LicensedCatalog)
        lc.name = "netease"
        lc.playlist_map = {}
        lc.songs = {"2": song(2, title="甲", subtitle=subtitle)}
        self.assertEqual(
            asyncio.run(lc.search_page(query, 10, 0))[0], [])
        maker = index_db()
        with patch.object(music_index, "SessionLocal", maker):
            music_index.store(
                "netease", "songs",
                [song(2, title="甲", subtitle=subtitle)])
            self.assertEqual(music_index.matches(
                "netease", "song", query, 10, 0), [])


class AccountSnapshotTest(unittest.TestCase):
    def test_lru_refresh_and_identity_change(self):
        from app.account_qishui import QishuiAccount
        acct = QishuiAccount()
        for i in range(64):
            acct._store_search_snapshot(f"q{i}", (0, [], True, "", "s"))
        acct._store_search_snapshot("q0", (0, [], True, "", "s"))
        acct._store_search_snapshot("new", (0, [], True, "", "s"))
        self.assertIn("q0", acct._search_cache)
        self.assertNotIn("q1", acct._search_cache)
        acct._set_account_id("111")
        acct._store_search_snapshot(
            "晴天", (time.monotonic() + 300, [], True, "", "s"))
        acct._set_account_id("111")
        self.assertIn("晴天", acct._search_cache)
        acct._set_account_id("222")
        self.assertEqual(acct._search_cache, {})


if __name__ == "__main__":
    unittest.main()
