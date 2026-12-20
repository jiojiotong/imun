"""Dig100 passes 40-52: server platform providers
(netease/qishui/QQ/kugou/bodian catalog/feed/login)."""
import asyncio
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

from app.provider_netease import NeteaseCatalog, _song as n_song
from app.provider_netease import _summary as n_summary
from app import account_netease
from app.provider_qishui_data import qishui_playlist, qishui_song
from app.provider_qishui import QishuiCatalog
from app.account_qishui import QishuiAccount, _business_code, _expiry
from app.schemas import CatalogItem, FavoriteCreate, clean_metadata
from app.main import SongCreate, _normalize_remote_id
from app.licensed import Export, LicensedCatalog


class Pass40NeteaseCatalog(unittest.IsolatedAsyncioTestCase):
    def test_string_artists_and_creator(self):
        song = n_song({"id": 1, "name": "T", "ar": ["周杰伦", "费玉清"]})
        self.assertEqual(song.subtitle, "周杰伦 / 费玉清")
        self.assertEqual(song.metadata["artist"], "周杰伦")
        self.assertEqual(n_song({"id": 1, "name": "T",
                                 "ar": "周杰伦"}).subtitle, "周杰伦")
        self.assertEqual(n_summary({"id": 1, "name": "P",
                                    "creator": "nick"}).subtitle, "nick")

    async def test_empty_songs_with_count_falls_back(self):
        catalog = NeteaseCatalog()
        calls = []

        async def fake_rj(client, prov, method, url, **kw):
            calls.append(url)
            return {"code": 200,
                    "result": {"songs": [], "songCount": 100}}

        async def fake_get(path, cookies=None, **params):
            calls.append(path)
            return {"code": 200, "result": {
                "songs": [{"id": 9, "name": "S", "al": {"picUrl": "https://x/9.jpg"}}], "songCount": 1}}

        with patch("app.provider_netease.request_json",
                   side_effect=fake_rj), \
                patch.object(catalog, "_get", side_effect=fake_get), \
                patch("app.account_netease.saved_cookies",
                      return_value={}):
            rows, degraded = await catalog.search_songs_with_status(
                "x", 30, 0)
        self.assertEqual([r.id for r in rows], ["9"])
        self.assertTrue(degraded)
        self.assertEqual(len(calls), 2)


class Pass41AccountNeteaseParse(unittest.TestCase):
    def test_account_parse_matches_catalog(self):
        self.assertEqual(account_netease._song(
            {"id": 123.0, "name": "T"}).id, "123")
        song = account_netease._song(
            {"id": 1, "name": "T", "ar": [None],
             "artists": [{"name": "A"}], "dt": "-5",
             "duration": 213000,
             "al": {"picUrl": "//p1.music.126.net/x.jpg"}})
        self.assertEqual(song.subtitle, "A")
        self.assertEqual(song.duration_ms, 213000)
        self.assertEqual(song.cover_url,
                         "https://p1.music.126.net/x.jpg")
        playlist = account_netease._playlist(
            {"id": 1, "name": "P", "playCount": "abc",
             "play_count": 99,
             "coverImgUrl": "//p1.music.126.net/x.jpg"})
        self.assertEqual(playlist.play_count, 99)
        self.assertTrue(playlist.cover_url.startswith("https://"))


class Pass42NeteaseLogin(unittest.TestCase):
    def test_code_spellings(self):
        for raw in ("+200", "200.0", " 200 ", 200.0):
            self.assertEqual(account_netease._code(raw), 200)
        with self.assertRaises(ValueError):
            account_netease._code(True)

    def test_cookie_value_injection_rejected(self):
        with patch.object(account_netease, "_read", return_value={
                "user_id": 1, "cookies": {"MUSIC_U": "old"}}), \
                patch.object(account_netease, "_save") as save:
            self.assertFalse(account_netease.absorb_cookies(
                {"MUSIC_U": "x; MUSIC_U=evil"}))
            save.assert_not_called()


class Pass43QishuiData(unittest.TestCase):
    def test_string_artists_album_list_owner(self):
        song = qishui_song({"id": "1", "name": "T",
                            "artists": ["A", "B"],
                            "album": [{}, {"name": "AL"}]})
        self.assertEqual(song.subtitle, "A / B")
        self.assertEqual(song.metadata["album"], "AL")
        self.assertEqual(qishui_playlist(
            {"id": "1", "title": "P", "owner": "nick",
             "desc": "d"}).subtitle, "nick")


class Pass44QishuiFeed(unittest.IsolatedAsyncioTestCase):
    def test_mode_preference_guard(self):
        self.assertEqual(QishuiCatalog._mode_preference(
            {"id": "x", "scene": "abc"}), {})

    async def test_mode_title_capped_and_feed_no_retry(self):
        catalog = QishuiCatalog()
        data = {"feed_mode_block": [{"feed_mode": [
            {"text": "x" * 600, "entity": {"feed_scene_mode": {
                "sub_queue_type": "scene_a",
                "scene_mode_id": "11"}}}]}]}
        with patch.object(catalog, "_read",
                          new=AsyncMock(return_value=data)):
            rows, _ = await catalog.modes_with_status()
        self.assertEqual(len(rows[-1]["title"]), 64)

        seen = {}

        async def fake_rj(client, prov, method, url, retry=True, **kw):
            seen["retry"] = retry
            return {"items": [{"track": {"id": "9", "name": "S"}}]}

        with patch("app.provider_qishui.request_json",
                   side_effect=fake_rj):
            songs, _, _ = await catalog._feed_page_full("song-tab", {})
        self.assertEqual([s.id for s in songs], ["9"])
        self.assertFalse(seen["retry"])


class Pass45QishuiLogin(unittest.TestCase):
    def test_expiry_bool_and_business_code(self):
        now = time.time()
        self.assertAlmostEqual(_expiry(True, now) - now, 180, delta=2)
        self.assertEqual(_business_code({"error_code": 0.0}, {}), 0)
        self.assertEqual(_business_code({"error_code": " 7 "}, {}), 7)
        with self.assertRaises(ValueError):
            _business_code({"error_code": True}, {})

    def test_session_cookie_semicolon_rejected(self):
        account = QishuiAccount.__new__(QishuiAccount)
        account.context = None
        account.has_session_cookie = False
        ok = asyncio.run(account._inject_session_cookie(
            {"session_cookie": {"sessionid": "x;sessionid=evil"}}))
        self.assertFalse(ok)
        self.assertFalse(account.has_session_cookie)


class Pass46To48Handles(unittest.TestCase):
    def test_qq_kugou_handle_whitespace_case(self):
        song = SongCreate(provider="qq", kind="song", id="mid 1",
                          title="T",
                          metadata={"qq_mid": "a\tb c",
                                    "kugou_hash": "AbC"})
        self.assertEqual(song.id, "mid1")
        self.assertEqual(song.metadata["qq_mid"], "abc")
        self.assertEqual(song.metadata["kugou_hash"], "AbC")

    def test_bodian_handle_and_unicode_id(self):
        fav = FavoriteCreate(provider="bodian", kind="song",
                             remote_id="0123", title="T",
                             metadata={"bodian_music_id": "0456"})
        self.assertEqual(fav.metadata["bodian_music_id"], "456")
        self.assertEqual(_normalize_remote_id("bodian", "١٢٣"), "123")
        self.assertEqual(_normalize_remote_id("netease", "１２３"), "123")
        self.assertEqual(_normalize_remote_id("kugou", "AbC"), "AbC")
        self.assertEqual(clean_metadata(
            {"kugou_album_audio_id": " 1 2 "}),
            {"kugou_album_audio_id": "12"})


class Pass49Catalog(unittest.TestCase):
    def test_radio_leading_zero_rejected(self):
        from fastapi import HTTPException
        from app import catalog
        with self.assertRaises(HTTPException):
            asyncio.run(catalog.radio(None, "0123"))


class Pass50BaseTransport(unittest.IsolatedAsyncioTestCase):
    async def test_shared_client_timeout_updates(self):
        catalog = NeteaseCatalog()
        first = catalog.shared_client(6)
        try:
            self.assertIs(catalog.shared_client(30), first)
            self.assertEqual(first.timeout.read, 30)
        finally:
            await first.aclose()


class Pass51PlatformLoginScrub(unittest.TestCase):
    def test_diagnose_scrubs_colon_value(self):
        from app import platform_login

        class Module:
            last_stage = "poll_request"
            last_error_code = None
            last_http = None
            last_message = "cookie: topsecretvalue"

        with self.assertLogs("imun.platform_login",
                             level="DEBUG") as logs:
            platform_login._diagnose(
                "netease", "check", Module, "failed",
                time.monotonic(),
                RuntimeError("failed cookie: abc123secret"))
        joined = "\n".join(logs.output)
        self.assertNotIn("abc123secret", joined)
        self.assertNotIn("topsecretvalue", joined)


class Pass52LicensedDuration(unittest.IsolatedAsyncioTestCase):
    def test_duration_zero_unknown(self):
        item = CatalogItem(id="1", provider="netease", kind="song",
                           title="T", duration_ms=0)
        self.assertIsNone(item.duration_ms)

    async def test_licensed_clamps_copies_play_count(self):
        export = Export(
            provider="netease",
            expires=datetime.now(timezone.utc) + timedelta(days=1),
            reference="r",
            playlists=[{"id": "1", "provider": "netease",
                        "kind": "playlist", "title": "P",
                        "play_count": 99,
                        "items": [{"id": "9", "provider": "netease",
                                   "kind": "song", "title": "S",
                                   "cover_url": "http://x/y.jpg"}]}])
        licensed = LicensedCatalog("netease", export)
        self.assertEqual(await licensed.playlists(-1), [])
        self.assertEqual((await licensed.playlists(10))[0].play_count, 99)
        self.assertEqual(await licensed.search_songs("s", 10, -1),
                         await licensed.search_songs("s", 10, 0))
        detail = await licensed.playlist("1")
        detail.title = "mutated"
        detail.items[0].title = "mutated"
        again = await licensed.playlist("1")
        self.assertEqual(again.title, "P")
        self.assertEqual(again.items[0].title, "S")
        self.assertEqual(again.items[0].cover_url, "")


if __name__ == "__main__":
    unittest.main()
