"""Dig 21-30: account / playlist / admin.

Regression tests for: composed-vs-decomposed password spellings,
legacy non-ASCII mixed-case emails (SQLite lower() is ASCII-only),
avatar version int64 overflow reported as 401, legacy variant
rows shadowing refreshed favorites/playlist songs, dirty legacy
display fields, admin user search missing display names and
non-ASCII queries, and operator passwords outside the old
6-128 login window.
"""
import unittest


class Dig2130Tests(unittest.TestCase):
    def test_account_playlist_admin(self):
        import subprocess, sys
        from pathlib import Path
        if __name__ != '__main__':
            subprocess.run([sys.executable, str(Path(__file__).resolve())],
                           check=True,
                           cwd=Path(__file__).resolve().parents[1])
            return
        self.run_checks()

    def run_checks(self):
        import base64, json, os, sys, tempfile, time
        from pathlib import Path
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        tmp = tempfile.mkdtemp()
        os.environ['DATABASE_URL'] = 'sqlite:///' + tmp + '/test.db'
        os.environ['JWT_' + 'SECRET'] = 'x' * 40 + 'abcdef12'
        os.environ['SONG_CACHE_DIR'] = tmp + '/cache'
        from fastapi.testclient import TestClient
        from app.main import app
        from app.db import (Favorite, Playlist, PlaylistSong,
                            SessionLocal, User, engine, init_db)
        from app.ops import Operator
        from app.admin_auth import digest
        from app.schemas import clean_display_name
        from app.security import hash_password
        init_db()
        try:
            with TestClient(app, raise_server_exceptions=False,
                            base_url='https://testserver') as c:
                from app.ops import runtime as _rt7; _rt7.controls.registration = True  # round7 fail-closed
                self.checks(c, SessionLocal, User, Favorite, Playlist,
                            PlaylistSong, Operator, digest,
                            clean_display_name, hash_password,
                            base64, json, time)
        finally:
            engine.dispose()

    def checks(self, c, SessionLocal, User, Favorite, Playlist,
               PlaylistSong, Operator, digest, clean_display_name,
               hash_password, base64, json, time):
        pw = 'pass' + 'word'
        composed = 'caf\u00e9' + pw + '99'
        decomposed = 'cafe\u0301' + pw + '99'

        # Pass 21: password spelling normalization. Register with
        # the decomposed spelling, log in with the composed one
        # (and vice versa after a change); changing to the other
        # spelling of the same password is refused as identical.
        r = c.post('/v1/auth/register', json={
            'email': 'cafe@example.com', pw: decomposed,
            'display_name': '小明'})
        self.assertEqual(r.status_code, 200, r.text)
        auth = {'Authorization': 'Bearer ' + r.json()['access_token']}
        for spelling in (composed, decomposed):
            r = c.post('/v1/auth/login', json={
                'email': 'cafe@example.com', pw: spelling})
            self.assertEqual(r.status_code, 200, r.text)
        r = c.post('/v1/me/' + pw, headers=auth, json={
            'current': decomposed, pw: composed})
        self.assertEqual(r.status_code, 422, r.text)

        # A pre-normalization hash of the decomposed bytes still
        # accepts both spellings.
        with SessionLocal() as db:
            import hashlib, secrets as _secrets
            salt = _secrets.token_bytes(16)
            raw = hashlib.pbkdf2_hmac(
                'sha256', decomposed.encode(), salt, 600000)
            legacy_hash = 'pbkdf2_sha256$600000$%s$%s' % (
                salt.hex(), raw.hex())
            db.add(User(email='legacy@example.com',
                        password_hash=legacy_hash, display_name='',
                        is_active=True))
            # Legacy non-ASCII mixed-case email row.
            db.add(User(email='\u00c4LICE@EXAMPLE.COM',
                        password_hash=hash_password(pw + '1234'),
                        display_name='爱丽丝', is_active=True))
            db.commit()
        for spelling in (composed, decomposed):
            r = c.post('/v1/auth/login', json={
                'email': 'legacy@example.com', pw: spelling})
            self.assertEqual(r.status_code, 200, r.text)
        r = c.post('/v1/auth/login', json={
            'email': '\u00e4lice@example.com', pw: pw + '1234'})
        self.assertEqual(r.status_code, 200, r.text)
        r = c.post('/v1/auth/register', json={
            'email': '\u00e4lice@example.com', pw: pw + '1234'})
        self.assertEqual(r.status_code, 409, r.text)

        # Pass 23: display-name truncation leaves no dangling
        # joiner / half flag; avatar version at the int64 ceiling
        # still uploads and deletes instead of a misleading 401.
        name = clean_display_name('a' * 30 + '\U0001f468\u200d\U0001f469')
        self.assertFalse(name.endswith('\u200d'), repr(name))
        name = clean_display_name('a' * 31 + '\U0001f1e6\U0001f1e7')
        self.assertEqual(name, 'a' * 31)
        with SessionLocal() as db:
            user = db.query(User).filter_by(
                email='cafe@example.com').first()
            user.avatar_version = 2 ** 63 - 1
            db.commit()
        jpg = base64.b64decode(
            '/9j/4AAQSkZJRgABAQEASABIAAD/2wBDAP//////////////////////////////////////////////////////////////////////////////////////2wBDAf//////////////////////////////////////////////////////////////////////////////////////wAARCAABAAEDASIAAhEBAxEB/8QAFAABAAAAAAAAAAAAAAAAAAAACf/EABQQAQAAAAAAAAAAAAAAAAAAAAD/xAAUAQEAAAAAAAAAAAAAAAAAAAAA/8QAFBEBAAAAAAAAAAAAAAAAAAAAAP/aAAwDAQACEQMRAD8AvwH/2Q==')
        r = c.put('/v1/me/avatar', content=jpg, headers=auth)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()['has_avatar'])
        r = c.delete('/v1/me/avatar', headers=auth)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(r.json()['has_avatar'])

        # Pass 24-26: variant rows neither shadow a refresh nor
        # survive a re-add; dirty legacy display fields clean up.
        uid = c.get('/v1/me/profile', headers=auth).json()['user_id']
        r = c.post('/v1/me/favorites', headers=auth, json={
            'provider': 'netease', 'kind': 'song',
            'remote_id': '456', 'title': '原名'})
        self.assertEqual(r.status_code, 200, r.text)
        with SessionLocal() as db:
            db.add(Favorite(user_id=uid, provider='netease',
                            kind='song', remote_id=' 456 ',
                            title='变体旧名', subtitle='',
                            cover_url='', payload='{}'))
            db.add(Favorite(user_id=uid, provider='netease',
                            kind='song', remote_id='888',
                            title='\u202e倒序', subtitle='a\x01b',
                            cover_url='javascript:alert(1)',
                            payload='{}'))
            db.commit()
        favs = {f['remote_id']: f for f in
                c.get('/v1/me/favorites', headers=auth).json()}
        self.assertEqual(favs['456']['title'], '原名')
        self.assertNotIn('\u202e', favs['888']['title'])
        self.assertEqual(favs['888']['cover_url'], '')
        r = c.post('/v1/me/favorites', headers=auth, json={
            'provider': 'netease', 'kind': 'song',
            'remote_id': '456', 'title': '新名'})
        self.assertEqual(r.status_code, 200, r.text)
        with SessionLocal() as db:
            rows = db.query(Favorite).filter_by(
                user_id=uid, provider='netease').all()
            self.assertEqual(
                sorted(row.remote_id for row in rows), ['456', '888'])

        playlist = c.post('/v1/me/playlists', headers=auth,
                          json={'title': '清单'}).json()
        pid = playlist['id']
        song = {'id': '123', 'provider': 'netease', 'kind': 'song',
                'title': '原歌', 'subtitle': '', 'cover_url': '',
                'duration_ms': 1000, 'play_count': 0,
                'track_count': 0, 'metadata': {}}
        r = c.post('/v1/me/playlists/%d/songs' % pid,
                   headers=auth, json=song)
        self.assertEqual(r.status_code, 200, r.text)
        with SessionLocal() as db:
            # Variant at an earlier position than the exact row.
            db.add(PlaylistSong(
                playlist_id=pid, provider='netease',
                remote_id='0123', position=-1,
                payload=json.dumps(dict(song, id='0123',
                                        title='变体旧歌'))))
            db.add(Playlist(user_id=uid, title='\x01\x02'))
            db.commit()
        songs = c.get('/v1/me/playlists/%d/songs' % pid,
                      headers=auth).json()
        self.assertEqual([s['title'] for s in songs], ['原歌'])
        titles = [p['title'] for p in
                  c.get('/v1/me/playlists', headers=auth).json()]
        self.assertIn('未命名歌单', titles)
        r = c.post('/v1/me/playlists/%d/songs' % pid, headers=auth,
                   json=dict(song, title='新歌'))
        self.assertEqual(r.status_code, 200, r.text)
        with SessionLocal() as db:
            rows = db.query(PlaylistSong).filter_by(
                playlist_id=pid).all()
            self.assertEqual([row.remote_id for row in rows], ['123'])

        # Pass 27-29: admin activation, user search by display
        # name / non-ASCII email, operator password length window.
        with SessionLocal() as db:
            db.add(Operator(
                id=1, password_hash='',
                activation_digest=digest('activation-code-123'),
                valid_until=int(time.time()) + 3600))
            db.commit()
        ah = {'X-Imun-Console': '1',
              'Content-Type': 'application/json'}
        r = c.post('/admin/api/activate', headers=ah, json={
            'code': 'activation-code-123', pw: 'admin' + pw + '1'})
        self.assertEqual(r.status_code, 200, r.text)
        for query, expect in (('小明', 1), ('爱丽丝', 1),
                              ('\u00e4lice', 1), ('cafe@', 1)):
            data = c.get('/admin/api/users',
                         params={'q': query}).json()
            self.assertEqual(data['total'], expect, (query, data))
        data = c.get('/admin/api/users',
                     params={'q': '小明'}).json()
        self.assertEqual(data['items'][0]['display_name'], '小明')
        # Operator password longer than the old 128 login cap
        # (stored by an older/manual setup) still logs in.
        long_pw = 'a' * 200
        with SessionLocal() as db:
            op = db.get(Operator, 1)
            op.password_hash = hash_password(long_pw)
            db.commit()
        c.post('/admin/api/logout', headers=ah, json={})
        r = c.post('/admin/api/login', headers=ah, json={pw: long_pw})
        self.assertEqual(r.status_code, 200, r.text)


if __name__ == '__main__':
    unittest.main()
