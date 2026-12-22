"""Hist3 catalog/account/UI residuals.

Probe evidence (before fix): radio generic exception unhandled
(500), playlist/radio "0123" 422, all-failed search flattened
429+Retry-After to bare 502, partial search More=1 on empty
exhausted pages forever.
"""
import asyncio
import time
import unittest
from unittest.mock import patch

from fastapi import HTTPException, Response

from app import catalog
from app.schemas import CatalogDetail, CatalogItem
from app.transport import UpstreamProviderError


def song(i, provider="netease"):
    return CatalogItem(id=str(i), provider=provider, kind="song",
                       title=f"歌{i}", subtitle="x")


class Hist3CatalogTest(unittest.TestCase):
    def tearDown(self):
        catalog._cache.clear()
        catalog._search_missing.clear()
        catalog._refresh_failed.clear()
        catalog._qishui_search_failed_at = -3600.0

    def test_radio_generic_exception_is_502_not_500(self):
        class Boom:
            name = "qishui"
            async def feed(self, radio=None, mode=None):
                raise RuntimeError("shape")
        async def go():
            with patch.object(catalog, "public_feeds", lambda: Boom()):
                with self.assertRaises(HTTPException) as ctx:
                    await catalog.radio(Response(), "123")
                return ctx.exception
        exc = asyncio.run(go())
        self.assertEqual(exc.status_code, 502)

    def test_leading_zero_playlist_and_radio_normalize(self):
        class Detail:
            name = "netease"
            async def playlist(self, rid):
                return CatalogDetail(
                    id=rid, provider="netease", kind="playlist",
                    title="P", items=[song(1)], track_count=1)
        class RadioOk:
            name = "qishui"
            async def feed(self, radio=None, mode=None):
                return [song(1, "qishui")]
        async def go():
            with patch.object(catalog, "backend", lambda n: Detail()):
                detail = await catalog.playlist(
                    Response(), "netease", "0123")
            with patch.object(catalog, "public_feeds",
                              lambda: RadioOk()):
                radio = await catalog.radio(Response(), "0456")
            return detail, radio
        detail, radio = asyncio.run(go())
        self.assertEqual(detail.id, "123")
        self.assertEqual(radio.id, "456")

    def test_all_zero_id_still_422(self):
        async def go():
            with self.assertRaises(HTTPException) as ctx:
                await catalog.radio(Response(), "000")
            return ctx.exception
        self.assertEqual(asyncio.run(go()).status_code, 422)

    def test_search_all_failed_preserves_429_retry_after(self):
        class Limited:
            name = "netease"
            async def search_page(self, t, c, o):
                raise UpstreamProviderError(
                    "netease", "rate", status_code=429,
                    retry_after=42)
        async def go():
            with patch.object(catalog, "backend",
                              lambda n: Limited()), \
                    patch.object(catalog, "PROVIDERS",
                                 {"netease": object()}):
                with self.assertRaises(HTTPException) as ctx:
                    await catalog.search(
                        Response(), q="晴天", provider="netease",
                        limit=24, offset=0)
                return ctx.exception
        exc = asyncio.run(go())
        self.assertEqual(exc.status_code, 429)
        self.assertEqual(exc.headers.get("Retry-After"), "42")

    def test_partial_search_more_terminates_when_exhausted(self):
        class Ok:
            name = "netease"
            async def search_page(self, t, c, o):
                return ([song(1)] if o == 0 else []), False, False
        class Down:
            name = "qishui"
            async def search_page(self, t, c, o):
                raise UpstreamProviderError(
                    "qishui", "down", status_code=502)
        fakes = {"netease": Ok(), "qishui": Down()}
        catalog._qishui_search_failed_at = time.monotonic()
        async def go():
            out = []
            with patch.object(catalog, "backend",
                              lambda n: fakes[n]):
                for off in (0, 24):
                    resp = Response()
                    rows = await catalog.search(
                        resp, q="晴天", limit=24, offset=off,
                        refresh=True)
                    out.append((len(rows),
                                resp.headers.get("x-imun-more"),
                                resp.headers.get(
                                    "x-imun-unavailable")))
            return out
        self.assertEqual(asyncio.run(go()),
                         [(1, "1", "qishui"), (0, "0", "qishui")])


if __name__ == "__main__":
    unittest.main()
