"""C-lane hardening: auth caps, body limits, sanitize-then-store,
idempotent playlist create, FK/migrations, redirect credential strip.
Isolated temp SQLite in a subprocess, like test_playback_logs."""
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import unittest


class HardeningTests(unittest.TestCase):
    def test_isolated_hardening(self):
        with tempfile.TemporaryDirectory() as root:
            secret = secrets.token_urlsafe(44)
            subprocess.run(
                [sys.executable, '-B', str(Path(__file__).resolve())],
                check=True, cwd=Path(__file__).resolve().parents[1],
                env={**os.environ,
                     'DATABASE_URL': 'sqlite:///' + root + '/ops.db',
                     'JWT_SECRET': secret, 'TEST_SECRET': secret,
                     'TEST_HARDENING_DIR': root})


def exercise():
    import threading
    import time

    import httpx
    import jwt as pyjwt
    from fastapi.testclient import TestClient
    from sqlalchemy import text
    from sqlalchemy.exc import IntegrityError

    from app import audio_sources
    from app.admin import _store_imported
    from app.db import (Favorite, Playlist, PlaylistSong, SessionLocal,
                        User, engine)
    from app.main import SongCreate, add_playlist_song, app
    from app.admin_auth import digest as admin_digest
    from app.ops import Operator, TokenSession, sanitize_controls

    pw = secrets.token_urlsafe(20)
    with TestClient(app, base_url='https://testserver') as c:
        from app.ops import runtime as _rt7; _rt7.controls.registration = True  # round7 fail-closed
        # healthz really checks the DB.
        health = c.get('/healthz')
        assert health.status_code == 200 and health.json()['database'] == 'ok'

        # 404/405 and validation errors are specific Chinese JSON.
        missing = c.get('/v1/nope')
        assert missing.status_code == 404
        assert '不存在' in missing.json()['detail'], missing.text
        wrong_method = c.get('/v1/auth/login')
        assert wrong_method.status_code == 405
        assert '方法' in wrong_method.json()['detail']
        bad_email = c.post('/v1/auth/register',
                           json={'email': 'nope', 'password': pw})
        assert bad_email.status_code == 422
        assert '邮箱' in bad_email.json()['detail'], bad_email.text

        # Registration refuses leading/trailing/all-space passwords.
        for bad_pw in (' ' + pw, pw + ' ', ' ' * 12):
            r = c.post('/v1/auth/register', json={
                'email': 'space@example.com', 'password': bad_pw})
            assert r.status_code == 422, r.text
            assert '空格' in r.json()['detail']

        account = {'email': 'hard@example.com', 'password': pw}
        user = c.post('/v1/auth/register', json=account).json()
        auth = {'Authorization': 'Bearer ' + user['access_token']}

        # Oversized integer ids: 422/401, never 500.
        huge = 2**63
        assert c.delete(f'/v1/me/favorites/{huge}',
                        headers=auth).status_code == 422
        assert c.get(f'/v1/me/playlists/{huge}/songs',
                     headers=auth).status_code == 422
        forged = pyjwt.encode(
            {'sub': str(huge), 'iss': 'imun-server',
             'iat': int(time.time()), 'exp': int(time.time()) + 600,
             'account': 'x'},
            os.environ['TEST_SECRET'], algorithm='HS256')
        r = c.get('/v1/me/favorites',
                  headers={'Authorization': 'Bearer ' + forged})
        assert r.status_code == 401, r.text

        # Favorites and playlist songs share sanitize-then-store:
        # special chars allowed, empty title filled, unknown
        # metadata dropped, values truncated. An overlong remote
        # id is rejected (422), never truncated into a merge with
        # another id sharing its 256-character prefix.
        overlong = c.post('/v1/me/favorites', headers=auth, json={
            'provider': 'qq', 'kind': 'song',
            'remote_id': 'a/b c!' + 'x' * 300, 'title': 'x'})
        assert overlong.status_code == 422, overlong.text
        fav = c.post('/v1/me/favorites', headers=auth, json={
            'provider': 'qq', 'kind': 'song',
            'remote_id': 'a/b c!' + 'x' * 100, 'title': '',
            'subtitle': 's' * 2000,
            'metadata': {'qq_mid': 'm' * 2000, 'bogus': 'drop'}})
        assert fav.status_code == 200, fav.text
        body = fav.json()
        assert body['remote_id'] == 'a/b c!' + 'x' * 100
        assert body['title'] == '未知标题'
        assert len(body['subtitle']) == 1024
        assert set(body['payload']) == {'qq_mid'}
        assert len(body['payload']['qq_mid']) == 1024
        bad_kind = c.post('/v1/me/favorites', headers=auth, json={
            'provider': 'qq', 'kind': 'playlist', 'remote_id': '1',
            'title': 'x'})
        assert bad_kind.status_code == 422
        assert '只能收藏歌曲' in bad_kind.json()['detail']

        # Playlist title control characters are cleaned; a title of
        # only control characters is empty.
        pl = c.post('/v1/me/playlists', headers=auth,
                    json={'title': '通勤\n\t歌单\x00'})
        assert pl.status_code == 200, pl.text
        assert pl.json()['title'] == '通勤 歌单'
        assert c.post('/v1/me/playlists', headers=auth,
                      json={'title': '\n\t\x00'}).status_code == 422

        # Idempotency-Key: replay, conflict, distinct keys.
        key = {'Idempotency-Key': 'create-1'}
        first = c.post('/v1/me/playlists', headers={**auth, **key},
                       json={'title': '幂等单'})
        again = c.post('/v1/me/playlists', headers={**auth, **key},
                       json={'title': '幂等单'})
        assert first.json()['id'] == again.json()['id']
        assert again.headers.get('idempotent-replay') == 'true'
        conflict = c.post('/v1/me/playlists', headers={**auth, **key},
                          json={'title': '别的单'})
        assert conflict.status_code == 409
        other = c.post('/v1/me/playlists',
                       headers={**auth, 'Idempotency-Key': 'create-2'},
                       json={'title': '幂等单'})
        assert other.json()['id'] != first.json()['id']
        # No key: same-title double-submit inside the window dedupes.
        d1 = c.post('/v1/me/playlists', headers=auth, json={'title': '双击单'})
        d2 = c.post('/v1/me/playlists', headers=auth, json={'title': '双击单'})
        assert d1.json()['id'] == d2.json()['id']

        # Body limit: declared and chunked, ordinary vs script paths.
        big = {'provider': 'netease', 'kind': 'song', 'remote_id': '1',
               'title': 'x' * 70000}
        assert c.post('/v1/me/favorites', headers=auth,
                      json=big).status_code == 413
        payload = ('{"title": "' + 'x' * 70000 + '"}').encode()
        chunked = c.post(
            '/v1/me/playlists',
            headers={**auth, 'Content-Type': 'application/json'},
            content=iter([payload[:30000], payload[30000:]]))
        assert chunked.status_code == 413, chunked.text

        # Refresh absolute cap: age the chain past 90 days.
        with SessionLocal() as db:
            row = db.query(TokenSession).filter_by(
                user_id=user['user_id']).order_by(
                TokenSession.origin.desc()).first()
            row.origin = int(time.time()) - 91 * 86400
            db.commit()
        capped = c.post('/v1/auth/refresh', headers=auth, json={})
        assert capped.status_code == 401, capped.text
        assert '90' in capped.json()['detail']

        # Fresh login, refresh inside the cap, then server logout:
        # the whole chain dies, a second device stays logged in.
        fresh = c.post('/v1/auth/login', json=account).json()
        fresh_auth = {'Authorization': 'Bearer ' + fresh['access_token']}
        time.sleep(1.1)  # distinct iat -> distinct token/chain
        second = c.post('/v1/auth/login', json=account).json()
        second_auth = {'Authorization': 'Bearer ' + second['access_token']}
        time.sleep(1.1)
        refreshed = c.post('/v1/auth/refresh', headers=fresh_auth, json={})
        assert refreshed.status_code == 200, refreshed.text
        refreshed_auth = {'Authorization':
                          'Bearer ' + refreshed.json()['access_token']}
        assert c.post('/v1/auth/logout', headers=refreshed_auth,
                      json={}).status_code == 200
        assert c.get('/v1/me/playlists',
                     headers=refreshed_auth).status_code == 401
        assert c.get('/v1/me/playlists',
                     headers=fresh_auth).status_code == 401
        assert c.get('/v1/me/playlists',
                     headers=second_auth).status_code == 200

        # Script-carrying admin endpoints get the 6 MB cap, not 64 KB.
        code = secrets.token_urlsafe(24)
        with SessionLocal() as db:
            db.add(Operator(id=1, password_hash='',
                            activation_digest=admin_digest(code),
                            valid_until=int(time.time()) + 600))
            db.commit()
        console = {'X-Imun-Console': '1', 'Origin': 'https://testserver'}
        assert c.post('/admin/api/activate', headers=console, json={
            'code': code, 'password': secrets.token_urlsafe(20)}
        ).status_code == 200
        script = ('/*\n@name 大脚本\n@version 1.0\n*/\n'
                  'lx.on("request", () => {}); // musicUrl\n'
                  + '// pad\n' * 20000)
        assert len(script) > 64 * 1024
        r = c.post('/admin/api/audio-sources/test', headers=console,
                   json={'script': script})
        assert r.status_code == 200, r.text
        # The JSON envelope cap is 16 MB (a 5 MB script escapes to
        # more than the old 6 MB): a 6 MB pad now reaches script
        # validation and fails the 5 MB script cap as 422, while a
        # body past the envelope cap is still 413.
        r = c.post('/admin/api/audio-sources/test', headers=console,
                   json={'script': script + 'x' * (6 * 1024 * 1024)})
        assert r.status_code == 422, r.status_code
        r = c.post('/admin/api/audio-sources/test', headers=console,
                   json={'script': script + 'x' * (17 * 1024 * 1024)})
        assert r.status_code == 413, r.status_code
        # Oversized admin ids validate, never 500.
        assert c.post(f'/admin/api/users/{2**63}/state', headers=console,
                      json={'active': False}).status_code == 422
        assert c.post(f'/admin/api/audio-sources/{2**63}/state',
                      headers=console,
                      json={'enabled': False}).status_code == 422
        # Overview stats carry their counting scope.
        overview = c.get('/admin/api/overview').json()
        assert '仅 App /v1' in overview['counting']['traffic']

    # Unhandled errors are Chinese JSON 500s, not bare tracebacks.
    @app.get('/v1/boom-hardening')
    def _boom():
        raise RuntimeError('boom')

    with TestClient(app, base_url='https://testserver',
                    raise_server_exceptions=False) as c:
        r = c.get('/v1/boom-hardening')
        assert r.status_code == 500, r.text
        assert '服务器内部错误' in r.json()['detail']

    # Controls boot fallback: unknown keys dropped, values coerced,
    # out-of-range/non-dict fall back to defaults, never raises.
    cleaned = sanitize_controls({'registration': 'false', 'per_minute': '120',
                                 'shelf_seconds': 99999, 'mystery': 1})
    assert cleaned.registration is False and cleaned.per_minute == 120
    assert cleaned.shelf_seconds == 300
    assert sanitize_controls('garbage').per_minute == 240
    # Dig round 7: missing/corrupt controls fail closed.
    assert sanitize_controls(None).registration is False
    assert sanitize_controls('garbage').registration is False
    assert sanitize_controls({}).registration is False

    # FK enforcement is on and migrations are registered.
    with engine.connect() as conn:
        assert conn.execute(text('PRAGMA foreign_keys')).scalar() == 1
        names = {r[0] for r in conn.execute(
            text('SELECT name FROM imun_schema_migrations'))}
    assert '0004_playlist_created_at' in names, names
    with SessionLocal() as db:
        db.add(Favorite(user_id=999999, provider='netease', kind='song',
                        remote_id='orphan', title='x'))
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
        else:
            raise AssertionError('orphan favorite accepted with FK on')

    # Concurrent song adds: unique positions, no lost rows.
    with SessionLocal() as db:
        owner = db.query(User).first()
        playlist = Playlist(user_id=owner.id, title='并发单')
        db.add(playlist)
        db.commit()
        db.refresh(playlist)
        owner_id, playlist_id = owner.id, playlist.id

    def add_one(n):
        with SessionLocal() as db:
            add_playlist_song(
                SongCreate(id=str(n), provider='netease', kind='song',
                           title=f'歌{n}'),
                db.get(Playlist, playlist_id), db)

    threads = [threading.Thread(target=add_one, args=(n,))
               for n in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    with SessionLocal() as db:
        positions = sorted(r.position for r in db.query(PlaylistSong)
                           .filter_by(playlist_id=playlist_id))
    assert positions == list(range(20)), positions

    # Same-name upgrade import echoes preserved enabled + downgrade.
    script_v2 = ('/*\n@name 降级源\n@version 2.0\n*/\n'
                 'lx.on("request", () => {}); // musicUrl\n')
    script_v1 = script_v2.replace('2.0', '1.0') + '// older\n'
    with SessionLocal() as db:
        source, updated, info = _store_imported(
            db, script_v2, '降级源', '2.0', '', False)
        assert not updated and info['enabled'] is False
        source, updated, info = _store_imported(
            db, script_v1, '降级源', '1.0', '', True)
        assert updated and info['enabled'] is False, info
        assert info['previous_version'] == '2.0'
        assert info['version_downgrade'] is True and info['warning']

    # Redirects: credentials stripped cross-host, kept same-host.
    seen = []

    def handler(request):
        seen.append((request.url.host, dict(request.headers)))
        if request.url.path == '/jump':
            return httpx.Response(
                302, headers={'Location': 'https://other.example/land'})
        if request.url.path == '/stay':
            return httpx.Response(
                302, headers={'Location': 'https://backend.example/land'})
        return httpx.Response(200, content=b'ok')

    real_resolve = audio_sources._resolve_host
    real_client = audio_sources._probe_http_client
    audio_sources._resolve_host = lambda host: ['93.184.216.34']
    audio_sources._probe_http_client = lambda timeout=None: httpx.Client(
        transport=httpx.MockTransport(handler), follow_redirects=False)
    try:
        headers = {'Authorization': 'Bearer sekrit', 'Cookie': 'a=b',
                   'X-Keep': '1'}
        audio_sources.fetch_public('https://backend.example/jump',
                                   headers=headers)
        landed = seen[-1][1]
        assert 'authorization' not in landed and 'cookie' not in landed
        # Whitelist (pass 35): custom headers do not ride cross-host
        # either; they may carry script credentials.
        assert 'x-keep' not in landed
        assert headers['Authorization'] == 'Bearer sekrit'
        audio_sources.fetch_public('https://backend.example/stay',
                                   headers=headers)
        assert seen[-1][1].get('authorization') == 'Bearer sekrit'
        assert seen[-1][1].get('x-keep') == '1'
    finally:
        audio_sources._resolve_host = real_resolve
        audio_sources._probe_http_client = real_client

    print('hardening C tests OK')


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    exercise()
