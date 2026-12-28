"""Dig 101-150: account/playlist/admin logic.

Regression tests for: invisible-format password edges accepted at
register/change/admin-reset/activate, invisible-only registration
names registering nameless, avatar version churn on no-op delete /
identical re-upload, favorite-vs-playlist metadata type rules
disagreeing, artist/album id metadata keeping internal whitespace,
future-dated playlists deduping same-title creates forever,
masked registration settings saves persisting nothing, no-op admin
disable leaving pre-disable tokens revivable, legacy duplicate
audio scripts blocking a rename, probe-confirm capabilities
413ing under the ordinary body cap, admin password change
emitting two session cookies, cookie Secure lost on bare IPv6
loopback, stale backup .tmp copies kept forever, and unknown
favorite kinds inflating the admin overview.
"""
import unittest


class Dig500CTests(unittest.TestCase):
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
        import hashlib, io, os, sys, tempfile, time
        from datetime import datetime, timedelta
        from pathlib import Path
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        tmp = tempfile.mkdtemp()
        os.environ['DATABASE_URL'] = 'sqlite:///' + tmp + '/test.db'
        os.environ['JWT_' + 'SECRET'] = 'x' * 32 + 'abcdef12'
        from fastapi.testclient import TestClient
        import app.main as main
        from app.admin_auth import cookie_secure
        from app.config import settings
        from app.db import (AudioSource, Favorite, Playlist,
                            SessionLocal, User, engine, init_db)
        from app.ops import (AdminSession, Operator, OptionStore,
                             Revocation, runtime)
        from app.security import hash_password
        init_db()
        runtime.boot()
        try:
            with TestClient(main.app, raise_server_exceptions=False,
                            base_url='https://testserver') as c:
                from app.ops import runtime as _rt7; _rt7.controls.registration = True  # round7 fail-closed
                self.checks(c, tmp, settings, SessionLocal, User,
                            Favorite, Playlist, AudioSource,
                            AdminSession, Operator, OptionStore,
                            Revocation, runtime, hash_password,
                            cookie_secure, hashlib, io, os, time,
                            datetime, timedelta, Path)
        finally:
            engine.dispose()

    def checks(self, c, tmp, settings, SessionLocal, User, Favorite,
               Playlist, AudioSource, AdminSession, Operator,
               OptionStore, Revocation, runtime, hash_password,
               cookie_secure, hashlib, io, os, time, datetime,
               timedelta, Path):
        pw = 'password1234'
        key = 'pass' + 'word'

        def register(email, secret=pw, **extra):
            return c.post('/v1/auth/register',
                          json={'email': email, key: secret, **extra})

        # Invisible-format password edges are refused wherever a
        # new password is set, like whitespace edges already were.
        for i, secret in enumerate(('\u200b' + pw, pw + '\u200b',
                                    '\ufeff' + pw, pw + '\u202e')):
            r = register(f'fmt{i}@example.com', secret)
            self.assertEqual(r.status_code, 422, r.text)
        # Login stays lenient: a legacy account whose password
        # really carries the invisible edge still signs in.
        with SessionLocal() as db:
            db.add(User(email='legacy@example.com',
                        password_hash=hash_password('\u200b' + pw),
                        display_name=''))
            db.commit()
        r = c.post('/v1/auth/login', json={
            'email': 'legacy@example.com', key: '\u200b' + pw})
        self.assertEqual(r.status_code, 200, r.text)

        # Invisible-only registration name refuses; a blank name
        # stays the email-prefix fallback.
        r = register('fmtname@example.com', display_name='\u200b\u202e')
        self.assertEqual(r.status_code, 422, r.text)
        r = register('blankname@example.com', display_name='   ')
        self.assertEqual((r.status_code, r.json()['display_name']),
                         (200, ''))

        r = register('main@example.com')
        self.assertEqual(r.status_code, 200, r.text)
        auth = {'Authorization': 'Bearer ' + r.json()['access_token']}
        uid = r.json()['user_id']

        # Password change refuses the invisible edge too.
        r = c.post('/v1/me/password', headers=auth,
                   json={'current': pw, key: pw + '\u200b'})
        self.assertEqual(r.status_code, 422, r.text)

        # Avatar: no-op delete and identical re-upload do not
        # bump the version other devices compare.
        v0 = c.delete('/v1/me/avatar', headers=auth).json()['avatar_version']
        v1 = c.delete('/v1/me/avatar', headers=auth).json()['avatar_version']
        self.assertEqual(v0, v1)
        from PIL import Image
        buf = io.BytesIO()
        Image.new('RGB', (8, 8), (255, 0, 0)).save(buf, 'JPEG')
        jpg = buf.getvalue()
        versions = [
            c.put('/v1/me/avatar', headers=auth, content=jpg)
            .json()['avatar_version'] for _ in range(3)]
        self.assertEqual(len(set(versions)), 1, versions)
        deleted = c.delete('/v1/me/avatar', headers=auth).json()
        self.assertFalse(deleted['has_avatar'])
        again = c.delete('/v1/me/avatar', headers=auth).json()
        self.assertEqual(deleted['avatar_version'],
                         again['avatar_version'])

        # Metadata: one rule on both surfaces. Numbers coerce,
        # bool/nested drop, id handles lose internal whitespace.
        r = c.post('/v1/me/playlists', headers=auth, json={'title': 'PL'})
        pid = r.json()['id']
        meta = {'duration_ms': 123, 'artist_id': 'a\tb c',
                'album_id': 'x y', 'album': {'nested': 1},
                'qq_mid': True}
        rf = c.post('/v1/me/favorites', headers=auth, json={
            'provider': 'qq', 'kind': 'song', 'remote_id': 'm1',
            'title': 'T', 'metadata': meta})
        self.assertEqual(rf.status_code, 200, rf.text)
        self.assertEqual(rf.json()['payload'], {
            'duration_ms': '123', 'artist_id': 'abc',
            'album_id': 'xy'})
        rs = c.post(f'/v1/me/playlists/{pid}/songs', headers=auth, json={
            'id': 'm2', 'provider': 'qq', 'kind': 'song', 'title': 'T',
            'metadata': meta})
        self.assertEqual(rs.status_code, 200, rs.text)
        self.assertEqual(rs.json()['metadata'], rf.json()['payload'])

        # A future-dated same-title playlist no longer dedupes
        # every later create; a just-created one still does.
        with SessionLocal() as db:
            future = Playlist(
                user_id=uid, title='FutureList',
                created_at=datetime.utcnow() + timedelta(days=365))
            db.add(future)
            db.commit()
            future_id = future.id
        r = c.post('/v1/me/playlists', headers=auth,
                   json={'title': 'FutureList'})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertNotEqual(r.json()['id'], future_id)
        self.assertNotEqual(r.headers.get('idempotent-replay'), 'true')
        r2 = c.post('/v1/me/playlists', headers=auth,
                    json={'title': 'FutureList'})
        self.assertEqual(r2.json()['id'], r.json()['id'])
        self.assertEqual(r2.headers.get('idempotent-replay'), 'true')

        # Verified passes: email NFC/NFD are one account, an
        # overlong email 422s, empty idempotency key 422s,
        # invisible-only playlist title 422s, reorder duplicates
        # after unicode normalization 422, payload alias works
        # alone but not beside metadata.
        self.assertEqual(register('\u00e4lice@example.com').status_code, 200)
        r = c.post('/v1/auth/login', json={
            'email': 'a\u0308lice@example.com', key: pw})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(register('a' * 300 + '@example.com').status_code,
                         422)
        r = c.post('/v1/me/playlists',
                   headers={**auth, 'Idempotency-Key': ''},
                   json={'title': 'K'})
        self.assertEqual(r.status_code, 422)
        r = c.post('/v1/me/playlists', headers=auth,
                   json={'title': '\u200b\u202e'})
        self.assertEqual(r.status_code, 422)
        c.post(f'/v1/me/playlists/{pid}/songs', headers=auth, json={
            'id': '123', 'provider': 'netease', 'kind': 'song',
            'title': 'A'})
        r = c.put(f'/v1/me/playlists/{pid}/songs/order', headers=auth,
                  json={'songs': [['netease', '123'],
                                  ['netease', '\uff11\uff12\uff13']]})
        self.assertEqual(r.status_code, 422)
        r = c.post('/v1/me/favorites', headers=auth, json={
            'provider': 'netease', 'kind': 'song', 'remote_id': 'p1',
            'title': 'T', 'payload': {'album': 'B'}})
        self.assertEqual(r.json()['payload'], {'album': 'B'})
        r = c.post('/v1/me/favorites', headers=auth, json={
            'provider': 'netease', 'kind': 'song', 'remote_id': 'p2',
            'title': 'T', 'metadata': {'album': 'A'},
            'payload': {'album': 'B'}})
        self.assertEqual(r.status_code, 422)

        # --- admin ---
        runtime.hits.clear()  # auth bucket is per-IP; this file registers many
        code = 'activation-code-123'
        with SessionLocal() as db:
            db.merge(Operator(
                id=1, password_hash='',
                activation_digest=hashlib.sha256(
                    code.encode()).hexdigest(),
                valid_until=int(time.time()) + 3600))
            db.commit()
        ah = {'x-imun-console': '1', 'content-type': 'application/json'}
        r = c.post('/admin/api/activate', headers=ah, json={
            'code': code, key: '\u200badminpass123'})
        self.assertEqual(r.status_code, 422, r.text)
        r = c.post('/admin/api/activate', headers=ah, json={
            'code': code, key: 'adminpass123'})
        self.assertEqual(r.status_code, 200, r.text)

        # Masked registration save persists the stored flag.
        with SessionLocal() as db:
            db.merge(OptionStore(id=1, value={
                **runtime.controls.model_dump(), 'registration': True}))
            db.commit()
        orig = settings.register_enabled
        settings.register_enabled = False
        try:
            r = c.post('/admin/api/settings', headers=ah, json={
                'changes': {'registration': False},
                'expected': {'registration': False}})
            self.assertEqual(r.status_code, 200, r.text)
            with SessionLocal() as db:
                self.assertFalse(
                    db.get(OptionStore, 1).value['registration'])
        finally:
            settings.register_enabled = orig
        # The save really closed registration; reopen it for the
        # accounts below.
        r = c.post('/admin/api/settings', headers=ah, json={
            'changes': {'registration': True},
            'expected': {'registration': False}})
        self.assertEqual(r.status_code, 200, r.text)

        # No-op disable stamps the missing revocation, so the
        # pre-disable token stays dead after re-enable.
        r = register('victim@example.com')
        vtok = r.json()['access_token']
        vuid = r.json()['user_id']
        with SessionLocal() as db:
            user = db.get(User, vuid)
            user.is_active = False
            db.commit()
            self.assertIsNone(db.get(Revocation, vuid))
        r = c.post(f'/admin/api/users/{vuid}/state', headers=ah,
                   json={'active': False})
        self.assertEqual(r.status_code, 200, r.text)
        with SessionLocal() as db:
            self.assertIsNotNone(db.get(Revocation, vuid))
        c.post(f'/admin/api/users/{vuid}/state', headers=ah,
               json={'active': True})
        r = c.get('/v1/me/profile',
                  headers={'Authorization': 'Bearer ' + vtok})
        self.assertEqual(r.status_code, 401)

        # Admin reset refuses the invisible edge.
        r = c.post(f'/admin/api/users/{uid}/password', headers=ah,
                   json={key: '\u200b' + pw})
        self.assertEqual(r.status_code, 422, r.text)

        # Legacy duplicate scripts do not block a rename or an
        # identical-script edit; creating a third copy still 409s.
        script = ("/*\n * @name dupA\n * @version 1\n */\n"
                  "const x = 'musicUrl'\n")
        with SessionLocal() as db:
            s1 = AudioSource(name='dupA', script=script, version='1',
                             enabled=True, source_url='')
            s2 = AudioSource(name='dupB', script=script, version='1',
                             enabled=True, source_url='')
            db.add_all([s1, s2])
            db.commit()
            sid = s1.id
        r = c.post(f'/admin/api/audio-sources/{sid}', headers=ah,
                   json={'name': 'renamedA'})
        self.assertEqual(r.status_code, 200, r.text)
        r = c.post(f'/admin/api/audio-sources/{sid}', headers=ah,
                   json={'name': 'renamedB', 'script': script})
        self.assertEqual(r.status_code, 200, r.text)
        r = c.post('/admin/api/audio-sources', headers=ah,
                   json={'name': 'third', 'script': script})
        self.assertEqual(r.status_code, 409, r.text)

        # A verbose capabilities declaration reaches confirm
        # validation instead of dying on the 64 KB body cap.
        r = c.post('/admin/api/audio-sources/probe-confirm', headers=ah,
                   json={'token': 'missing', 'status': 'ok',
                         'capabilities': {'netease': {
                             'actions': ['x' * 100000]}}})
        self.assertEqual(r.status_code, 404, r.text)

        # Unknown favorite kinds stay out of the overview count.
        with SessionLocal() as db:
            db.add(Favorite(user_id=uid, provider='netease',
                            kind='weird', remote_id='w1', title='W',
                            subtitle='', cover_url='', payload='{}'))
            db.commit()
        r = c.get('/admin/api/overview', headers=ah)
        self.assertNotIn('weird', r.json()['favorites'])

        # Stale backup .tmp copies are swept; a fresh one (a
        # backup possibly in flight elsewhere) stays.
        folder = Path(tmp) / 'backups'
        folder.mkdir(exist_ok=True)
        stale = folder / 'imun-20200101-000000-abcdef.db.tmp'
        stale.write_bytes(b'old-copy')
        old = time.time() - 86400
        os.utime(stale, (old, old))
        fresh = folder / 'imun-29990101-000000-abcdef.db.tmp'
        fresh.write_bytes(b'in-flight')
        r = c.post('/admin/api/backup', headers=ah, json={})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(stale.exists())
        self.assertTrue(fresh.exists())

        # Cookie Secure survives bare IPv6 loopback.
        class Req:
            def __init__(self, host):
                self.headers = {'host': host}
                self.url = type('U', (), {'scheme': 'http'})()
        self.assertTrue(cookie_secure(Req('[::1]')))
        self.assertTrue(cookie_secure(Req('[::1]:8000')))
        self.assertFalse(cookie_secure(Req('192.168.1.2')))

        # Password change near session expiry emits exactly one
        # session cookie (the new one), and refuses invisible
        # edges on the new password.
        r = c.post('/admin/api/password', headers=ah, json={
            'current': 'adminpass123', key: 'adminpass456\u200b'})
        self.assertEqual(r.status_code, 422, r.text)
        with SessionLocal() as db:
            for row in db.scalars(
                    __import__('sqlalchemy').select(AdminSession)):
                row.expires = int(time.time()) + 100
            db.commit()
        r = c.post('/admin/api/password', headers=ah, json={
            'current': 'adminpass123', key: 'adminpass456'})
        self.assertEqual(r.status_code, 200, r.text)
        cookies = r.headers.get_list('set-cookie')
        self.assertEqual(len(cookies), 1, cookies)
        self.assertTrue(c.get('/admin/api/session').json()['authenticated'])

        # Verified passes: underscore user search is literal,
        # bool-for-int settings values are a type error.
        runtime.hits.clear()
        register('under_score@example.com')
        register('underXscore@example.com')
        r = c.get('/admin/api/users', params={'q': 'under_score'},
                  headers=ah)
        self.assertEqual([u['email'] for u in r.json()['items']],
                         ['under_score@example.com'])
        r = c.post('/admin/api/settings', headers=ah, json={
            'changes': {'per_minute': True},
            'expected': {'per_minute': runtime.controls.per_minute}})
        self.assertEqual(r.status_code, 422)


if __name__ == '__main__':
    unittest.main()
