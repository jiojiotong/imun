"""Dig 31-40: qishui/netease providers.

31 data parsing / 32 shelf+seed / 33 qishui detail deadline /
34 corpus search seed / 35 radios+modes / 36 radio feed /
37 mode feed / 38 netease parsing / 39 netease shelf+search /
40 netease detail + eapi + shared client.
"""
import asyncio
import json
import os
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

from app.provider_base import bounded_int, image_url, is_private_row
from app.provider_netease import NeteaseCatalog, _covers, _summary
from app.provider_qishui import QishuiCatalog
from app.provider_qishui_data import (
    _cover, qishui_playlist, qishui_song, status_failed)
from app.schemas import CatalogItem
from app.transport import UpstreamProviderError


class ParseTests(unittest.TestCase):
    def test_cover_list_dict_http_does_not_shadow_https(self):
        self.assertEqual(
            _cover(['http://cdn/a.jpg', 'https://cdn/b.jpg']),
            'https://cdn/b.jpg')
        self.assertEqual(
            _cover({'urls': [{'url': 'http://cdn/a.jpg',
                              'picUrl': 'https://cdn/b.jpg'}]}),
            'https://cdn/b.jpg')
        self.assertEqual(
            qishui_song({'id': 1, 'name': 'x', 'cover_url': [
                'http://cdn/a.jpg', 'https://cdn/b.jpg']}).cover_url,
            'https://cdn/b.jpg')
        self.assertEqual(
            _covers(['http://cdn/a.jpg', 'https://cdn/b.jpg']),
            'https://cdn/b.jpg')
        self.assertEqual(
            _covers({'url': 'http://cdn/a.jpg',
                     'picUrl': 'https://cdn/b.jpg'}),
            'https://cdn/b.jpg')

    def test_image_url_authority_and_overlong(self):
        self.assertEqual(image_url('https:///x.jpg'), '')
        self.assertEqual(image_url('https://user:pass@cdn/x.jpg'), '')
        self.assertEqual(image_url('https://cdn:99999/x.jpg'), '')
        self.assertEqual(image_url('https://cdn:0/x.jpg'), '')
        self.assertEqual(image_url('https://cdn/' + 'a' * 5000), '')
        self.assertEqual(image_url('https://cdn:8443/x.jpg'),
                         'https://cdn:8443/x.jpg')

    def test_privacy_fail_closed_every_field(self):
        for row in ({'is_private': 'garbage'}, {'public': 'garbage'},
                    {'visibility': 'friends'}, {'visibility': 1},
                    {'is_public': False}, {'visible': False}):
            self.assertTrue(is_private_row(row), row)
        for row in ({}, {'is_private': '0'}, {'public': 'yes'},
                    {'visibility': 'public'}, {'is_public': True}):
            self.assertFalse(is_private_row(row), row)

    def test_status_and_count_spellings(self):
        self.assertFalse(status_failed({'status_code': '0e0'}))
        self.assertTrue(status_failed({'status_code': '5e0'}))
        self.assertEqual(bounded_int('12.3万+'), 123000)
        self.assertEqual(bounded_int('1,234+'), 1234)

    def test_owner_creator_list_and_album_merge(self):
        self.assertEqual(qishui_playlist(
            {'id': 1, 'title': 't',
             'owner': [{'nickname': 'N'}]}).subtitle, 'N')
        self.assertEqual(_summary(
            {'id': 1, 'name': 't',
             'creator': [{'nickname': 'N'}]}).subtitle, 'N')
        song = qishui_song({'id': 1, 'name': 'x', 'album': [
            {'cover_url': 'https://a/b.jpg'},
            {'name': 'Real', 'id': 9}]})
        self.assertEqual(song.cover_url, 'https://a/b.jpg')
        self.assertEqual(song.metadata['album'], 'Real')
        self.assertEqual(song.metadata['album_id'], '9')

    def test_played_negative_clamped(self):
        played = QishuiCatalog._played({'1': -5000})
        self.assertEqual(played[0]['played_mills'], 0)


class ProviderFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_blank_id_shelf_rows_do_not_count(self):
        for catalog, target in (
                (QishuiCatalog(), 'app.account_qishui.recommendations'),
                (NeteaseCatalog(),
                 'app.account_netease.personalized_playlists')):
            rows = [CatalogItem(id='', provider=catalog.name,
                                kind='playlist', title='Blank')]
            identity = ('app.account_qishui.account_identity'
                        if catalog.name == 'qishui'
                        else 'app.account_netease.account_identity')
            with patch(target, new=AsyncMock(return_value=rows)), \
                    patch(identity, return_value='a'), \
                    patch('app.account_qishui.note_degraded'), \
                    patch('app.account_netease.note_degraded'):
                if catalog.name == 'qishui':
                    catalog._read = AsyncMock(return_value={
                        'inner_block': [{'resources': [{'entity': {
                            'playlist': {'id': 5, 'title': 'Real'}}}]}]})
                else:
                    catalog._get = AsyncMock(return_value={
                        'code': 200, 'playlists': [
                            {'id': 5, 'name': 'Real'}]})
                rows, degraded = await catalog.playlists_with_status(1)
            self.assertEqual([r.id for r in rows], ['5'])
            self.assertTrue(degraded)

    async def test_qishui_detail_deadline_empty_pages(self):
        catalog = QishuiCatalog()
        catalog._DETAIL_DEADLINE = 0.3
        calls = 0

        async def fake_read(url, **kwargs):
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.1)
            return {'playlist': {'id': 123, 'title': 'P',
                                 'count_tracks': 99},
                    'media_resources': [], 'has_more': True,
                    'next_cursor': str(calls)}

        catalog._read = fake_read
        started = time.monotonic()
        with patch('app.account_qishui.account_identity',
                   return_value=None), \
                patch('app.account_qishui.playlist_detail',
                      new=AsyncMock(return_value=None)):
            with self.assertRaises(UpstreamProviderError):
                await catalog.playlist_with_status('123')
        self.assertLess(time.monotonic() - started, 2)
        self.assertLess(calls, 10)

    async def test_concurrent_empty_seed_runs_once(self):
        catalog = QishuiCatalog()
        calls = 0

        async def fake_playlists(limit=30):
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.05)
            return []

        catalog.playlists = fake_playlists
        catalog.feed = AsyncMock(return_value=[])
        catalog.radios = AsyncMock(return_value=[])
        with patch('app.account_qishui.account_identity',
                   return_value=None):
            results = await asyncio.gather(*(
                catalog.search_songs_with_status('晴天')
                for _ in range(5)), return_exceptions=True)
        self.assertEqual(calls, 1)
        self.assertTrue(all(isinstance(r, UpstreamProviderError)
                            for r in results))

    async def test_radio_cover_fallback_and_mode_obj_title(self):
        catalog = QishuiCatalog()
        stations = catalog._parse_radios({'inner_block': [{'resources': [
            {'type': 'radio', 'resource_id': 11,
             'style': {'title': 'R'},
             'cover_url': 'https://cdn/r.jpg'}]}]})
        self.assertEqual(stations['11'].cover_url, 'https://cdn/r.jpg')

        async def fake_read(url, **kwargs):
            return {'feed_mode_block': [{'feed_mode': [
                {'entity': {'feed_scene_mode': {
                    'sub_queue_type': 'scene_a', 'scene_mode_id': 55,
                    'title': '场景A'}}}]}]}

        catalog._read = fake_read
        with patch('app.account_qishui.account_identity',
                   return_value=None):
            modes, degraded = await catalog.modes_with_status()
        # Round 7 partial-shell floor: one scene is degraded.
        self.assertTrue(degraded)
        self.assertIn({'id': 'scene_a', 'title': '场景A', 'scene': '55'},
                      modes)

    async def test_netease_garbage_search_falls_back(self):
        catalog = NeteaseCatalog()
        pages = [{'code': 200, 'result': {'songs': [{'foo': 1}]}},
                 {'code': 200, 'result': {'songs': [
                     {'id': 8, 'name': '夜曲',
                      'al': {'picUrl': 'https://p1.music.126.net/a.jpg'}}]}}]

        async def fake_request_json(*args, **kwargs):
            return pages.pop(0)

        with patch('app.provider_netease.request_json',
                   side_effect=fake_request_json), \
                patch('app.account_netease.saved_cookies',
                      return_value={}), \
                patch('app.account_netease.account_identity',
                      return_value=None):
            rows, degraded = await catalog.search_songs_with_status('夜曲')
        self.assertEqual([r.id for r in rows], ['8'])
        self.assertTrue(degraded)

    async def test_netease_cover_fill_deadline_keeps_search(self):
        catalog = NeteaseCatalog()
        catalog._COVER_FILL_DEADLINE = 0.2
        item = CatalogItem(id='8', provider='netease', kind='song',
                           title='夜曲')

        async def slow_get(*args, **kwargs):
            await asyncio.sleep(5)
            return {'code': 200, 'songs': []}

        catalog._get = slow_get
        started = time.monotonic()
        await catalog._fill_covers([item])
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(item.cover_url, '')

    async def test_netease_playlist_batch_deadline_serves_partial(self):
        catalog = NeteaseCatalog()
        catalog._DETAIL_DEADLINE = 0.4
        detail = {'code': 200, 'playlist': {
            'id': 7, 'name': 'P', 'trackCount': 102,
            'tracks': [{'id': 1, 'name': 'A'}],
            'trackIds': [{'id': i} for i in range(1, 103)]}}

        async def fake_get(path, cookies=None, **params):
            if path == '/v6/playlist/detail':
                return detail
            await asyncio.sleep(5)
            return {'code': 200, 'songs': []}

        catalog._get = fake_get
        started = time.monotonic()
        with patch('app.account_netease.saved_cookies', return_value={}), \
                patch('app.account_netease.account_identity',
                      return_value=None):
            result, degraded = await catalog.playlist_with_status('7')
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual([i.id for i in result.items], ['1'])
        self.assertTrue(degraded)

    async def test_shared_client_jar_cleared_on_acquire(self):
        catalog = NeteaseCatalog()
        client = catalog.shared_client(6)
        client.cookies.set('MUSIC_U', 'secret',
                           domain='music.163.com')
        again = catalog.shared_client(6)
        self.assertIs(client, again)
        request = again.build_request(
            'GET', 'https://music.163.com/api/playlist/list')
        self.assertIsNone(request.headers.get('cookie'))
        await client.aclose()


class EapiTests(unittest.TestCase):
    def test_identity_repair_persisted_and_cookie_injection_dropped(self):
        from app import netease_eapi as eapi
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'dev.json')
            with open(path, 'w') as handle:
                json.dump({'deviceId': 'Z' * 52, '_ntes_nuid': '',
                           'NMTID': {'x': 1}}, handle)
            with patch.dict(os.environ,
                            {'NETEASE_DEVICE_PATH': path}):
                eapi._identity = None
                identity = eapi.identity()
                self.assertTrue(eapi._valid_hex(identity['deviceId'], 52))
                self.assertTrue(eapi._valid_hex(identity['NMTID'], 32))
                with open(path) as handle:
                    self.assertEqual(json.load(handle), identity)
                header = eapi.header({'MUSIC_U': 'a; os=evil',
                                      '__csrf': 'x\r\nInjected: 1'})
                self.assertNotIn('MUSIC_U', header)
                self.assertEqual(header['__csrf'], '')
                profile = eapi._profile_cookies(
                    {'MUSIC_U': 'a; os=evil'})
                self.assertNotIn('os=evil', profile)
                eapi._identity = None


if __name__ == '__main__':
    unittest.main()
