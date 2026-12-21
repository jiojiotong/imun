"""Bug hunt 路2: catalog/mode/radio/playlist/account/transport.

Probe evidence (改前): 403/408/425+RA120 and 503/500+RA3 each
3 taps = 3 upstream hits, no cooldown; netease cloudsearch
403+RA fell back to /search/get+cover-fill; netease detail
cookie 429 fell back anonymous; qishui signed feed switched
A->B mid-draw served A's song and absorbed cookies as B;
netease personalized served A's shelf as B; qishui corpus +
seed stamp survived A->B; seen old snapshot overwrote new;
shelf/radios/modes had no timing log; shared-jar cookie
rotation was lost to a concurrent clear-on-acquire.
"""
import asyncio
import logging
import time
import unittest
from unittest.mock import patch

import httpx
from fastapi import Response

from app import account_netease, account_qishui, catalog, transport
from app.provider_netease import NeteaseCatalog
from app.provider_qishui import QishuiCatalog
from app.schemas import CatalogItem
from app.transport import UpstreamProviderError, request_json


class TransportCooldownTest(unittest.TestCase):
    def tearDown(self):
        transport._cooldowns.clear()

    def _hits(self, status, hint):
        transport._cooldowns.clear()
        hits = 0
        def handler(req):
            nonlocal hits
            hits += 1
            return httpx.Response(
                status, headers={'Retry-After': str(hint)}, json={})
        async def go():
            client = httpx.AsyncClient(
                transport=httpx.MockTransport(handler),
                timeout=5, trust_env=False)
            errs = []
            for _ in range(3):
                try:
                    await request_json(
                        client, 'netease', 'GET',
                        'https://music.163.com/api/x', retry=False)
                except UpstreamProviderError as e:
                    errs.append((e.status_code, e.retry_after))
            await client.aclose()
            return errs
        errs = asyncio.run(go())
        return hits, errs

    def test_limiter_statuses_cool_down(self):
        for status, hint in [(403, 120), (408, 120), (425, 120),
                             (503, 3), (500, 3), (429, 120)]:
            hits, errs = self._hits(status, hint)
            # two-strike: 3rd tap fails fast, no upstream hit
            self.assertEqual(hits, 2, (status, hint))
            self.assertEqual(errs[-1], (status, hint))

    def test_set_cookie_sink_survives_jar_clear(self):
        def handler(req):
            return httpx.Response(
                200, headers={'Set-Cookie': 'MUSIC_U=rotated; Path=/'},
                json={'code': 200})
        async def go():
            client = httpx.AsyncClient(
                transport=httpx.MockTransport(handler),
                timeout=5, trust_env=False)
            sink = {}
            await request_json(
                client, 'netease', 'GET',
                'https://music.163.com/api/x',
                _set_cookie_sink=sink)
            client.cookies.clear()  # concurrent acquire
            await client.aclose()
            return sink
        self.assertEqual(asyncio.run(go()), {'MUSIC_U': 'rotated'})


class NeteaseLimiterFallbackTest(unittest.TestCase):
    def test_search_403_ra_no_fallback_hit(self):
        cat = NeteaseCatalog()
        calls = []
        async def fake_req(client, provider, method, url, **kw):
            calls.append(url)
            raise UpstreamProviderError(provider, 'x', 403,
                                        retry_after=120)
        async def fake_get(path, cookies=None, **p):
            calls.append(path)
            return {}
        cat._get = fake_get
        from app import provider_netease
        with patch.object(provider_netease, 'request_json', fake_req), \
                patch.object(account_netease, 'saved_cookies',
                             lambda: {}):
            with self.assertRaises(UpstreamProviderError) as ctx:
                asyncio.run(cat.search_page('x', 10, 0))
        self.assertEqual(ctx.exception.retry_after, 120)
        self.assertEqual(len(calls), 1)  # no /search/get second hit

    def test_detail_cookie_429_no_anon_retry(self):
        cat = NeteaseCatalog()
        calls = []
        async def fake_get(path, cookies=None, **p):
            calls.append(bool(cookies))
            raise UpstreamProviderError('netease', 'x', 429,
                                        retry_after=60)
        cat._get = fake_get
        with patch.object(account_netease, 'saved_cookies',
                          lambda: {'MUSIC_U': 'x'}), \
                patch.object(account_netease, 'session_fresh',
                             lambda: True), \
                patch.object(account_netease, 'session_stale',
                             lambda: False):
            with self.assertRaises(UpstreamProviderError):
                asyncio.run(cat.playlist_with_status('123'))
        self.assertEqual(calls, [True])


class OwnerBindingTest(unittest.TestCase):
    def test_qishui_signed_feed_switch_discards(self):
        acct = account_qishui.QishuiAccount.__new__(
            account_qishui.QishuiAccount)
        acct._logged_in = True
        acct._account_id = 'A'
        acct.context = object()
        acct.device_id = '1' * 16
        acct.install_id = '1' * 15
        acct._cookie_pairs = {'sessionid': 'a'}
        acct._cookie_cache_context = acct.context
        async def fake_sign(url, headers, method='GET', body=''):
            acct._account_id = 'B'
            return {'x-helios': 'h', 'x-medusa': 'm'}
        acct._sign = fake_sign
        absorbed = []
        async def fake_absorb(r, owner=None):
            absorbed.append(owner)
        acct._absorb_response_cookies = fake_absorb
        class Resp:
            status_code = 200
            content = b'{}'
            headers = {}
            def json(self):
                return {'items': [{'track': {
                    'id': '111', 'name': 'songA',
                    'artists': [{'name': 'x'}]}}]}
        class Client:
            async def post(self, *a, **k):
                return Resp()
        acct._shared_client = lambda slot, **kw: Client()
        page = asyncio.run(acct.signed_feed_page_full('song-tab', {}))
        self.assertIsNone(page)
        self.assertEqual(absorbed, [])

    def test_qishui_signed_feed_limiter_raises(self):
        acct = account_qishui.QishuiAccount.__new__(
            account_qishui.QishuiAccount)
        acct._logged_in = True
        acct._account_id = 'A'
        acct.context = object()
        acct.device_id = '1' * 16
        acct.install_id = '1' * 15
        acct._cookie_pairs = {'sessionid': 'a'}
        acct._cookie_cache_context = acct.context
        async def fake_sign(url, headers, method='GET', body=''):
            return {'x-helios': 'h', 'x-medusa': 'm'}
        acct._sign = fake_sign
        class Resp:
            status_code = 429
            content = b'{}'
            headers = {'retry-after': '90'}
            def json(self):
                return {}
        class Client:
            async def post(self, *a, **k):
                return Resp()
        acct._shared_client = lambda slot, **kw: Client()
        with self.assertRaises(UpstreamProviderError) as ctx:
            asyncio.run(acct.signed_feed_page_full('song-tab', {}))
        self.assertEqual(ctx.exception.retry_after, 90)

    def test_netease_personalized_switch_discards(self):
        ident = {'v': 'A'}
        async def fake_verified(force=False):
            return httpx.AsyncClient(timeout=5, trust_env=False)
        async def fake_post(client, endpoint, payload):
            ident['v'] = 'B'
            return {'code': 200, 'result': [
                {'id': 9, 'name': 'A歌单', 'trackCount': 3}]}
        with patch.object(account_netease, 'account_identity',
                          lambda: ident['v']), \
                patch.object(account_netease, '_verified_client',
                             fake_verified), \
                patch.object(account_netease, '_post', fake_post), \
                patch.object(account_netease, 'absorb_cookies',
                             lambda c, o: None):
            rows = asyncio.run(
                account_netease.personalized_playlists(30))
        self.assertIsNone(rows)


class CorpusAndSeenTest(unittest.TestCase):
    def test_corpus_cleared_on_account_switch(self):
        cat = QishuiCatalog()
        cat._feed_account_flag = 'A'
        cat._seen_loaded = True
        cat._songs['1'] = (time.monotonic(), CatalogItem(
            id='1', provider='qishui', kind='song', title='A的歌'), 'a')
        cat._seeded = time.monotonic()
        with patch.object(account_qishui, 'account_identity',
                          lambda: 'B'):
            cat._check_account_flag()
        self.assertEqual(list(cat._songs), [])
        self.assertEqual(cat._seeded, 0.0)

    def test_seen_old_write_does_not_overwrite_new(self):
        import pathlib, tempfile
        cat = QishuiCatalog()
        tmp = pathlib.Path(tempfile.mkdtemp()) / 'feed-seen.json'
        with patch.object(QishuiCatalog, '_seen_path',
                          staticmethod(lambda: tmp)), \
                patch.object(QishuiCatalog, '_seen_persist_ready',
                             staticmethod(lambda: True)):
            QishuiCatalog._seen_last_write_key = (0, 0.0)
            cat._write_seen_payload({
                'version': 1, 'saved_at': 2000000002, 'feed': [
                    ['familiar', 'A', '', [['2', 1]], []]],
                'radio': []})
            cat._write_seen_payload({
                'version': 1, 'saved_at': 2000000001, 'feed': [
                    ['familiar', 'A', '', [['1', 1]], []]],
                'radio': []})
            self.assertIn('"2"', tmp.read_text())


class CatalogTimingTest(unittest.TestCase):
    def tearDown(self):
        catalog._cache.clear()

    def test_shelf_radios_modes_timing_logged(self):
        class Fake:
            name = 'qishui'
            async def playlists_with_status(self, n):
                return [CatalogItem(id='1', provider='qishui',
                                    kind='playlist', title='p')], False
            async def radios_with_status(self, n):
                return [CatalogItem(id='2', provider='qishui',
                                    kind='radio', title='r')], False
            async def modes_with_status(self):
                return [{'id': 'familiar', 'title': '熟悉模式',
                         'scene': ''}], False
        fake = Fake()
        records = []
        class H(logging.Handler):
            def emit(self, r):
                records.append(r.getMessage())
        handler = H()
        catalog.log.addHandler(handler)
        catalog.log.setLevel(logging.INFO)
        catalog._cache.clear()
        try:
            async def go():
                with patch.object(catalog, 'backend',
                                  lambda n: fake), \
                        patch.object(catalog, 'PROVIDERS',
                                     {'qishui': object()}), \
                        patch.object(catalog, 'public_feeds',
                                     lambda: fake):
                    await catalog.playlists(
                        Response(), provider='qishui', limit=30)
                    await catalog.radios(Response(), limit=30)
                    await catalog.modes(Response())
            asyncio.run(go())
        finally:
            catalog.log.removeHandler(handler)
        timing = [r for r in records if 'timing' in r]
        self.assertEqual(len(timing), 3, timing)


if __name__ == '__main__':
    unittest.main()
