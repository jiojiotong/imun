"""Playlist/account/admin audit regressions (2026-12-19).

Measured before fixing, in an isolated probe:
- Favoriting a QQ/KuGou/Bodian song (the heart button on such a
  track) always 422'd: favorites were netease/qishui-only while
  personal playlists already accepted those providers.
- One playlist song could store a ~450KB payload (unbounded
  title/subtitle/metadata); duplicate adds returned the stale
  stored copy; playlists/songs had no caps; no rename/reorder.
- No token refresh (14-day hard logout) and no self-service
  password change.
- Platform logout left personalized catalog caches untouched.
- Admin: error-log day filter could not reach retained rows
  older than 7 days, a paused provider could not be tested,
  same-name audio sources could duplicate, and a probe-confirm
  409 consumed the one-time token.
"""
import secrets
import tempfile
import unittest

from fastapi.testclient import TestClient
from pydantic import SecretStr


class PlaylistAccountAuditTests(unittest.TestCase):
    def test_isolated(self):
        import os, subprocess, sys
        from pathlib import Path
        if __name__ != '__main__':
            subprocess.run([sys.executable, str(Path(__file__).resolve())],
                           check=True,
                           cwd=Path(__file__).resolve().parents[1])
            return
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from app.config import settings
        with tempfile.TemporaryDirectory() as tmp:
            settings.database_url = f"sqlite:///{tmp}/test.db"
            settings.jwt_secret = SecretStr(secrets.token_urlsafe(42))
            settings.max_playlists_per_user = 3
            settings.max_songs_per_playlist = 3
            from app.main import app
            from app.db import engine
            self.assertEqual(engine.url.database, f"{tmp}/test.db")
            try:
                with TestClient(app, base_url='https://testserver') as client:
                    from app.ops import runtime as _rt7; _rt7.controls.registration = True  # round7 fail-closed
                    self.check(client)
            finally:
                engine.dispose()

    def check(self, c):
        passwords = {}

        def register(name):
            passwords[name] = secrets.token_urlsafe(20)
            r = c.post('/v1/auth/register', json={
                'email': f'{name}@example.com', 'password': passwords[name]})
            self.assertEqual(r.status_code, 200, r.text)
            return {'Authorization': 'Bearer ' + r.json()['access_token']}

        a, b = register('alice'), register('bob')

        # Cross-provider song favorites, with playback handles.
        for provider, remote, meta in (
                ('qq', '0039MnYb0qxYhV', {'qq_mid': '0039MnYb0qxYhV',
                                          'qq_media_mid': 'media1'}),
                ('kugou', 'a' * 32, {'kugou_hash': 'a' * 32,
                                     'kugou_album_audio_id': '42'}),
                ('bodian', '228908', {'bodian_music_id': '228908'})):
            r = c.post('/v1/me/favorites', headers=a, json={
                'provider': provider, 'kind': 'song', 'remote_id': remote,
                'title': '歌', 'metadata': meta})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()['payload'], meta)
        # Non-catalog providers stay song-only.
        self.assertEqual(c.post('/v1/me/favorites', headers=a, json={
            'provider': 'qq', 'kind': 'playlist', 'remote_id': '1',
            'title': 'x'}).status_code, 422)
        # Re-adding refreshes display data, merges metadata, and
        # keeps the row (and its order) instead of duplicating.
        first = c.post('/v1/me/favorites', headers=a, json={
            'provider': 'netease', 'kind': 'song', 'remote_id': '7',
            'title': '旧名', 'metadata': {'artist': '甲'}}).json()
        again = c.post('/v1/me/favorites', headers=a, json={
            'provider': 'netease', 'kind': 'song', 'remote_id': '7',
            'title': '新名', 'cover_url': 'https://example.com/n.jpg',
            'metadata': {'album': '乙'}}).json()
        self.assertEqual(again['id'], first['id'])
        self.assertEqual(again['title'], '新名')
        self.assertEqual(again['payload'], {'artist': '甲', 'album': '乙'})

        # Playlist caps, rename, reorder, payload bounds, merge.
        lists = [c.post('/v1/me/playlists', headers=a,
                        json={'title': f'单{i}'}).json() for i in range(3)]
        self.assertEqual(c.post('/v1/me/playlists', headers=a,
                                json={'title': '超额'}).status_code, 413)
        self.assertEqual(c.post('/v1/me/playlists/with-song', headers=a, json={
            'title': '超额', 'song': {'id': '1', 'provider': 'netease',
                                     'kind': 'song', 'title': 'x'}}
        ).status_code, 413)
        pl = lists[0]
        renamed = c.patch(f"/v1/me/playlists/{pl['id']}", headers=a,
                          json={'title': '改名后'})
        self.assertEqual(renamed.json()['title'], '改名后')
        self.assertEqual(c.patch(f"/v1/me/playlists/{pl['id']}", headers=b,
                                 json={'title': '别人的'}).status_code, 404)
        self.assertEqual(c.patch(f"/v1/me/playlists/{pl['id']}", headers=a,
                                 json={'title': '  '}).status_code, 422)

        def song(i, **extra):
            base = {'id': str(i), 'provider': 'netease', 'kind': 'song',
                    'title': f'歌{i}', 'subtitle': '歌手',
                    'cover_url': 'https://example.com/a.jpg',
                    'duration_ms': 1000, 'metadata': {'album': '专'}}
            base.update(extra)
            return base

        songs = f"/v1/me/playlists/{pl['id']}/songs"
        for i in (1, 2, 3):
            self.assertEqual(c.post(songs, headers=a,
                                    json=song(i)).status_code, 200)
        self.assertEqual(c.post(songs, headers=a,
                                json=song(4)).status_code, 413)
        # Duplicate add at cap still succeeds and merges fresher
        # data without dropping stored metadata or moving the song.
        merged = c.post(songs, headers=a, json=song(
            2, title='歌2新', metadata={'artist': '丙'})).json()
        self.assertEqual(merged['title'], '歌2新')
        self.assertEqual(merged['metadata'], {'album': '专', 'artist': '丙'})
        self.assertEqual([s['id'] for s in c.get(songs, headers=a).json()],
                         ['1', '2', '3'])
        # Reorder: listed first, unlisted keep relative order,
        # unknown ignored, duplicates rejected, other user 404.
        order = c.put(songs + '/order', headers=a, json={
            'songs': [['netease', '3'], ['netease', 'gone']]})
        self.assertEqual([s['id'] for s in order.json()], ['3', '1', '2'])
        self.assertEqual([s['id'] for s in c.get(songs, headers=a).json()],
                         ['3', '1', '2'])
        self.assertEqual(c.put(songs + '/order', headers=a, json={
            'songs': [['netease', '1'], ['netease', '1']]}).status_code, 422)
        self.assertEqual(c.put(songs + '/order', headers=b, json={
            'songs': []}).status_code, 404)
        # A newly appended song lands after the reordered tail.
        c.delete(songs, headers=a,
                 params={'provider': 'netease', 'remote_id': '1'})
        c.post(songs, headers=a, json=song(9))
        self.assertEqual([s['id'] for s in c.get(songs, headers=a).json()],
                         ['3', '2', '9'])
        self.assertEqual(c.delete(
            songs, headers=a,
            params={'provider': 'migu', 'remote_id': '9'}).status_code, 422)

        # Oversized song payloads are sanitized, not stored whole.
        # (Fields stay oversized vs their stored bounds but inside the
        # 64 KB request-body cap; beyond that the body limit 413s.)
        other = c.post('/v1/me/playlists', headers=b,
                       json={'title': '界'}).json()
        huge = song(1, title='x' * 5000, subtitle='y' * 5000,
                    duration_ms=-5, play_count=-1,
                    metadata={f'k{i}': 'v' * 1000 for i in range(20)})
        stored = c.post(f"/v1/me/playlists/{other['id']}/songs",
                        headers=b, json=huge)
        self.assertEqual(stored.status_code, 200)
        self.assertLess(len(stored.text), 4096)
        self.assertEqual(len(stored.json()['title']), 512)
        self.assertIsNone(stored.json()['duration_ms'])
        self.assertEqual(stored.json()['metadata'], {})

        # Token refresh + self-service password change.
        refreshed = c.post('/v1/auth/refresh', headers=a, json={})
        self.assertEqual(refreshed.status_code, 200)
        a2 = {'Authorization': 'Bearer ' + refreshed.json()['access_token']}
        self.assertEqual(c.get('/v1/me/playlists', headers=a2).status_code, 200)
        self.assertEqual(c.post('/v1/auth/refresh', json={}).status_code, 401)
        self.assertEqual(c.post('/v1/me/password', headers=a, json={
            'current': 'wrong-password-1',
            'password': 'new-password-123'}).status_code, 403)
        changed = c.post('/v1/me/password', headers=a, json={
            'current': passwords['alice'], 'password': 'new-password-123'})
        self.assertEqual(changed.status_code, 200, changed.text)
        # Every pre-change token is revoked; the returned one works.
        self.assertEqual(c.get('/v1/me/playlists', headers=a).status_code, 401)
        self.assertEqual(c.get('/v1/me/playlists', headers=a2).status_code, 401)
        a3 = {'Authorization': 'Bearer ' + changed.json()['access_token']}
        self.assertEqual(c.get('/v1/me/playlists', headers=a3).status_code, 200)
        self.assertEqual(c.post('/v1/auth/login', json={
            'email': 'alice@example.com',
            'password': passwords['alice']}).status_code, 401)
        self.assertEqual(c.post('/v1/auth/login', json={
            'email': 'alice@example.com',
            'password': 'new-password-123'}).status_code, 200)

        self.check_admin(c)

    def check_admin(self, c):
        import time
        from app.db import SessionLocal
        from app.admin_auth import digest
        from app.ops import Operator, Traffic, runtime, LOCAL
        from app import catalog
        from datetime import datetime, timedelta
        code = secrets.token_urlsafe(24)
        with SessionLocal() as db:
            db.add(Operator(id=1, password_hash='',
                            activation_digest=digest(code),
                            valid_until=int(time.time()) + 600))
            db.commit()
        headers = {'X-Imun-Console': '1', 'Origin': 'https://testserver'}
        # Long admin passphrases are allowed now; short ones are not.
        self.assertEqual(c.post('/admin/api/activate', headers=headers, json={
            'code': code, 'password': 'short'}).status_code, 422)
        self.assertEqual(c.post('/admin/api/activate', headers=headers, json={
            'code': code,
            'password': 'a-long-admin-passphrase-2026'}).status_code, 200)

        # Error-log day filter reaches retained rows beyond 7 days.
        day = (datetime.now(LOCAL).date() - timedelta(days=10)).isoformat()
        with SessionLocal() as db:
            db.add(Traffic(day=day, total=5, errors=2,
                           failures={'502 /v1/x': [2, int(time.time())]}))
            db.commit()
        rows = c.get(f'/admin/api/logs?kind=errors&day={day}').json()
        self.assertEqual(rows['total'], 1)

        # A paused provider can still be directory-tested.
        from unittest.mock import AsyncMock, patch
        from app.catalog import PROVIDERS
        from app.schemas import CatalogItem, CatalogDetail
        info = c.get('/admin/api/overview').json()
        s = info['settings']

        def delta(before, **changes):
            return {'expected': {k: before[k] for k in changes},
                    'changes': changes}

        off = c.post('/admin/api/settings', headers=headers,
                     json=delta(s, netease=False, netease_licensed=False))
        self.assertEqual(off.status_code, 200, off.text)
        song = CatalogItem(provider='netease', kind='song', id='1', title='A')
        with patch.object(PROVIDERS['netease'], 'playlists', AsyncMock(
                return_value=[CatalogItem(id='2', provider='netease',
                                          title='A', kind='playlist')])), \
             patch.object(PROVIDERS['netease'], 'playlist', AsyncMock(
                 return_value=CatalogDetail(provider='netease', id='2',
                                            items=[song]))):
            tested = c.post('/admin/api/providers/netease/check',
                            headers=headers, json={})
        self.assertEqual(tested.status_code, 200, tested.text)
        self.assertTrue(tested.json()['ok'])

        # Platform logout drops personalized catalog caches.
        catalog._cache[(runtime.version, 'netease', 'list', 30)] = (
            time.monotonic() + 300, ['stale'])
        self.assertEqual(c.post('/admin/api/accounts/netease/logout',
                                headers=headers, json={}).status_code, 200)
        self.assertEqual(len(catalog._cache), 0)

        # Same-name audio sources cannot duplicate; a probe-confirm
        # 409 does not consume the token.
        script = ("/*\n@name Dup\n@version 1.0.0\n*/\n"
                  "const {EVENT_NAMES,on}=globalThis.lx;"
                  "on(EVENT_NAMES.request,()=>{})")
        script2 = script.replace('1.0.0', '2.0.0').replace(
            '()=>{}', '()=>{return 1}')
        self.assertEqual(c.post('/admin/api/audio-sources', headers=headers,
                                json={'script': script}).status_code, 200)
        self.assertEqual(c.post('/admin/api/audio-sources', headers=headers,
                                json={'script': script2}).status_code, 409)
        prepared = c.post('/admin/api/audio-sources/probe', headers=headers,
                          json={'script': script}).json()
        for _ in range(2):
            self.assertEqual(c.post(
                '/admin/api/audio-sources/probe-confirm', headers=headers,
                json={'token': prepared['token'], 'status': 'ok',
                      'enabled': True}).status_code, 409)


if __name__ == '__main__':
    unittest.main()
