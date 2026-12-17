"""Audio-source management + playlist completion, isolated temp SQLite.

The import fetch is always mocked: no external network, no script execution.
"""
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import unittest


class AudioSourceTests(unittest.TestCase):
    def test_isolated_audio_sources(self):
        with tempfile.TemporaryDirectory() as root:
            subprocess.run([sys.executable, '-B', str(Path(__file__).resolve())], check=True,
                           cwd=Path(__file__).resolve().parents[1],
                           env={**os.environ, 'DATABASE_URL': f'sqlite:///{root}/audio.db',
                                'REGISTER_ENABLED': 'true',
                                'JWT_SECRET': secrets.token_urlsafe(44),
                                'TEST_AUDIO_DIR': root})


MARKER = 'SCRIPT_MARKER_DO_NOT_LOG'


def fake_script(name='测试音源', version='1.2.3', extra=''):
    header = f"/*\n * @name {name}\n * @version {version}\n */\n" if name else ''
    return (header + f"// {MARKER}\nconst {{ EVENT_NAMES, on, send }} = globalThis.lx\n"
            "on(EVENT_NAMES.request, ({ action }) => {\n"
            "  if (action === 'musicUrl') return Promise.resolve('https://example.invalid/x.mp3')\n"
            "})\nsend(EVENT_NAMES.inited, { sources: {} })\n" + extra)


def exercise():
    from time import time
    import httpx
    from fastapi.testclient import TestClient
    from app.main import app
    from app import audio_sources
    from app.audio_sources import MAX_SCRIPT_BYTES, ScriptError
    from app.db import SessionLocal, engine
    from app.admin_auth import digest
    from app.ops import Audit, Operator
    from sqlalchemy import select

    root = Path(os.environ['TEST_AUDIO_DIR'])
    assert Path(engine.url.database) == root / 'audio.db'
    headers = {'X-Imun-Console': '1', 'Origin': 'https://testserver'}
    base = '/admin/api/'
    code = secrets.token_urlsafe(24)
    admin_password = secrets.token_hex(3)

    def register(c, name):
        account = {'email': f'{name}@example.com', 'password': secrets.token_urlsafe(20)}
        r = c.post('/v1/auth/register', json=account)
        assert r.status_code == 200, r.text
        return {'Authorization': 'Bearer ' + r.json()['access_token']}

    with TestClient(app, base_url='https://testserver') as c:
        alice, bob = register(c, 'alice'), register(c, 'bob')

        # Unauthenticated / normal-user access is refused everywhere.
        assert c.get('/v1/me/audio-sources').status_code == 401
        assert c.get('/v1/me/audio-sources',
                     headers={'Authorization': 'Bearer nope'}).status_code == 401
        assert c.get(base + 'audio-sources', headers=alice).status_code == 401
        assert c.post(base + 'audio-sources', headers={**headers, **alice},
                      json={'script': fake_script()}).status_code == 401
        assert c.post(base + 'audio-sources/import', headers={**headers, **alice},
                      json={'url': 'https://raw.githubusercontent.com/pdone/lx-music-source/main/a.js'}
                      ).status_code == 401
        assert c.get('/v1/me/audio-sources', headers=alice).json() == []

        # Admin sign-in (same activation flow as test_console).
        with SessionLocal() as db:
            db.add(Operator(id=1, password_hash='', activation_digest=digest(code),
                            valid_until=int(time()) + 600))
            db.commit()
        assert c.post(base + 'activate', headers=headers,
                      json={'code': code, 'password': admin_password}).status_code == 200

        def post(path, body, expect=200):
            r = c.post(base + path, json=body, headers=headers)
            assert r.status_code == expect, (path, r.status_code, r.text[:200])
            assert MARKER not in r.text or expect == 200 and 'script' in r.text, path
            return r

        # Create: name/version parsed from the header comment.
        first = post('audio-sources', {'script': fake_script()}).json()
        assert first['name'] == '测试音源' and first['version'] == '1.2.3'
        assert first['enabled'] is True and first['source_url'] == ''
        assert first['created_at'].endswith('Z') and first['updated_at'].endswith('Z')
        assert set(first) == {'id', 'name', 'version', 'script', 'enabled',
                              'source_url', 'created_at', 'updated_at'}

        second = post('audio-sources', {'name': '禁用源', 'script': fake_script('乙源', '2.0'),
                                        'enabled': False}).json()
        assert second['name'] == '禁用源' and second['enabled'] is False

        # Admin list includes disabled; normal users only see enabled, by id.
        admin_list = c.get(base + 'audio-sources').json()
        assert [s['id'] for s in admin_list] == [first['id'], second['id']]
        mine = c.get('/v1/me/audio-sources', headers=alice).json()
        assert [s['id'] for s in mine] == [first['id']]
        assert set(mine[0]) == {'id', 'name', 'version', 'script', 'enabled',
                                'source_url', 'updated_at'}
        assert mine[0]['enabled'] is True and mine[0]['script'] == fake_script()

        # Static test endpoint.
        checked = post('audio-sources/test', {'script': fake_script('丙源', '3.1')}).json()
        assert checked == {'ok': True, 'name': '丙源', 'version': '3.1',
                           'bytes': len(fake_script('丙源', '3.1').encode())}

        # Script validation: empty, oversize, missing markers, missing name.
        for bad in ('', '   \n', 'const x = "musicUrl"  // ' + MARKER,
                    'send(EVENT_NAMES.inited, {})  // ' + MARKER,
                    fake_script(name=None)):
            r = post('audio-sources/test', {'script': bad}, expect=422)
            assert MARKER not in r.text
        big = fake_script() + 'x' * MAX_SCRIPT_BYTES
        r = post('audio-sources/test', {'script': big}, expect=422)
        assert MARKER not in r.text
        post('audio-sources', {'script': 'not a script ' + MARKER}, expect=422)
        # No header name is fine when the admin supplies one.
        named = post('audio-sources', {'name': '手填名', 'script': fake_script(name=None),
                                       'enabled': False}).json()
        assert named['name'] == '手填名' and named['version'] == ''

        # Update: new script re-parses name/version; name-only; enabled flip.
        updated = post(f"audio-sources/{first['id']}",
                       {'script': fake_script('测试音源二版', '1.3.0')}).json()
        assert updated['name'] == '测试音源二版' and updated['version'] == '1.3.0'
        renamed = post(f"audio-sources/{first['id']}", {'name': '改名源'}).json()
        assert renamed['name'] == '改名源' and renamed['version'] == '1.3.0'
        assert c.get('/v1/me/audio-sources', headers=alice).json()[0]['name'] == '改名源'
        post(f"audio-sources/{first['id']}", {'enabled': False})
        assert c.get('/v1/me/audio-sources', headers=alice).json() == []
        post(f"audio-sources/{first['id']}/state", {'enabled': True})
        assert len(c.get('/v1/me/audio-sources', headers=alice).json()) == 1
        for path, body in (('audio-sources/999999', {'name': 'x'}),
                           ('audio-sources/999999/state', {'enabled': True}),
                           ('audio-sources/999999/delete', {})):
            post(path, body, expect=404)

        # Import URL validation never reaches the fetcher.
        calls = []
        real_fetch = audio_sources.fetch_import_script
        audio_sources.fetch_import_script = lambda url: calls.append(url) or fake_script('导入源', '4.0')
        try:
            good_url = 'https://raw.githubusercontent.com/pdone/lx-music-source/main/source/a.js'
            for bad_url in (
                    'http://raw.githubusercontent.com/pdone/lx-music-source/main/a.js',
                    'https://evil.example/pdone/lx-music-source/main/a.js',
                    'https://raw.githubusercontent.com/other/lx-music-source/main/a.js',
                    'https://raw.githubusercontent.com/pdone/other/main/a.js',
                    good_url + '?token=secret',
                    good_url + '#frag',
                    'https://user@raw.githubusercontent.com/pdone/lx-music-source/main/a.js',
                    'https://raw.githubusercontent.com:8443/pdone/lx-music-source/main/a.js',
                    'https://raw.githubusercontent.com/pdone/lx-music-source/main/a.txt',
                    'https://raw.githubusercontent.com/pdone/lx-music-source/../a.js',
                    'https://raw.githubusercontent.com/pdone/lx-music-source/%2e%2e/a.js',
                    'https://raw.githubusercontent.com/pdone/lx-music-source/%252e%252e/a.js',
                    'https://raw.githubusercontent.com/pdone/lx-music-source/main\\a.js',
                    'https://raw.githubusercontent.com/pdone/lx-music-source/.js',
            ):
                r = post('audio-sources/import', {'url': bad_url}, expect=422)
                assert 'secret' not in r.text
            assert calls == [], calls

            imported = post('audio-sources/import', {'url': good_url}).json()
            assert calls == [good_url]
            assert imported['name'] == '导入源' and imported['source_url'] == good_url
            assert imported['enabled'] is True

            def refuse(url):
                raise ScriptError('导入地址发生重定向，已拒绝')
            audio_sources.fetch_import_script = refuse
            post('audio-sources/import', {'url': good_url}, expect=422)

            def upstream(url):
                raise ScriptError('下载音源失败（HTTP 404）', status=502)
            audio_sources.fetch_import_script = upstream
            post('audio-sources/import', {'url': good_url}, expect=502)
        finally:
            audio_sources.fetch_import_script = real_fetch

        # Fetch implementation against a mock transport (no real network).
        real_client = audio_sources._http_client
        assert real_client().follow_redirects is False
        real_client().close()

        def with_transport(handler):
            audio_sources._http_client = lambda: httpx.Client(
                transport=httpx.MockTransport(handler), follow_redirects=False)
            try:
                return audio_sources.fetch_import_script(good_url)
            finally:
                audio_sources._http_client = real_client

        assert with_transport(lambda req: httpx.Response(200, text=fake_script())) == fake_script()
        for handler, status in (
                (lambda req: httpx.Response(302, headers={'Location': 'https://evil.example/a.js'}), 422),
                (lambda req: httpx.Response(404, text='nope'), 502),
                (lambda req: httpx.Response(200, content=b'x' * (MAX_SCRIPT_BYTES + 1)), 422),
        ):
            try:
                with_transport(handler)
                raise AssertionError('fetch should have failed')
            except ScriptError as exc:
                assert exc.status == status, exc

        def timeout_handler(req):
            raise httpx.ConnectTimeout('slow', request=req)
        try:
            with_transport(timeout_handler)
            raise AssertionError('fetch should have timed out')
        except ScriptError as exc:
            assert exc.status == 502

        # Delete returns ok, removes visibility, and ids are never reused.
        assert post(f"audio-sources/{named['id']}/delete", {}).json() == {'ok': True}
        assert named['id'] not in [s['id'] for s in c.get(base + 'audio-sources').json()]
        again = post('audio-sources', {'script': fake_script('新源', '1.0'),
                                       'enabled': False}).json()
        assert again['id'] > named['id']

        # Audit trail: actions + id/name only, never script or URL query.
        with SessionLocal() as db:
            rows = [(r.action, r.target) for r in db.scalars(select(Audit))]
        assert any(a == '创建音源' for a, _ in rows)
        assert any(a == '导入音源' for a, _ in rows)
        assert any(a == '删除音源' for a, _ in rows)
        assert all(MARKER not in target and 'token=' not in target for _, target in rows)

        # Admin UI ships the sources section and escapes interpolated values.
        page = c.get('/admin/app.js')
        assert page.status_code == 200 and '音源管理' in page.text
        assert 'audio-sources/import' in page.text and 'esc(s.name)' in page.text
        assert "$('srcScript').value=source.script" in page.text

        check_playlists(c, alice, bob)
    print('Audio sources, import guard, audit and playlist completion OK')


def check_playlists(c, alice, bob):
    path = '/v1/me/playlists'
    song = dict(id='123', provider='netease', kind='song', title='风', subtitle='歌手',
                cover_url='https://example.com/a.jpg', duration_ms=123456, play_count=7,
                track_count=0, metadata={'album': '春日'})
    other = dict(song, id='456', provider='qishui', title='云')

    assert c.post(path + '/with-song', json={'title': 'x', 'song': song}).status_code == 401
    assert c.post(path + '/with-song', headers=alice,
                  json={'title': '  ', 'song': song}).status_code == 422
    assert c.post(path + '/with-song', headers=alice,
                  json={'title': '通勤', 'song': dict(song, kind='album')}).status_code == 422
    assert c.get(path, headers=alice).json() == []

    created = c.post(path + '/with-song', headers=alice,
                     json={'title': '通勤', 'song': song})
    assert created.status_code == 200, created.text
    playlist = created.json()
    assert playlist == {'id': playlist['id'], 'title': '通勤'}
    songs = f"{path}/{playlist['id']}/songs"
    assert c.get(songs, headers=alice).json() == [song]
    assert c.post(songs, headers=alice, json=other).status_code == 200

    # Account isolation for both delete routes.
    assert c.delete(songs, headers=bob,
                    params={'provider': 'netease', 'remote_id': '123'}).status_code == 404
    assert c.delete(f"{path}/{playlist['id']}", headers=bob).status_code == 404
    assert c.get(songs, headers=alice).json() == [song, other]

    # Owner removes one song; repeating is a no-op success.
    assert c.delete(songs, headers=alice,
                    params={'provider': 'netease', 'remote_id': '123'}).status_code == 204
    assert c.get(songs, headers=alice).json() == [other]
    assert c.delete(songs, headers=alice,
                    params={'provider': 'netease', 'remote_id': '123'}).status_code == 204

    # Owner deletes the playlist and its remaining songs.
    assert c.delete(f"{path}/{playlist['id']}", headers=alice).status_code == 204
    assert c.get(path, headers=alice).json() == []
    assert c.get(songs, headers=alice).status_code == 404
    assert c.delete(f"{path}/{playlist['id']}", headers=alice).status_code == 404


if __name__ == '__main__' and 'TEST_AUDIO_DIR' in os.environ:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    exercise()
