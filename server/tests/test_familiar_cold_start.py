"""Cold first tap after a restart paid the qishui restore serially.

Production 2026-12-22 00:32 CST (container up 55 idle minutes):
playlists 6.5s; familiar assembly 4847ms = ~3.1s queued on the
account restore lock behind the shelf + signed page 1732ms
(cookie 34 + sign 582 cold + upstream 1112). Later familiar taps
were 1276-1492ms / prefetch hit. Lifespan warmed resolve sources
and NAS sync but not the account, so warm_account() now restores
+ refills the cookie cache + warms the signer at startup.
"""
import asyncio
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app import account_qishui


class FakeAccount:
    def __init__(self, sign_error=None):
        self.context = object()
        self._sign_failed_at = -3600.0
        self.cookie_refills = 0
        self.sign_calls = []
        self._sign_error = sign_error

    async def _cookie_header(self):
        self.cookie_refills += 1
        return 'sessionid=x'

    async def _sign(self, url, headers, method='GET', body=''):
        self.sign_calls.append((url, dict(headers), method, body))
        if self._sign_error is not None:
            # Real _sign stamps the 30s cooldown on failure.
            self._sign_failed_at = time.monotonic()
            raise self._sign_error
        return {'x-helios': 'h', 'x-medusa': 'm'}


class WarmAccountTests(unittest.IsolatedAsyncioTestCase):
    async def test_warm_restores_refills_cookie_and_signs(self):
        account = FakeAccount()
        with patch.object(account_qishui, '_ensure_account',
                          AsyncMock(return_value=account)):
            self.assertTrue(await account_qishui.warm_account())
        self.assertEqual(account.cookie_refills, 1)
        self.assertEqual(len(account.sign_calls), 1)
        url, headers, method, body = account.sign_calls[0]
        self.assertIn('/luna/pc/feed/song-tab', url)
        self.assertEqual(method, 'POST')
        # No session cookie rides to the signer for a throwaway.
        self.assertNotIn('Cookie', headers)

    async def test_warm_signer_failure_keeps_cooldown_clean(self):
        account = FakeAccount(sign_error=RuntimeError('signer down'))
        with patch.object(account_qishui, '_ensure_account',
                          AsyncMock(return_value=account)):
            # Restore still counts as warm; the first real page
            # must sign cold, not fail fast into anonymous fill
            # under a cooldown the warm attempt stamped.
            self.assertTrue(await account_qishui.warm_account())
        self.assertEqual(account._sign_failed_at, -3600.0)

    async def test_warm_without_saved_session_is_noop(self):
        with patch.object(account_qishui, '_ensure_account',
                          AsyncMock(return_value=None)):
            self.assertFalse(await account_qishui.warm_account())


class LifespanWarmTests(unittest.IsolatedAsyncioTestCase):
    async def test_lifespan_schedules_account_warm(self):
        from app import main
        started = asyncio.Event()

        async def fake_warm_account():
            started.set()
            return True

        async def idle():
            await asyncio.sleep(3600)

        runtime = SimpleNamespace(
            boot=lambda: None, flush=lambda: None,
            persist_metrics=lambda: idle())
        song_cache = SimpleNamespace(
            sync_missing_to_nas=lambda: None,
            shutdown=lambda: None)
        with patch.object(main, 'settings', SimpleNamespace(
                          validate_runtime=lambda: None)), \
                patch.object(main, 'init_db', lambda: None), \
                patch.object(main, 'runtime', runtime), \
                patch.object(main, 'reload_exports', lambda: None), \
                patch.object(main, 'warm_sources',
                             lambda: idle()), \
                patch.object(main, 'song_cache', song_cache), \
                patch.object(main.lx_pool, 'shutdown',
                             AsyncMock()), \
                patch.object(account_qishui, 'warm_account',
                             fake_warm_account):
            async with main.lifespan(main.app):
                await asyncio.wait_for(started.wait(), 2)


if __name__ == '__main__':
    unittest.main()
