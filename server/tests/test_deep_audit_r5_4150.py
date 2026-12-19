"""Round 5 deep audit passes 41-50 regressions (server side).

41 throttled warnings instead of invisible debug; 42 per_minute
label scope; 43 clock-rollback prune/freshness; 44 identity pick
typing, persist-file size cap, migration self-heal, Traffic
failures sanitizing; 45 song-cache shutdown signal; 46 upstream
429 retry/Retry-After/stale; 47 prefetch per-user LRU; 48
healthz tables+writable; 49 interval clamp, password rounds cap,
privacy variants, bool/nan counts. Swift halves (logout pending
revocation, storage trim notice, album date pinning, cookie
record-after-success, ImageCache gate, EQ cap, licenses entry,
IOSUpdater single-flight) are static-reviewed, no Swift toolchain
in this environment.
"""
import asyncio
import json
import os
import secrets
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault('DATABASE_URL', 'sqlite://')
os.environ.setdefault('JWT_SECRET', secrets.token_urlsafe(44))


class Pass41WarningTest(unittest.TestCase):
    def test_warn_throttled_emits_once_per_window(self):
        from app import resolve
        resolve._persist_warned.clear()
        with self.assertLogs('imun.resolve', level='WARNING') as logs:
            resolve._warn_throttled('k1', 'boom %s', 'x')
            resolve._warn_throttled('k1', 'boom %s', 'y')
            resolve._warn_throttled('k2', 'other')
        self.assertEqual(len(logs.output), 2)
        resolve._persist_warned.clear()


class Pass42LabelTest(unittest.TestCase):
    def test_per_minute_label_states_scope(self):
        app_js = (Path(__file__).resolve().parents[1]
                  / 'app' / 'web' / 'app.js').read_text()
        self.assertIn('App 接口请求数（不含登录、后台与健康检查）', app_js)


class Pass43ClockRollbackTest(unittest.TestCase):
    def test_prune_rearms_after_rollback_and_drops_future(self):
        from sqlalchemy import create_engine, select
        from sqlalchemy.orm import sessionmaker
        from sqlalchemy.pool import StaticPool
        from app import music_index
        from app.db import Base
        engine = create_engine(
            'sqlite://', connect_args={'check_same_thread': False},
            poolclass=StaticPool)
        Base.metadata.create_all(engine, tables=[
            music_index.Entry.__table__,
            music_index.Snapshot.__table__])
        maker = sessionmaker(bind=engine)
        now = int(time.time())
        with maker.begin() as db:
            db.add(music_index.Entry(
                provider='netease', kind='song', remote='future',
                payload={}, words='x', updated=now + 10 * 86400))
            db.add(music_index.Entry(
                provider='netease', kind='song', remote='fresh',
                payload={}, words='x', updated=now))
        music_index._last_prune = now + 10 * 86400  # clock was ahead
        with maker.begin() as db:
            music_index._prune(db, now)
        with maker() as db:
            remotes = {r.remote for r in db.scalars(
                select(music_index.Entry))}
        self.assertEqual(remotes, {'fresh'})
        music_index._last_prune = 0.0


class Pass44IdentityTrafficMigrationTest(unittest.TestCase):
    def test_sanitize_pick_types(self):
        from app.resolve import _sanitize_pick
        pick = _sanitize_pick({
            'platform': 'tx', 'id': 123, 'name': 42,
            'singer': '歌手', 'duration_ms': '228000',
            'extra': 'garbage'})
        self.assertEqual(pick['id'], '123')
        self.assertEqual(pick['duration_ms'], 0)
        self.assertEqual(pick['extra']['hash'], '')
        self.assertIsNone(_sanitize_pick(
            {'platform': 'xx', 'id': '1'}))
        self.assertIsNone(_sanitize_pick(
            {'platform': 'tx', 'id': True}))
        big = _sanitize_pick({'platform': 'wy', 'id': '1',
                              'duration_ms': float('inf')})
        self.assertEqual(big['duration_ms'], 0)

    def test_read_capped_rejects_oversized(self):
        from app.resolve import _PERSIST_FILE_LIMIT, _read_capped
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'identity-cache.json'
            path.write_bytes(b'x' * (_PERSIST_FILE_LIMIT + 1))
            with self.assertRaises(ValueError):
                _read_capped(path)
            path.write_text('{"ok": true}')
            self.assertEqual(json.loads(_read_capped(path)),
                             {'ok': True})

    def test_migration_self_heals_dropped_column(self):
        from sqlalchemy import create_engine, inspect, text
        from app.db import Base, init_db
        with tempfile.TemporaryDirectory() as tmp:
            engine = create_engine(f'sqlite:///{tmp}/t.db')
            init_db(engine)
            with engine.begin() as conn:
                conn.execute(text(
                    'ALTER TABLE audio_sources '
                    'DROP COLUMN capabilities'))
            columns = {c['name'] for c in inspect(engine)
                       .get_columns('audio_sources')}
            self.assertNotIn('capabilities', columns)
            # Registry already records 0001; the step must still
            # run and bring the column back.
            init_db(engine)
            columns = {c['name'] for c in inspect(engine)
                       .get_columns('audio_sources')}
            self.assertIn('capabilities', columns)
            engine.dispose()

    def test_sanitize_failures(self):
        from app.ops import sanitize_failures
        self.assertEqual(sanitize_failures('garbage'), {})
        self.assertEqual(sanitize_failures(['x']), {})
        cleaned = sanitize_failures({
            '500 /v1/x': [3, 100],
            'bad': 'nope',
            'bool': [True, 1],
            'neg': [-1, 1],
            'strnum': ['2', '50'],
        })
        self.assertEqual(cleaned, {'500 /v1/x': [3, 100],
                                   'strnum': [2, 50]})

    def test_flush_survives_malformed_traffic_row(self):
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from sqlalchemy.pool import StaticPool
        from app import ops
        from app.db import Base
        engine = create_engine(
            'sqlite://', connect_args={'check_same_thread': False},
            poolclass=StaticPool)
        Base.metadata.create_all(
            engine, tables=[ops.Traffic.__table__])
        maker = sessionmaker(bind=engine)
        day = ops.today()
        with maker.begin() as db:
            db.add(ops.Traffic(day=day, total=None, errors=None,
                               failures='garbage'))
        state = ops.ServiceState()
        state.pending = {day: {'total': 2, 'errors': 1,
                               'failures': {'500 /v1/x': [1, 9]}}}
        with patch.object(ops, 'SessionLocal', maker):
            state.flush()
        with maker() as db:
            row = db.get(ops.Traffic, day)
            self.assertEqual((row.total, row.errors), (2, 1))
            self.assertEqual(row.failures, {'500 /v1/x': [1, 9]})


class Pass45ShutdownTest(unittest.TestCase):
    def test_shutdown_signal_stops_scheduling(self):
        from app import song_cache
        self.assertFalse(song_cache._shutdown.is_set())
        song_cache.shutdown()
        try:
            self.assertTrue(song_cache._shutdown.is_set())
            self.assertFalse(song_cache._schedule(
                song_cache._sync_to_nas, 'x.flac'))
            song_cache.sync_missing_to_nas()  # returns at once
        finally:
            song_cache._shutdown.clear()
            # shutdown() also closed the pools; rebuild them so
            # later tests in this process can still schedule.
            from concurrent.futures import ThreadPoolExecutor
            song_cache._download_executor = ThreadPoolExecutor(
                max_workers=4, thread_name_prefix='song-download')
            song_cache._sync_executor = ThreadPoolExecutor(
                max_workers=2, thread_name_prefix='song-sync')


class Pass46Upstream429Test(unittest.TestCase):
    def test_parse_retry_after_clamps(self):
        from app.transport import parse_retry_after
        self.assertEqual(parse_retry_after('5'), 5)
        self.assertEqual(parse_retry_after('99999'), 300)
        self.assertEqual(parse_retry_after('-3'), 1)
        self.assertIsNone(parse_retry_after('garbage'))
        self.assertIsNone(parse_retry_after(None))

    def test_request_json_retries_short_429(self):
        import httpx
        from app.transport import request_json
        calls = []

        def handler(request):
            calls.append(1)
            if len(calls) == 1:
                return httpx.Response(
                    429, headers={'Retry-After': '1'}, json={})
            return httpx.Response(200, json={'ok': True})

        async def run():
            transport = httpx.MockTransport(handler)
            async with httpx.AsyncClient(
                    transport=transport) as client:
                with patch('app.transport.asyncio.sleep',
                           new=_no_sleep):
                    return await request_json(
                        client, 'netease', 'GET',
                        'https://example.test/x')
        self.assertEqual(asyncio.run(run()), {'ok': True})
        self.assertEqual(len(calls), 2)

    def test_request_json_long_429_raises_with_hint(self):
        import httpx
        from app.transport import UpstreamProviderError, request_json

        def handler(request):
            return httpx.Response(
                429, headers={'Retry-After': '120'}, json={})

        async def run():
            transport = httpx.MockTransport(handler)
            async with httpx.AsyncClient(
                    transport=transport) as client:
                await request_json(client, 'netease', 'GET',
                                   'https://example.test/x')
        with self.assertRaises(UpstreamProviderError) as caught:
            asyncio.run(run())
        self.assertEqual(caught.exception.status_code, 429)
        self.assertEqual(caught.exception.retry_after, 120)

    def test_cached_serves_stale_on_429(self):
        from app import catalog
        from app.transport import UpstreamProviderError
        catalog._cache.clear()
        catalog._pending.clear()
        catalog._refresh_failed.clear()
        key = ('netease', 'detail', '1')
        stale = ({'items': []}, False)
        full_key = (catalog.runtime.version, *key)
        catalog._cache[full_key] = (
            time.monotonic() - 10, stale, time.monotonic() - 4000)

        async def fetch():
            raise UpstreamProviderError('netease', 'rl', 429,
                                        retry_after=30)
        result = asyncio.run(catalog._cached(key, 600, fetch))
        self.assertEqual(result, ({'items': []}, True))
        catalog._cache.clear()

    def test_upstream_http_error_passes_429(self):
        from app.catalog import _upstream_http_error
        from app.transport import UpstreamProviderError
        exc = _upstream_http_error(UpstreamProviderError(
            'netease', 'rl', 429, retry_after=45))
        self.assertEqual(exc.status_code, 429)
        self.assertEqual(exc.headers['Retry-After'], '45')
        exc = _upstream_http_error(UpstreamProviderError(
            'netease', 'x', 500))
        self.assertEqual(exc.status_code, 502)


async def _no_sleep(_seconds):
    return None


class Pass47PrefetchLruTest(unittest.TestCase):
    def test_per_user_tables_capped(self):
        from app import resolve
        resolve._prefetch_generation.clear()
        resolve._prefetch_latest_keys.clear()
        with patch.object(resolve, '_PREFETCH_USER_LIMIT', 3):
            for user_id in range(6):
                resolve._prefetch_register_batch(
                    user_id, {f'k{user_id}'})
        self.assertEqual(len(resolve._prefetch_generation), 3)
        self.assertEqual(len(resolve._prefetch_latest_keys), 3)
        self.assertEqual(set(resolve._prefetch_generation),
                         {3, 4, 5})
        generation = resolve._prefetch_register_batch(5, {'k5b'})
        self.assertEqual(generation, 2)
        resolve._prefetch_generation.clear()
        resolve._prefetch_latest_keys.clear()


class Pass48HealthzTest(unittest.TestCase):
    def test_healthz_writable_and_tables(self):
        # Importing main registers every model table on Base.
        from app.main import healthz
        from app.db import Base, engine, init_db
        init_db()
        result = healthz()
        self.assertTrue(result['ok'])
        self.assertTrue(result['database_writable'])
        self.assertGreater(len(Base.metadata.tables), 4)
        self.assertIsNotNone(engine)


class Pass49Test(unittest.TestCase):
    def test_interval_overflow_clamped(self):
        from app.resolve import _hit_duration_ms
        cap = 4 * 3600 * 1000
        self.assertEqual(
            _hit_duration_ms({'interval': '1e308:00'}), cap)
        self.assertEqual(
            _hit_duration_ms({'interval': '1e308'}), cap)
        self.assertEqual(
            _hit_duration_ms({'interval': float('inf')}), 0)
        self.assertEqual(
            _hit_duration_ms({'interval': '04:29'}), 269000)
        self.assertEqual(
            _hit_duration_ms({'interval': 'inf:30'}), 0)

    def test_password_rounds_capped(self):
        from app.security import hash_password, verify_password
        encoded = hash_password('correct horse')
        self.assertTrue(verify_password('correct horse', encoded))
        parts = encoded.split('$')
        parts[1] = '1000000000000'
        started = time.monotonic()
        self.assertFalse(verify_password(
            'correct horse', '$'.join(parts)))
        self.assertLess(time.monotonic() - started, 1)

    def test_privacy_variants(self):
        from app.provider_base import is_private_row
        for row in ({'privacy': 10}, {'privacy': '10'},
                    {'is_private': 'True'}, {'is_private': 2},
                    {'is_private': 'yes'}, {'private': True},
                    {'public': False}, {'public': 'false'},
                    {'visibility': 'private'},
                    {'privacy': 'weird'}):
            self.assertTrue(is_private_row(row), row)
        for row in ({}, {'privacy': 0}, {'privacy': '0'},
                    {'privacy': '00'}, {'privacy': False},
                    {'is_private': False}, {'public': True},
                    {'visibility': 'public'}):
            self.assertFalse(is_private_row(row), row)

    def test_bool_and_nan_counts(self):
        from app.provider_base import bounded_int
        from app.schemas import CatalogItem
        self.assertEqual(bounded_int(True), 0)
        self.assertEqual(bounded_int(float('nan')), 0)
        self.assertEqual(bounded_int(float('inf')), 0)
        item = CatalogItem(id='1', provider='netease', kind='song',
                           title='t', duration_ms=True,
                           play_count=float('nan'),
                           track_count=True)
        self.assertIsNone(item.duration_ms)
        self.assertEqual(item.play_count, 0)
        self.assertEqual(item.track_count, 0)


if __name__ == '__main__':
    unittest.main()
