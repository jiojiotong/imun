"""Dig 14-25 regressions: cache/download/NAS/stream, playlists,
favorites, account/profile. Isolated subprocess, temp DB/dirs."""
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import unittest


class Dig7bTests(unittest.TestCase):
    def test_isolated(self):
        with tempfile.TemporaryDirectory() as root:
            subprocess.run(
                [sys.executable, '-B', str(Path(__file__).resolve())],
                check=True, cwd=Path(__file__).resolve().parents[1],
                env={**os.environ,
                     'DATABASE_URL': f'sqlite:///{root}/test.db',
                     'JWT_SECRET': secrets.token_urlsafe(44),
                     'TEST_ROOT': root,
                     'SONG_CACHE_DIR': root + '/cache',
                     'SONG_CACHE_NAS_DIR': root + '/nas',
                     'PUBLIC_BASE_URL': 'https://testserver/imun'})


def exercise():
    import hashlib
    import json
    import os
    import sqlite3
    import time
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from fastapi.testclient import TestClient

    from app import admin, song_cache
    from app.config import settings
    from app.db import (Favorite, PlaylistSong, SessionLocal, User)
    from app.main import app
    from app.ops import TokenSession

    root = Path(os.environ['TEST_ROOT'])
    local, nas = root / 'cache', root / 'nas'
    local.mkdir(parents=True, exist_ok=True)
    nas.mkdir(parents=True, exist_ok=True)

    # --- pass 14/15: pick tie-break, safe id, regular-file gate
    flac = {'quality': 'flac', 'ext': 'flac', 'size': 10,
            'filename': 'wy_1_flac_aaaaaaaaaaaaaaaa.flac'}
    wav = {'quality': 'flac', 'ext': 'wav', 'size': 999,
           'filename': 'wy_1_flac_aaaaaaaaaaaaaaaa.wav'}
    assert song_cache._pick([wav, flac], 'auto') is flac
    assert song_cache._safe_song_id('123') == '123'
    assert song_cache._safe_song_id('a/b') != \
        song_cache._safe_song_id('a_b')
    assert song_cache._safe_song_id('x' * 90) != \
        song_cache._safe_song_id('x' * 89 + 'y')
    assert len(song_cache._safe_song_id('x' * 90)) <= 80
    fake = local / 'wy_9_flac_bbbbbbbbbbbbbbbb.flac'
    fake.mkdir()
    assert song_cache._regular_file_stat(fake) is None
    assert song_cache.lookup('b' * 16, 'auto') is None
    fake.rmdir()

    # --- pass 16: prune verifies sha, admin usage dedupes links
    name = 'wy_7_320k_cccccccccccccccc.mp3'
    body = b'x' * 1000
    (local / name).write_bytes(body)
    (nas / name).write_bytes(b'y' * 1000)
    for directory, sha in ((local, 'a' * 64), (nas, 'b' * 64)):
        (directory / (name.rsplit('.', 1)[0] + '.json')).write_text(
            json.dumps({'sha256': sha, 'cached_at': 1}))
    old = time.time() - 3600
    os.utime(local / name, (old, old))
    song_cache._sync_ok[name] = time.monotonic()
    settings.song_cache_max_bytes = 10
    song_cache._prune_local(keep='', force=True)
    assert (local / name).is_file(), 'prune deleted last good copy'
    settings.song_cache_max_bytes = 20 * 1024 ** 3
    alias = local / 'wy_7_320k_dddddddddddddddd.mp3'
    os.link(local / name, alias)
    usage = admin._scan_song_cache_dir(str(local))
    assert usage['bytes'] == 1000 and usage['files'] == 1, usage
    alias.unlink()

    with TestClient(app, base_url='https://testserver',
                    client=('127.0.0.1', 50000)) as client:
        from app.ops import runtime as _rt7; _rt7.controls.registration = True  # round7 fail-closed
        # --- pass 22/25: name headroom, avatar trailer + versions
        r = client.post('/v1/auth/register', json={
            'email': 'dig@example.com', 'password': 'password1234',
            'display_name': '  ' + '名' * 32 + '  '})
        assert r.status_code == 200, r.text
        assert r.json()['display_name'] == '名' * 32
        auth = {'Authorization': 'Bearer ' + r.json()['access_token']}
        r = client.patch('/v1/me/profile', json={
            'display_name': ' 阿明 '}, headers=auth)
        assert r.json()['display_name'] == '阿明', r.text
        r = client.put('/v1/me/avatar',
                       content=b'\xff\xd8\xff\xe0' + b'0' * 50,
                       headers=auth)
        assert r.status_code == 422, r.text  # truncated, no trailer
        import base64 as _b64
        jpg = _b64.b64decode(
            '/9j/4AAQSkZJRgABAQEASABIAAD/2wBDAP//////////////////////////////////////////////////////////////////////////////////////2wBDAf//////////////////////////////////////////////////////////////////////////////////////wAARCAABAAEDASIAAhEBAxEB/8QAFAABAAAAAAAAAAAAAAAAAAAACf/EABQQAQAAAAAAAAAAAAAAAAAAAAD/xAAUAQEAAAAAAAAAAAAAAAAAAAAA/8QAFBEBAAAAAAAAAAAAAAAAAAAAAP/aAAwDAQACEQMRAD8AvwH/2Q==')
        r = client.put('/v1/me/avatar', content=jpg, headers=auth)
        assert r.json()['has_avatar'], r.text
        v1 = r.json()['avatar_version']
        r = client.delete('/v1/me/avatar', headers=auth)
        assert not r.json()['has_avatar'], r.text
        assert r.json()['avatar_version'] > v1, r.text
        v2 = r.json()['avatar_version']
        r = client.put('/v1/me/avatar', content=jpg, headers=auth)
        assert r.json()['has_avatar']
        assert r.json()['avatar_version'] > v2, r.text
        assert client.get('/v1/me/avatar',
                          headers=auth).content == jpg
        # healthz: missing cache dir under writable parent
        settings.song_cache_dir = str(root / 'newcache')
        health = client.get('/healthz').json()
        assert health['song_cache_writable'] is True, health
        settings.song_cache_dir = str(local)

        # --- pass 18: stale idempotency row starts fresh
        raw = sqlite3.connect(root / 'test.db')
        raw.execute('PRAGMA foreign_keys=OFF')
        with SessionLocal() as db:
            uid = db.query(User).first().id
        fingerprint = hashlib.sha256('playlist\0旧单'.encode()).hexdigest()
        raw.execute(
            'INSERT INTO playlist_idempotency'
            ' (user_id, key, playlist_id, fingerprint, created_at)'
            ' VALUES (?, ?, ?, ?, datetime("now"))',
            (uid, 'stale-key', 999999, fingerprint))
        raw.commit()
        raw.close()
        r = client.post('/v1/me/playlists', json={'title': '旧单'},
                        headers={**auth, 'Idempotency-Key': 'stale-key'})
        assert r.status_code == 200, r.text
        playlist_id = r.json()['id']

        # --- pass 19: metadata clear signal + variant dedupe
        song = {'id': '123', 'provider': 'netease', 'kind': 'song',
                'title': '歌', 'subtitle': '甲', 'cover_url': '',
                'duration_ms': 1000, 'track_count': 0, 'play_count': 0,
                'metadata': {'qq_mid': 'mid1', 'artist': '甲'}}
        r = client.post(f'/v1/me/playlists/{playlist_id}/songs',
                        json=song, headers=auth)
        assert r.json()['metadata'].get('qq_mid') == 'mid1', r.text
        song['metadata'] = {'qq_mid': ''}
        r = client.post(f'/v1/me/playlists/{playlist_id}/songs',
                        json=song, headers=auth)
        assert 'qq_mid' not in r.json()['metadata'], r.text
        assert r.json()['metadata'].get('artist') == '甲', r.text
        with SessionLocal() as db:
            db.add(PlaylistSong(
                playlist_id=playlist_id, provider='netease',
                remote_id='0123', position=99,
                payload=json.dumps({**song, 'id': '0123',
                                    'metadata': {}})))
            db.add(Favorite(
                user_id=uid, provider='netease', kind='song',
                remote_id='0456', title='藏', subtitle='',
                cover_url='', payload='{}'))
            db.add(Favorite(
                user_id=uid, provider='netease', kind='song',
                remote_id='456', title='藏', subtitle='',
                cover_url='', payload='{}'))
            db.commit()
        r = client.get(f'/v1/me/playlists/{playlist_id}/songs',
                       headers=auth)
        assert [s['id'] for s in r.json()] == ['123'], r.text
        r = client.get('/v1/me/favorites', headers=auth)
        assert [f['remote_id'] for f in r.json()] == ['456'], r.text

        # --- pass 21: future refresh origin anchors at now
        with SessionLocal() as db:
            for row in db.query(TokenSession).all():
                row.origin = int(time.time()) + 10 * 86400
            db.commit()
        r = client.post('/v1/auth/refresh', json={}, headers=auth)
        assert r.status_code == 200, r.text
        with SessionLocal() as db:
            origins = [row.origin
                       for row in db.query(TokenSession).all()]
        # The newly recorded session anchors at now, not the
        # future origin the old rows carry.
        assert min(origins) <= int(time.time()) + 5, origins

        # --- pass 17: signed stream refuses a directory
        fake = local / 'wy_9_flac_bbbbbbbbbbbbbbbb.flac'
        fake.mkdir(exist_ok=True)
        url = song_cache.stream_url(fake.name)
        path = url.split('testserver', 1)[1].removeprefix('/imun')
        r = client.get(path)
        assert r.status_code == 404, r.text
        fake.rmdir()
    print('dig7b ok')


if __name__ == '__main__':
    if os.environ.get('TEST_ROOT'):
        exercise()
    else:
        unittest.main()
