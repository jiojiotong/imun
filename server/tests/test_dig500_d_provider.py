"""Dig 151-200: platform providers (netease/qishui).

151-157 provider_base / 158-166 netease catalog /
167-171 netease account+eapi / 172-178 qishui data /
179-186 qishui catalog / 187-193 qishui account /
194-196 transport / 197-200 cross-checks.
"""
import asyncio
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from app import account_netease, account_qishui, netease_eapi
from app.provider_base import (
    bounded_int, image_url, is_private_row, is_true, string)
from app.provider_netease import (
    NeteaseCatalog, _code, _creator_name, _id, _song, _summary)
from app.provider_qishui import QishuiCatalog, _term
from app.provider_qishui_data import (
    _cover, cursor_text, discover_playlists, qishui_playlist,
    qishui_song, status_failed)
from app.schemas import CatalogItem
from app.transport import UpstreamProviderError, request_json
from app import transport as transport_mod


def playlist_item(pid, provider='netease'):
    return CatalogItem(id=str(pid), provider=provider,
                       kind='playlist', title='x')


class BaseTests(unittest.TestCase):
    def test_151_is_true_has_more_spellings(self):
        for value in ('yes', 'y', 'on', 'TRUE', 1, 1.0, True):
            self.assertTrue(is_true(value), value)
        for value in ('no', 'false', 0, 2, None, float('nan')):
            self.assertFalse(is_true(value), value)

    def test_152_privacy_zero_spellings(self):
        for value in ('0e0', '.0', '0.', '０', '00', '+0'):
            self.assertFalse(
                is_private_row({'privacy': value}), value)
            self.assertFalse(
                is_private_row({'is_private': value}), value)
        self.assertTrue(is_private_row({'privacy': '0.5'}))

    def test_153_string_surrogate_and_controls(self):
        self.assertEqual(string('a\ud800b\nc\x00d'), 'ab c d')
        self.assertEqual(string('\ud800'), '')

    def test_154_bounded_int_spaced_display(self):
        self.assertEqual(bounded_int('1 234'), 1234)
        self.assertEqual(bounded_int('12.3 万'), 123000)
        self.assertEqual(bounded_int('1.2 亿 +'), 120000000)

    def test_155_image_url_host_labels(self):
        for url in ('https://.cdn/x.jpg', 'https://cdn../x.jpg',
                    'https://-cdn-/x.jpg', 'https://cdn-/x.jpg'):
            self.assertEqual(image_url(url), '', url)
        self.assertEqual(image_url('https://cdn.example.com./x.jpg'),
                         'https://cdn.example.com./x.jpg')

    def test_156_image_url_music_http_port(self):
        self.assertEqual(
            image_url('http://p1.music.126.net:80/x.jpg?a=1'),
            'https://p1.music.126.net/x.jpg?a=1')
        self.assertEqual(
            image_url('http://p1.music.126.net:8080/x.jpg'), '')

    def test_157_cover_recursion_depth(self):
        deep = ['https://cdn/a.jpg']
        for _ in range(3000):
            deep = [deep]
        self.assertEqual(image_url(deep), '')
        self.assertEqual(_cover(deep), '')


class NeteaseCatalogTests(unittest.IsolatedAsyncioTestCase):
    def test_158_id_leading_zero(self):
        self.assertEqual(_id('00123'), '123')
        self.assertEqual(_id('000'), '')
        self.assertEqual(_song({'id': '0011', 'name': 'x'}).id, '11')

    def test_159_code_e_notation(self):
        self.assertEqual(_code('2e2'), 200)
        self.assertEqual(account_netease._code('2e2'), 200)
        self.assertEqual(
            account_qishui._business_code({'error_code': '7e0'}, {}), 7)
        self.assertIsNone(_code('2.5e2x'))

    def test_160_summary_nested_privacy_complete(self):
        for key, value in (('is_public', False), ('isPublic', False),
                           ('visible', False), ('is_visible', False)):
            self.assertIsNone(_summary(
                {key: value,
                 'playlist': {'id': 1, 'name': 'x'}}), key)

    def test_161_summary_creator_and_nested_identity(self):
        row = _summary({'id': 1, 'name': 'x', 'creator': '',
                        'description': 'desc'})
        self.assertEqual(row.subtitle, 'desc')
        self.assertEqual(
            _creator_name([{'nickname': ''}, {'nickname': 'Bob'}]),
            'Bob')
        nested = _summary({'playlist': {'playlistId': 2,
                                         'title': 'x'}})
        self.assertEqual(nested.id, '2')

    def test_162_artists_scan_and_dedupe(self):
        song = _song({'id': 1, 'name': 'x',
                      'ar': [None] * 40 + [{'id': 9, 'name': 'A'},
                                           {'id': 9, 'name': 'A alias'},
                                           {'id': 10, 'name': 'A'}]})
        self.assertEqual(song.subtitle, 'A / A')
        self.assertEqual(song.metadata['artist_id'], '9')

    async def test_163_shelf_short_note_and_blank_mirror(self):
        catalog = NeteaseCatalog()
        noted = []
        with patch.object(account_netease, 'personalized_playlists',
                          new=AsyncMock(return_value=[
                              playlist_item(1), playlist_item(2)])), \
                patch.object(account_netease, 'account_identity',
                             return_value='u1'), \
                patch.object(account_netease, 'note_degraded',
                             lambda: noted.append(1)):
            rows, degraded = await catalog.playlists_with_status(5)
        self.assertTrue(degraded)
        self.assertEqual(noted, [1])
        catalog.degraded_search = False
        self.assertEqual(await catalog.search_page('  ', 10, 0),
                         ([], True, False))
        self.assertTrue(catalog.degraded_search)

    async def test_164_search_query_normalized(self):
        catalog = NeteaseCatalog()
        captured = {}

        async def fake_request(client, provider, method, url, **kw):
            captured.update(kw)
            return {'code': 200, 'result': {
                'songCount': 1,
                'songs': [{'id': 1, 'name': 'x',
                           'al': {'picUrl': 'https://cdn/a.jpg'}}]}}

        with patch('app.provider_netease.request_json', fake_request), \
                patch.object(account_netease, 'saved_cookies',
                             return_value={}), \
                patch.object(account_netease, 'account_identity',
                             return_value=None):
            rows, degraded, _more = await catalog.search_page(
                '  晴天  ', 10, 0)
            self.assertEqual(captured['data']['s'], '晴天')
            self.assertEqual([r.id for r in rows], ['1'])
            captured.clear()
            rows, degraded, _more = await catalog.search_page(
                ['晴天'], 10, 0)
            self.assertEqual(rows, [])
            self.assertTrue(degraded)
            self.assertEqual(captured, {})

    async def test_165_cover_fill_straggler_cleanup(self):
        catalog = NeteaseCatalog()
        catalog._COVER_FILL_DEADLINE = 0.05
        finished = []

        async def slow_get(path, cookies=None, **params):
            try:
                await asyncio.sleep(5)
            finally:
                finished.append(True)
            return {'code': 200, 'songs': []}

        catalog._get = slow_get
        item = CatalogItem(id='11', provider='netease',
                           kind='song', title='a')
        await catalog._fill_covers([item])
        self.assertEqual(finished, [True])

    async def test_166_cover_fill_shell_album_merge(self):
        catalog = NeteaseCatalog()

        async def fake_get(path, cookies=None, **params):
            return {'code': 200, 'songs': [
                {'id': 11, 'al': {'picUrl': None},
                 'album': {'picUrl': 'https://cdn/a.jpg'}}]}

        catalog._get = fake_get
        item = CatalogItem(id='11', provider='netease',
                           kind='song', title='a')
        await catalog._fill_covers([item])
        self.assertEqual(item.cover_url, 'https://cdn/a.jpg')


class NeteaseAccountTests(unittest.IsolatedAsyncioTestCase):
    async def _with_post(self, payload, coro):
        async def fake_verified():
            return httpx.AsyncClient(trust_env=False)

        async def fake_post(client, endpoint, body):
            return payload

        with patch.object(account_netease, '_verified_client',
                          fake_verified), \
                patch.object(account_netease, '_post', fake_post), \
                patch.object(account_netease, 'absorb_cookies',
                             return_value=False):
            return await coro

    async def test_167_daily_shell_shadow(self):
        rows = await self._with_post(
            {'code': 200, 'data': {
                'dailySongs': [{'garbage': 1}],
                'songs': [{'id': 1, 'name': 'x'}]}},
            account_netease.recommendations(10))
        self.assertEqual([r.id for r in rows], ['1'])

    async def test_168_personalized_empty_shadow(self):
        rows = await self._with_post(
            {'code': 200, 'result': [],
             'data': {'playlists': [{'id': 1, 'name': 'x'}]}},
            account_netease.personalized_playlists(10))
        self.assertEqual([r.id for r in rows], ['1'])

    def test_169_cookie_size_caps(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'ne.json'
            path.write_text(json.dumps({
                'user_id': '1',
                'cookies': {'MUSIC_U': 'x' * 100000,
                            'A' * 5000: 'v', '__csrf': 'ok'}}))
            with patch.dict(os.environ,
                            {'NETEASE_CREDENTIALS_PATH': str(path)}):
                cred = account_netease._read()
                self.assertEqual(cred['cookies'], {'__csrf': 'ok'})
                self.assertFalse(account_netease.absorb_cookies(
                    {'MUSIC_U': 'x' * 100000}))

    def test_170_eapi_cookie_name_injection(self):
        with patch.object(netease_eapi, '_identity', {
                'deviceId': 'a' * 52, '_ntes_nuid': 'b' * 32,
                'NMTID': 'c' * 32}):
            header = netease_eapi._profile_cookies(
                {'x; evil': '1', 'MUSIC_U': 'abc'})
            self.assertNotIn('evil', header)
            self.assertIn('MUSIC_U=abc', header)
            self.assertEqual(
                netease_eapi.header(None)['deviceId'], 'a' * 52)

    def test_171_eapi_unique_tmp(self):
        captured = []
        real_replace = os.replace

        def capturing_replace(src, dst):
            captured.append(str(src))
            real_replace(src, dst)

        with tempfile.TemporaryDirectory() as td, \
                patch.object(netease_eapi, '_identity',
                             {'deviceId': 'a' * 52}), \
                patch('app.netease_eapi.os.replace',
                      capturing_replace):
            path = Path(td) / 'device.json'
            netease_eapi._persist_identity(path)
            netease_eapi._persist_identity(path)
        self.assertEqual(len(captured), 2)
        self.assertNotEqual(captured[0], captured[1])
        for tmp in captured:
            Path(tmp).unlink(missing_ok=True)


class QishuiDataTests(unittest.TestCase):
    def test_172_id_fallback_and_leading_zero(self):
        self.assertEqual(qishui_playlist(
            {'id': 'abc', 'playlist_id': 123, 'title': 'x'}).id, '123')
        self.assertEqual(qishui_song(
            {'id': '!!!', 'track_id': 123, 'name': 'x'}).id, '123')
        self.assertEqual(qishui_playlist(
            {'id': '00123', 'title': 'x'}).id, '123')

    def test_173_cursor_reject(self):
        for value in ('a b', 'a\nb'):
            self.assertEqual(cursor_text(value), '', value)
        # Negative cursors are an upstream sentinel, kept.
        self.assertEqual(cursor_text(-5), '-5')
        self.assertEqual(cursor_text(-5.0), '-5')
        self.assertEqual(cursor_text(0), '0')
        self.assertEqual(cursor_text('abc-123'), 'abc-123')

    def test_174_cover_template_bounds(self):
        self.assertEqual(_cover({'uri': 'abc',
                                 'template_prefix': 't' * 5000}), '')
        self.assertEqual(_cover({'uri': '/abc',
                                 'template_prefix': 'tpl'}), '')
        self.assertIn('~tpl-resize', _cover(
            {'uri': 'abc', 'template_prefix': 'tpl'}))

    def test_175_discover_private_entity_block(self):
        body = {'inner_block': [{'resources': [{
            'entity': {'playlist': {'id': 1, 'title': 'x',
                                    'is_private': True}},
            'playlist': {'id': 1, 'title': 'x'}}]}]}
        self.assertEqual(discover_playlists(body), [])

    def test_176_song_duration_cover_album_id(self):
        song = qishui_song({
            'id': 1, 'name': 'x', 'duration': 213,
            'duration_ms': 213000,
            'pic_url': 'https://cdn/a.jpg',
            'album': {'id': '!!!', 'album_id': 42, 'name': 'al'}})
        self.assertEqual(song.duration_ms, 213000)
        self.assertEqual(song.cover_url, 'https://cdn/a.jpg')
        self.assertEqual(song.metadata['album_id'], '42')

    def test_177_artists_and_owner_scan(self):
        song = qishui_song({'id': 1, 'name': 'x', 'artists':
                            [None] * 40 + [{'id': 9, 'name': 'A'},
                                           {'id': 9, 'name': 'A alias'}]})
        self.assertEqual(song.subtitle, 'A')
        row = qishui_playlist({'id': 1, 'title': 'x',
                               'owner': [{'nickname': ''},
                                         {'nickname': 'Bob'}],
                               'desc': 'd'})
        self.assertEqual(row.subtitle, 'Bob')

    def test_178_status_failed_non_dict(self):
        self.assertFalse(status_failed(None))
        self.assertFalse(status_failed([]))
        self.assertTrue(status_failed({'status_code': 7}))


class QishuiCatalogTests(unittest.IsolatedAsyncioTestCase):
    async def test_179_shelf_reroll_empty_and_errors(self):
        catalog = QishuiCatalog()
        calls = []

        async def fake_read(url, **kwargs):
            calls.append(1)
            if len(calls) <= 3:
                if len(calls) == 1:
                    return {'inner_block': []}
                raise UpstreamProviderError('qishui', 'boom')
            return {'inner_block': [{'resources': [{
                'entity': {'playlist': {'id': 7, 'title': 'x'}}}]}]}

        catalog._read = fake_read
        with patch.object(account_qishui, 'recommendations',
                          new=AsyncMock(return_value=None)), \
                patch.object(account_qishui, 'account_identity',
                             return_value=None), \
                patch.object(account_qishui, 'note_degraded',
                             return_value=None):
            rows, degraded = await catalog.playlists_with_status(5)
        self.assertEqual([r.id for r in rows], ['7'])
        self.assertTrue(degraded)
        self.assertGreater(len(calls), 3)

    async def test_180_detail_partial_degraded(self):
        catalog = QishuiCatalog()
        pages = [
            {'playlist': {'id': 1, 'title': 'x', 'count_tracks': 10},
             'media_resources': [{'track': {'id': 11, 'name': 'a'}}],
             'has_more': True, 'next_cursor': 'c1'},
            {'playlist': {'id': 1, 'title': 'x', 'count_tracks': 10},
             'media_resources': [{'garbage': 1}], 'has_more': False}]

        async def fake_read(url, **kwargs):
            return pages.pop(0)

        catalog._read = fake_read
        with patch.object(account_qishui, 'account_identity',
                          return_value=None), \
                patch.object(account_qishui, 'playlist_detail',
                             new=AsyncMock(return_value=None)), \
                patch.object(account_qishui, 'STATE',
                             Path('/tmp/no-such-state-500d.json')):
            detail, degraded = await catalog.playlist_with_status('1')
        self.assertEqual(detail.track_count, 1)
        self.assertTrue(degraded)

    async def test_181_shelf_short_note(self):
        catalog = QishuiCatalog()
        noted = []
        with patch.object(account_qishui, 'recommendations',
                          new=AsyncMock(return_value=[
                              playlist_item(1, 'qishui'),
                              playlist_item(2, 'qishui')])), \
                patch.object(account_qishui, 'account_identity',
                             return_value='u1'), \
                patch.object(account_qishui, 'note_degraded',
                             lambda: noted.append(1)):
            rows, degraded = await catalog.playlists_with_status(5)
        self.assertTrue(degraded)
        self.assertEqual(noted, [1])

    async def test_182_radios_timeout_upstream_error(self):
        catalog = QishuiCatalog()
        catalog._SHELF_DEADLINE = 0.05

        async def slow(url, **kwargs):
            await asyncio.sleep(1)
            return {}

        catalog._read = slow
        with patch.object(account_qishui, 'discover_mix',
                          new=AsyncMock(return_value=None)), \
                patch.object(account_qishui, 'account_identity',
                             return_value=None), \
                patch.object(account_qishui, 'note_degraded',
                             return_value=None):
            with self.assertRaises(UpstreamProviderError):
                await catalog.radios_with_status()

    def test_183_radio_trigger_cap(self):
        catalog = QishuiCatalog()
        result = {'inner_block': [{'resources': [{
            'type': 'radio', 'resource_id': 5,
            'style': {'title': 'R',
                      'link': 'https://x/?flow_type=3&trigger_info='
                              + 't' * 4000}}]}]}
        catalog._parse_radios(result)
        self.assertLessEqual(
            len(catalog._radio_meta['5']['trigger_info']), 512)

    def test_184_account_switch_clears_state(self):
        catalog = QishuiCatalog()
        catalog._feed_account_flag = 'old'
        catalog.degraded_shelf = True
        catalog._feed_prefetch = {'familiar': {'ready': None}}
        catalog._seed_failed_at = time.monotonic()
        with patch.object(account_qishui, 'account_identity',
                          return_value='new'):
            catalog._check_account_flag()
        self.assertEqual(catalog._feed_prefetch, {})
        self.assertFalse(catalog.degraded_shelf)
        self.assertLess(catalog._seed_failed_at, 0)

    async def test_185_seed_empty_not_seeded(self):
        catalog = QishuiCatalog()
        catalog.playlists = AsyncMock(
            return_value=[playlist_item(1, 'qishui')])
        catalog.playlist = AsyncMock(side_effect=RuntimeError('x'))
        catalog.feed = AsyncMock(side_effect=RuntimeError('x'))
        catalog.radios = AsyncMock(side_effect=RuntimeError('x'))
        await catalog._seed_corpus()
        self.assertEqual(catalog._seeded, 0.0)
        self.assertGreater(catalog._seed_failed_at, 0)

    async def test_186_corpus_query_cap(self):
        catalog = QishuiCatalog()
        song = CatalogItem(id='1', provider='qishui', kind='song',
                           title='x' * 600)
        catalog._songs['1'] = (time.monotonic(), song, 'x' * 600)
        catalog._seeded = time.monotonic()
        with patch.object(account_qishui, 'account_identity',
                          return_value=None):
            rows, degraded, _more = await catalog.search_page(
                'x' * 100000, 10, 0)
        self.assertEqual([r.id for r in rows], ['1'])


class QishuiAccountTests(unittest.IsolatedAsyncioTestCase):
    def _account(self):
        acc = account_qishui.QishuiAccount.__new__(
            account_qishui.QishuiAccount)
        acc._sign_failed_at = -3600.0
        acc._signer_client = None
        acc._feed_client = None
        acc._cookie_pairs = None
        acc._cookie_cache_context = None
        acc._persist_tasks = set()
        acc._last_persist_at = 0.0
        acc._logged_in = True
        acc._search_cache = {}
        acc.device_id = '1' * 16
        acc.install_id = '1' * 15
        return acc

    async def test_187_clamp_limits(self):
        catalog = NeteaseCatalog()
        with patch.object(account_netease, 'personalized_playlists',
                          new=AsyncMock(return_value=[
                              playlist_item(1)])), \
                patch.object(account_netease, 'account_identity',
                             return_value='u1'):
            rows, _ = await catalog.playlists_with_status(
                float('nan'))
            self.assertEqual(len(rows), 1)
        qishui = QishuiCatalog()
        qishui._songs['1'] = (time.monotonic(), CatalogItem(
            id='1', provider='qishui', kind='song', title='x'), 'x')
        qishui._seeded = time.monotonic()
        with patch.object(account_qishui, 'account_identity',
                          return_value=None):
            rows, _, _ = await qishui.search_page(
                'x', float('inf'), None)
            self.assertEqual(len(rows), 1)
        acc = self._account()
        acc._logged_in = False
        self.assertIsNone(await acc.recommendations(float('nan')))

    async def test_188_account_search_blank_no_signer(self):
        acc = self._account()
        acc.context = object()
        acc._sign = AsyncMock(side_effect=AssertionError('signed'))
        self.assertEqual(await acc.search_page('  ', 10, 0),
                         ([], True))
        acc._sign.assert_not_called()

    async def test_189_sign_validation_cooldown(self):
        acc = self._account()

        class Resp:
            def __init__(self, payload):
                self._payload = payload

            def raise_for_status(self):
                pass

            def json(self):
                return self._payload

        class Client:
            def __init__(self, payload):
                self._payload = payload

            async def post(self, *args, **kwargs):
                return Resp(self._payload)

        acc._shared_client = lambda slot, **kw: Client(
            {'headers': {'x-helios': True, 'x-medusa': 'm'}})
        with self.assertRaises(RuntimeError):
            await acc._sign('https://x', {})
        self.assertGreater(acc._sign_failed_at, 0)
        acc2 = self._account()
        acc2._shared_client = lambda slot, **kw: Client(
            {'headers': {'x-helios': 'h', 'x-medusa': 'm'},
             'ms_token': {'a': 1}})
        result = await acc2._sign('https://x', {})
        self.assertNotIn('_ms_token', result)

    async def test_190_cookie_header_domain_injection(self):
        acc = self._account()

        class Ctx:
            async def cookies(self):
                return [
                    {'name': 'sessionid', 'value': 'good',
                     'domain': '.qishui.com'},
                    {'name': 'sessionid', 'value': 'a; evil=1',
                     'domain': '.douyin.com'},
                    {'name': 'x', 'value': '', 'domain': '.qishui.com'}]

        acc.context = Ctx()
        self.assertEqual(await acc._cookie_header(),
                         'sessionid=good')

    async def test_191_absorb_empty_cookie(self):
        acc = self._account()
        acc.context = object()
        acc._cookie_pairs = {'sessionid': 'good'}
        acc._cookie_cache_context = acc.context

        class Resp:
            cookies = {'sessionid': ''}

        await acc._absorb_response_cookies(Resp())
        self.assertEqual(acc._cookie_pairs, {'sessionid': 'good'})

    def test_192_unpack_and_expiry(self):
        acc = self._account()
        data, code, _status = acc._unpack(
            {'status': '200', 'text': '{}'})
        self.assertEqual((data, code, acc.last_http), ({}, 0, 200))
        with self.assertRaises(ValueError):
            acc._unpack({'status': 200})
        now = time.time()
        self.assertGreater(account_qishui._expiry(1000000001, now), now)

    async def test_193_signed_feed_body_cap(self):
        acc = self._account()
        acc.context = object()
        acc._cookie_pairs = {'sessionid': 'x'}
        acc._cookie_cache_context = acc.context
        acc._sign = AsyncMock(return_value={
            'x-helios': 'h', 'x-medusa': 'm'})

        class Huge(bytes):
            def __len__(self):
                return 64 * 1024 * 1024 + 1

        class Resp:
            status_code = 200
            content = Huge(b'x')

            def json(self):
                raise AssertionError('parsed oversized body')

        class Client:
            async def post(self, *args, **kwargs):
                return Resp()

        acc._shared_client = lambda slot, **kw: Client()
        self.assertIsNone(await acc.signed_feed_page_full(
            'song-tab', {}))


class TransportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        transport_mod._cooldowns.clear()

    def tearDown(self):
        transport_mod._cooldowns.clear()

    async def test_194_transport_204(self):
        def handler(request):
            return httpx.Response(204)

        async with httpx.AsyncClient(
                trust_env=False,
                transport=httpx.MockTransport(handler)) as client:
            self.assertEqual(await request_json(
                client, 'qishui', 'GET', 'https://api.qishui.com/x',
                retry=False), {})

    async def test_195_transport_5xx_cooldown_redirect_hint(self):
        calls = []

        def handler(request):
            calls.append(1)
            return httpx.Response(
                500, headers={'Retry-After': '60'})

        async with httpx.AsyncClient(
                trust_env=False,
                transport=httpx.MockTransport(handler)) as client:
            for _ in range(2):
                with self.assertRaises(UpstreamProviderError):
                    await request_json(
                        client, 'qishui', 'GET',
                        'https://api.qishui.com/x', retry=False)
            with self.assertRaises(UpstreamProviderError) as ctx:
                await request_json(
                    client, 'qishui', 'GET',
                    'https://api.qishui.com/x', retry=False)
            self.assertEqual(len(calls), 2)
            self.assertGreater(ctx.exception.retry_after, 0)

        def redirect(request):
            return httpx.Response(302, headers={
                'Location': 'https://api.qishui.com/y',
                'Retry-After': '30'})

        async with httpx.AsyncClient(
                trust_env=False,
                transport=httpx.MockTransport(redirect)) as client:
            with self.assertRaises(UpstreamProviderError) as ctx:
                await request_json(
                    client, 'qishui', 'GET',
                    'https://api.qishui.com/z', retry=False)
            self.assertEqual(ctx.exception.retry_after, 30)

    async def test_196_transport_userinfo_reject(self):
        def handler(request):
            raise AssertionError('request sent')

        async with httpx.AsyncClient(
                trust_env=False,
                transport=httpx.MockTransport(handler)) as client:
            with self.assertRaises(UpstreamProviderError):
                await request_json(
                    client, 'qishui', 'GET',
                    'https://user:pass@api.qishui.com/x',
                    retry=False)


class CrossTests(unittest.IsolatedAsyncioTestCase):
    async def test_197_unikey_validation(self):
        with patch.object(account_netease, '_qr_post',
                          new=AsyncMock(return_value={
                              'code': 200, 'unikey': 'a b' * 300})):
            with self.assertRaises(RuntimeError):
                await account_netease.start()
        self.assertIsNone(account_netease._flow)

    async def test_198_profile_account_fallback(self):
        async def fake_post(client, endpoint, payload):
            return {'code': 200, 'profile': {},
                    'account': {'id': 123, 'userName': 'Bob'}}

        with patch.object(account_netease, '_post', fake_post):
            person = await account_netease._profile(object())
        self.assertEqual(person['userId'], '123')
        self.assertEqual(person['nickname'], 'Bob')

    def test_199_term_nfc(self):
        self.assertEqual(_term('Cafe\u0301'), _term('Café'))
        self.assertEqual(_term('周杰伦-晴天'), '周杰伦晴天')

    async def test_200_integration_smoke(self):
        netease = NeteaseCatalog()
        with patch.object(account_netease, 'personalized_playlists',
                          new=AsyncMock(return_value=[
                              playlist_item(1), playlist_item(2)])), \
                patch.object(account_netease, 'account_identity',
                             return_value='u1'):
            rows, degraded = await netease.playlists_with_status(2)
        self.assertEqual(([r.id for r in rows], degraded),
                         (['1', '2'], False))

        qishui = QishuiCatalog()

        async def fake_read(url, **kwargs):
            return {'playlist': {'id': 1, 'title': 'x',
                                 'count_tracks': 1},
                    'media_resources': [
                        {'track': {'id': 11, 'name': 'a'}}],
                    'has_more': False}

        qishui._read = fake_read
        with patch.object(account_qishui, 'account_identity',
                          return_value=None), \
                patch.object(account_qishui, 'playlist_detail',
                             new=AsyncMock(return_value=None)), \
                patch.object(account_qishui, 'STATE',
                             Path('/tmp/no-such-state-500d.json')):
            detail, degraded = await qishui.playlist_with_status('1')
        self.assertEqual((detail.track_count, degraded), (1, False))


if __name__ == '__main__':
    unittest.main()
