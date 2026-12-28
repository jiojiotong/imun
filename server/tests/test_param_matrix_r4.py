"""Parameter-matrix audit round 4 (passes 1-3): resolve/prefetch/search.

Regression coverage for the sanitize-don't-reject fixes: an overlong
catalog title used to 422 every resolve (the song could never play)
and one malformed item poisoned a whole prefetch batch; an overlong
or control-character search paste 422'd / rode upstream verbatim.
Isolated temp SQLite in a subprocess, like test_playlists.
"""
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import unittest


class ParamMatrixR4Tests(unittest.TestCase):
    def test_isolated_param_matrix(self):
        with tempfile.TemporaryDirectory() as root:
            subprocess.run(
                [sys.executable, '-B', str(Path(__file__).resolve())],
                check=True, cwd=Path(__file__).resolve().parents[1],
                env={**os.environ,
                     'DATABASE_URL': f'sqlite:///{root}/t.db',
                     'JWT_SECRET': secrets.token_urlsafe(44),
                     'SONG_CACHE_DIR': root + '/cache',
                     'SONG_CACHE_NAS_DIR': root + '/nas'})


def exercise():
    import time

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from fastapi.testclient import TestClient
    from pydantic import ValidationError

    from app import catalog, ops
    from app import resolve as resolve_module
    from app.main import app
    from app.schemas import CatalogItem

    ops.runtime.allowed = lambda *a, **k: True

    # --- ResolveRequest sanitizes instead of rejecting ---------------
    req = resolve_module.ResolveRequest(
        title='t' * 600, album='a' * 600,
        artists=['', '  ', 'x' * 600] + ['y'] * 20,
        platform='wy', platform_id='p' * 300, qq_mid=None)
    assert len(req.title) == 512 and len(req.album) == 512
    assert len(req.platform_id) == 256 and req.qq_mid == ''
    assert len(req.artists) == 16 and len(req.artists[0]) == 512
    for bad_duration in (True, '123'):
        try:
            resolve_module.ResolveRequest(title='歌',
                                          duration_ms=bad_duration)
        except ValidationError:
            pass
        else:
            raise AssertionError(f'duration {bad_duration!r} accepted')
    # Non-string artist items are rejected, not crashed on.
    try:
        resolve_module.ResolveRequest(title='歌', artists=[123])
    except ValidationError:
        pass
    else:
        raise AssertionError('int artist accepted')

    calls = []

    async def fake_resolve(req, user_id, log=True, background=False,
                           upgrade=False):
        calls.append((req.title, log, background))
        return 200, {'url': 'https://cdn.example/x.flac', 'attempts': []}

    resolve_module._resolve_track = fake_resolve

    class FakeAdapter:
        def __init__(self, name):
            self.name = name
            self.seen = []

        async def search_songs(self, text, count, offset):
            self.seen.append((text, count, offset))
            return [CatalogItem(id='1', provider=self.name, kind='song',
                                title=text)]

    adapters = {n: FakeAdapter(n) for n in ('netease', 'qishui')}

    def fake_adapter(name):
        from fastapi import HTTPException
        if name not in adapters:
            raise HTTPException(404, '不支持的目录平台')
        return adapters[name]

    catalog._adapter = fake_adapter
    catalog._qishui_search_failed_at = time.monotonic()

    with TestClient(app) as client:
        from app.ops import runtime as _rt7; _rt7.controls.registration = True  # round7 fail-closed
        account = {'email': 'matrix@example.com',
                   'password': secrets.token_urlsafe(20)}
        response = client.post('/v1/auth/register', json=account)
        assert response.status_code == 200, response.text
        auth = {'Authorization': 'Bearer ' + response.json()['access_token']}

        # Overlong title resolves (truncated), purpose=prefetch runs
        # background without a playback log.
        response = client.post('/v1/me/resolve', headers=auth, json={
            'title': '长' * 600, 'quality': 'flac', 'purpose': 'prefetch'})
        assert response.status_code == 200, response.text
        assert calls[-1] == ('长' * 512, False, True), calls

        # One malformed item no longer poisons the prefetch batch:
        # it is counted invalid (not dropped -- dropped is the
        # queue-full signal the client retries on), the rest queue.
        calls.clear()
        response = client.post('/v1/me/prefetch', headers=auth, json={
            'items': [{'title': '甲歌'}, {'title': ''}, {'title': '乙歌'}]})
        assert response.status_code == 202, response.text
        body = response.json()
        assert body['accepted'] == 3 and body['invalid'] == 1, body
        assert body['queued'] == 2 and body['dropped'] == 0, body
        deadline = time.monotonic() + 5
        while len(calls) < 2 and time.monotonic() < deadline:
            time.sleep(0.05)
        assert len(calls) == 2, calls
        # A batch with nothing usable is still a 422.
        response = client.post('/v1/me/prefetch', headers=auth,
                               json={'items': [{'title': ''}]})
        assert response.status_code == 422, response.text

        # Search: overlong paste truncates, control characters are
        # cleaned, provider spelling is normalized.
        response = client.get('/v1/catalog/search/songs', headers=auth,
                              params={'q': 'x' * 300, 'provider': 'NETEASE'})
        assert response.status_code == 200, response.text
        assert adapters['netease'].seen[-1][0] == 'x' * 200
        response = client.get('/v1/catalog/search/songs?q=%00%E6%99%B4%E5%A4%A9'
                              '&provider=netease', headers=auth)
        assert response.status_code == 200, response.text
        assert adapters['netease'].seen[-1][0] == '晴天'
        response = client.get('/v1/catalog/search/songs', headers=auth,
                              params={'q': '\x00\x01'})
        assert response.status_code == 422, response.text


if __name__ == '__main__':
    if os.environ.get('DATABASE_URL', '').startswith('sqlite:////tmp') \
            or 'SONG_CACHE_DIR' in os.environ:
        exercise()
    else:
        unittest.main()
