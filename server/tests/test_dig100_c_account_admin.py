"""Dig 27-39: account/playlist/favorite/profile/admin/security.

Regression tests for: login timing short-circuit defeating the
dummy hash, invisible/bidi format characters in names/titles/ids,
token-session rows mislabelled with another account, playlist cap
counting invisible undeletable rows, concurrent admin password
change, sanitize_controls crashing on a huge digit string, and
settings adoption resurrecting a stale probe verdict at boot.
"""
import unittest


class Dig100CTests(unittest.TestCase):
    def test_account_admin_security(self):
        import os, subprocess, sys
        from pathlib import Path
        if __name__ != '__main__':
            subprocess.run([sys.executable, str(Path(__file__).resolve())],
                           check=True,
                           cwd=Path(__file__).resolve().parents[1])
            return
        self.run_checks()

    def run_checks(self):
        import hashlib, os, sys, tempfile, threading, time
        from pathlib import Path
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        tmp = tempfile.mkdtemp()
        os.environ['DATABASE_URL'] = 'sqlite:///' + tmp + '/t.db'
        os.environ['JWT_' + 'SECRET'] = 'x' * 32 + 'abcdef12'
        from fastapi.testclient import TestClient
        import app.main as main
        from app.db import PlaylistSong, SessionLocal, User, engine, init_db
        from app.ops import (Controls, Operator, OptionStore, ProbeRecord,
                             TokenSession, runtime, sanitize_controls)
        init_db()
        runtime.boot()
        try:
            with TestClient(main.app, raise_server_exceptions=False,
                            base_url='https://testserver') as c:
                from app.ops import runtime as _rt7; _rt7.controls.registration = True  # round7 fail-closed
                self.checks(c, main, SessionLocal, User, PlaylistSong,
                            TokenSession, Operator, OptionStore,
                            ProbeRecord, Controls, runtime,
                            sanitize_controls, hashlib, threading, time)
        finally:
            engine.dispose()

    def checks(self, c, main, SessionLocal, User, PlaylistSong,
               TokenSession, Operator, OptionStore, ProbeRecord,
               Controls, runtime, sanitize_controls, hashlib,
               threading, time):
        # sanitize_controls never raises, even on a digit string
        # past Python's int-conversion limit.
        self.assertEqual(
            sanitize_controls({'per_minute': '9' * 5000}).per_minute, 240)

        r = c.post('/v1/auth/register', json={
            'email': 'a@b.com', 'password': 'password1234'})
        self.assertEqual(r.status_code, 200, r.text)
        tok = r.json()['access_token']
        auth = {'Authorization': 'Bearer ' + tok}

        # Login verifies the dummy hash for unknown/disabled
        # accounts too (no timing enumeration).
        calls = []
        real_verify = main.verify_password
        main.verify_password = lambda pw, enc: (
            calls.append(enc), real_verify(pw, enc))[1]
        try:
            r = c.post('/v1/auth/login', json={
                'email': 'no@b.com', 'password': 'password1234'})
            self.assertEqual(r.status_code, 401)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0], main._DUMMY_HASH)
        finally:
            main.verify_password = real_verify

        # Invisible / bidi names and titles are refused or cleaned.
        r = c.patch('/v1/me/profile',
                    json={'display_name': '\u200b\u200b'}, headers=auth)
        self.assertEqual(r.status_code, 422, r.text)
        r = c.patch('/v1/me/profile',
                    json={'display_name': 'abc\u202edef'}, headers=auth)
        self.assertEqual(r.json()['display_name'], 'abcdef')
        r = c.post('/v1/me/playlists', json={'title': '\u200b'},
                   headers=auth)
        self.assertEqual(r.status_code, 422, r.text)
        # A zero-width variant id is the same favorite, not a second.
        fav = {'provider': 'netease', 'kind': 'song',
               'remote_id': '1234', 'title': 't'}
        self.assertEqual(c.post('/v1/me/favorites', json=fav,
                                headers=auth).status_code, 200)
        r = c.post('/v1/me/favorites',
                   json=dict(fav, remote_id='12\u200b34'), headers=auth)
        self.assertEqual(r.json()['remote_id'], '1234')
        self.assertEqual(
            len(c.get('/v1/me/favorites', headers=auth).json()), 1)

        # Avatar round-trip still works; cache stays no-store.
        import base64 as _b64
        jpg = _b64.b64decode(
            '/9j/4AAQSkZJRgABAQEASABIAAD/2wBDAP//////////////////////////////////////////////////////////////////////////////////////2wBDAf//////////////////////////////////////////////////////////////////////////////////////wAARCAABAAEDASIAAhEBAxEB/8QAFAABAAAAAAAAAAAAAAAAAAAACf/EABQQAQAAAAAAAAAAAAAAAAAAAAD/xAAUAQEAAAAAAAAAAAAAAAAAAAAA/8QAFBEBAAAAAAAAAAAAAAAAAAAAAP/aAAwDAQACEQMRAD8AvwH/2Q==')
        r = c.put('/v1/me/avatar', content=jpg, headers=auth)
        self.assertEqual(r.status_code, 200, r.text)
        r = c.get('/v1/me/avatar', headers=auth)
        self.assertEqual(r.content, jpg)
        self.assertEqual(r.headers.get('cache-control'),
                         'private, no-store')

        # Playlist cap ignores invisible/undeletable legacy rows.
        r = c.post('/v1/me/playlists', json={'title': 'P'}, headers=auth)
        pid = r.json()['id']
        song = {'provider': 'netease', 'kind': 'song', 'id': '1',
                'title': 'S1'}
        self.assertEqual(c.post(f'/v1/me/playlists/{pid}/songs',
                                json=song, headers=auth).status_code, 200)
        with SessionLocal() as db:
            db.add(PlaylistSong(playlist_id=pid, provider='spotify',
                                remote_id='x', payload='{}', position=90))
            db.add(PlaylistSong(playlist_id=pid, provider='netease',
                                remote_id='9' * 300, payload='{}',
                                position=91))
            db.commit()
        main.settings.max_songs_per_playlist = 2
        try:
            r = c.post(f'/v1/me/playlists/{pid}/songs',
                       json=dict(song, id='2'), headers=auth)
            self.assertEqual(r.status_code, 200, r.text)
            r = c.post(f'/v1/me/playlists/{pid}/songs',
                       json=dict(song, id='3'), headers=auth)
            self.assertEqual(r.status_code, 413, r.text)
        finally:
            main.settings.max_songs_per_playlist = 10000

        # Session row mislabelled with another account: refresh
        # ignores it (new chain), logout still revokes the token.
        digest = hashlib.sha256(tok.encode()).hexdigest()
        with SessionLocal() as db:
            row = db.get(TokenSession, digest)
            row.user_id = 999
            db.commit()
        r = c.post('/v1/auth/refresh', headers=auth)
        self.assertEqual(r.status_code, 200, r.text)
        r = c.post('/v1/auth/logout', headers=auth)
        self.assertEqual(r.status_code, 200, r.text)
        r = c.get('/v1/me/profile', headers=auth)
        self.assertEqual(r.status_code, 401, r.text)

        # Admin: activation, concurrent password change (exactly
        # one winner), settings adoption drops the probe record.
        code = 'A' * 32
        with SessionLocal() as db:
            db.add(Operator(
                id=1, password_hash='',
                activation_digest=hashlib.sha256(
                    code.encode()).hexdigest(),
                valid_until=int(time.time()) + 3600))
            db.commit()
        ah = {'x-imun-console': '1', 'content-type': 'application/json'}
        r = c.post('/admin/api/activate',
                   json={'code': code, 'password': 'adminpass123'},
                   headers=ah)
        self.assertEqual(r.status_code, 200, r.text)

        from fastapi.testclient import TestClient
        results = {}

        def change(new_password):
            cc = TestClient(main.app, raise_server_exceptions=False,
                            base_url='https://testserver')
            cc.post('/admin/api/login',
                    json={'password': 'adminpass123'}, headers=ah)
            results[new_password] = cc.post(
                '/admin/api/password',
                json={'current': 'adminpass123',
                      'password': new_password},
                headers=ah).status_code

        threads = [threading.Thread(target=change,
                                     args=(f'newpassword{i}',))
                   for i in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(results.values()), [200, 403], results)
        winner = next(pw for pw, code_ in results.items() if code_ == 200)
        r = c.post('/admin/api/login', json={'password': winner},
                   headers=ah)
        self.assertEqual(r.status_code, 200, r.text)

        with SessionLocal() as db:
            db.merge(OptionStore(
                id=1, value=Controls(netease=False).model_dump()))
            db.merge(ProbeRecord(name='netease',
                                 result={'ok': True, 'status': 'ok'}))
            db.commit()
        runtime.checks['netease'] = {'ok': True, 'status': 'ok'}
        r = c.post('/admin/api/settings',
                   json={'changes': {'per_minute': 240},
                         'expected': {'per_minute': 240}}, headers=ah)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(runtime.controls.netease)
        with SessionLocal() as db:
            self.assertIsNone(db.get(ProbeRecord, 'netease'))
        runtime.boot()
        self.assertNotIn('netease', runtime.checks)


if __name__ == '__main__':
    unittest.main()
