"""Dig r2 (catalog/mode/playlist/API/account) regression tests.

Probe evidence (pre-fix, measured 2026-12-21): a public wrapper
overwrote a private nested netease playlist and leaked it; qishui
discover wrapper privacy flags were ignored; qishui account search
returning only unusable rows served healthy-empty with no corpus
fallback; a refresh joining an ordinary pending draw stamped no
failure cooldown; seen-ring persist with inf/dict rows raised
OverflowError/TypeError after _seen_loaded was set; radio id
"0123" dropped whole; dict inner_block judged a shell; mode list
cap pushed built-ins out and duplicate scenes drew twice; licensed
song ids "0"/"0123" collided; metadata key variants stored three
"artist" keys; extra-field 422 echoed U+202E; evilqishui.com
scored as qishui for cookie ranking; music_index admin matches
served a cross-provider payload and store() snapshot counted an
invalid twin.
"""
import asyncio
import time
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import Response
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import account_netease, account_qishui, catalog, music_index
from app.licensed import Export, LicensedCatalog
from app.main import _validation_detail
from app.provider_netease import _summary
from app.provider_qishui import QishuiCatalog
from app.provider_qishui_data import discover_playlists, qishui_song
from app.schemas import CatalogDetail, CatalogItem


class PrivacyLeakTest(unittest.TestCase):
    def test_netease_nested_privacy_fail_closed(self):
        self.assertIsNone(_summary({
            'privacy': 0,
            'playlist': {'id': 123, 'name': 'x', 'privacy': 1}}))
        self.assertIsNone(_summary({
            'privacy': 1,
            'playlist': {'id': 123, 'name': 'x', 'privacy': 0}}))
        self.assertIsNone(_summary({
            'visibility': 'public',
            'playlist': {'id': 123, 'name': 'x',
                         'visibility': 'private'}}))
        item = _summary({
            'privacy': 0,
            'playlist': {'id': 123, 'name': 'x', 'privacy': 0}})
        self.assertEqual(item.id, '123')

    def test_qishui_discover_wrapper_privacy(self):
        def body(**wrapper):
            resource = {'entity': {'playlist': {
                'id': '123', 'name': 'P', 'privacy': 0}}}
            resource.update(wrapper.get('resource', {}))
            resource['entity'].update(wrapper.get('entity', {}))
            return {'inner_block': [{'resources': [resource]}]}
        self.assertEqual(
            [i.id for i in discover_playlists(body())], ['123'])
        self.assertEqual(discover_playlists(
            body(resource={'privacy': 1})), [])
        self.assertEqual(discover_playlists(
            body(entity={'privacy': 1})), [])


class PlaceholderIdTest(unittest.TestCase):
    def test_qishui_song_placeholder_ids_rejected(self):
        for sid in ('0', '000', '-', '-123', '_x'):
            self.assertIsNone(
                qishui_song({'id': sid, 'name': 't'}), sid)
        self.assertEqual(
            qishui_song({'id': '0123', 'name': 't'}).id, '123')
        song = qishui_song({
            'id': '9', 'name': 't',
            'artists': [{'id': '0', 'name': 'A'}],
            'album': {'id': '00', 'name': 'Al'}})
        self.assertNotIn('artist_id', song.metadata)
        self.assertNotIn('album_id', song.metadata)

    def test_licensed_song_ids_canonicalized(self):
        def export(song_id):
            return Export.model_validate({
                'provider': 'netease',
                'expires': '2099-01-01T00:00:00+00:00',
                'reference': 'x',
                'playlists': [{
                    'id': '10', 'provider': 'netease',
                    'kind': 'playlist', 'title': 'P',
                    'items': [{'id': song_id,
                               'provider': 'netease',
                               'kind': 'song', 'title': 'S'}]}]})
        with self.assertRaises(ValueError):
            LicensedCatalog('netease', export('0'))
        cat = LicensedCatalog('netease', export('0123'))
        self.assertEqual(list(cat.songs), ['123'])
        self.assertEqual(
            cat.playlist_map['10'].items[0].id, '123')

    def test_radio_leading_zero_id(self):
        qc = QishuiCatalog()
        body = {'inner_block': [{'resources': [
            {'type': 'radio', 'resource_id': '0123',
             'style': {'title': 'R1'}},
            {'type': 'radio', 'resource_id': '0',
             'id': '456', 'style': {'title': 'R2'}},
            {'type': 'radio', 'resource_id': '0',
             'style': {'title': 'R3'}}]}]}
        stations = qc._parse_radios(body)
        self.assertEqual(sorted(stations), ['123', '456'])


class SeenRingTest(unittest.TestCase):
    def test_clean_ring_corrupt_rows(self):
        ring = QishuiCatalog._clean_ring([
            ['1', float('inf')], ['2', float('nan')],
            [True, 100], [{'x': 1}, 100], ['3', '5000'],
            ['', 100], ['4', True], ['5', -1]])
        self.assertEqual(dict(ring), {'3': 5000, '5': 0})


class ModesTest(unittest.IsolatedAsyncioTestCase):
    async def _modes(self, rows):
        catalog._cache.clear()
        self.addCleanup(catalog._cache.clear)

        class Fake:
            async def modes_with_status(self):
                return rows, False
        with patch.object(catalog, 'public_feeds',
                          lambda: Fake()):
            return await catalog.modes(Response())

    async def test_builtins_survive_cap_and_scene_dedupe(self):
        rows = [{'id': f's{i}', 'title': f'S{i}',
                 'scene': str(100 + i)} for i in range(70)]
        rows.append({'id': 'familiar', 'title': '熟悉模式',
                     'scene': ''})
        out = await self._modes(rows)
        ids = [m['id'] for m in out]
        self.assertIn('familiar', ids)
        # Built-ins upstream did not list are not invented.
        self.assertNotIn('fresh', ids)
        out = await self._modes([
            {'id': 'a', 'title': 'A', 'scene': '123'},
            {'id': 'b', 'title': 'B', 'scene': '123'}])
        self.assertEqual(
            [m['id'] for m in out if m['scene'] == '123'], ['a'])

    async def test_mode_title_bidi_cleaned(self):
        out = await self._modes([
            {'id': 'a', 'title': 'A\u202eB\u200b',
             'scene': '123'}])
        self.assertEqual(out[0]['title'], 'AB')


class PendingRefreshTest(unittest.IsolatedAsyncioTestCase):
    async def test_joining_refresh_stamps_cooldown(self):
        catalog._cache.clear()
        catalog._pending.clear()
        catalog._pending_refresh.clear()
        catalog._refresh_failed.clear()
        calls = 0
        gate = asyncio.Event()

        async def fetch():
            nonlocal calls
            calls += 1
            await gate.wait()
            raise RuntimeError('upstream down')

        async def draw(refresh):
            try:
                await catalog._cached(
                    ('r2-probe',), 60, fetch, refresh=refresh)
            except Exception:
                pass

        first = asyncio.create_task(draw(False))
        await asyncio.sleep(0.05)
        second = asyncio.create_task(draw(True))
        await asyncio.sleep(0.05)
        gate.set()
        await asyncio.gather(first, second)
        self.assertEqual(calls, 1)
        # The refresh that joined the failed draw observed the
        # failure: the next refresh fails fast, no new draw.
        with self.assertRaises(Exception):
            await catalog._cached(
                ('r2-probe',), 60, fetch, refresh=True)
        self.assertEqual(calls, 1)
        catalog._cache.clear()
        catalog._refresh_failed.clear()


class AccountSearchGarbageTest(unittest.IsolatedAsyncioTestCase):
    async def test_garbage_rows_fall_back_to_corpus(self):
        catalog._cache.clear()
        catalog._qishui_search_failed_at = -3600.0
        self.addCleanup(catalog._cache.clear)
        garbage = [
            CatalogItem(id='0', provider='qishui',
                        kind='song', title='x'),
            CatalogItem(id='5', provider='netease',
                        kind='song', title='y'),
            CatalogItem(id='6', provider='qishui',
                        kind='playlist', title='z')]

        async def fake_page(text, count, offset):
            return garbage, True

        corpus = [CatalogItem(id='77', provider='qishui',
                              kind='song', title='晴天')]
        response = Response()
        async def fake_fetch(adapter, text, count, offset):
            return corpus, False, False
        with patch.object(account_qishui, 'search_page',
                          fake_page), \
             patch.object(catalog, '_fetch_search',
                          AsyncMock(side_effect=fake_fetch)) \
                    as corpus_mock:
            rows = await catalog.search(
                response, q='晴天', provider='qishui')
        corpus_mock.assert_called()
        self.assertEqual([r.id for r in rows], ['77'])
        self.assertIn('x-imun-platform-degraded',
                      {k.lower() for k in response.headers})


class MetadataAndValidationTest(unittest.TestCase):
    def test_metadata_key_variants_and_empty_values(self):
        item = CatalogItem(
            id='1', provider='netease', kind='song', title='x',
            metadata={'artist': '\u200b', ' artist': 'A',
                      'artist\u200b': 'B', 'album': ' x '})
        self.assertEqual(item.metadata,
                         {'artist': 'A', 'album': 'x'})

    def test_extra_field_bidi_flattened(self):
        class FakeExc:
            def errors(self):
                return [{'type': 'extra_forbidden',
                         'loc': ('body', 'evil\u202efield')}]
        detail = _validation_detail(FakeExc())
        self.assertNotIn('\u202e', detail)


class CookieDomainTest(unittest.IsolatedAsyncioTestCase):
    async def test_lookalike_domain_does_not_win(self):
        acc = account_qishui.QishuiAccount.__new__(
            account_qishui.QishuiAccount)
        acc._cookie_pairs = None
        acc._cookie_cache_context = None

        class Ctx:
            async def cookies(self):
                return [
                    {'name': 'sessionid', 'value': 'real',
                     'domain': '.qishui.com'},
                    {'name': 'sessionid', 'value': 'evil',
                     'domain': 'evilqishui.com'},
                    {'name': 'other', 'value': 'dy',
                     'domain': '.douyin.com'},
                    {'name': 'other', 'value': 'notdy',
                     'domain': 'notdouyin.com'}]
        acc.context = Ctx()
        header = await acc._cookie_header()
        self.assertIn('sessionid=real', header)
        self.assertIn('other=dy', header)


class DiscoverMixDictTest(unittest.IsolatedAsyncioTestCase):
    async def test_dict_inner_block_not_shell(self):
        acc = account_qishui.QishuiAccount.__new__(
            account_qishui.QishuiAccount)
        acc._logged_in = True
        acc._account_id = '123'

        class Resp:
            status = 200
            headers = {}

            async def json(self):
                return {'inner_block': {
                    '0': {'resources': []}}}
        class Request:
            async def post(self, *a, **kw):
                return Resp()
        class Ctx:
            request = Request()
        acc.context = Ctx()
        with patch.object(account_qishui, '_note_healthy'), \
             patch.object(acc, '_persist_later'):
            data = await acc.discover_mix(-2)
        self.assertIsNotNone(data)


class NeteaseProfileTest(unittest.IsolatedAsyncioTestCase):
    async def test_garbage_account_id_does_not_shadow(self):
        async def fake_post(client, path, payload):
            return {'code': 200, 'profile': {},
                    'account': {'id': 'abc', 'userId': 123,
                                'userName': 'N'}}
        with patch.object(account_netease, '_post', fake_post):
            person = await account_netease._profile(None)
        self.assertEqual(person['userId'], '123')


class MusicIndexTest(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine('sqlite://')
        music_index.Base.metadata.create_all(
            self.engine,
            tables=[music_index.Entry.__table__,
                    music_index.Snapshot.__table__])
        self.maker = sessionmaker(bind=self.engine)

    def test_admin_matches_provider_identity(self):
        now = int(time.time())
        with self.maker.begin() as db:
            db.add(music_index.Entry(
                provider='netease', kind='song', remote='1',
                words='晴天', updated=now,
                payload={'id': '1', 'provider': 'qishui',
                         'kind': 'song', 'title': '晴天',
                         'subtitle': '', 'cover_url': '',
                         'metadata': {}}))
        with patch.object(music_index, 'SessionLocal',
                          self.maker):
            out = music_index.matches(
                '', 'song', '晴天', 10, 0, True)
        self.assertEqual(out['items'], [])

    def test_store_snapshot_and_legacy_merge(self):
        detail = CatalogDetail(
            id='10', provider='netease', kind='playlist',
            title='P', track_count=1, items=[
                CatalogItem(id='1', provider='netease',
                            kind='song', title='A'),
                CatalogItem(id='1', provider='qishui',
                            kind='song', title='B')])
        with patch.object(music_index, 'SessionLocal',
                          self.maker):
            music_index.store('netease', 'detail', detail)
            read = music_index.read('netease', '10', 0)
            self.assertEqual(
                [(i.provider, i.title) for i in read.items],
                [('netease', 'A')])
            with self.maker.begin() as db:
                entry = db.get(
                    music_index.Entry, ('netease', 'song', '1'))
                entry.payload = {
                    **entry.payload,
                    'duration_ms': float('inf'),
                    'metadata': {'qq_mid': 'handle',
                                 'artist': 'Old'}}
            music_index.store('netease', 'songs', [
                CatalogItem(id='1', provider='netease',
                            kind='song', title='A2')])
            with self.maker() as db:
                entry = db.get(
                    music_index.Entry, ('netease', 'song', '1'))
                self.assertNotIn(
                    'qq_mid', entry.payload['metadata'])
                self.assertEqual(
                    entry.payload['metadata']['artist'], 'Old')
                self.assertNotEqual(
                    entry.payload.get('duration_ms'),
                    float('inf'))


if __name__ == '__main__':
    unittest.main()
