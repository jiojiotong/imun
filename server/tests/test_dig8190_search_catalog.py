"""Dig 81-90: search/catalog pagination witnesses, ranking,
local-index corruption, cache/permit classification."""
import asyncio
import json
import time
import unittest
from unittest.mock import patch

from fastapi import HTTPException, Response

from app import catalog, music_index
from app.schemas import CatalogDetail, CatalogItem


def song(i, provider="netease", title=None, subtitle="周杰伦"):
    return CatalogItem(id=str(i), provider=provider, kind="song",
                       title=title or f"歌{i}", subtitle=subtitle)


def index_db():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.db import Base
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine, tables=[
        music_index.Entry.__table__, music_index.Snapshot.__table__])
    return sessionmaker(bind=engine)


class NormalizeTest(unittest.TestCase):
    def test_zwj_and_nbsp_fold(self):
        self.assertEqual(catalog._clean_search_text("晴\u200d天"), "晴天")
        self.assertEqual(catalog._clean_search_text("晴\u200c天"), "晴天")
        self.assertEqual(catalog._clean_search_text("周杰伦\u00a0晴天"),
                         "周杰伦 晴天")
        self.assertEqual(catalog._clean_search_text("周杰伦\u3000晴天"),
                         "周杰伦 晴天")


class PaginationWitnessTest(unittest.TestCase):
    def tearDown(self):
        catalog._cache.clear()
        catalog._search_missing.clear()

    def _search_with_fake(self, fake):
        async def go():
            with patch.object(catalog, "backend",
                              lambda name: fake), \
                    patch.object(catalog, "PROVIDERS",
                                 {"netease": object()}):
                resp = Response()
                rows = await catalog.search(
                    resp, q="晴天", provider="netease",
                    limit=24, offset=0)
                return rows, resp.headers.get("x-imun-more")
        return asyncio.run(go())

    def test_short_page_with_more_upstream(self):
        class Fake:
            name = "netease"
            async def search_page(self, text, count, offset):
                return [song(i + 1) for i in range(20)], False, True
        rows, more = self._search_with_fake(Fake())
        self.assertEqual(len(rows), 20)
        self.assertEqual(more, "1")

    def test_exact_fill_final_page_no_more(self):
        class Fake:
            name = "netease"
            async def search_page(self, text, count, offset):
                return [song(i + 1) for i in range(24)], False, False
        rows, more = self._search_with_fake(Fake())
        self.assertEqual(len(rows), 24)
        self.assertEqual(more, "0")

    def test_search_count_not_capped_below_limit(self):
        seen = {}
        class Fake:
            name = "netease"
            async def search_page(self, text, count, offset):
                seen["count"] = count
                return [song(1)], False, False
        with patch.object(catalog.settings, "catalog_max_limit", 10):
            self._search_with_fake(Fake())
        self.assertEqual(seen["count"], 24)

    def test_netease_invalid_rows_still_has_more(self):
        import app.provider_netease as pn
        from app.provider_netease import NeteaseCatalog
        async def fake_rj(client, name, method, url, **kw):
            return {"code": 200, "result": {"songCount": 100, "songs": [
                {"id": i, "name": f"歌{i}",
                 "ar": [{"id": 9, "name": "周杰伦"}]}
                for i in range(1, 21)] + [
                {"id": 0, "name": ""}, {"name": "无id"},
                {"id": 99}, None]}}
        nc = NeteaseCatalog()
        async def nofill(items):
            pass
        nc._fill_covers = nofill
        with patch.object(pn, "request_json", fake_rj):
            rows, degraded, has_more = asyncio.run(
                nc.search_page("晴天", 24, 0))
        self.assertEqual(len(rows), 20)
        self.assertTrue(has_more)

    def test_corpus_exact_fill_final_page(self):
        from app.provider_qishui import QishuiCatalog, _term
        qc = QishuiCatalog()
        now = time.monotonic()
        for i in range(24):
            s = song(i + 1, provider="qishui", title=f"晴天{i}")
            qc._songs[s.id] = (now, s, _term(s.title + s.subtitle))
        qc._seeded = now
        rows, degraded, has_more = asyncio.run(
            qc.search_page("晴天", 24, 0))
        self.assertEqual(len(rows), 24)
        self.assertFalse(has_more)


class AccountSearchPageTest(unittest.TestCase):
    def _account(self):
        from app.account_qishui import QishuiAccount
        acct = QishuiAccount()
        acct._logged_in = True
        async def cookie_header():
            return "a=b"
        acct._cookie_header = cookie_header
        async def sign(url, headers, **kw):
            return {"x-helios": "h", "x-medusa": "m"}
        acct._sign = sign
        async def persist():
            pass
        acct._persist_throttled = persist
        page_no = [0]
        class Resp:
            status = 200
            def __init__(self, body):
                self._b = body
            async def text(self):
                return json.dumps(self._b)
        class Req:
            async def get(self, url, headers=None, **kw):
                page_no[0] += 1
                n = page_no[0]
                rows = [{"id": str(n * 1000 + i), "name": f"歌{n}-{i}",
                         "artists": [{"id": "9", "name": "周杰伦"}]}
                        for i in range(20)]
                return Resp({"result_groups": [
                    {"data": rows, "has_more": True,
                     "next_cursor": str(n)}]})
        class Ctx:
            request = Req()
        acct.context = Ctx()
        return acct

    def test_deep_offset_not_exhausted(self):
        acct = self._account()
        rows, exhausted = asyncio.run(acct.search_page("晴天", 24, 240))
        self.assertEqual(rows, [])
        self.assertFalse(exhausted)

    def test_snapshot_evicts_oldest_not_all(self):
        acct = self._account()
        for i in range(64):
            acct._store_search_snapshot(f"q{i}", (0, [], True, "", "s"))
        acct._store_search_snapshot("new", (0, [], True, "", "s"))
        self.assertEqual(len(acct._search_cache), 64)
        self.assertNotIn("q0", acct._search_cache)
        self.assertIn("q63", acct._search_cache)
        self.assertIn("new", acct._search_cache)


class RankingTest(unittest.TestCase):
    def test_local_multi_token_exact_first(self):
        maker = index_db()
        with patch.object(music_index, "SessionLocal", maker):
            music_index.store("netease", "songs",
                              [song(1, title="晴天")])
            music_index.store("netease", "songs",
                              [song(2, title="晴天娃娃")])
            with maker.begin() as db:
                row = db.get(music_index.Entry,
                             ("netease", "song", "2"))
                row.updated += 100
            rows = music_index.matches(
                "netease", "song", "周杰伦 晴天", 10, 0)
        self.assertEqual([r.id for r in rows], ["1", "2"])

    def test_licensed_exact_first_and_has_more(self):
        from app.licensed import LicensedCatalog
        lc = object.__new__(LicensedCatalog)
        lc.name = "netease"
        lc.playlist_map = {}
        lc.songs = {"2": song(2, title="晴天娃娃"),
                    "1": song(1, title="晴天")}
        rows, degraded, has_more = asyncio.run(
            lc.search_page("周杰伦 晴天", 1, 0))
        self.assertEqual([r.id for r in rows], ["1"])
        self.assertTrue(has_more)

    def test_corpus_exact_first(self):
        from app.provider_qishui import QishuiCatalog, _term
        qc = QishuiCatalog()
        now = time.monotonic()
        for s in [song(1, provider="qishui", title="晴天娃娃"),
                  song(9, provider="qishui", title="晴天")]:
            qc._songs[s.id] = (now, s, _term(s.title + s.subtitle))
        qc._seeded = now
        rows, degraded, has_more = asyncio.run(
            qc.search_page("周杰伦 晴天", 10, 0))
        self.assertEqual([r.id for r in rows], ["9", "1"])


class MusicIndexRobustTest(unittest.TestCase):
    def test_punctuation_tokens_match(self):
        maker = index_db()
        with patch.object(music_index, "SessionLocal", maker):
            music_index.store("netease", "songs",
                              [song(1, title="晴天 (Live)")])
            for q in ["周杰伦-晴天", "晴天。", "晴天live", "dont"]:
                rows = music_index.matches(
                    "netease", "song", q, 10, 0)
                if q != "dont":
                    self.assertEqual([r.id for r in rows], ["1"], q)
            self.assertEqual(music_index.matches(
                "netease", "song", "---", 10, 0), [])

    def test_corrupt_payloads_do_not_raise(self):
        maker = index_db()
        with patch.object(music_index, "SessionLocal", maker):
            music_index.store("netease", "songs",
                              [song(1, title="晴天")])
            with maker.begin() as db:
                db.merge(music_index.Entry(
                    provider="netease", kind="song", remote="bad",
                    payload=["x"], words="晴天",
                    updated=int(time.time())))
                db.merge(music_index.Snapshot(
                    provider="netease", remote="shelf",
                    payload="junk", updated=int(time.time())))
                db.merge(music_index.Snapshot(
                    provider="netease", remote="999",
                    payload={"ids": ["1"], "info": "junk"},
                    updated=int(time.time())))
            rows = music_index.matches("netease", "song", "晴天", 10, 0)
            self.assertEqual([r.id for r in rows], ["1"])
            self.assertIsNone(music_index.read(
                "netease", "shelf", 10, True))
            self.assertIsNone(music_index.read(
                "netease", "999", 0, True))

    def test_detail_subset_snapshot(self):
        maker = index_db()
        detail = CatalogDetail(
            id="555", provider="netease", kind="playlist",
            title="单", track_count=2,
            items=[song(10, title="甲"),
                   song(11, provider="qishui", title="乙")])
        with patch.object(music_index, "SessionLocal", maker):
            music_index.store("netease", "detail", detail)
            read = music_index.read("netease", "555", 0, True)
            indexed = music_index.matches(
                "netease", "song", "甲", 10, 0)
        self.assertIsNotNone(read)
        self.assertEqual([i.id for i in read.items], ["10"])
        self.assertEqual([r.id for r in indexed], ["10"])

    def test_run_swallows_type_error(self):
        def boom():
            raise TypeError("corrupt")
        self.assertIsNone(asyncio.run(music_index.run(boom)))


class CachePermitTest(unittest.TestCase):
    def tearDown(self):
        catalog._cache.clear()
        catalog._pending.clear()
        catalog._refresh_failed.clear()

    def test_generic_error_serves_stale_and_stamps(self):
        key = (catalog.runtime.version, "netease", "detail", "123")
        catalog._cache[key] = (time.monotonic() + 600,
                               ("DETAIL", False),
                               time.monotonic() - 60)
        async def fetch():
            raise RuntimeError("boom")
        result = asyncio.run(catalog._cached(
            ("netease", "detail", "123"), 600, fetch, refresh=True))
        self.assertEqual(result, ("DETAIL", True))
        self.assertIn(key, catalog._refresh_failed)

    def test_permit_queue_is_503_busy(self):
        async def go():
            for _ in range(8):
                await catalog._permits.acquire()
            try:
                async def fetch():
                    return ("rows", False)
                with self.assertRaises(HTTPException) as ctx:
                    await catalog._cached(
                        ("netease", "list", 30), 300, fetch,
                        timeout=0.2)
                self.assertEqual(ctx.exception.status_code, 503)
            finally:
                for _ in range(8):
                    catalog._permits.release()
        asyncio.run(go())


class ModesRadiosTest(unittest.TestCase):
    def tearDown(self):
        catalog._cache.clear()

    def test_scene_normalized_and_invalid_dropped(self):
        class Fake:
            name = "qishui"
            async def modes_with_status(self):
                return ([{"id": "scene1", "title": "场景",
                          "scene": {"x": 1}},
                         {"id": "scene2", "title": "场景2",
                          "scene": " 678 "},
                         {"id": "default", "title": "默认推荐",
                          "scene": ""}], False)
        with patch.object(catalog, "public_feeds", lambda: Fake()):
            rows = asyncio.run(catalog.modes())
        self.assertEqual([(r["id"], r["scene"]) for r in rows],
                         [("scene2", "678"), ("default", "")])


class SchemaTest(unittest.TestCase):
    def test_id_whitespace_and_numeric_metadata(self):
        item = CatalogItem(
            id="a b\tc", provider="netease", kind="song",
            title="x", metadata={"duration_ms": 123,
                                 "artist": "周杰伦"})
        self.assertEqual(item.id, "abc")
        self.assertEqual(item.metadata["duration_ms"], "123")


if __name__ == "__main__":
    unittest.main()
