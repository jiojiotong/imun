"""Admin song-cache slow request + platform_login check log spam
(production 2026-12-20).

Root cause chain: disabling a source in the settings playback-log
card refreshes the whole tab; the re-render re-mounts both account
cards (check per provider) and the song-cache card. An expired
song-cache TTL put a full NAS walk on the request and every mount
during the walk started another; each connected check re-ran the
upstream profile/restore and logged WARNING.
"""
import asyncio
import logging
import os
import secrets
import stat as statmod
import sys
import threading
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault('DATABASE_URL', 'sqlite:///' + str(
    Path(__file__).with_name('.tmp-admin-polish.db')))
os.environ.setdefault('JWT_SECRET', secrets.token_urlsafe(44))


def _usage(files):
    return {'configured': True, 'available': True, 'files': files,
            'bytes': files * 10, 'partial_files': 0, 'partial_bytes': 0}


class ScanDirTest(unittest.TestCase):
    def test_name_checked_before_stat(self):
        from app import admin
        calls = []

        class Entry:
            def __init__(self, name, mode, size):
                self.name, self._mode, self._size = name, mode, size

            def stat(self, follow_symlinks=True):
                calls.append(self.name)
                return types.SimpleNamespace(
                    st_mode=self._mode, st_size=self._size)

            def is_file(self, follow_symlinks=True):
                calls.append('is_file:' + self.name)
                return statmod.S_ISREG(self._mode)

        entries = [
            Entry('wy_123_flac_0123456789abcdef.flac',
                  statmod.S_IFREG, 100),
            # Sidecar per song: must not pay a NAS stat round trip.
            Entry('wy_123_flac_0123456789abcdef.json',
                  statmod.S_IFREG, 5),
            Entry('unrelated.txt', statmod.S_IFREG, 7),
            Entry('wy_9_320k_0123456789abcdef.mp3.part',
                  statmod.S_IFREG, 40),
            # Symlink / directory wearing a song name: not counted,
            # same as the old is_file(follow_symlinks=False).
            Entry('qs_1_flac_0123456789abcdef.flac',
                  statmod.S_IFLNK, 100),
            Entry('tx_2_flac_0123456789abcdef.mp3',
                  statmod.S_IFDIR, 100),
        ]

        class Scandir:
            def __enter__(self):
                return iter(entries)

            def __exit__(self, *exc):
                return False

        with patch.object(admin.os, 'scandir', lambda path: Scandir()):
            usage = admin._scan_song_cache_dir('/nas')
        self.assertEqual(usage['files'], 1)
        self.assertEqual(usage['bytes'], 100)
        self.assertEqual(usage['partial_files'], 1)
        self.assertEqual(usage['partial_bytes'], 40)
        self.assertNotIn('wy_123_flac_0123456789abcdef.json', calls)
        self.assertNotIn('unrelated.txt', calls)
        self.assertFalse([c for c in calls if c.startswith('is_file:')])


class SongCacheUsageTest(unittest.TestCase):
    def setUp(self):
        from app import admin
        self.admin = admin
        admin._song_cache_usage_cache.update(
            key=None, at=0.0, value=None, seq=0, next_seq=0,
            inflight=None)

    def tearDown(self):
        self.admin._song_cache_usage_cache.update(
            key=None, at=0.0, value=None, seq=0, next_seq=0,
            inflight=None)

    def _key(self):
        from app.config import settings
        return (settings.song_cache_dir, settings.song_cache_nas_dir,
                settings.song_cache_max_bytes)

    def test_expired_cache_serves_stale_and_refreshes_once(self):
        admin = self.admin
        stale = {'local': _usage(1), 'nas': _usage(1), 'at': 1}
        admin._song_cache_usage_cache.update(
            key=self._key(),
            at=time.monotonic() - admin._SONG_CACHE_TTL - 1,
            value=stale, seq=1, next_seq=1)
        entered, release = threading.Event(), threading.Event()
        scans = []

        def scan(path):
            scans.append(path)
            entered.set()
            release.wait(5)
            return _usage(2)

        with patch.object(admin, '_scan_song_cache_dir', scan):
            started = time.monotonic()
            got = admin.song_cache_usage()
            # Stale answer immediately, not after the NAS walk.
            self.assertIs(got, stale)
            self.assertLess(time.monotonic() - started, 1)
            self.assertTrue(entered.wait(5))
            # Mounts during the background walk neither block nor
            # start a second walk.
            self.assertIs(admin.song_cache_usage(), stale)
            self.assertIs(admin.song_cache_usage(), stale)
            release.set()
            deadline = time.monotonic() + 5
            while (admin._song_cache_usage_cache['value'] is stale
                   and time.monotonic() < deadline):
                time.sleep(0.01)
        self.assertEqual(
            admin._song_cache_usage_cache['value']['local']['files'], 2)
        # One walk = local + NAS.
        self.assertEqual(len(scans), 2)

    def test_cold_cache_single_flight(self):
        admin = self.admin
        entered, release = threading.Event(), threading.Event()
        scans = []

        def scan(path):
            scans.append(path)
            entered.set()
            release.wait(5)
            return _usage(3)

        results = {}
        with patch.object(admin, '_scan_song_cache_dir', scan):
            threads = [threading.Thread(
                target=lambda i=i: results.update(
                    {i: admin.song_cache_usage()}))
                for i in range(3)]
            for thread in threads:
                thread.start()
            self.assertTrue(entered.wait(5))
            time.sleep(0.2)
            # Only the leader is walking (local first); the other
            # mounts share its scan instead of stampeding.
            self.assertEqual(len(scans), 1)
            release.set()
            for thread in threads:
                thread.join(5)
        self.assertEqual(len(scans), 2)
        self.assertEqual(
            [results[i]['local']['files'] for i in range(3)], [3, 3, 3])


class DiagnoseLevelTest(unittest.TestCase):
    def _levels(self, action, status, exc=None, code=None):
        from app import platform_login
        module = types.SimpleNamespace(
            last_stage='status_route', last_error_code=code,
            last_http=None, last_message='', has_session_cookie=True)
        records = []

        class Handler(logging.Handler):
            def emit(self, record):
                records.append(record.levelno)

        handler = Handler()
        old_level = platform_login.log.level
        platform_login.log.setLevel(logging.DEBUG)
        platform_login.log.addHandler(handler)
        try:
            platform_login._diagnose(
                'netease', action, module, status,
                time.monotonic(), exc)
        finally:
            platform_login.log.removeHandler(handler)
            platform_login.log.setLevel(old_level)
        return records

    def test_connected_check_is_not_warning(self):
        self.assertEqual(
            self._levels('check', 'connected'), [logging.DEBUG])
        self.assertEqual(
            self._levels('check', 'idle'), [logging.DEBUG])
        self.assertEqual(
            self._levels('check', 'verification_required'),
            [logging.DEBUG])

    def test_failures_stay_warning_and_start_is_info(self):
        self.assertEqual(
            self._levels('check', 'failed', code=8821),
            [logging.WARNING])
        self.assertEqual(
            self._levels('check', 'expired'), [logging.WARNING])
        self.assertEqual(
            self._levels('check', 'failed', exc=RuntimeError('boom')),
            [logging.WARNING])
        self.assertEqual(
            self._levels('start', 'waiting'), [logging.INFO])
        self.assertEqual(
            self._levels('logout', 'idle'), [logging.INFO])


class CheckCacheTest(unittest.TestCase):
    def test_settled_check_cached_pending_and_logout_not(self):
        from app import platform_login
        calls = {'check': 0, 'logout': 0}
        state = {'result': {'connected': True, 'status': 'connected',
                            'nickname': 'n'}}

        async def check():
            calls['check'] += 1
            return dict(state['result'])

        async def logout():
            calls['logout'] += 1
            return {'connected': False, 'status': 'idle'}

        fake = types.SimpleNamespace(
            check=check, logout=logout,
            account_identity=lambda: 'user-1',
            last_stage='status_route', last_error_code=None,
            last_http=None, last_message='', has_session_cookie=True)

        async def run():
            first = await platform_login.account('netease', 'check')
            second = await platform_login.account('netease', 'check')
            self.assertTrue(first['connected'] and second['connected'])
            self.assertEqual(calls['check'], 1)
            # Expiry re-checks upstream.
            at, value = platform_login._check_cache['netease']
            platform_login._check_cache['netease'] = (
                at - platform_login._CHECK_CACHE_TTL - 1, value)
            await platform_login.account('netease', 'check')
            self.assertEqual(calls['check'], 2)
            # Logout drops the settled answer.
            await platform_login.account('netease', 'logout')
            await platform_login.account('netease', 'check')
            self.assertEqual(calls['check'], 3)
            # Pending QR states are never cached: every poll asks.
            state['result'] = {'connected': False, 'status': 'waiting'}
            platform_login._check_cache.clear()
            await platform_login.account('netease', 'check')
            await platform_login.account('netease', 'check')
            self.assertEqual(calls['check'], 5)

        platform_login._check_cache.clear()
        platform_login._last_connected.clear()
        with patch.dict(sys.modules, {'app.account_netease': fake}), \
                patch.object(platform_login, '_drop_personalized',
                             lambda p: None):
            asyncio.run(run())
        platform_login._check_cache.clear()
        platform_login._last_connected.clear()


if __name__ == '__main__':
    unittest.main()
