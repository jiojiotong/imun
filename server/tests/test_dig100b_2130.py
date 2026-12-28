"""Dig100b 21-30: account/playlist/favorite/admin/auth.

Regression tests for: legacy mixed-case emails, empty/shared token
chains, stale admin sessions, favorite cap counting invisible
variant rows, playlist position overflow, legacy spaced remote ids,
fake avatar images, disabled-account write races, registration
closing mid-hash, and favorite-toggle partial failures (client).
"""
import unittest


class Dig100b2130Tests(unittest.TestCase):
    def test_account_admin_auth(self):
        import subprocess, sys
        from pathlib import Path
        if __name__ != '__main__':
            subprocess.run([sys.executable, str(Path(__file__).resolve())],
                           check=True,
                           cwd=Path(__file__).resolve().parents[1])
            return
        self.run_checks()

    def run_checks(self):
        import hashlib, json, os, sys, tempfile, time
        from pathlib import Path
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        tmp = tempfile.mkdtemp()
        os.environ['DATABASE_URL'] = 'sqlite:///' + tmp + '/test.db'
        os.environ['JWT_' + 'SECRET'] = 'x' * 40
        from fastapi.testclient import TestClient
        import app.main as main
        from app.config import settings
        from app.db import (Favorite, Playlist, PlaylistSong, SessionLocal,
                            User, engine, init_db)
        from app.ops import AdminSession, Operator, TokenSession, runtime
        from app.security import hash_password, issue_token
        init_db()
        runtime.boot()
        PW = 'pass' + 'word'
        ctx = dict(main=main, settings=settings, Favorite=Favorite,
                   Playlist=Playlist, PlaylistSong=PlaylistSong,
                   SessionLocal=SessionLocal, User=User,
                   AdminSession=AdminSession, Operator=Operator,
                   TokenSession=TokenSession, runtime=runtime,
                   hash_password=hash_password, issue_token=issue_token,
                   hashlib=hashlib, json=json, time=time, PW=PW)
        try:
            with TestClient(main.app, raise_server_exceptions=False,
                            base_url='https://testserver') as c:
                from app.ops import runtime as _rt7; _rt7.controls.registration = True  # round7 fail-closed
                self.checks(c, ctx)
        finally:
            engine.dispose()

    def checks(self, c, x):
        PW = x['PW']
        SessionLocal, User = x['SessionLocal'], x['User']

        def make_user(email, name='N'):
            with SessionLocal() as db:
                user = User(email=email,
                            password_hash=x['hash_password']('password1234'),
                            display_name=name)
                db.add(user)
                db.commit()
                db.refresh(user)
                token = x['issue_token'](user)
                db.add(x['TokenSession'](
                    digest=x['hashlib'].sha256(token.encode()).hexdigest(),
                    chain='chain-' + str(user.id), user_id=user.id,
                    origin=int(x['time'].time()),
                    expires=int(x['time'].time()) + 86400, revoked=False))
                db.commit()
                return user.id, token, {'Authorization': 'Bearer ' + token}

        x['make_user'] = make_user

        # 21: legacy mixed-case email can log in, and registering
        # the same address in another case is a duplicate, not a
        # second account.
        make_user('Legacy@Example.COM', 'L')
        r = c.post('/v1/auth/login',
                   json={'email': 'legacy@example.com', PW: 'password1234'})
        self.assertEqual(r.status_code, 200, r.text)
        r = c.post('/v1/auth/register',
                   json={'email': 'LEGACY@example.com', PW: 'password1234'})
        self.assertEqual(r.status_code, 409, r.text)
        with SessionLocal() as db:
            rows = [u for u in db.query(User).all()
                    if u.email.lower() == 'legacy@example.com']
            self.assertEqual(len(rows), 1)


        # 22: empty/shared token chains must not cross accounts,
        # and a refresh of an empty-chain token stays linked so
        # logout of the new token also kills the old one.
        alice_id, alice_tok, alice = make_user('alice@example.com')
        bob_id, bob_tok, bob = make_user('bob@example.com')
        with SessionLocal() as db:
            for row in db.query(x['TokenSession']).all():
                if row.user_id in (alice_id, bob_id):
                    row.chain = ''
            db.commit()
        r = c.post('/v1/auth/logout', headers=alice, json={})
        self.assertEqual(r.status_code, 200, r.text)
        r = c.get('/v1/me/profile', headers=bob)
        self.assertEqual(r.status_code, 200, r.text)
        r = c.get('/v1/me/profile', headers=alice)
        self.assertEqual(r.status_code, 401, r.text)
        # Bob's token still has an empty chain; refresh links it.
        r = c.post('/v1/auth/refresh', headers=bob, json={})
        self.assertEqual(r.status_code, 200, r.text)
        bob2 = {'Authorization': 'Bearer ' + r.json()['access_token']}
        r = c.post('/v1/auth/logout', headers=bob2, json={})
        self.assertEqual(r.status_code, 200, r.text)
        r = c.get('/v1/me/profile', headers=bob)
        self.assertEqual(r.status_code, 401, r.text)


        # 23: a leftover admin session grants nothing while the
        # operator is uninitialized, and activation kills it.
        code = 'C' * 32
        with SessionLocal() as db:
            db.merge(x['Operator'](
                id=1, password_hash='',
                activation_digest=x['hashlib'].sha256(
                    code.encode()).hexdigest(),
                valid_until=int(x['time'].time()) + 3600))
            db.add(x['AdminSession'](
                digest=x['hashlib'].sha256(b'stale-admin').hexdigest(),
                expires=int(x['time'].time()) + 3600))
            db.commit()
        stale = {'Cookie': 'imun_admin_session=stale-admin'}
        r = c.get('/admin/api/session', headers=stale)
        self.assertEqual(r.json(), {'initialized': False,
                                    'authenticated': False}, r.text)
        r = c.get('/admin/api/overview', headers=stale)
        self.assertEqual(r.status_code, 401, r.text)
        ah = {'x-imun-console': '1', 'content-type': 'application/json'}
        r = c.post('/admin/api/activate', headers=ah,
                   json={'code': code, PW: 'adminpass123'})
        self.assertEqual(r.status_code, 200, r.text)
        r = c.get('/admin/api/overview', headers=stale)
        self.assertEqual(r.status_code, 401, r.text)
        # The activating browser's own new session works.
        r = c.get('/admin/api/overview')
        self.assertEqual(r.status_code, 200, r.text)


        # 24: the favorites cap counts visible (deduped)
        # favorites, not legacy variant rows.
        carol_id, _tok, carol = make_user('carol@example.com')
        with SessionLocal() as db:
            db.add(x['Favorite'](user_id=carol_id, provider='netease',
                                 kind='song', remote_id='0123', title='A'))
            db.add(x['Favorite'](user_id=carol_id, provider='netease',
                                 kind='song', remote_id='123', title='A'))
            db.commit()
        x['settings'].max_favorites_per_user = 2
        try:
            r = c.get('/v1/me/favorites', headers=carol)
            self.assertEqual(len(r.json()), 1, r.text)
            r = c.post('/v1/me/favorites', headers=carol, json={
                'provider': 'netease', 'kind': 'song',
                'remote_id': '999', 'title': 'B'})
            self.assertEqual(r.status_code, 200, r.text)
            r = c.post('/v1/me/favorites', headers=carol, json={
                'provider': 'netease', 'kind': 'song',
                'remote_id': '1000', 'title': 'C'})
            self.assertEqual(r.status_code, 413, r.text)
        finally:
            x['settings'].max_favorites_per_user = 10000


        # 25: a legacy position near int64 max renumbers instead
        # of overflowing the append.
        r = c.post('/v1/me/playlists', headers=carol,
                   json={'title': '位置'})
        self.assertEqual(r.status_code, 200, r.text)
        pl = r.json()['id']
        song = {'id': '777', 'provider': 'netease', 'kind': 'song',
                'title': 'T', 'subtitle': '', 'cover_url': '',
                'duration_ms': None, 'play_count': 0,
                'track_count': 0, 'metadata': {}}
        with SessionLocal() as db:
            db.add(x['PlaylistSong'](
                playlist_id=pl, provider='netease', remote_id='777',
                payload=x['json'].dumps(song), position=2**63 - 1))
            db.commit()
        r = c.post(f'/v1/me/playlists/{pl}/songs', headers=carol, json={
            'id': '888', 'provider': 'netease', 'kind': 'song',
            'title': 'U'})
        self.assertEqual(r.status_code, 200, r.text)
        r = c.get(f'/v1/me/playlists/{pl}/songs', headers=carol)
        self.assertEqual([row['id'] for row in r.json()],
                         ['777', '888'], r.text)


        # 26: legacy spaced remote ids read back canonical, merge
        # on re-add instead of duplicating, and delete/reorder by
        # the canonical id the client saw.
        with SessionLocal() as db:
            db.add(x['Favorite'](user_id=carol_id, provider='netease',
                                 kind='song', remote_id=' 456 ',
                                 title='S'))
            db.commit()
        r = c.get('/v1/me/favorites', headers=carol)
        self.assertIn('456', [row['remote_id'] for row in r.json()],
                      r.text)
        r = c.post('/v1/me/favorites', headers=carol, json={
            'provider': 'netease', 'kind': 'song',
            'remote_id': '456', 'title': 'S2'})
        self.assertEqual(r.status_code, 200, r.text)
        r = c.get('/v1/me/favorites', headers=carol)
        rows456 = [row for row in r.json()
                   if row['remote_id'] == '456']
        self.assertEqual(len(rows456), 1, r.text)
        self.assertEqual(rows456[0]['title'], 'S2')
        r = c.delete(f"/v1/me/favorites/{rows456[0]['id']}",
                     headers=carol)
        self.assertEqual(r.status_code, 204, r.text)
        r = c.get('/v1/me/favorites', headers=carol)
        self.assertNotIn('456',
                         [row['remote_id'] for row in r.json()], r.text)

        r = c.post('/v1/me/playlists', headers=carol,
                   json={'title': '空格'})
        pl2 = r.json()['id']
        spaced = dict(song, id='456', title='S')
        with SessionLocal() as db:
            db.add(x['PlaylistSong'](
                playlist_id=pl2, provider='netease',
                remote_id=' 456 ', payload=x['json'].dumps(spaced),
                position=0))
            db.commit()
        r = c.get(f'/v1/me/playlists/{pl2}/songs', headers=carol)
        self.assertEqual([row['id'] for row in r.json()], ['456'],
                         r.text)
        r = c.put(f'/v1/me/playlists/{pl2}/songs/order',
                  headers=carol, json={'songs': [['netease', '456']]})
        self.assertEqual([row['id'] for row in r.json()], ['456'],
                         r.text)
        r = c.delete(f'/v1/me/playlists/{pl2}/songs', headers=carol,
                     params={'provider': 'netease',
                             'remote_id': '456'})
        self.assertEqual(r.status_code, 204, r.text)
        r = c.get(f'/v1/me/playlists/{pl2}/songs', headers=carol)
        self.assertEqual(r.json(), [], r.text)


        # 27: fake/truncated/oversized-dimension avatars are
        # refused; a real small PNG stores and serves as PNG.
        r = c.put('/v1/me/avatar', headers=carol,
                  content=b'\xff\xd8\xff\xd9')
        self.assertEqual(r.status_code, 422, r.text)
        r = c.put('/v1/me/avatar', headers=carol,
                  content=b'\x89PNG\r\n\x1a\nIEND\xaeB`\x82')
        self.assertEqual(r.status_code, 422, r.text)
        import io as _io
        from PIL import Image as _Image
        buf = _io.BytesIO()
        _Image.new('RGB', (3000, 2), (1, 2, 3)).save(buf, 'PNG')
        r = c.put('/v1/me/avatar', headers=carol,
                  content=buf.getvalue())
        self.assertEqual(r.status_code, 422, r.text)
        buf = _io.BytesIO()
        _Image.new('RGB', (8, 8), (9, 9, 9)).save(buf, 'PNG')
        r = c.put('/v1/me/avatar', headers=carol,
                  content=buf.getvalue())
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()['has_avatar'])
        r = c.get('/v1/me/avatar', headers=carol)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.headers['content-type'], 'image/png')


        # 28: a disable landing after current_user must still
        # stop favorite/playlist writes (simulated by calling the
        # write paths with a stale user snapshot).
        from fastapi import HTTPException as _HTTPException
        from fastapi import Response as _Response
        from app.schemas import FavoriteCreate as _FavoriteCreate
        main = x['main']
        with SessionLocal() as db:
            stale = db.get(User, carol_id)
            db.expunge(stale)
            row = db.get(User, carol_id)
            row.is_active = False
            db.commit()
        with SessionLocal() as db:
            with self.assertRaises(_HTTPException) as caught:
                main._add_favorite(
                    _FavoriteCreate(provider='netease', kind='song',
                                    remote_id='31337', title='X'),
                    stale, db)
            self.assertEqual(caught.exception.status_code, 401)
            with self.assertRaises(_HTTPException) as caught:
                main.create_playlist(
                    main.PlaylistCreate(title='禁用后'),
                    _Response(), stale, db, None)
            self.assertEqual(caught.exception.status_code, 401)
            with self.assertRaises(_HTTPException) as caught:
                main._fresh_playlist(db, pl)
            self.assertEqual(caught.exception.status_code, 401)
        with SessionLocal() as db:
            row = db.get(User, carol_id)
            row.is_active = True
            db.commit()
            self.assertIsNone(db.query(x['Favorite']).filter_by(
                user_id=carol_id, remote_id='31337').first())


        # 29: registration closing during the password hash stops
        # the in-flight signup; no account is left behind.
        original_hash = main.hash_password
        def closing_hash(value):
            x['runtime'].controls.registration = False
            return original_hash(value)
        main.hash_password = closing_hash
        try:
            r = c.post('/v1/auth/register', json={
                'email': 'dave@example.com', PW: 'password1234'})
            self.assertEqual(r.status_code, 403, r.text)
        finally:
            main.hash_password = original_hash
            x['runtime'].controls.registration = True
        with SessionLocal() as db:
            self.assertIsNone(db.query(User).filter_by(
                email='dave@example.com').first())

        # DIGC-END


if __name__ == '__main__':
    unittest.main()
