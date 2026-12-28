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
                                'TEST_AUDIO_DIR': root,
                                'IMUN_SOURCE_UPDATE_STATE_FILE': root + '/update-state.json'})


class ProbeHarnessTests(unittest.TestCase):
    def test_browser_probe_fixtures(self):
        import shutil
        node = shutil.which('node')
        if not node:
            self.skipTest('node not available')
        harness = Path(__file__).resolve().parent / 'probe_harness.js'
        result = subprocess.run([node, str(harness)], capture_output=True,
                                text=True, timeout=120)
        assert result.returncode == 0, result.stdout + result.stderr
        assert 'probe harness OK' in result.stdout



class CapabilitiesMigrationTests(unittest.TestCase):
    def test_old_database_gains_capabilities_column(self):
        # A database from before the capabilities column: init_db must add
        # it in place, old rows read as unknown (NULL), and re-running is a
        # no-op. Runs against a throwaway SQLite file with the old schema.
        import sqlite3
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        os.environ.setdefault('DATABASE_URL', 'sqlite://')
        os.environ.setdefault('JWT_SECRET', secrets.token_urlsafe(44))
        from sqlalchemy import create_engine, inspect, text
        from app.db import init_db
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'old.db'
            with sqlite3.connect(path) as conn:
                conn.execute(
                    'CREATE TABLE audio_sources ('
                    'id INTEGER PRIMARY KEY AUTOINCREMENT, name VARCHAR(200), '
                    'script TEXT, version VARCHAR(64), enabled BOOLEAN NOT NULL, '
                    'source_url TEXT, created_at DATETIME NOT NULL, '
                    'updated_at DATETIME NOT NULL)')
                conn.execute(
                    "INSERT INTO audio_sources VALUES (1, '老源', 'x', '1.0', 1, '', "
                    "'2026-01-01 00:00:00', '2026-01-01 00:00:00')")
            engine = create_engine(f'sqlite:///{path}')
            init_db(engine)
            columns = {c['name'] for c in inspect(engine).get_columns('audio_sources')}
            assert 'capabilities' in columns
            with engine.connect() as conn:
                row = conn.execute(text(
                    'SELECT name, capabilities FROM audio_sources')).one()
            assert row == ('老源', None)
            init_db(engine)  # idempotent
            engine.dispose()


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
    from app import resolve as resolve_module
    from app.audio_sources import MAX_SCRIPT_BYTES, ScriptError
    from app.db import SessionLocal, engine
    from app.admin_auth import digest
    from app.ops import Audit, Operator, runtime
    from sqlalchemy import select

    root = Path(os.environ['TEST_AUDIO_DIR'])
    assert Path(engine.url.database) == root / 'audio.db'
    headers = {'X-Imun-Console': '1', 'Origin': 'https://testserver'}
    base = '/admin/api/'
    code = secrets.token_urlsafe(24)
    admin_password = secrets.token_hex(8)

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
        assert c.post(base + 'audio-sources/repo-list', headers={**headers, **alice},
                      json={'repo': 'https://github.com/pdone/lx-music-source'}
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

        def seed_resolved(source_id, key):
            # A resolved address won by this source, as _store_resolved
            # files it (primary + alias share one entry object).
            resolve_module._resolved_cache[key] = {
                'source': {'id': source_id, 'name': 'seed'},
                'url': 'https://cdn.example/seed.mp3'}

        # Create: name/version parsed from the header comment.
        first = post('audio-sources', {'script': fake_script()}).json()
        assert first['name'] == '测试音源' and first['version'] == '1.2.3'
        assert first['enabled'] is True and first['source_url'] == ''
        assert first['created_at'].endswith('Z') and first['updated_at'].endswith('Z')
        assert set(first) == {'id', 'name', 'version', 'script', 'enabled',
                              'source_url', 'capabilities', 'created_at',
                              'updated_at', 'script_sha256', 'git_blob_sha',
                              'update_check'}
        assert first['update_check'] is None  # never auto-checked
        assert first['capabilities'] is None  # never probed: unknown
        assert len(first['script_sha256']) == 64 and len(first['git_blob_sha']) == 40

        dup = post('audio-sources', {'script': fake_script('测试音源', '1.2.3', '// changed')},
                   expect=409)
        assert '同名' in dup.json()['detail'] or '脚本相同' in dup.json()['detail']
        second = post('audio-sources', {'name': '禁用源', 'script': fake_script('乙源', '2.0'),
                                        'enabled': False}).json()
        assert second['name'] == '禁用源' and second['enabled'] is False

        # Admin list includes disabled; normal users only see enabled, by id.
        admin_list = c.get(base + 'audio-sources').json()
        assert [s['id'] for s in admin_list] == [first['id'], second['id']]
        mine_response = c.get('/v1/me/audio-sources', headers=alice)
        mine = mine_response.json()
        assert [s['id'] for s in mine] == [first['id']]
        # Metadata only: playback resolves server-side, so neither the
        # script body nor its source URL is sent to normal users.
        assert set(mine[0]) == {'id', 'name', 'version', 'enabled',
                                'capabilities', 'updated_at'}
        assert mine[0]['capabilities'] is None
        assert mine[0]['enabled'] is True
        assert MARKER not in mine_response.text
        assert 'source_url' not in mine_response.text

        # Editing into another source's script, or its name+version,
        # is refused like a duplicate import; re-saving a source's own
        # script/name is not a duplicate of itself.
        dup_edit = post(f"audio-sources/{second['id']}",
                        {'script': fake_script()}, expect=409)
        assert '脚本相同' in dup_edit.json()['detail']
        dup_edit = post(f"audio-sources/{second['id']}",
                        {'script': fake_script('测试音源', '1.2.3',
                                               '// different bytes')},
                        expect=409)
        assert '同名' in dup_edit.json()['detail']
        unchanged = {x['id']: x for x in c.get(base + 'audio-sources').json()}
        assert unchanged[second['id']]['script'] == fake_script('乙源', '2.0')
        assert unchanged[second['id']]['name'] == '禁用源'
        own = post(f"audio-sources/{first['id']}",
                   {'name': '测试音源', 'script': fake_script()}).json()
        assert own['id'] == first['id'] and own['version'] == '1.2.3'
        third = post('audio-sources',
                     {'script': fake_script('丙源', '1.2.3'),
                      'enabled': False}).json()
        dup_rename = post(f"audio-sources/{third['id']}",
                          {'name': '测试音源'}, expect=409)
        assert '同名' in dup_rename.json()['detail']
        post(f"audio-sources/{third['id']}/delete", {})

        # Static test endpoint.
        checked = post('audio-sources/test', {'script': fake_script('丙源', '3.1')}).json()
        assert checked == {'ok': True, 'name': '丙源', 'version': '3.1',
                           'bytes': len(fake_script('丙源', '3.1').encode())}

        # Script validation: empty, oversize, missing markers, missing name.
        for bad in ('', '   \n', fake_script(name=None)):
            r = post('audio-sources/test', {'script': bad}, expect=422)
            assert MARKER not in r.text
        # Either marker alone passes the static gate: obfuscated sources
        # hide the musicUrl literal but still register via lx.on/inited;
        # the probe, not this check, proves the source works.
        obfuscated = ('/*\n * @name 混淆源\n * @version 9.9\n */\n'
                      'const _0x1a2b = ["\\x6d\\x75\\x73\\x69\\x63"];  // ' + MARKER + '\n'
                      'globalThis.lx.on(globalThis.lx.EVENT_NAMES.request, () => {});\n'
                      'globalThis.lx.send(globalThis.lx.EVENT_NAMES.inited, { sources: {} });\n')
        assert 'musicUrl' not in obfuscated
        checked = post('audio-sources/test', {'script': obfuscated}).json()
        assert checked['ok'] is True and checked['name'] == '混淆源'
        checked = post('audio-sources/test',
                       {'script': '/*\n * @name 只有地址\n */\nconst x = "musicUrl"  // ' + MARKER}).json()
        assert checked['ok'] is True
        # Neither marker: refused, with the new wording.
        r = post('audio-sources/test',
                 {'script': '/*\n * @name 假源\n */\nconst x = 1;  // ' + MARKER}, expect=422)
        assert '没有 musicUrl，也没有初始化标记' in r.text and MARKER not in r.text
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

        # Import URL validation never reaches the fetcher. A non-GitHub
        # https host is a script direct link now (covered below), so the
        # rejected list is raw-host violations and non-https addresses.
        calls = []
        direct_calls = []
        real_fetch = audio_sources.fetch_import_script
        real_direct_fetch = audio_sources.fetch_direct_script
        audio_sources.fetch_import_script = (
            lambda url: calls.append(url) or fake_script(
                '导入源' if 'pdone' in url else '导入源二',
                '4.0' if 'pdone' in url else '4.1'))
        audio_sources.fetch_direct_script = (
            lambda url: direct_calls.append(url) or fake_script('直链源', '0.1'))
        try:
            good_url = 'https://raw.githubusercontent.com/pdone/lx-music-source/main/source/a.js'
            for bad_url in (
                    'http://raw.githubusercontent.com/pdone/lx-music-source/main/a.js',
                    'http://scripts.example/a.js',
                    'https://raw.githubusercontent.com/pdone/lx-music-source/main',
                    'https://raw.githubusercontent.com/pdone/lx-music-source/a.js',
                    'https://raw.githubusercontent.com/-bad/repo/main/a.js',
                    'https://raw.githubusercontent.com/owner/re..po/main/a.js',
                    'https://raw.githubusercontent.com/%2e%2e/repo/main/a.js',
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
            assert calls == [] and direct_calls == [], (calls, direct_calls)

            imported = post('audio-sources/import', {'url': good_url}).json()
            assert calls == [good_url]
            assert imported['name'] == '导入源' and imported['source_url'] == good_url
            assert imported['enabled'] is True

            # Any public repository's Raw address imports the same way.
            other_url = 'https://raw.githubusercontent.com/someone/my.sources/dev/root.js'
            other = post('audio-sources/import', {'url': other_url, 'enabled': False}).json()
            assert calls == [good_url, other_url] and other['source_url'] == other_url

            def refuse(url):
                raise ScriptError('导入地址发生重定向，已拒绝')
            audio_sources.fetch_import_script = refuse
            post('audio-sources/import', {'url': good_url}, expect=422)

            def upstream(url):
                raise ScriptError('下载音源失败：文件不存在（HTTP 404），请检查 Raw 地址',
                                  status=404)
            audio_sources.fetch_import_script = upstream
            missing = post('audio-sources/import', {'url': good_url}, expect=404)
            assert '文件不存在（HTTP 404）' in missing.json()['detail']
            assert direct_calls == [], direct_calls
        finally:
            audio_sources.fetch_import_script = real_fetch
            audio_sources.fetch_direct_script = real_direct_fetch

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
        for handler, status, needle in (
                (lambda req: httpx.Response(302, headers={'Location': 'https://evil.example/a.js'}), 422, '重定向'),
                (lambda req: httpx.Response(404, text='nope'), 404, '文件不存在（HTTP 404）'),
                (lambda req: httpx.Response(403, text='rate'), 502, '限流'),
                (lambda req: httpx.Response(429, text='rate'), 502, '限流'),
                (lambda req: httpx.Response(503, text='x'), 502, '上游错误（HTTP 503）'),
                (lambda req: httpx.Response(200, content=b'x' * (MAX_SCRIPT_BYTES + 1)), 422, '5 MB'),
        ):
            try:
                with_transport(handler)
                raise AssertionError('fetch should have failed')
            except ScriptError as exc:
                assert exc.status == status and needle in str(exc), exc

        def timeout_handler(req):
            raise httpx.ConnectTimeout('slow', request=req)
        try:
            with_transport(timeout_handler)
            raise AssertionError('fetch should have timed out')
        except ScriptError as exc:
            assert exc.status == 502

        # Repository browsing: address forms, filtering, imported flag, cache.
        tree = [
            {'type': 'blob', 'path': 'xinghai/3.2.23.js',
             'sha': audio_sources.git_blob_sha(fake_script('导入源', '4.0'))},
            {'type': 'blob', 'path': 'source/4.0.js'},
            {'type': 'blob', 'path': 'xinghai/latest.js'},
            {'type': 'blob', 'path': 'feichangdao/latest.js'},
            {'type': 'blob', 'path': 'source/a.js'},
            {'type': 'blob', 'path': 'tests/helper.js'},
            {'type': 'blob', 'path': 'archive/old.js'},
            {'type': 'blob', 'path': '.github/workflows/x.js'},
            {'type': 'blob', 'path': 'README.md'},
            {'type': 'blob', 'path': 'root.js'},
            {'type': 'tree', 'path': 'xinghai'},
            {'type': 'blob', 'path': 'changqing/latest.js'},
        ]
        tree_calls = []
        real_tree = audio_sources.fetch_repo_tree
        audio_sources.fetch_repo_tree = (
            lambda repo: tree_calls.append(repo) or ('main', tree))
        audio_sources._repo_cache.clear()
        try:
            for address in ('https://github.com/pdone/lx-music-source',
                            'https://github.com/pdone/lx-music-source/',
                            'https://github.com/pdone/lx-music-source.git',
                            'pdone/lx-music-source',
                            'https://www.github.com/PDone/LX-Music-Source'):
                listed = post('audio-sources/repo-list', {'repo': address}).json()
                assert listed['repo'].lower() == 'pdone/lx-music-source'
            # Ten-minute cache per repository: five listings, one fetch.
            assert tree_calls == ['pdone/lx-music-source'], tree_calls
            items = listed['items']
            assert [i['path'] for i in items] == [
                'changqing/latest.js', 'feichangdao/latest.js', 'xinghai/latest.js',
                'root.js', 'source/4.0.js', 'source/a.js', 'xinghai/3.2.23.js'], items
            assert [i['latest'] for i in items] == [True, True, True, False, False, False, False]
            assert items[0]['name'] == 'changqing' and items[0]['version'] == ''
            assert items[3]['name'] == 'root' and items[3]['version'] == 'root'
            assert items[-1]['version'] == '3.2.23'
            assert items[2]['url'] == ('https://raw.githubusercontent.com/'
                                       'pdone/lx-music-source/main/xinghai/latest.js')
            # Imported marking: same URL (source/a.js), same name+version
            # (source/4.0.js vs imported 导入源 4.0 from source/), and same
            # script bytes by git blob SHA (xinghai/3.2.23.js).
            assert [i['imported'] for i in items] == [False, False, False, False, True, True, True], items

            # Another repository lists independently and caches separately.
            other_listed = post('audio-sources/repo-list',
                                {'repo': 'https://github.com/SomeOne/My.Sources'}).json()
            assert other_listed['repo'] == 'SomeOne/My.Sources'
            assert other_listed['items'][0]['url'].startswith(
                'https://raw.githubusercontent.com/SomeOne/My.Sources/main/')
            post('audio-sources/repo-list', {'repo': 'someone/my.sources'})
            post('audio-sources/repo-list', {'repo': 'pdone/lx-music-source'})
            assert tree_calls == ['pdone/lx-music-source', 'SomeOne/My.Sources'], tree_calls

            # A non-GitHub https URL is a script direct link, not a bad
            # repository (covered in the direct-link section below).
            # A /tree/<branch> address-bar URL names the same
            # repository and is accepted (dig 71-80 r2).
            for bad_repo in ('https://github.com/pdone/lx-music-source?x=1',
                             'https://github.com/onlyowner',
                             'owner/repo/extra',
                             '-bad/repo',
                             'owner/re..po',
                             'owner/..',
                             'owner/.git',
                             'not a repo',
                             ''):
                r = post('audio-sources/repo-list', {'repo': bad_repo}, expect=422)
                assert '仓库地址无效' in r.json()['detail'], r.text
            assert tree_calls == ['pdone/lx-music-source', 'SomeOne/My.Sources'], tree_calls

            # Missing/private repository and rate limit surface clear messages,
            # and failures are not cached.
            def missing(repo):
                raise ScriptError('仓库不存在或不是公开仓库', status=404)
            audio_sources.fetch_repo_tree = missing
            r = post('audio-sources/repo-list', {'repo': 'ghost/nope'}, expect=404)
            assert '不存在或不是公开仓库' in r.json()['detail']

            def limited(repo):
                raise ScriptError('GitHub 接口请求太频繁（速率限制），请稍等几分钟再点「列出音源」',
                                  status=502)
            audio_sources.fetch_repo_tree = limited
            r = post('audio-sources/repo-list', {'repo': 'ghost/nope'}, expect=502)
            assert '速率限制' in r.json()['detail']
        finally:
            audio_sources.fetch_repo_tree = real_tree
            audio_sources._repo_cache.clear()

        # Tree fetch against a mock transport: ok, rate limit, redirect, cap.
        real_repo_client = audio_sources._repo_http_client
        assert real_repo_client().follow_redirects is False
        real_repo_client().close()

        def tree_with_transport(handler, repo='someone/sources'):
            audio_sources._repo_http_client = lambda: httpx.Client(
                transport=httpx.MockTransport(handler), follow_redirects=False)
            try:
                return audio_sources.fetch_repo_tree(repo)
            finally:
                audio_sources._repo_http_client = real_repo_client

        seen = []

        def ok_handler(req):
            seen.append(str(req.url))
            if req.url.path == '/repos/someone/sources':
                return httpx.Response(200, json={'default_branch': 'dev'})
            return httpx.Response(200, json={'tree': tree})

        assert tree_with_transport(ok_handler) == ('dev', tree)
        assert seen == ['https://api.github.com/repos/someone/sources',
                        'https://api.github.com/repos/someone/sources/git/trees/dev?recursive=1'], seen
        for handler, status, needle in (
                (lambda req: httpx.Response(404, text='nope'), 404, '不存在或不是公开仓库'),
                (lambda req: httpx.Response(403, text='rate'), 502, '速率限制'),
                (lambda req: httpx.Response(429, text='rate'), 502, '速率限制'),
                (lambda req: httpx.Response(302, headers={'Location': 'https://evil.example/'}),
                 502, '重定向'),
                (lambda req: httpx.Response(500, text='x'), 502, 'HTTP 500'),
                (lambda req: httpx.Response(
                    200, content=b'x' * (audio_sources.REPO_API_MAX_BYTES + 1)), 502, '过大')):
            try:
                tree_with_transport(handler)
                raise AssertionError('tree fetch should have failed')
            except ScriptError as exc:
                assert exc.status == status and needle in str(exc), exc

        # Probe flow: prepare stashes, failed/skipped without force stores
        # nothing, force stores the exact prepared script, token is one-time.
        prepared = post('audio-sources/probe',
                        {'script': fake_script('探活源', '5.0'), 'name': '探活源'}).json()
        assert prepared['name'] == '探活源' and prepared['script'] == fake_script('探活源', '5.0')
        assert '探活源' not in [x['name'] for x in c.get(base + 'audio-sources').json()]
        post('audio-sources/probe-confirm',
             {'token': prepared['token'], 'status': 'failed', 'force': False}, expect=422)
        post('audio-sources/probe-confirm',
             {'token': prepared['token'], 'status': 'skipped', 'force': False}, expect=422)
        assert '探活源' not in [x['name'] for x in c.get(base + 'audio-sources').json()]
        forced = post('audio-sources/probe-confirm',
                      {'token': prepared['token'], 'status': 'skipped',
                       'force': True, 'enabled': False}).json()
        assert forced['name'] == '探活源' and forced['enabled'] is False
        assert forced['capabilities'] is None
        assert forced['script'] == fake_script('探活源', '5.0')
        post('audio-sources/probe-confirm',
             {'token': prepared['token'], 'status': 'ok'}, expect=404)
        dup_probe = post('audio-sources/probe',
                         {'script': fake_script('探活源', '5.0')}).json()
        dup_confirm = post('audio-sources/probe-confirm',
                           {'token': dup_probe['token'], 'status': 'ok'}, expect=409)
        assert '未重复导入' in dup_confirm.json()['detail']
        post('audio-sources/probe', {'script': 'x', 'url': good_url}, expect=422)
        post('audio-sources/probe', {}, expect=422)

        # Prepare by URL fetches once; confirm ok stores with source_url.
        audio_sources.fetch_import_script = lambda url: fake_script('地址探活源', '6.0')
        try:
            by_url = post('audio-sources/probe', {'url': good_url}).json()
        finally:
            audio_sources.fetch_import_script = real_fetch
        assert by_url['source_url'] == good_url
        assert 'description' in by_url and 'author' in by_url and 'homepage' in by_url
        stored = post('audio-sources/probe-confirm',
                      {'token': by_url['token'], 'status': 'ok'}).json()
        assert stored['name'] == '地址探活源' and stored['source_url'] == good_url
        assert stored['capabilities'] is None

        # The console rate limiter (90/min) is not under test here and the
        # capability checks below add many POSTs inside one minute.
        runtime.hits.clear()

        # Capabilities: confirm stores the sanitized declaration (unknown
        # platforms/actions/qualitys and the name field dropped, canonical
        # ordering), and both admin list and /v1/me carry it.
        cap_probe = post('audio-sources/probe',
                         {'script': fake_script('能力源', '7.0')}).json()
        capped = post('audio-sources/probe-confirm', {
            'token': cap_probe['token'], 'status': 'ok',
            'capabilities': {
                'wy': {'name': '网易云', 'actions': ['search', 'musicUrl', 'evil'],
                       'qualitys': ['flac', '128k', 'hires']},
                'tx': {'actions': ['musicUrl'], 'qualitys': ['320k']},
                'xx': {'actions': ['search'], 'qualitys': ['flac']},
                'kg': {'actions': 'search', 'qualitys': []},
            }}).json()
        expected_caps = {
            'wy': {'actions': ['musicUrl', 'search'], 'qualitys': ['128k', 'flac']},
            'tx': {'actions': ['musicUrl'], 'qualitys': ['320k']}}
        assert capped['capabilities'] == expected_caps, capped['capabilities']
        listed = {x['id']: x for x in c.get(base + 'audio-sources').json()}
        assert listed[capped['id']]['capabilities'] == expected_caps
        mine_caps = {x['id']: x for x in
                     c.get('/v1/me/audio-sources', headers=alice).json()}
        assert mine_caps[capped['id']]['capabilities'] == expected_caps

        # Forged/oversized capabilities sanitize to unknown, never 422 and
        # never stored raw.
        for index, junk in enumerate((
                'search', ['wy'], {'wy': {'actions': ['x'] * 500}},
                {f'p{i}': {'actions': ['search']} for i in range(100)})):
            junk_probe = post('audio-sources/probe', {
                'script': fake_script('垃圾能力源', '7.1', f'// junk {index}')}).json()
            junked = post('audio-sources/probe-confirm', {
                'token': junk_probe['token'], 'status': 'failed', 'force': True,
                'enabled': False, 'capabilities': junk}).json()
            assert junked['capabilities'] is None, (junk, junked['capabilities'])
            post(f"audio-sources/{junked['id']}/delete", {})
        assert audio_sources.sanitize_capabilities(None) is None
        assert audio_sources.decode_capabilities('not json') is None
        assert audio_sources.decode_capabilities(
            '{"wy":{"actions":["search"]}}') == \
            {'wy': {'actions': ['search'], 'qualitys': []}}

        # Rename / enable flips keep capabilities; editing the script
        # clears them back to unknown; re-saving identical bytes keeps them.
        # Resolved addresses follow the same line: disabling or replacing
        # the script drops this source's cached addresses at once (they
        # used to serve for the rest of the 30-min TTL), while a rename,
        # an enable, or an identical re-save keeps the warm cache, and
        # another source's entries are never touched.
        seed_resolved(capped['id'], 'seed-capped')
        seed_resolved(999001, 'seed-other')
        renamed_caps = post(f"audio-sources/{capped['id']}",
                            {'name': '能力源改名'}).json()
        assert renamed_caps['capabilities'] == expected_caps
        assert 'seed-capped' in resolve_module._resolved_cache
        post(f"audio-sources/{capped['id']}/state", {'enabled': False})
        assert 'seed-capped' not in resolve_module._resolved_cache
        assert 'seed-other' in resolve_module._resolved_cache
        seed_resolved(capped['id'], 'seed-capped')
        flipped = post(f"audio-sources/{capped['id']}/state",
                       {'enabled': True}).json()
        assert flipped['capabilities'] == expected_caps
        assert 'seed-capped' in resolve_module._resolved_cache
        same = post(f"audio-sources/{capped['id']}",
                    {'script': fake_script('能力源', '7.0')}).json()
        assert same['capabilities'] == expected_caps
        assert 'seed-capped' in resolve_module._resolved_cache
        edited = post(f"audio-sources/{capped['id']}",
                      {'script': fake_script('能力源', '7.0', '// changed')}).json()
        assert edited['capabilities'] is None
        assert 'seed-capped' not in resolve_module._resolved_cache
        assert 'seed-other' in resolve_module._resolved_cache
        resolve_module._resolved_cache.pop('seed-other', None)

        # Re-probe: prepare binds token to source id + script hash, confirm
        # updates only capabilities — no new row, script/enabled untouched.
        before_ids = [x['id'] for x in c.get(base + 'audio-sources').json()]
        reprobe = post(f"audio-sources/{capped['id']}/reprobe", {}).json()
        assert reprobe['source_id'] == capped['id']
        assert reprobe['script'] == fake_script('能力源', '7.0', '// changed')
        new_caps = {'kw': {'actions': ['musicSearch', 'musicUrl'],
                           'qualitys': ['128k', 'flac24bit']}}
        reprobed = post('audio-sources/probe-confirm', {
            'token': reprobe['token'], 'status': 'ok', 'enabled': False,
            'capabilities': new_caps}).json()
        assert reprobed['id'] == capped['id']
        assert reprobed['capabilities'] == {
            'kw': {'actions': ['musicUrl', 'musicSearch'],
                   'qualitys': ['128k', 'flac24bit']}}
        assert reprobed['enabled'] is True  # confirm enabled ignored on re-probe
        assert reprobed['script'] == fake_script('能力源', '7.0', '// changed')
        assert [x['id'] for x in c.get(base + 'audio-sources').json()] == before_ids
        post('audio-sources/probe-confirm',
             {'token': reprobe['token'], 'status': 'ok'}, expect=404)
        post('audio-sources/999999/reprobe', {}, expect=404)
        # A re-probe that never reached inited (no capabilities) keeps the
        # known label, even on a skipped verdict without force.
        reprobe2 = post(f"audio-sources/{capped['id']}/reprobe", {}).json()
        kept = post('audio-sources/probe-confirm', {
            'token': reprobe2['token'], 'status': 'skipped'}).json()
        assert kept['capabilities'] == reprobed['capabilities']
        # Editing the script between prepare and confirm voids the verdict.
        reprobe3 = post(f"audio-sources/{capped['id']}/reprobe", {}).json()
        post(f"audio-sources/{capped['id']}",
             {'script': fake_script('能力源', '7.0', '// changed again')})
        post('audio-sources/probe-confirm',
             {'token': reprobe3['token'], 'status': 'ok',
              'capabilities': new_caps}, expect=409)
        after_void = {x['id']: x for x in c.get(base + 'audio-sources').json()}
        assert after_void[capped['id']]['capabilities'] is None

        # SSRF guard: private/loopback/link-local targets never fetch.
        for bad in ('http://127.0.0.1/admin', 'http://[::1]/x', 'http://10.0.0.8/x',
                    'http://169.254.169.254/latest/meta-data/', 'http://192.168.1.1/x',
                    'ftp://example.com/x', 'https://user@example.com/x',
                    'https://example.com:8443/x'):
            r = post('audio-sources/probe-request', {'url': bad}, expect=422)
            assert 'secret' not in r.text
            verdict = post('audio-sources/probe-media', {'url': bad}).json()
            assert verdict['ok'] is False and verdict['kind'] == 'invalid', (bad, verdict)

        # Proxy + media verdicts against a mock transport, public DNS faked.
        real_resolve = audio_sources._resolve_host
        real_probe_client = audio_sources._probe_http_client
        audio_sources._resolve_host = lambda host: ['93.184.216.34']

        def probe_handler(req):
            path = req.url.path
            if path == '/api':
                assert 'Chrome/120' in req.headers.get('user-agent', ''), req.headers
                return httpx.Response(200, json={'url': 'https://cdn.example/song.mp3'},
                                      headers={'X-Sign': 'abc'})
            if path == '/echo':
                return httpx.Response(200, json={
                    'method': req.method,
                    'content_type': req.headers.get('content-type', ''),
                    'body': req.content.decode('utf-8', 'replace')})
            if path == '/bin':
                return httpx.Response(200, content=b'\x00\x01\x02hello',
                                      headers={'Content-Type': 'application/octet-stream'})
            if path == '/big':
                return httpx.Response(200, content=b'x' * (3 * 1024 * 1024))
            if path == '/redir-private':
                return httpx.Response(302, headers={'Location': 'http://127.0.0.1/admin'})
            if path == '/dead.mp3':
                return httpx.Response(410, text='gone')
            if path == '/voice.mp3':
                return httpx.Response(206, content=b'ID3' + b'x' * 39,
                                      headers={'Content-Range': 'bytes 0-41/181000',
                                               'Content-Type': 'audio/mpeg'})
            if path == '/song.ogg':
                return httpx.Response(206, content=b'x' * 42,
                                      headers={'Content-Range': 'bytes 0-41/5000000',
                                               'Content-Type': 'audio/ogg'})
            if path == '/song.mp3':
                return httpx.Response(206, content=b'ID3' + b'x' * 39,
                                      headers={'Content-Range': 'bytes 0-41/5000000',
                                               'Content-Type': 'audio/mpeg'})
            return httpx.Response(404, text='nope')

        audio_sources._probe_http_client = lambda timeout=None: httpx.Client(
            transport=httpx.MockTransport(probe_handler), follow_redirects=False)
        try:
            proxied = post('audio-sources/probe-request',
                           {'url': 'https://backend.example/api', 'method': 'GET'}).json()
            assert proxied['status'] == 200 and 'cdn.example' in proxied['body']
            assert proxied['headers'].get('x-sign') == 'abc', proxied['headers']
            assert proxied['statusMessage'] == 'OK'
            # formData dict and string both urlencode like the client host.
            echoed = post('audio-sources/probe-request',
                          {'url': 'https://backend.example/echo', 'method': 'POST',
                           'form_data': {'a': '晴天', 'b': '2'}}).json()
            assert 'application/x-www-form-urlencoded' in echoed['body'], echoed
            assert 'a=%E6%99%B4%E5%A4%A9' in echoed['body'], echoed
            echoed = post('audio-sources/probe-request',
                          {'url': 'https://backend.example/echo', 'method': 'POST',
                           'form_data': 'x=1&y=2', 'timeout_ms': 3000}).json()
            assert 'x=1&y=2' in echoed['body'], echoed
            # binary answers come back base64, oversize bodies truncate.
            binary = post('audio-sources/probe-request',
                          {'url': 'https://backend.example/bin', 'binary': True}).json()
            assert binary['body'] is None and binary['body_base64'], binary
            big = post('audio-sources/probe-request',
                       {'url': 'https://backend.example/big'}).json()
            assert big['truncated'] is True and len(big['body']) <= 2 * 1024 * 1024
            post('audio-sources/probe-request',
                 {'url': 'https://backend.example/redir-private'}, expect=422)
            for path, kind, needle in (
                    ('/dead.mp3', 'dead', 'HTTP 410'),
                    ('/voice.mp3', 'placeholder', '占位'),
                    ('/song.ogg', 'not_audio', '.ogg')):
                verdict = post('audio-sources/probe-media',
                               {'url': 'https://cdn.example' + path,
                                'duration_ms': 269000}).json()
                assert verdict['ok'] is False and verdict['kind'] == kind, verdict
                assert needle in verdict['message'], verdict
            verdict = post('audio-sources/probe-media',
                           {'url': 'https://cdn.example/song.mp3',
                            'duration_ms': 269000}).json()
            assert verdict['ok'] is True and verdict['kind'] == 'playable', verdict
        finally:
            audio_sources._resolve_host = real_resolve
            audio_sources._probe_http_client = real_probe_client


        # Script direct links: the repo box lists one item, probe-confirm
        # and import upgrade a same-name source in place, and the exact
        # same script is a 409. Fetch and DNS are mocked throughout.
        direct_url = 'https://scripts.example/fish.js'
        direct_scripts = {direct_url: fake_script('直链源', '2.0')}
        direct_calls = []
        real_resolve_direct = audio_sources._resolve_host
        audio_sources._resolve_host = lambda host: ['93.184.216.34']
        audio_sources.fetch_direct_script = (
            lambda url: direct_calls.append(url) or direct_scripts[url])
        try:
            existing = post('audio-sources',
                            {'script': fake_script('直链源', '1.0')}).json()
            listed = post('audio-sources/repo-list', {'repo': direct_url}).json()
            assert listed['direct'] is True and listed['repo'] == ''
            assert len(listed['items']) == 1
            item = listed['items'][0]
            assert item['name'] == '直链源' and item['version'] == '2.0'
            assert item['url'] == direct_url and item['direct'] is True
            assert item['imported'] is False and item['update'] is True
            assert item['existing_version'] == '1.0'

            # Probe prepare by direct link; confirm upgrades the same row.
            prepared = post('audio-sources/probe', {'url': direct_url}).json()
            assert prepared['name'] == '直链源' and prepared['version'] == '2.0'
            assert prepared['source_url'] == direct_url
            seed_resolved(existing['id'], 'seed-upgrade')
            upgraded = post('audio-sources/probe-confirm', {
                'token': prepared['token'], 'status': 'ok', 'enabled': False,
                'capabilities': {'wy': {'actions': ['musicUrl'],
                                        'qualitys': ['320k']}}}).json()
            assert upgraded['id'] == existing['id'] and upgraded['updated'] is True
            # Same-name upgrade keeps the standing enabled state (the
            # confirm's enabled=False does not disable an enabled source).
            assert upgraded['version'] == '2.0' and upgraded['enabled'] is True
            assert upgraded['source_url'] == direct_url
            assert upgraded['script'] == fake_script('直链源', '2.0')
            assert upgraded['capabilities'] == {
                'wy': {'actions': ['musicUrl'], 'qualitys': ['320k']}}
            assert 'seed-upgrade' not in resolve_module._resolved_cache
            same_name = [x for x in c.get(base + 'audio-sources').json()
                         if x['name'] == '直链源']
            assert len(same_name) == 1

            # The same script again: listed as imported, confirm/import 409.
            listed = post('audio-sources/repo-list', {'repo': direct_url}).json()
            item = listed['items'][0]
            assert item['imported'] is True and item['update'] is False
            prepared = post('audio-sources/probe', {'url': direct_url}).json()
            dup = post('audio-sources/probe-confirm',
                       {'token': prepared['token'], 'status': 'ok'}, expect=409)
            assert '已在库中' in dup.json()['detail']
            post('audio-sources/import', {'url': direct_url}, expect=409)

            # /import with a newer script upgrades in place too. It
            # observes no capabilities, so the old script's label clears
            # to unknown (same as editing the script), a disabled source
            # stays disabled despite enabled=True, and addresses the old
            # script resolved are dropped instead of serving out the TTL.
            post(f"audio-sources/{existing['id']}/state", {'enabled': False})
            seed_resolved(existing['id'], 'seed-direct')
            direct_scripts[direct_url] = fake_script('直链源', '2.1')
            imported = post('audio-sources/import',
                            {'url': direct_url, 'enabled': True}).json()
            assert imported['id'] == existing['id'] and imported['updated'] is True
            assert imported['version'] == '2.1' and imported['enabled'] is False
            assert imported['capabilities'] is None
            assert 'seed-direct' not in resolve_module._resolved_cache

            # A brand-new direct source imports as a new row.
            direct_scripts['https://scripts.example/new.js'] = \
                fake_script('直链新源', '1.0')
            listed = post('audio-sources/repo-list',
                          {'repo': 'https://scripts.example/new.js'}).json()
            item = listed['items'][0]
            assert item['imported'] is False and item['update'] is False
            prepared = post('audio-sources/probe',
                            {'url': 'https://scripts.example/new.js'}).json()
            created = post('audio-sources/probe-confirm',
                           {'token': prepared['token'], 'status': 'ok'}).json()
            assert created['updated'] is False and created['id'] != existing['id']
            # Deleting drops its resolved addresses too.
            seed_resolved(created['id'], 'seed-created')
            post(f"audio-sources/{created['id']}/delete", {})
            assert 'seed-created' not in resolve_module._resolved_cache

            # A Raw address in the repo box lists as a direct item as well.
            audio_sources.fetch_import_script = \
                lambda url: fake_script('直链源', '2.1')
            try:
                listed = post('audio-sources/repo-list', {'repo': good_url}).json()
            finally:
                audio_sources.fetch_import_script = real_fetch
            assert listed['direct'] is True
            assert listed['items'][0]['imported'] is True

            # Non-script content is refused at listing, probe and import.
            direct_scripts['https://scripts.example/page'] = \
                '<html><body>hi</body></html>'
            r = post('audio-sources/repo-list',
                     {'repo': 'https://scripts.example/page'}, expect=422)
            assert '不是有效的 LX 音源脚本' in r.json()['detail']
            post('audio-sources/probe',
                 {'url': 'https://scripts.example/page'}, expect=422)
            post('audio-sources/import',
                 {'url': 'https://scripts.example/page'}, expect=422)

            # Private / non-https direct links never reach the fetcher.
            before = list(direct_calls)
            for bad in ('https://127.0.0.1/x.js', 'https://192.168.1.1/x.js',
                        'https://[::1]/x.js', 'http://scripts.example/x.js',
                        'https://user@scripts.example/x.js',
                        'https://scripts.example:8443/x.js'):
                post('audio-sources/repo-list', {'repo': bad}, expect=422)
                post('audio-sources/probe', {'url': bad}, expect=422)
                post('audio-sources/import', {'url': bad}, expect=422)
            assert direct_calls == before, direct_calls
            post(f"audio-sources/{existing['id']}/delete", {})
        finally:
            audio_sources._resolve_host = real_resolve_direct
            audio_sources.fetch_direct_script = real_direct_fetch

        # Direct fetch implementation against a mock transport: https-only
        # redirects, SSRF re-checked per hop, 5 MB truncation is an error
        # (never a cut-off script), upstream status named.
        real_probe_client_direct = audio_sources._probe_http_client
        audio_sources._resolve_host = lambda host: ['93.184.216.34']

        def direct_with_transport(handler):
            audio_sources._probe_http_client = lambda timeout=None: httpx.Client(
                transport=httpx.MockTransport(handler), follow_redirects=False)
            try:
                return audio_sources.fetch_direct_script(
                    'https://scripts.example/fish.js')
            finally:
                audio_sources._probe_http_client = real_probe_client_direct

        try:
            assert direct_with_transport(
                lambda req: httpx.Response(200, text=fake_script())) == fake_script()

            def redir_ok(req):
                if req.url.host == 'scripts.example':
                    return httpx.Response(
                        302, headers={'Location': 'https://cdn.example/fish.js'})
                return httpx.Response(200, text=fake_script('跳转源', '1.0'))

            assert '跳转源' in direct_with_transport(redir_ok)
            for handler, status, needle in (
                    (lambda req: httpx.Response(
                        302, headers={'Location': 'http://cdn.example/fish.js'}),
                     422, '非 https'),
                    (lambda req: httpx.Response(
                        302, headers={'Location': 'https://127.0.0.1/fish.js'}),
                     422, '内网'),
                    (lambda req: httpx.Response(404, text='nope'),
                     404, '文件不存在（HTTP 404）'),
                    (lambda req: httpx.Response(503, text='x'),
                     502, '对方服务器错误（HTTP 503）'),
                    (lambda req: httpx.Response(
                        200, content=b'x' * (MAX_SCRIPT_BYTES + 1)),
                     422, '5 MB')):
                try:
                    direct_with_transport(handler)
                    raise AssertionError('direct fetch should have failed')
                except ScriptError as exc:
                    assert exc.status == status and needle in str(exc), exc
        finally:
            audio_sources._resolve_host = real_resolve_direct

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
        assert any(a == '更新音源' for a, _ in rows)
        assert any(a == '删除音源' for a, _ in rows)
        assert all(MARKER not in target and 'token=' not in target for _, target in rows)

        # Admin UI ships the sources section and escapes interpolated values.
        page = c.get('/admin/app.js')
        assert page.status_code == 200 and '音源管理' in page.text
        assert 'audio-sources/probe' in page.text and 'esc(s.name)' in page.text
        assert 'audio-sources/repo-list' in page.text and '列出音源' in page.text
        assert 'https://github.com/pdone/lx-music-source' in page.text
        assert '仓库导入' in page.text and '粘贴脚本' in page.text and 'Raw 地址' in page.text
        # Script direct links: repo box accepts them, the Raw page is a
        # direct-link page, and a same-name item offers 更新 not 导入.
        assert '仓库地址或脚本直链' in page.text and '脚本直链' in page.text
        assert '任意 https 公网直链' in page.text
        assert "item.update?'更新':'导入'" in page.text
        assert '更新将覆盖' in page.text and 'item.direct' in page.text
        assert 'saved.updated' in page.text
        assert 'src-mode' in page.text and '只支持 pdone' not in page.text
        assert '已导入' in page.text and 'esc(meta)' in page.text
        assert "$('srcScript').value=source.script" in page.text
        assert 'probeAndImport' in page.text and '仍要导入' in page.text
        assert '检测正常' in page.text and '未入库' in page.text
        # One-click batch probe: button, per-row log line, progress counts,
        # stop, and selective import reusing the probe token.
        assert '一键探活' in page.text and 'src-probe-all' in page.text
        assert '停止探活' in page.text and 'src-progress' in page.text
        assert 'probe-log' in page.text and '✓ 正常' in page.text
        assert '✗ 失败' in page.text and '? 未检测' in page.text
        assert 'repoProbeLogs' in page.text and 'expiresAt' in page.text
        assert '探活结果已过期，正在重新探活' in page.text
        assert 'runBatch' in page.text and 'concurrency:2' in page.text
        assert 'startDelayMs:400' in page.text and 'AbortController' in page.text
        assert '正在停止…' in page.text and '耗时' in page.text
        assert 'sessionStorage' in page.text and 'imun-admin-ui' in page.text
        assert '脚本为空，请先粘贴脚本内容' in page.text
        assert '未入库 · ' in page.text and '已导入音源' in page.text
        assert '已删除音源' in page.text and '已保存音源' in page.text
        assert 'today_error_breakdown' in page.text
        assert '能力未知' in page.text and 'capabilityChip' in page.text
        assert 'cap-search' in page.text and 'src-reprobe' in page.text
        # Version display never doubles the v; probing disables the
        # row's buttons; collapsing the accounts fold resets shotTimer
        # (suspend) so screenshot polling resumes on re-expand.
        assert 'versionLabel' in page.text and "'v'+s.version" not in page.text
        assert "'v'+item.version" not in page.text
        assert 'reprobeDisabled' in page.text and 'probing?' in page.text
        assert 'suspend:stopShot' in page.text and 'shotInFlight' in page.text
        css = c.get('/admin/screen.css').text
        assert 'repeat(2,minmax(0,1fr))' in css  # 320px src-actions
        assert '重新探活' in page.text and 'reprobeSource' in page.text
        assert 'capabilities:verdict.capabilities' in page.text
        assert 'capabilities:log.capabilities' in page.text
        assert 'capabilities:fresh.capabilities' in page.text
        probe_page = c.get('/admin/probe.js')
        assert probe_page.status_code == 200 and 'ImunProbe' in probe_page.text
        assert 'capabilitySummary' in probe_page.text
        assert '支持搜索' in probe_page.text and '仅换地址' in probe_page.text
        assert '网易云' in probe_page.text and 'QQ音乐' in probe_page.text
        assert 'PROBE_KEYWORDS' in probe_page.text and '探活没找到可测的歌' in probe_page.text
        assert 'probe-worker.js' in probe_page.text and 'createObjectURL' not in probe_page.text
        # CSP split: the admin page stays strict (worker-src 'self', no
        # unsafe-eval); only the same-origin probe worker response allows
        # eval, sealed with connect-src 'none'. A Blob worker inheriting the
        # page CSP is what broke probing on a real phone.
        page_csp = c.get('/admin/').headers['content-security-policy']
        assert "worker-src 'self'" in page_csp and 'unsafe-eval' not in page_csp
        assert 'unsafe-eval' not in probe_page.headers['content-security-policy']
        worker_page = c.get('/admin/probe-worker.js')
        assert worker_page.status_code == 200 and 'lxWorkerMain' in worker_page.text
        worker_csp = worker_page.headers['content-security-policy']
        assert "script-src 'unsafe-eval'" in worker_csp
        assert "connect-src 'none'" in worker_csp and "default-src 'none'" in worker_csp
        assert "worker-src 'none'" in worker_csp

        # Rate-limit buckets: with the 90/min console bucket exhausted,
        # batch-probe reprobe/confirm and the account check poll still
        # go through (console-probe), while ordinary console actions
        # and the manual provider catalog check stay limited.
        from collections import deque
        from time import monotonic
        runtime.hits[('console', 'testclient')] = deque([monotonic()] * 90)
        try:
            assert c.post(base + 'audio-sources/test', headers=headers,
                          json={'script': fake_script()}).status_code == 429
            assert c.post(base + 'providers/netease/check', headers=headers,
                          json={}).status_code == 429
            assert post(f"audio-sources/{again['id']}/reprobe", {}).status_code == 200
            post('audio-sources/probe-confirm',
                 {'token': 'no-such-token', 'status': 'ok'}, expect=404)
            assert c.post(base + 'accounts/unknown/check', headers=headers,
                          json={}).status_code == 404
        finally:
            runtime.hits.clear()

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
