"""Dig next2 (catalog/modes/playlists/API): probe-locked fixes.

Probes (/tmp/probe_next2.py, probe2.py, probe3.py) measured:
mode_feed generic bug -> bare RuntimeError (radio -> 502);
live seen ring dropped by snapshot truncation at archive cap;
netease session fresh/stale not uid-bound (A->B cross-account);
netease playlist trackCount=100/ids=2 served healthy;
transport 429 Retry-After:1 cooldown never engaged (6 hits/3 req);
403+Retry-After flattened to bare 502;
refresh 404 re-fetched per tap (3 taps = 3 fetches);
qishui playlist duplicate track dropped + degraded;
music_index snapshot served playlist 999 for 123;
_fresh_playlist returned another user's playlist.
"""
import asyncio
import time
import unittest
from collections import OrderedDict
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import HTTPException, Response

from app import catalog, music_index, transport
from app.schemas import CatalogItem
from app.transport import UpstreamProviderError


class ModeFeedErrorTest(unittest.IsolatedAsyncioTestCase):
    async def test_generic_provider_bug_is_502_not_500(self):
        class Boom:
            name = 'qishui'
            async def feed_with_status(self, **kw):
                raise RuntimeError('boom')
        with patch.object(catalog, 'public_feeds', return_value=Boom()):
            with self.assertRaises(HTTPException) as ctx:
                await catalog.mode_feed(Response(), 'default')
        self.assertEqual(ctx.exception.status_code, 502)


class UpstreamErrorMapTest(unittest.TestCase):
    def test_403_408_425_with_retry_after_pass_hint(self):
        for status in (403, 408, 425):
            exc = catalog._upstream_http_error(
                UpstreamProviderError('netease', 'x', status,
                                      retry_after=120))
            self.assertEqual(exc.status_code, 503, status)
            self.assertEqual(exc.headers['Retry-After'], '120')
    def test_403_without_hint_stays_502(self):
        exc = catalog._upstream_http_error(
            UpstreamProviderError('netease', 'x', 403))
        self.assertEqual(exc.status_code, 502)


class RefreshCooldownTest(unittest.IsolatedAsyncioTestCase):
    async def test_refresh_404_stamps_cooldown_without_cache(self):
        catalog._cache.clear(); catalog._refresh_failed.clear()
        catalog._pending.clear()
        calls = 0
        async def fetch404():
            nonlocal calls; calls += 1
            raise HTTPException(404, 'gone')
        for _ in range(3):
            with self.assertRaises(HTTPException):
                await catalog._cached(('netease', 'detail', '9'),
                                      60, fetch404, refresh=True)
        self.assertEqual(calls, 1)


class TransportCooldownTest(unittest.IsolatedAsyncioTestCase):
    async def test_short_retry_after_cooldown_engages(self):
        hits = 0
        def handler(req):
            nonlocal hits; hits += 1
            return httpx.Response(429, headers={'Retry-After': '1'},
                                  json={})
        transport._cooldowns.clear()
        async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler)) as client:
            for _ in range(3):
                with self.assertRaises(UpstreamProviderError):
                    await transport.request_json(
                        client, 'netease', 'GET',
                        'https://music.163.com/api/x')
        # First request: attempt + retry (2 hits, second strike
        # engages). Later requests fail fast in cooldown.
        self.assertEqual(hits, 2)


class SeenSnapshotTest(unittest.TestCase):
    def test_live_ring_survives_archive_cap_truncation(self):
        from app.provider_qishui import QishuiCatalog
        q = QishuiCatalog.__new__(QishuiCatalog)
        q._feed_seen_archive = OrderedDict()
        q._radio_seen_archive = OrderedDict()
        q._feed_sessions = OrderedDict(); q._radio_sessions = OrderedDict()
        lim = QishuiCatalog._ARCHIVE_LIMIT
        for i in range(lim):
            q._feed_seen_archive[(f'm{i}', 'acct', '')] = {
                'seen': OrderedDict([(str(i), 1000)]),
                'fill_seen': OrderedDict()}
        q._feed_sessions['m0'] = {
            'account_flag': 'acct', 'scene': '',
            'seen': OrderedDict([('999999', 1000)]),
            'fill_seen': OrderedDict()}
        q._feed_sessions['newmode'] = {
            'account_flag': 'acct', 'scene': '',
            'seen': OrderedDict([('888', 1000)]),
            'fill_seen': OrderedDict()}
        keys = [r[0] for r in q._seen_snapshot()['feed']]
        self.assertIn('m0', keys)
        self.assertIn('newmode', keys)

    def test_clean_ring_duplicate_newest_position(self):
        from app.provider_qishui import QishuiCatalog
        ring = QishuiCatalog._clean_ring(
            [['1', 100], ['2', 100], ['1', 200]])
        self.assertEqual(list(ring), ['2', '1'])
        self.assertEqual(ring['1'], 200)


class NeteaseSessionUidTest(unittest.TestCase):
    def tearDown(self):
        from app import account_netease as an
        an._session_verified_uid = None
        an._session_stale = False
        an._session_verified_at = -3600.0
        an._profile_failed = (None, -3600.0)

    def test_fresh_and_stale_are_uid_bound(self):
        from app import account_netease as an
        an._mark_verified('111')
        with patch.object(an, '_read', return_value={
                'user_id': '222', 'cookies': {'MUSIC_U': 'x'}}):
            self.assertFalse(an.session_fresh())
        with patch.object(an, '_read', return_value={
                'user_id': '111', 'cookies': {'MUSIC_U': 'x'}}):
            self.assertTrue(an.session_fresh())
        an._mark_stale('111')
        with patch.object(an, '_read', return_value={
                'user_id': '222', 'cookies': {'MUSIC_U': 'x'}}):
            self.assertFalse(an.session_stale())
            self.assertFalse(an.session_fresh())

    def test_absorb_drops_other_account_rotation(self):
        from app import account_netease as an
        cred = {'user_id': '222', 'cookies': {'MUSIC_U': 'b'}}
        with patch.object(an, '_read', return_value=cred), \
             patch.object(an, '_save') as save:
            self.assertFalse(an.absorb_cookies(
                {'MUSIC_U': 'a-session'}, expected_uid='111'))
            save.assert_not_called()
            self.assertTrue(an.absorb_cookies(
                {'MUSIC_U': 'b2'}, expected_uid='222'))
            save.assert_called_once()


class NeteasePlaylistPartialTest(unittest.IsolatedAsyncioTestCase):
    async def test_truncated_membership_is_degraded(self):
        from app.provider_netease import NeteaseCatalog
        nc = NeteaseCatalog()
        async def fake_get(path, cookies=None, **p):
            if 'playlist/detail' in path:
                return {'code': 200, 'playlist': {
                    'id': 123, 'name': 'P', 'trackCount': 100,
                    'tracks': [{'id': 1, 'name': 'a'}],
                    'trackIds': [{'id': 1}, {'id': 2}]}}
            return {'code': 200, 'songs': [{'id': 2, 'name': 'b'}]}
        with patch.object(nc, '_get', side_effect=fake_get), \
             patch('app.account_netease.saved_cookies',
                   return_value={}):
            detail, degraded = await nc.playlist_with_status('123')
        self.assertEqual(len(detail.items), 2)
        self.assertTrue(degraded)

    async def test_search_429_does_not_fallback(self):
        from app.provider_netease import NeteaseCatalog
        nc = NeteaseCatalog()
        async def boom(*a, **k):
            raise UpstreamProviderError('netease', 'limited', 429,
                                        retry_after=30)
        with patch('app.account_netease.saved_cookies',
                   return_value={}), \
             patch('app.provider_netease.request_json',
                   side_effect=boom), \
             patch.object(nc, '_get', new=AsyncMock()) as fallback:
            with self.assertRaises(UpstreamProviderError) as ctx:
                await nc.search_page('晴天', 24, 0)
        self.assertEqual(ctx.exception.status_code, 429)
        fallback.assert_not_called()


class QishuiPlaylistDuplicateTest(unittest.IsolatedAsyncioTestCase):
    async def test_duplicate_track_preserved(self):
        from app.provider_qishui import QishuiCatalog
        q = QishuiCatalog.__new__(QishuiCatalog)
        q.name = 'qishui'; q._songs = OrderedDict()
        q._check_account_flag = lambda: None
        page = {'playlist': {'id': '123', 'title': 'P',
                             'track_count': 3},
                'media_resources': [
                    {'track': {'id': '1', 'title': 'a'}},
                    {'track': {'id': '2', 'title': 'b'}},
                    {'track': {'id': '1', 'title': 'a'}}],
                'has_more': False}
        async def anon(*a, **k):
            return page
        q._read = anon
        with patch('app.account_qishui.account_identity',
                   return_value=None), \
             patch('app.account_qishui.playlist_detail',
                   new=AsyncMock(return_value=page)):
            detail, degraded = await q.playlist_with_status('123')
        self.assertEqual([i.id for i in detail.items],
                         ['1', '2', '1'])
        self.assertEqual(detail.track_count, 3)
        self.assertFalse(degraded)


class MusicIndexIdentityTest(unittest.TestCase):
    def test_snapshot_identity_mismatch_not_served(self):
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from app.db import Base
        engine = create_engine('sqlite://')
        Base.metadata.create_all(engine, tables=[
            music_index.Entry.__table__,
            music_index.Snapshot.__table__])
        maker = sessionmaker(bind=engine)
        now = int(time.time())
        with maker.begin() as db:
            db.merge(music_index.Snapshot(
                provider='netease', remote='123', updated=now,
                payload={'info': {
                    'id': '999', 'provider': 'netease',
                    'kind': 'playlist', 'title': 'WRONG',
                    'subtitle': '', 'cover_url': '',
                    'play_count': 0, 'track_count': 1,
                    'metadata': {}}, 'ids': ['1']}))
            db.merge(music_index.Entry(
                provider='netease', kind='song', remote='1',
                updated=now, words='a', payload={
                    'id': '1', 'provider': 'netease', 'kind': 'song',
                    'title': 'a', 'subtitle': '', 'cover_url': '',
                    'metadata': {}}))
        with patch.object(music_index, 'SessionLocal', maker):
            self.assertIsNone(
                music_index.read('netease', '123', 0, True))


class FreshPlaylistOwnershipTest(unittest.TestCase):
    def test_other_users_playlist_is_404(self):
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from app import main as m
        from app.db import Base
        engine = create_engine('sqlite://')
        Base.metadata.create_all(engine)
        maker = sessionmaker(bind=engine)
        with maker() as db:
            u1 = m.User(email='a@x.com', password_hash='x')
            u2 = m.User(email='b@x.com', password_hash='x')
            db.add_all([u1, u2]); db.commit()
            p = m.Playlist(user_id=u2.id, title='B list')
            db.add(p); db.commit()
            with self.assertRaises(HTTPException) as ctx:
                m._fresh_playlist(db, p.id, u1.id)
            self.assertEqual(ctx.exception.status_code, 404)
            self.assertEqual(
                m._fresh_playlist(db, p.id, u2.id).id, p.id)


class SearchTimingLogTest(unittest.IsolatedAsyncioTestCase):
    async def test_search_emits_timing_line(self):
        from app.providers import PROVIDERS
        real = PROVIDERS['netease']
        catalog._cache.clear(); catalog._search_missing.clear()
        rows = [CatalogItem(id='1', provider='netease',
                            kind='song', title='晴天')]
        with patch.object(type(real), 'search_page',
                          new=AsyncMock(return_value=(rows, False, False))), \
             patch.object(catalog, '_adapter', return_value=real), \
             self.assertLogs('imun.catalog', level='INFO') as logs:
            await catalog.search(Response(), q='晴天',
                                 provider='netease', limit=24,
                                 offset=0)
        self.assertTrue(any('catalog search timing' in line
                            and 'ms=' in line
                            for line in logs.output), logs.output)


if __name__ == '__main__':
    unittest.main()
