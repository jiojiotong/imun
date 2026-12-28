"""Deep audit passes 31-35 regressions (2026-12-19).

Measured before fixing, in isolated probes:
- 31: playlist song duration_ms=true stored as 1ms (bool is int).
- 32: a legacy favorite payload with numeric/nested values was
  returned verbatim, failing the client's [String:String] decode
  for the whole favorites list; the client precheck also let QQ
  playlist/radio favorites through to a server 422.
- 33: concurrent password changes all returned 200 while only the
  last hash survived (other new passwords/tokens dead on arrival);
  a legacy short-password account could not log in at all
  (login shared registration's 10-char minimum).
- 34: anonymous cache-stream sig with non-ASCII characters 500'd
  (compare_digest str TypeError) instead of 404ing.
- 35: admin user/source toggles and source edit/delete had no
  optimistic lock (stale window silently overwrote); a no-op
  settings save bumped the catalog version and cleared the cache;
  an expired licensed export trapped the provider on (pausing
  409'd); concurrent backups all passed the once-a-minute check.
"""
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import unittest


class DeepAudit3135Tests(unittest.TestCase):
    def test_isolated(self):
        with tempfile.TemporaryDirectory() as root:
            subprocess.run(
                [sys.executable, '-B', str(Path(__file__).resolve())],
                check=True, cwd=Path(__file__).resolve().parents[1],
                env={**os.environ,
                     'DATABASE_URL': f'sqlite:///{root}/t.db',
                     'JWT_SECRET': secrets.token_urlsafe(44),
                     'TEST_3135_DIR': root})


def exercise():
    import json
    import threading
    import time

    from fastapi.testclient import TestClient

    from app.db import AudioSource, Favorite, SessionLocal, User
    from app.main import app
    from app.ops import Controls, Operator, OptionStore, runtime
    from app.admin_auth import digest as admin_digest
    from app.security import hash_password

    def fresh_buckets():
        # Rate limits are covered elsewhere; this file spends many
        # auth calls from one test IP inside a minute.
        runtime.hits.clear()

    pw = secrets.token_urlsafe(20)
    with TestClient(app, base_url='https://testserver',
                    raise_server_exceptions=False) as c:
        from app.ops import runtime as _rt7; _rt7.controls.registration = True  # round7 fail-closed
        r = c.post('/v1/auth/register',
                   json={'email': 'a@example.com', 'password': pw})
        assert r.status_code == 200, r.text
        uid = r.json()['user_id']
        A = {'Authorization': 'Bearer ' + r.json()['access_token']}

        # --- 32: favorites matrix, every provider x kind ---
        for provider in ('netease', 'qishui', 'qq', 'kugou', 'bodian'):
            for kind in ('song', 'playlist', 'album', 'artist', 'radio'):
                rr = c.post('/v1/me/favorites', headers=A, json={
                    'provider': provider, 'kind': kind,
                    'remote_id': 'x1', 'title': 't'})
                want = 200 if (provider in ('netease', 'qishui')
                               or kind == 'song') else 422
                assert rr.status_code == want, (provider, kind, rr.text)
        # Legacy payload rows sanitize on read and on refresh-merge.
        with SessionLocal() as db:
            db.add(Favorite(
                user_id=uid, provider='netease', kind='song',
                remote_id='legacy1', title='old',
                payload=json.dumps({'duration_ms': 123000,
                                    'nested': {'a': 1},
                                    'flag': True, 'artist': '甲'})))
            db.commit()
        rows = c.get('/v1/me/favorites', headers=A).json()
        legacy = next(x for x in rows if x['remote_id'] == 'legacy1')
        assert legacy['payload'] == {'duration_ms': '123000',
                                     'artist': '甲'}, legacy
        assert all(isinstance(v, str)
                   for x in rows for v in x['payload'].values())
        rr = c.post('/v1/me/favorites', headers=A, json={
            'provider': 'netease', 'kind': 'song',
            'remote_id': 'legacy1', 'title': 'new',
            'metadata': {'album': '乙'}})
        assert rr.json()['payload'] == {
            'duration_ms': '123000', 'artist': '甲', 'album': '乙'}

        # --- 31: playlist validation + mixed concurrent ops ---
        pl = c.post('/v1/me/playlists',
                    headers={**A, 'Idempotency-Key': 'p31'},
                    json={'title': '单'}).json()
        songs = f"/v1/me/playlists/{pl['id']}/songs"
        assert c.post(songs, headers=A, json={
            'id': 'b1', 'provider': 'netease', 'kind': 'song',
            'title': 'b', 'duration_ms': True}).status_code == 422
        assert c.put(songs + '/order', headers=A, json={
            'songs': [['NetEase', '1']]}).status_code == 422
        for i in range(6):
            assert c.post(songs, headers=A, json={
                'id': str(i), 'provider': 'netease', 'kind': 'song',
                'title': f's{i}'}).status_code == 200
        codes = []

        def call(fn):
            with TestClient(app, base_url='https://testserver',
                            raise_server_exceptions=False) as cc:
                codes.append(fn(cc).status_code)

        ops = [
            lambda cc: cc.put(
                songs + '/order', headers=A,
                json={'songs': [['netease', str(i)]
                                for i in reversed(range(6))]}),
            lambda cc: cc.delete(
                songs, headers=A,
                params={'provider': 'netease', 'remote_id': '3'}),
            lambda cc: cc.post(
                songs, headers=A,
                json={'id': '99', 'provider': 'qq', 'kind': 'song',
                      'title': 'new'}),
        ]
        threads = [threading.Thread(target=call, args=(op,))
                   for op in ops]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert sorted(codes) == [200, 200, 204], codes
        rows = c.get(songs, headers=A).json()
        ids = [x['id'] for x in rows]
        assert len(ids) == len(set(ids)) == 6, ids
        assert '3' not in ids and '99' in ids

        # --- 34: permission boundary per surface ---
        with SessionLocal() as db:
            db.add(AudioSource(name='开', script='x', enabled=True,
                               source_url='https://example.com/a.js'))
            db.add(AudioSource(name='关', script='y', enabled=False))
            db.commit()
        mine = c.get('/v1/me/audio-sources', headers=A)
        assert mine.status_code == 200
        assert [x['name'] for x in mine.json()] == ['开']
        assert all('script' not in x and 'source_url' not in x
                   for x in mine.json())
        for method, path in (
                ('GET', '/v1/me/favorites'), ('GET', '/v1/me/playlists'),
                ('GET', '/v1/me/audio-sources'),
                ('POST', '/v1/me/resolve'), ('POST', '/v1/me/prefetch'),
                ('POST', '/v1/auth/refresh'), ('POST', '/v1/auth/logout'),
                ('POST', '/v1/me/password'),
                ('GET', '/admin/api/overview'),
                ('GET', '/admin/api/users'),
                ('GET', '/admin/api/audio-sources'),
                ('GET', '/admin/api/logs?kind=events'),
                ('GET', '/admin/api/playback-logs'),
                ('GET', '/admin/api/library'),
                ('GET', '/admin/api/song-cache'),
                ('POST', '/admin/api/settings'),
                ('POST', '/admin/api/backup'),
                ('POST', '/admin/api/cache'),
                ('POST', '/admin/api/users/1/state'),
                ('POST', '/admin/api/users/1/password'),
                ('POST', '/admin/api/audio-sources/1/delete'),
                ('POST', '/admin/api/accounts/netease/logout')):
            rr = c.request(method, path,
                           json={} if method == 'POST' else None)
            # Admin writes without the console header hit the CSRF
            # guard (403) before the session check (401).
            want = (401, 403) if path.startswith('/admin/') else (401,)
            assert rr.status_code in want, (method, path, rr.status_code)
            # A normal user token never opens the admin surface.
            if path.startswith('/admin/'):
                rr = c.request(
                    method, path,
                    headers={**A, 'X-Imun-Console': '1',
                             'Origin': 'https://testserver'},
                    json={} if method == 'POST' else None)
                assert rr.status_code == 401, (method, path,
                                               rr.status_code)
        # Bad cache signatures 404, never 500 -- including non-ASCII.
        for sig in ('', 'zz', 'ééé', 'a' * 64):
            rr = c.get('/v1/me/cache/wy_123_flac_0123456789abcdef.flac',
                       params={'exp': int(time.time()) + 600, 'sig': sig})
            assert rr.status_code == 404, (sig, rr.status_code)

        # --- 33: legacy short password can log in and rotate ---
        with SessionLocal() as db:
            db.add(User(email='legacy@example.com',
                        password_hash=hash_password('short6')))
            db.commit()
        fresh_buckets()
        r = c.post('/v1/auth/login', json={
            'email': 'legacy@example.com', 'password': 'short6'})
        assert r.status_code == 200, r.text
        legacy_auth = {'Authorization': 'Bearer ' + r.json()['access_token']}
        r = c.post('/v1/me/password', headers=legacy_auth, json={
            'current': 'short6', 'password': 'a-new-password-123'})
        assert r.status_code == 200, r.text
        # Registration still enforces the minimum.
        assert c.post('/v1/auth/register', json={
            'email': 'short@example.com',
            'password': 'short6'}).status_code == 422

        # Concurrent password changes: exactly one wins.
        fresh_buckets()
        base = c.post('/v1/auth/login',
                      json={'email': 'a@example.com', 'password': pw})
        assert base.status_code == 200, base.text
        BA = {'Authorization': 'Bearer ' + base.json()['access_token']}
        outs = []
        barrier = threading.Barrier(4)

        def change(n):
            with TestClient(app, base_url='https://testserver',
                            raise_server_exceptions=False) as cc:
                barrier.wait()
                rr = cc.post('/v1/me/password', headers=BA, json={
                    'current': pw, 'password': f'changed-pass-{n}-xyz'})
                outs.append((n, rr.status_code,
                             rr.json().get('access_token')
                             if rr.status_code == 200 else None))

        threads = [threading.Thread(target=change, args=(i,))
                   for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        winners = [o for o in outs if o[1] == 200]
        assert len(winners) == 1, outs
        assert all(o[1] == 403 for o in outs if o[1] != 200), outs
        winner_auth = {'Authorization': 'Bearer ' + winners[0][2]}
        assert c.get('/v1/me/playlists',
                     headers=winner_auth).status_code == 200
        pw = f'changed-pass-{winners[0][0]}-xyz'

        # Concurrent same-second logins all succeed.
        fresh_buckets()
        codes = []
        barrier = threading.Barrier(8)

        def login_thread():
            with TestClient(app, base_url='https://testserver',
                            raise_server_exceptions=False) as cc:
                barrier.wait()
                codes.append(cc.post('/v1/auth/login', json={
                    'email': 'a@example.com',
                    'password': pw}).status_code)

        threads = [threading.Thread(target=login_thread)
                   for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert codes == [200] * 8, codes

        # Refresh racing logout: no live token survives the logout.
        for _ in range(4):
            fresh_buckets()
            r = c.post('/v1/auth/login',
                       json={'email': 'a@example.com', 'password': pw})
            auth = {'Authorization': 'Bearer ' + r.json()['access_token']}
            results = {}
            barrier = threading.Barrier(2)

            def do_refresh():
                with TestClient(app, base_url='https://testserver',
                                raise_server_exceptions=False) as cc:
                    barrier.wait()
                    results['refresh'] = cc.post(
                        '/v1/auth/refresh', headers=auth, json={})

            def do_logout():
                with TestClient(app, base_url='https://testserver',
                                raise_server_exceptions=False) as cc:
                    barrier.wait()
                    results['logout'] = cc.post(
                        '/v1/auth/logout', headers=auth, json={})

            threads = [threading.Thread(target=do_refresh),
                       threading.Thread(target=do_logout)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            assert results['logout'].status_code == 200
            assert c.get('/v1/me/playlists',
                         headers=auth).status_code == 401
            if results['refresh'].status_code == 200:
                renewed = {'Authorization': 'Bearer '
                           + results['refresh'].json()['access_token']}
                assert c.get('/v1/me/playlists',
                             headers=renewed).status_code == 401

        # --- 35: admin optimistic locks / settings / backup ---
        code = secrets.token_urlsafe(24)
        admin_pw = secrets.token_urlsafe(20)
        with SessionLocal() as db:
            db.add(Operator(id=1, password_hash='',
                            activation_digest=admin_digest(code),
                            valid_until=int(time.time()) + 600))
            db.commit()
        H = {'X-Imun-Console': '1', 'Origin': 'https://testserver'}
        assert c.post('/admin/api/activate', headers=H, json={
            'code': code, 'password': admin_pw}).status_code == 200
        # Admin cookie alone never opens user endpoints.
        assert c.get('/v1/me/favorites').status_code == 401

        # Stale user toggle is refused; fresh one works.
        assert c.post('/admin/api/users/1/state', headers=H, json={
            'active': False, 'expected_active': False}).status_code == 409
        assert c.post('/admin/api/users/1/state', headers=H, json={
            'active': False, 'expected_active': True}).status_code == 200
        assert c.post('/admin/api/users/1/state', headers=H, json={
            'active': True, 'expected_active': False}).status_code == 200

        # Settings: no-op save changes nothing (no version bump).
        s = c.get('/admin/api/overview').json()['settings']
        version = runtime.version
        rr = c.post('/admin/api/settings', headers=H, json={
            'expected': {'shelf_seconds': s['shelf_seconds']},
            'changes': {'shelf_seconds': s['shelf_seconds']}})
        assert rr.status_code == 200, rr.text
        assert runtime.version == version

        # Licensed export expired after enabling: pausing still works.
        val = Controls(**{**s, 'netease_licensed': True})
        with SessionLocal() as db:
            db.merge(OptionStore(id=1, value=val.model_dump()))
            db.commit()
        runtime.controls = val
        rr = c.post('/admin/api/settings', headers=H, json={
            'expected': {'netease': True, 'netease_licensed': True},
            'changes': {'netease': False, 'netease_licensed': True}})
        assert rr.status_code == 200, rr.text
        # Turning licensed on while unavailable still refuses.
        rr = c.post('/admin/api/settings', headers=H, json={
            'expected': {'netease': False, 'netease_licensed': True},
            'changes': {'netease': True, 'netease_licensed': True}})
        assert rr.status_code == 409, rr.text
        rr = c.post('/admin/api/settings', headers=H, json={
            'expected': {'netease': False, 'netease_licensed': True},
            'changes': {'netease': True, 'netease_licensed': False}})
        assert rr.status_code == 200, rr.text

        # Source edit/state/delete optimistic locks.
        script = ("/*\n@name LockSrc\n@version 1.0.0\n*/\n"
                  "const {EVENT_NAMES,on}=globalThis.lx;\n"
                  "on(EVENT_NAMES.request,()=>{})")
        src = c.post('/admin/api/audio-sources', headers=H,
                     json={'script': script}).json()
        sid = src['id']
        edited = c.post(f'/admin/api/audio-sources/{sid}', headers=H,
                        json={'name': 'LockSrc',
                              'script': script.replace('1.0.0', '2.0.0'),
                              'enabled': True,
                              'expected_updated_at': src['updated_at']})
        assert edited.status_code == 200, edited.text
        stale = c.post(f'/admin/api/audio-sources/{sid}', headers=H,
                       json={'name': 'LockSrc', 'script': script,
                             'enabled': True,
                             'expected_updated_at': src['updated_at']})
        assert stale.status_code == 409, stale.text
        assert c.post(f'/admin/api/audio-sources/{sid}/state',
                      headers=H, json={
                          'enabled': False,
                          'expected_enabled': False}).status_code == 409
        assert c.post(f'/admin/api/audio-sources/{sid}/state',
                      headers=H, json={
                          'enabled': False,
                          'expected_enabled': True}).status_code == 200
        assert c.post(f'/admin/api/audio-sources/{sid}/delete',
                      headers=H, json={
                          'expected_updated_at': src['updated_at']}
                      ).status_code == 409
        current = next(x for x in
                       c.get('/admin/api/audio-sources').json()
                       if x['id'] == sid)
        assert c.post(f'/admin/api/audio-sources/{sid}/delete',
                      headers=H, json={
                          'expected_updated_at': current['updated_at']}
                      ).status_code == 200

        # Concurrent backups: one wins, the rest hit the throttle.
        codes = []
        barrier = threading.Barrier(4)

        def backup_thread():
            with TestClient(app, base_url='https://testserver',
                            raise_server_exceptions=False) as cc:
                cc.cookies.update(c.cookies)
                barrier.wait()
                codes.append(cc.post('/admin/api/backup', headers=H,
                                     json={}).status_code)

        threads = [threading.Thread(target=backup_thread)
                   for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert sorted(codes) == [200, 429, 429, 429], codes
    print('deep audit 31-35 tests OK')


if __name__ == '__main__' and 'TEST_3135_DIR' in os.environ:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    exercise()
