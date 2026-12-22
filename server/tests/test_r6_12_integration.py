"""Round-6 integration B: healthz lx observability, catalog 503
Retry-After passthrough, daily/shelf degraded consistency, and
platform cookie persist races (netease absorb vs logout, qishui
shared tmp / persist stamp order / logout resurrection).

All credential paths are redirected to a temp dir; no production
credential file is read or written.
"""
import asyncio
import json
import os
import secrets
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
_TMP = tempfile.mkdtemp(prefix='imun-r6-12-')
os.environ.setdefault('DATABASE_URL', 'sqlite:///' + _TMP + '/test.db')
os.environ.setdefault('JWT_SECRET', secrets.token_urlsafe(44))
os.environ.setdefault('IMUN_PLATFORM_STATE_DIR', _TMP + '/platforms')
os.environ.setdefault('NETEASE_CREDENTIALS_PATH',
                      _TMP + '/platforms/netease.json')

from app import account_netease, account_qishui  # noqa: E402
from app.schemas import CatalogItem  # noqa: E402


def item(i, provider='qishui'):
    return CatalogItem(id=str(i), provider=provider, kind='playlist',
                       title='p%d' % i)


class HealthzLxTest(unittest.TestCase):
    def test_lx_node_field_present_and_never_503(self):
        from app import lx_runtime
        from app.db import init_db
        from app.main import healthz
        init_db()
        for available in (True, False):
            with patch.object(lx_runtime, 'node_available',
                              lambda a=available: a):
                result = healthz()
            # Dict (200) even when Node is missing: observability
            # only, a restart cannot install Node.
            self.assertIsInstance(result, dict)
            self.assertTrue(result['ok'])
            self.assertIs(result['lx_node_available'], available)

    def test_lx_probe_failure_reads_false_not_503(self):
        from app import lx_runtime
        from app.db import init_db
        from app.main import healthz
        init_db()

        def boom():
            raise RuntimeError('probe exploded')

        with patch.object(lx_runtime, 'node_available', boom):
            result = healthz()
        self.assertIsInstance(result, dict)
        self.assertIs(result['lx_node_available'], False)


class UpstreamHttpErrorTest(unittest.TestCase):
    def test_503_with_hint_passes_through(self):
        from app.catalog import _upstream_http_error
        from app.transport import UpstreamProviderError
        exc = _upstream_http_error(UpstreamProviderError(
            'qishui', 'maint', 503, retry_after=120))
        self.assertEqual(exc.status_code, 503)
        self.assertEqual(exc.headers['Retry-After'], '120')

    def test_503_without_hint_stays_502(self):
        from app.catalog import _upstream_http_error
        from app.transport import UpstreamProviderError
        exc = _upstream_http_error(UpstreamProviderError(
            'qishui', 'down', 503))
        self.assertEqual(exc.status_code, 502)
        self.assertFalse(exc.headers)

    def test_429_unchanged(self):
        from app.catalog import _upstream_http_error
        from app.transport import UpstreamProviderError
        exc = _upstream_http_error(UpstreamProviderError(
            'netease', 'rl', 429, retry_after=45))
        self.assertEqual(exc.status_code, 429)
        self.assertEqual(exc.headers['Retry-After'], '45')


class ShelfDegradedConsistencyTest(unittest.IsolatedAsyncioTestCase):
    """Short account page -> degraded (catalog caches degraded
    shelves 60s, healthy shelf_seconds) on both platforms. The
    account recommendations() calls themselves carry no TTL:
    qishui's feed the shelf below, netease daily is admin-only
    and uncached, netease's shelf uses personalized_playlists."""

    async def test_qishui_short_shelf_degraded_full_healthy(self):
        from app.provider_qishui import QishuiCatalog
        catalog = QishuiCatalog()
        with patch.object(account_qishui, 'recommendations',
                          new=AsyncMock(return_value=[item(1)])):
            rows, degraded = await catalog.playlists_with_status(30)
        self.assertEqual(len(rows), 1)
        self.assertTrue(degraded)
        catalog = QishuiCatalog()
        with patch.object(
                account_qishui, 'recommendations',
                new=AsyncMock(return_value=[item(i) for i in range(1, 31)])):
            rows, degraded = await catalog.playlists_with_status(30)
        self.assertEqual(len(rows), 30)
        self.assertFalse(degraded)

    async def test_netease_short_shelf_degraded_full_healthy(self):
        from app.provider_netease import NeteaseCatalog
        catalog = NeteaseCatalog()
        with patch.object(
                account_netease, 'personalized_playlists',
                new=AsyncMock(return_value=[item(1, 'netease')])):
            rows, degraded = await catalog.playlists_with_status(30)
        self.assertEqual(len(rows), 1)
        self.assertTrue(degraded)
        catalog = NeteaseCatalog()
        with patch.object(
                account_netease, 'personalized_playlists',
                new=AsyncMock(return_value=[
                    item(i, 'netease') for i in range(1, 31)])):
            rows, degraded = await catalog.playlists_with_status(30)
        self.assertEqual(len(rows), 30)
        self.assertFalse(degraded)


class NeteasePersistRaceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'netease.json'
        self.env = patch.dict(
            os.environ, {'NETEASE_CREDENTIALS_PATH': str(self.path)})
        self.env.start()
        account_netease._save(
            {'cookies': {'MUSIC_U': 'old', 'MUSIC_R_T': 'r0'},
             'user_id': 42, 'nickname': 'n'})

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_absorb_after_logout_unlink_does_not_resurrect(self):
        self.path.unlink()
        self.assertFalse(account_netease.absorb_cookies(
            {'MUSIC_R_T': 'rotated'}))
        self.assertFalse(self.path.exists())

    def test_absorb_vs_logout_race_never_resurrects(self):
        # Hammer both orders: whichever wins the store lock, the
        # credential must be gone once logout has unlinked.
        for round_no in range(30):
            account_netease._save(
                {'cookies': {'MUSIC_U': 'old', 'MUSIC_R_T': 'r0'},
                 'user_id': 42})
            barrier = threading.Barrier(2)

            def absorb():
                barrier.wait()
                account_netease.absorb_cookies(
                    {'MUSIC_R_T': 'rotated-%d' % round_no})

            def unlink():
                barrier.wait()
                with account_netease._store_lock:
                    self.path.unlink(missing_ok=True)

            threads = [threading.Thread(target=absorb),
                       threading.Thread(target=unlink)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertFalse(
                self.path.exists(),
                'round %d resurrected credential' % round_no)

    def test_concurrent_saves_leave_one_valid_file_no_tmp(self):
        def save(n):
            for i in range(20):
                account_netease._save(
                    {'cookies': {'MUSIC_U': 'u%d-%d' % (n, i)},
                     'user_id': n})

        threads = [threading.Thread(target=save, args=(n,))
                   for n in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        cred = json.loads(self.path.read_text())
        self.assertIn(cred['user_id'], range(4))
        leftovers = [p.name for p in self.path.parent.iterdir()
                     if p.name != self.path.name]
        self.assertEqual(leftovers, [])


class QishuiPersistRaceTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tmp.name)
        self.state = self.state_dir / 'qishui' / 'state.json'
        self.patches = [
            patch.object(account_qishui, 'STATE_DIR', self.state_dir),
            patch.object(account_qishui, 'STATE', self.state),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def make_account(self, context):
        account = account_qishui.QishuiAccount()
        account.context = context
        account._logged_in = True
        return account

    async def test_concurrent_saves_unique_tmp_last_writer_valid(self):
        seen_paths = []

        class Context:
            async def storage_state(self, path):
                seen_paths.append(path)
                # Yield so both saves are in flight together;
                # with a shared tmp name they would clobber.
                await asyncio.sleep(0.01)
                Path(path).write_text(json.dumps(
                    {'cookies': [{'name': 'sessionid',
                                  'value': path}]}))

            async def clear_cookies(self):
                pass

        account = self.make_account(Context())
        await asyncio.gather(account._save(), account._save(),
                             account._save())
        self.assertEqual(len(seen_paths), 3)
        self.assertEqual(len(set(seen_paths)), 3)
        saved = json.loads(self.state.read_text())
        self.assertIn(saved['cookies'][0]['value'], seen_paths)
        leftovers = [p.name for p in self.state.parent.iterdir()
                     if p.name != self.state.name]
        self.assertEqual(leftovers, [])

    async def test_persist_throttled_stamps_only_after_success(self):
        calls = []

        class FlakyContext:
            async def storage_state(self, path):
                calls.append(path)
                if len(calls) == 1:
                    raise RuntimeError('disk busy')
                Path(path).write_text('{}')

            async def clear_cookies(self):
                pass

        account = self.make_account(FlakyContext())
        await account._persist_throttled()
        # Failed save must not consume the 300s window.
        self.assertLess(account._last_persist_at,
                        time.monotonic() - 300)
        await account._persist_throttled()
        self.assertEqual(len(calls), 2)
        self.assertGreater(account._last_persist_at,
                           time.monotonic() - 300)
        # Inside the window now: no third dump.
        await account._persist_throttled()
        self.assertEqual(len(calls), 2)

    async def test_save_in_flight_during_logout_does_not_resurrect(self):
        self.state.parent.mkdir(parents=True, exist_ok=True)
        self.state.write_text('{"cookies": []}')
        dump_started = asyncio.Event()
        release_dump = asyncio.Event()

        class SlowContext:
            async def storage_state(self, path):
                dump_started.set()
                await release_dump.wait()
                Path(path).write_text('{"cookies": ["rotated"]}')

            async def clear_cookies(self):
                pass

        account = self.make_account(SlowContext())
        save_task = asyncio.create_task(account._save())
        await dump_started.wait()
        logout_task = asyncio.create_task(account.logout())
        await asyncio.sleep(0.02)
        release_dump.set()
        with self.assertRaises(RuntimeError):
            await save_task
        result = await logout_task
        self.assertFalse(result['connected'])
        self.assertFalse(self.state.exists())
        # A save queued after logout also refuses.
        with self.assertRaises(RuntimeError):
            await account._save()
        self.assertFalse(self.state.exists())

    async def test_module_logout_revokes_inflight_save(self):
        self.state.parent.mkdir(parents=True, exist_ok=True)
        self.state.write_text('{"cookies": []}')
        dump_started = asyncio.Event()
        release_dump = asyncio.Event()

        class SlowContext:
            async def storage_state(self, path):
                dump_started.set()
                await release_dump.wait()
                Path(path).write_text('{"cookies": ["rotated"]}')

            async def clear_cookies(self):
                pass

        account = self.make_account(SlowContext())
        old_default = account_qishui._default
        account_qishui._default = account
        try:
            save_task = asyncio.create_task(account._save())
            await dump_started.wait()
            logout_task = asyncio.create_task(
                account_qishui.logout())
            await asyncio.sleep(0.02)
            release_dump.set()
            with self.assertRaises(RuntimeError):
                await save_task
            result = await logout_task
        finally:
            account_qishui._default = old_default
        self.assertEqual(result['status'], 'idle')
        self.assertFalse(self.state.exists())


if __name__ == '__main__':
    unittest.main()
