"""Dig100b passes 31-40: platform providers netease/qishui/QQ/
kugou/bodian, new angles (id/title/count/cover/status/cursor/
handle spellings, corpus seed cooldown, account uid/cookies)."""
import asyncio
import time
import unittest
from unittest.mock import AsyncMock, patch

from app.provider_netease import NeteaseCatalog, _song as n_song
from app.provider_netease import _summary as n_summary
from app import account_netease
from app.provider_qishui_data import (
    _cover, cursor_text, discover_playlists, qishui_playlist,
    qishui_song, status_failed, unwrap)
from app.provider_qishui import QishuiCatalog
from app.provider_base import bounded_int, image_url, is_private_row
from app.schemas import CatalogItem, clean_metadata, clean_payload
from app.transport import UpstreamProviderError


class Pass31NeteaseSong(unittest.TestCase):
    def test_id_title_variants_and_artist_dedupe(self):
        song = n_song({"songId": 2, "title": "T",
                       "ar": [{"name": "A", "id": 1},
                              {"name": "A", "id": 1},
                              {"name": "A", "id": 9},
                              {"name": "B"}],
                       "al": {"title": "AL"},
                       "cover_url": "https://x/y.jpg"})
        self.assertEqual(song.id, "2")
        self.assertEqual(song.title, "T")
        self.assertEqual(song.subtitle, "A / A / B")
        self.assertEqual(song.metadata["album"], "AL")
        self.assertEqual(song.cover_url, "https://x/y.jpg")
        self.assertEqual(
            n_song({"trackId": 3, "name": "T"}).id, "3")
        nested = n_song({"song": {"songId": 4, "title": "N"}})
        self.assertEqual((nested.id, nested.title), ("4", "N"))


class Pass32NeteaseSummaryBatch(unittest.IsolatedAsyncioTestCase):
    def test_summary_variants(self):
        item = n_summary({"playlistId": 4, "title": "P",
                          "creator": {"name": "Nick"},
                          "cover_url": "https://x/y.jpg",
                          "playCount": "12.3万"})
        self.assertEqual(item.subtitle, "Nick")
        self.assertEqual(item.cover_url, "https://x/y.jpg")
        self.assertEqual(item.play_count, 123000)
        wrapped = n_summary({"playlist": {"id": 5, "name": "W"},
                             "privacy": 1})
        self.assertIsNone(wrapped)  # private wrapper stays private
        desc = n_summary({"id": 6, "name": "D",
                          "description": "about"})
        self.assertEqual(desc.subtitle, "about")

    async def test_blank_search_and_batch_anon_retry(self):
        catalog = NeteaseCatalog()
        rows, degraded = await catalog.search_songs_with_status("  ")
        self.assertEqual((rows, degraded), ([], True))

        calls = []

        async def fake_get(path, cookies=None, **params):
            calls.append((path, bool(cookies)))
            if path == "/v6/playlist/detail":
                return {"playlist": {
                    "id": 10, "name": "P", "trackCount": 1,
                    "trackIds": [{"id": 11}], "tracks": []}}
            if cookies:
                raise UpstreamProviderError("netease", "rejected")
            return {"songs": [{"id": 11, "name": "S",
                               "ar": [{"name": "A"}]}]}

        with patch.object(catalog, "_get", side_effect=fake_get), \
                patch("app.account_netease.saved_cookies",
                      return_value={"MUSIC_U": "x"}), \
                patch("app.account_netease.session_fresh",
                      return_value=True), \
                patch("app.account_netease.session_stale",
                      return_value=False), \
                patch("app.account_netease.note_degraded"):
            detail, degraded = await catalog.playlist_with_status("10")
        self.assertEqual([s.id for s in detail.items], ["11"])
        self.assertTrue(degraded)
        self.assertIn(("/v3/song/detail", False), calls)


class Pass33QishuiParse(unittest.TestCase):
    def test_playlist_song_variants(self):
        item = qishui_playlist({
            "playlistId": 6, "title": "P", "playCount": 99,
            "trackCount": 7, "owner": {"name": "O"},
            "cover": "https://x/y.jpg"})
        self.assertEqual((item.play_count, item.track_count), (99, 7))
        self.assertEqual(item.subtitle, "O")
        self.assertEqual(item.cover_url, "https://x/y.jpg")
        song = qishui_song({
            "id": 7, "name": "T", "artists": [{"id": 1}],
            "artist": {"name": "A", "id": 2},
            "album": {"title": "AL", "album_id": 8}})
        self.assertEqual(song.subtitle, "A")
        self.assertEqual(song.metadata["album"], "AL")
        self.assertEqual(song.metadata["album_id"], "8")
        dup = qishui_song({"id": 9, "name": "T", "artists": [
            {"name": "A", "id": 1}, {"name": "A", "id": 1}]})
        self.assertEqual(dup.subtitle, "A")

    def test_discover_dict_and_entity_playlist(self):
        body = {"inner_block": {"a": {"resources": {"b": {
            "entity": {"id": 12, "title": "E"}}}}}}
        rows = discover_playlists(body)
        self.assertEqual([r.id for r in rows], ["12"])


class Pass34QishuiEnvelopeCover(unittest.TestCase):
    def test_status_zero_spellings(self):
        for value in ("00", "0.0", "+0", "", 0.0, False, None):
            self.assertFalse(status_failed({"status_code": value}),
                             value)
        for value in (True, "7", -1, "x"):
            self.assertTrue(status_failed({"status_code": value}),
                            value)
        self.assertEqual(
            unwrap({"status_code": "00", "data": {"x": 1}}),
            {"x": 1})
        carried = unwrap({"status_code": 1000006,
                          "data": {"status_code": "00", "x": 1}})
        self.assertEqual(carried["status_code"], 1000006)

    def test_cover_urls_variants_and_upper_scheme(self):
        self.assertEqual(
            _cover({"urls": [{"url": "https://x/a.jpg"}]}),
            "https://x/a.jpg")
        self.assertEqual(_cover({"urls": "https://x/a.jpg"}),
                         "https://x/a.jpg")
        self.assertEqual(
            image_url("HTTPS://p1.music.126.net/a.jpg"),
            "https://p1.music.126.net/a.jpg")
        self.assertEqual(cursor_text(123.0), "123")
        self.assertEqual(cursor_text(0), "0")
        self.assertEqual(cursor_text("x" * 600), "")


class Pass35QishuiRadiosModes(unittest.IsolatedAsyncioTestCase):
    def test_radios_cover_fallback_and_flow(self):
        catalog = QishuiCatalog()
        result = {"inner_block": [{"resources": [
            {"type": "Radio", "id": 21.0, "name": "R",
             "style": {"cover_url_list": [
                 "http://x/a.jpg", "https://x/b.jpg"],
                 "link": "app://r?flow_type=%2B3.0&"
                         "trigger_info=t1"}},
            {"type": "radio", "resource_id": "21",
             "style": {"title": "R2",
                       "cover_url_list": ["https://x/c.jpg"]}},
        ]}]}
        stations = catalog._parse_radios(result)
        self.assertEqual(stations["21"].cover_url,
                         "https://x/b.jpg")
        self.assertEqual(catalog._radio_meta["21"]["flow_type"], 3)
        self.assertEqual(
            catalog._radio_meta["21"]["trigger_info"], "t1")

    async def test_modes_variants_scene_dedupe(self):
        catalog = QishuiCatalog()
        body = {"feed_mode_block": [{"feed_mode": [
            {"title": "场景一", "feed_scene_mode": {
                "sub_queue_type": "scene_a",
                "scene_mode_id": 31.0}},
            {"text": "场景二", "entity": {"feed_scene_mode": {
                "sub_queue_type": "scene_b",
                "scene_mode_id": "31"}}},
        ]}]}
        with patch.object(catalog, "_read",
                          new=AsyncMock(return_value=body)), \
                patch.object(catalog, "_check_account_flag"):
            rows, degraded = await catalog.modes_with_status()
        scenes = [r for r in rows if r["scene"]]
        self.assertEqual(len(scenes), 1)
        self.assertEqual(scenes[0]["scene"], "31")
        # Round 7 partial-shell floor: one scene is degraded.
        self.assertTrue(degraded)
        self.assertEqual(QishuiCatalog._mode_preference({}), {})
        self.assertEqual(
            QishuiCatalog._mode_preference({"id": "familiar"}),
            {"feed_preference": {"preference_mode": "familiar"}})


class Pass36QishuiCorpus(unittest.IsolatedAsyncioTestCase):
    async def test_punctuation_and_artist_segment_ranking(self):
        catalog = QishuiCatalog()
        catalog._seeded = time.monotonic()
        now = time.monotonic()
        songs = [
            CatalogItem(id="1", provider="qishui", kind="song",
                        title="晴天", subtitle="周杰伦 / 费玉清"),
            CatalogItem(id="2", provider="qishui", kind="song",
                        title="晴天娃娃", subtitle="别人"),
        ]
        from app.provider_qishui import _term
        for song in songs:
            catalog._songs[song.id] = (
                now, song,
                _term(song.title + song.subtitle))
        rows, _ = await catalog.search_songs_with_status(
            "周杰伦-晴天", 10, 0)
        self.assertEqual([r.id for r in rows], ["1"])
        rows, _ = await catalog.search_songs_with_status(
            "费玉清", 10, 0)
        self.assertEqual(rows[0].id, "1")

    async def test_seed_failure_cooldown(self):
        catalog = QishuiCatalog()
        catalog._seed_failed_at = time.monotonic()
        with self.assertRaises(UpstreamProviderError):
            await catalog.search_songs_with_status("晴天", 10, 0)

    def test_played_duration_cap(self):
        from collections import OrderedDict
        played = QishuiCatalog._played(
            OrderedDict([("1", 10 ** 15)]))
        self.assertEqual(played[0]["played_mills"], 86_400_000)
        self.assertEqual(played[0]["duration"], 86_400)


class Pass37QishuiAccountSearch(unittest.IsolatedAsyncioTestCase):
    async def test_float_cursor_dict_groups_cache_copies(self):
        from app.account_qishui import QishuiAccount
        account = QishuiAccount.__new__(QishuiAccount)
        account._logged_in = True
        account._search_cache = {}
        account.device_id = "d"
        account.install_id = "i"
        account.context = object()
        pages = [
            {"result_groups": {"g": {
                "has_more": True, "next_cursor": 40.0,
                "data": {"a": {"id": 1, "name": "One"}}}}},
            {"result_groups": [{
                "has_more": False,
                "data": [{"id": 2, "name": "Two"}]}]},
        ]
        cursors = []

        class Resp:
            status = 200

            def __init__(self, body):
                self._body = body

            async def text(self):
                import json
                return json.dumps(self._body)

        class Request:
            async def get(self, url, headers=None, timeout=None):
                cursors.append(url)
                return Resp(pages[len(cursors) - 1])

        class Context:
            request = Request()

            async def cookies(self):
                return [{"name": "sessionid", "value": "x"}]

        account.context = Context()
        with patch.object(account, "_sign",
                          new=AsyncMock(return_value={})), \
                patch("app.account_qishui._note_healthy"), \
                patch.object(account, "_persist_throttled",
                             new=AsyncMock()):
            rows = await account.search_songs("q", 2, 0)
            self.assertEqual([r.id for r in rows], ["1", "2"])
            self.assertIn("cursor=40", cursors[1])
            rows[0].title = "mutated"
            again = await account.search_songs("q", 2, 0)
            self.assertEqual(again[0].title, "One")
            clamped = await account.search_songs("q", -5, -1)
            self.assertEqual(len(clamped), 1)


class Pass38NeteaseAccount(unittest.TestCase):
    def test_uid_and_cookie_name(self):
        self.assertEqual(account_netease._uid_text(123.0), "123")
        self.assertEqual(account_netease._uid_text("00123"), "123")
        self.assertEqual(account_netease._uid_text("0"), "")
        self.assertTrue(account_netease._cookie_pair_ok(
            "MUSIC_U", "abc"))
        self.assertFalse(account_netease._cookie_pair_ok(
            "MUSIC_U; evil=x", "abc"))
        self.assertFalse(account_netease._cookie_pair_ok(
            "MUSIC_U", "a;b"))

    def test_extract_cookies_empty_not_overwrite(self):
        class Cookie:
            def __init__(self, name, value, domain):
                self.name, self.value, self.domain = (
                    name, value, domain)

        class Jar:
            jar = [Cookie("MUSIC_U", "good", "music.163.com"),
                   Cookie("MUSIC_U", "", "interface.music.163.com"),
                   Cookie("bad;name", "x", "music.163.com")]

        class Client:
            cookies = Jar()

        self.assertEqual(
            account_netease._extract_cookies(Client()),
            {"MUSIC_U": "good"})


class Pass39Handles(unittest.TestCase):
    def test_handle_cleaning(self):
        cleaned = clean_metadata({
            "qq_mid": "ab\u200bcd\x00ef",
            "kugou_hash": "AB\u202ecd",
            "bodian_music_id": "０１２３",
            "kugou_album_audio_id": "00123"})
        self.assertEqual(cleaned["qq_mid"], "abcdef")
        self.assertEqual(cleaned["kugou_hash"], "ABcd")
        self.assertEqual(cleaned["bodian_music_id"], "123")
        self.assertEqual(cleaned["kugou_album_audio_id"], "123")
        payload = clean_payload({"qq_mid": "ab\tcd"})
        self.assertEqual(payload["qq_mid"], "abcd")
        item = CatalogItem(
            id="1", provider="netease", kind="song", title="T",
            metadata={"artist_id": "12\t3", "artist": "A B"})
        self.assertEqual(item.metadata["artist_id"], "123")
        self.assertEqual(item.metadata["artist"], "A B")


class Pass40BaseCatalogLicensed(unittest.IsolatedAsyncioTestCase):
    def test_bounded_and_private_spellings(self):
        self.assertEqual(bounded_int("1,234"), 1234)
        self.assertEqual(bounded_int("12.3万"), 123000)
        self.assertEqual(bounded_int("1.2亿"), 120000000)
        self.assertEqual(bounded_int("3千"), 3000)
        self.assertFalse(is_private_row({"privacy": "0.0"}))
        self.assertTrue(is_private_row({"public": "00"}))
        self.assertFalse(is_private_row({"is_private": "00"}))

    def test_catalog_provider_normalize_and_search_text(self):
        from app import catalog as catalog_mod
        adapter = catalog_mod._adapter(" NetEase ")
        self.assertEqual(adapter.name, "netease")
        self.assertEqual(
            catalog_mod._clean_search_text("晴\u200b天"), "晴天")

    async def test_licensed_multi_term_search(self):
        from datetime import datetime, timedelta, timezone
        from app.licensed import Export, LicensedCatalog
        data = Export(
            provider="netease",
            expires=datetime.now(timezone.utc)
            + timedelta(days=1),
            reference="r",
            playlists=[{
                "id": "1", "provider": "netease",
                "kind": "playlist", "title": "P",
                "items": [{"id": "2", "provider": "netease",
                           "kind": "song", "title": "晴天",
                           "subtitle": "周杰伦"}]}])
        licensed = LicensedCatalog("netease", data)
        rows = await licensed.search_songs("晴天 周杰伦", 10, 0)
        self.assertEqual([r.id for r in rows], ["2"])
        rows = await licensed.search_songs("周杰伦-晴天", 10, 0)
        self.assertEqual([r.id for r in rows], ["2"])


if __name__ == "__main__":
    unittest.main()
