"""Round-6 passes 26-30: multi-device, multi-account, cross-platform
playlist/favorites, account-boundary variants.

Measured before fixing, in isolated probes:
- A failed-login flood filled the shared 12/min auth bucket and
  429'd a legitimate logout (the token stayed valid) and refresh.
- A playlist-song payload whose provider/id drifted from its row
  read back under the payload key, so delete/reorder by the key
  the client saw silently matched nothing.
- Leading-zero variants of numeric ids ("0123" vs "123") stored
  as second favorites/playlist songs that neither deduped nor
  deleted with the first.

Re-verified (already correct, pinned here): logout revokes only
its own chain, password change / admin reset / disable kill other
devices' tokens, cross-account reads/writes 404, the same
Idempotency-Key is per-user, and the same song favorited on two
platforms stays two rows (identity-level heart state is the
client's job; each platform copy remains playable).
"""
import secrets
import tempfile
import unittest

from fastapi.testclient import TestClient


class R606AccountTests(unittest.TestCase):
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
        from pydantic import SecretStr
        with tempfile.TemporaryDirectory() as tmp:
            settings.database_url = f'sqlite:///{tmp}/test.db'
            settings.jwt_secret = SecretStr(secrets.token_urlsafe(48))
            settings.song_cache_dir = tmp
            settings.song_cache_nas_dir = f'{tmp}/nas'
            from app.main import app
            from app.db import engine
            self.assertEqual(engine.url.database, f'{tmp}/test.db')
            try:
                with TestClient(app, base_url='https://testserver') as client:
                    self.check(client)
            finally:
                engine.dispose()

    def check(self, c):
        passwords = {}

        def register(name):
            passwords[name] = secrets.token_urlsafe(20)
            r = c.post('/v1/auth/register', json={
                'email': f'{name}@example.com',
                'password': passwords[name]})
            self.assertEqual(r.status_code, 200, r.text)
            return r.json()

        def login(name):
            r = c.post('/v1/auth/login', json={
                'email': f'{name}@example.com',
                'password': passwords[name]})
            self.assertEqual(r.status_code, 200, r.text)
            return r.json()['access_token']

        def hdr(token):
            return {'Authorization': 'Bearer ' + token}

        alice = register('alice')
        bob = register('bob')
        dev1 = alice['access_token']       # device 1 chain
        dev2 = login('alice')              # device 2 chain
        bob_h = hdr(bob['access_token'])
        self.assertNotEqual(dev1, dev2)

        # 26: refresh mints a descendant in the same chain; the
        # presented token stays usable until expiry/logout
        # (sliding renewal, not rotation -- a lost refresh response
        # must not force a re-login), but logout of that chain
        # kills every descendant and replay, while the other
        # device's chain is untouched. Logout is idempotent.
        refreshed = c.post('/v1/auth/refresh', headers=hdr(dev1),
                           json={})
        self.assertEqual(refreshed.status_code, 200, refreshed.text)
        dev1b = refreshed.json()['access_token']
        self.assertEqual(c.post('/v1/auth/logout', headers=hdr(dev1),
                                json={}).status_code, 200)
        self.assertEqual(c.get('/v1/me/favorites',
                               headers=hdr(dev1b)).status_code, 401)
        self.assertEqual(c.post('/v1/auth/refresh', headers=hdr(dev1),
                                json={}).status_code, 401)
        self.assertEqual(c.post('/v1/auth/logout', headers=hdr(dev1),
                                json={}).status_code, 200)
        self.assertEqual(c.get('/v1/me/favorites',
                               headers=hdr(dev2)).status_code, 200)
        a = hdr(dev2)

        # 27: cross-account isolation; same Idempotency-Key is
        # scoped per user.
        pl_a = c.post('/v1/me/playlists',
                      headers={**a, 'Idempotency-Key': 'k1'},
                      json={'title': 'A单'}).json()
        pl_b = c.post('/v1/me/playlists',
                      headers={**bob_h, 'Idempotency-Key': 'k1'},
                      json={'title': 'B单'})
        self.assertEqual(pl_b.status_code, 200, pl_b.text)
        self.assertNotEqual(pl_b.json()['id'], pl_a['id'])
        self.assertEqual(c.get(f"/v1/me/playlists/{pl_a['id']}/songs",
                               headers=bob_h).status_code, 404)
        self.assertEqual(c.patch(f"/v1/me/playlists/{pl_a['id']}",
                                 headers=bob_h,
                                 json={'title': 'x'}).status_code, 404)
        self.assertEqual(c.delete(f"/v1/me/playlists/{pl_a['id']}",
                                  headers=bob_h).status_code, 404)
        self.assertEqual(c.get('/v1/me/favorites',
                               headers=bob_h).json(), [])

        # 28/29: variant ids dedupe; alphanumeric ids untouched.
        first = c.post('/v1/me/favorites', headers=a, json={
            'provider': 'netease', 'kind': 'song', 'remote_id': '0123',
            'title': '同一首', 'subtitle': '歌手'}).json()
        self.assertEqual(first['remote_id'], '123')
        again = c.post('/v1/me/favorites', headers=a, json={
            'provider': 'netease', 'kind': 'song', 'remote_id': '123',
            'title': '同一首', 'subtitle': '歌手'}).json()
        self.assertEqual(again['id'], first['id'])
        qq = c.post('/v1/me/favorites', headers=a, json={
            'provider': 'qq', 'kind': 'song', 'remote_id': '00123abc',
            'title': '同一首', 'subtitle': '歌手'}).json()
        self.assertEqual(qq['remote_id'], '00123abc')
        # Same song on a second platform: a second row by design.
        qishui = c.post('/v1/me/favorites', headers=a, json={
            'provider': 'qishui', 'kind': 'song', 'remote_id': '456',
            'title': '同一首', 'subtitle': '歌手'}).json()
        self.assertNotEqual(qishui['id'], first['id'])
        self.assertEqual(c.delete(f"/v1/me/favorites/{first['id']}",
                                  headers=a).status_code, 204)
        remaining = {(f['provider'], f['remote_id'])
                     for f in c.get('/v1/me/favorites',
                                    headers=a).json()}
        self.assertEqual(remaining,
                         {('qq', '00123abc'), ('qishui', '456')})

        songs_url = f"/v1/me/playlists/{pl_a['id']}/songs"
        for provider, rid in (('netease', '0123'), ('netease', '123'),
                              ('qishui', '456')):
            r = c.post(songs_url, headers=a, json={
                'id': rid, 'provider': provider, 'kind': 'song',
                'title': '同一首', 'subtitle': '歌手'})
            self.assertEqual(r.status_code, 200, r.text)
        rows = c.get(songs_url, headers=a).json()
        self.assertEqual([(s['provider'], s['id']) for s in rows],
                         [('netease', '123'), ('qishui', '456')])

        # Legacy variant row + payload/row key drift: the read
        # reports the normalized row key, and delete/reorder by
        # that key actually land.
        import json
        from app.db import PlaylistSong, SessionLocal
        db = SessionLocal()
        row = db.query(PlaylistSong).filter_by(
            playlist_id=pl_a['id'], provider='netease').one()
        row.remote_id = '000123'
        payload = json.loads(row.payload)
        payload['id'] = '999'
        payload['provider'] = 'qishui'
        row.payload = json.dumps(payload)
        db.commit()
        db.close()
        rows = c.get(songs_url, headers=a).json()
        self.assertEqual([(s['provider'], s['id']) for s in rows],
                         [('netease', '123'), ('qishui', '456')])
        r = c.put(songs_url + '/order', headers=a, json={
            'songs': [['qishui', '456'], ['netease', '123']]})
        self.assertEqual([s['id'] for s in r.json()], ['456', '123'])
        r = c.request('DELETE', songs_url, headers=a, params={
            'provider': 'netease', 'remote_id': '123'})
        self.assertEqual(r.status_code, 204)
        self.assertEqual(
            [(s['provider'], s['id'])
             for s in c.get(songs_url, headers=a).json()],
            [('qishui', '456')])

        # 30: registration case variant duplicates; plus-address
        # is a distinct account (accepted, no email verification).
        self.assertEqual(c.post('/v1/auth/register', json={
            'email': 'ALICE@example.com',
            'password': secrets.token_urlsafe(20)}).status_code, 409)

        # 30: password change kills the other device and the
        # changer's old token; the fresh token works.
        dev3 = login('alice')
        new_password = secrets.token_urlsafe(20)
        changed = c.post('/v1/me/password', headers=a, json={
            'current': passwords['alice'], 'password': new_password})
        self.assertEqual(changed.status_code, 200, changed.text)
        passwords['alice'] = new_password
        self.assertEqual(c.get('/v1/me/favorites',
                               headers=hdr(dev3)).status_code, 401)
        self.assertEqual(c.post('/v1/auth/refresh', headers=hdr(dev3),
                                json={}).status_code, 401)
        a = hdr(changed.json()['access_token'])
        self.assertEqual(c.get('/v1/me/favorites',
                               headers=a).status_code, 200)

        # 30: admin reset and disable/reenable kill live tokens.
        from pydantic import SecretStr
        from app import admin as admin_mod
        db = SessionLocal()
        admin_mod.reset(alice['user_id'], admin_mod.PasswordReset(
            password=SecretStr(secrets.token_urlsafe(20))), db)
        db.close()
        self.assertEqual(c.get('/v1/me/favorites',
                               headers=a).status_code, 401)
        db = SessionLocal()
        admin_mod._user_state(bob['user_id'],
                              admin_mod.UserState(active=False), db)
        self.assertEqual(c.get('/v1/me/favorites',
                               headers=bob_h).status_code, 401)
        admin_mod._user_state(bob['user_id'],
                              admin_mod.UserState(active=True), db)
        db.close()
        self.assertEqual(c.get('/v1/me/favorites',
                               headers=bob_h).status_code, 401)
        bob_token = login('bob')
        bob_h = hdr(bob_token)

        # 26/30: a failed-login flood must not block logout or
        # refresh (separate buckets); login/register stay tight.
        codes = [c.post('/v1/auth/login', json={
            'email': 'bob@example.com',
            'password': 'wrong-password-x'}).status_code
            for _ in range(14)]
        self.assertIn(429, codes)
        self.assertEqual(c.post('/v1/auth/refresh', headers=bob_h,
                                json={}).status_code, 200)
        self.assertEqual(c.post('/v1/auth/logout', headers=bob_h,
                                json={}).status_code, 200)
        self.assertEqual(c.get('/v1/me/favorites',
                               headers=bob_h).status_code, 401)


if __name__ == '__main__':
    unittest.main()
