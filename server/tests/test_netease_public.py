import json
import unittest
from unittest.mock import patch

from app.provider_netease import NeteaseCatalog, UpstreamProviderError


class PublicCatalogTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.catalog = NeteaseCatalog()
        mock = patch('app.provider_netease.request_json')
        self.get = mock.start()
        self.addCleanup(mock.stop)
        # No saved account in unit tests: shelf/search take the public
        # path deterministically regardless of the host's /data.
        for target, value in (
                ('app.account_netease.personalized_playlists', None),
                ('app.account_netease.saved_cookies', {})):
            m = patch(target, return_value=value)
            if target.endswith('personalized_playlists'):
                from unittest.mock import AsyncMock
                m = patch(target, new=AsyncMock(return_value=None))
            m.start()
            self.addCleanup(m.stop)

    async def test_public_list(self):
        self.get.return_value = {'code': 200, 'playlists': [
            {'id': 18512323217, 'name': 'List', 'playCount': 7, 'trackCount': 107},
            {'id': 2, 'name': 'Private', 'privacy': 10}]}
        item, = await self.catalog.playlists(2)
        self.assertEqual((item.id, item.provider, item.track_count, item.play_count, item.metadata),
                         ('18512323217', 'netease', 107, 7, {}))
        client, provider, method, url = self.get.await_args.args
        self.assertEqual((provider, method, url), ('netease', 'GET', 'https://music.163.com/api/playlist/list'))
        self.assertFalse(client.cookies or client.follow_redirects or client.trust_env)
        self.assertEqual(set(self.get.await_args.kwargs), {'params'})

    async def test_search(self):
        # Cloudsearch, not anonymous /search/get: the latter silently
        # answers 10 generic unrelated songs (measured 2026-12-19).
        # Albums without picUrl still get the batched detail cover fill.
        song = {'id': 8, 'name': '夜曲', 'al': {'id': 9, 'name': 'A', 'picId': 109951}, 'dt': 42,
                'ar': [{'id': 4, 'name': 'B'}, {'name': 'C'}], 'extra': 'ignored'}
        detail = {'id': 8, 'name': '夜曲', 'al': {'id': 9, 'name': 'A',
                  'picUrl': 'http://p2.music.126.net/x/109951.jpg'}}
        self.get.side_effect = [{'code': 200, 'result': {'songs': [song]}},
                                {'code': 200, 'songs': [detail]}]
        item, = await self.catalog.search_songs('夜曲', 2, 1)
        first = self.get.await_args_list[0]
        self.assertEqual(first.args[2:], ('POST', 'https://music.163.com/api/cloudsearch/pc'))
        self.assertEqual(first.kwargs['data'],
                         {'s': '夜曲', 'type': '1', 'limit': '2', 'offset': '1', 'total': 'true'})
        self.assertEqual(json.loads(self.get.await_args.kwargs['params']['c']), [{'id': 8}])
        self.assertEqual(item.cover_url, 'https://p2.music.126.net/x/109951.jpg')
        self.assertEqual(item.metadata, {'album_id': '9', 'album': 'A', 'artist_id': '4',
                                         'artist': 'B', 'artists': 'B / C'})
        self.assertEqual(item.duration_ms, 42)

    async def test_search_cover_fill_failure_keeps_results(self):
        song = {'id': 8, 'name': '夜曲', 'al': {'id': 9, 'name': 'A'}, 'ar': []}
        self.get.side_effect = [{'code': 200, 'result': {'songs': [song]}}, {'code': 503}]
        item, = await self.catalog.search_songs('夜曲', 2, 0)
        self.assertEqual((item.id, item.cover_url), ('8', ''))

    async def test_playlist_cover_http_upgraded_to_https(self):
        self.get.return_value = {'code': 200, 'playlists': [
            {'id': 18512323217, 'name': 'List',
             'coverImgUrl': 'http://p2.music.126.net/y/1.jpg'}]}
        item, = await self.catalog.playlists(1)
        self.assertEqual(item.cover_url, 'https://p2.music.126.net/y/1.jpg')

    async def test_complete_in_source_order(self):
        ids = [1, 3, 2, 3]
        row = {'id': 7, 'name': 'P', 'trackCount': 4, 'trackIds': [{'id': i} for i in ids],
               'tracks': [{'id': 1, 'name': 'A', 'dt': 123}]}
        self.get.side_effect = [{'code': 200, 'playlist': row},
                                {'code': 200, 'songs': [{'id': 2, 'name': 'B'}, {'id': 3, 'name': 'C'}]}]
        detail = await self.catalog.playlist('7')
        self.assertEqual([i.id for i in detail.items], list(map(str, ids)))
        self.assertEqual(detail.items[0].duration_ms, 123)
        self.assertEqual(json.loads(self.get.await_args.kwargs['params']['c']), [{'id': 3}, {'id': 2}])

    async def test_reject_invalid_or_incomplete(self):
        with self.assertRaises(ValueError):
            await self.catalog.playlist('1&bad')
        self.get.assert_not_awaited()
        for response in [{'code': 403}, {'code': 200},
                         {'code': 200, 'playlist': {'id': 1, 'name': 'P', 'trackCount': 2, 'tracks': []}}]:
            self.get.return_value = response
            with self.assertRaises(UpstreamProviderError):
                await self.catalog.playlist('1')
