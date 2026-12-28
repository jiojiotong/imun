"""Deep audit round 4, passes 36-40 regressions.

36 source import/probe/update/disable chain, 37 playback-log
counting, 38 Chinese specific errors, 39 boundary values,
40 concurrency races. Isolated temp SQLite in a subprocess.
"""
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import unittest


class DeepAudit3639Tests(unittest.TestCase):
    def test_isolated_3639(self):
        with tempfile.TemporaryDirectory() as root:
            subprocess.run(
                [sys.executable, '-B', str(Path(__file__).resolve())],
                check=True, cwd=Path(__file__).resolve().parents[1],
                env={**os.environ,
                     'DATABASE_URL': 'sqlite:///' + root + '/audit.db',
                     'REGISTER_ENABLED': 'true',
                     'JWT_SECRET': secrets.token_urlsafe(44),
                     'TEST_3639_DIR': root})


def fake_script(name='测试音源', version='1.0.0', extra=''):
    return (f"/*\n * @name {name}\n * @version {version}\n */\n"
            "const { EVENT_NAMES, on, send } = globalThis.lx\n"
            "on(EVENT_NAMES.request, () => Promise.resolve('x'))\n"
            "send(EVENT_NAMES.inited, { sources: {} })\n" + extra)


def exercise():
    import asyncio
    import threading
    import time

    from fastapi import HTTPException
    from fastapi.testclient import TestClient

    from app import admin as admin_module
    from app import audio_sources, playback_logs
    from app import resolve as resolve_module
    from app.db import AudioSource, PlaybackLog, SessionLocal, User
    from app.main import _BodyLimit, _validation_detail, app
    from app.ops import ServiceState
    from app.schemas import clean_url

    # --- 36: BOM header, truncated repo tree -------------------
    assert audio_sources.parse_header(
        '\ufeff/*\n@name X源\n@version 2.0\n*/\nmusicUrl')['name'] == 'X源'
    original_json = audio_sources._github_json
    audio_sources._github_json = lambda url, **k: (
        {'default_branch': 'main'} if url.endswith('/repos/a/b')
        else {'tree': [], 'truncated': True})
    try:
        audio_sources.fetch_repo_tree('a/b')
        raise AssertionError('truncated tree accepted')
    except audio_sources.ScriptError as exc:
        assert '不完整' in str(exc), exc
    finally:
        audio_sources._github_json = original_json

    # --- 39: probe_media survives a 5000-digit content-length --
    original_fetch = audio_sources.fetch_public
    audio_sources.fetch_public = lambda *a, **k: {
        'status': 200,
        'headers': {'content-type': 'audio/mpeg',
                    'content-length': '9' * 5000},
        'body': b'ID3' + b'\0' * 40,
        'url': 'https://example.invalid/x.mp3', 'truncated': False}
    try:
        verdict = audio_sources.probe_media(
            'https://example.invalid/x.mp3')
        # No 500; the unparseable length is unknown size, and a
        # 43-byte body read to the end is a placeholder (pass 35:
        # unknown total no longer passes as playable).
        assert not verdict['ok'], verdict
        assert verdict['kind'] == 'placeholder', verdict
    finally:
        audio_sources.fetch_public = original_fetch
    assert clean_url('https://x/a b') == ''
    assert clean_url('https://x/a\nb') == ''
    assert clean_url('https://x/a.jpg') == 'https://x/a.jpg'

    # --- 38/39: body-limit paths are exact ----------------------
    script_limit = _BodyLimit._limit('/admin/api/audio-sources/probe')
    assert script_limit > 1024 * 1024
    assert _BodyLimit._limit(
        '/admin/api/audio-sources/3/state') < script_limit
    assert _BodyLimit._limit(
        '/admin/api/audio-sourcesXYZ') < script_limit
    # Order limit scales with the playlist song cap (pass 38).
    assert _BodyLimit._limit('/v1/me/playlists/3/songs/order') \
        == max(1024 * 1024, 10000 * 384)
    assert _BodyLimit._limit('/anything/songs/order') < 1024 * 1024

    with TestClient(app, base_url='https://testserver',
                    raise_server_exceptions=False) as c:
        from app.ops import runtime as _rt7; _rt7.controls.registration = True  # round7 fail-closed
        account = {'email': 'audit@example.com',
                   'password': secrets.token_urlsafe(20)}
        user = c.post('/v1/auth/register', json=account).json()
        auth = {'Authorization': 'Bearer ' + user['access_token']}
        # 38: field labels are Chinese, bad JSON says so.
        r = c.post('/v1/me/resolve', headers=auth,
                   json={'title': '歌', 'quality': 'bogus'})
        assert r.status_code == 422 and '音质' in r.text, r.text
        r = c.post('/v1/me/resolve', headers={
            **auth, 'Content-Type': 'application/json'},
            content=b'{bad json')
        assert r.status_code == 422 and 'JSON' in r.text, r.text
        r = c.get('/v1/me/cache/x.mp3?exp=' + '9' * 5000 + '&sig=abc')
        assert '过期时间' in r.text, r.text
        # 39: control-only title is rejected, not resolved.
        r = c.post('/v1/me/resolve', headers=auth,
                   json={'title': '\x00\x01', 'artists': ['\n']})
        assert r.status_code == 422, r.text
        # 39: playlist order provider is a closed set.
        created = c.post('/v1/me/playlists', headers=auth,
                         json={'title': '审计歌单'}).json()
        r = c.put(f"/v1/me/playlists/{created['id']}/songs/order",
                  headers=auth,
                  json={'songs': [['bogus-provider', '1']]})
        assert r.status_code == 422 and '平台' in r.text, r.text

    # --- 36: repo-list update preview + edit clears source_url -
    with SessionLocal() as db:
        source = AudioSource(
            name='fish_music', script=fake_script('fish_music', '1.9.0'),
            version='1.9.0', enabled=False,
            source_url='https://raw.githubusercontent.com/pdone/'
                       'lx-music-source/main/fish_music/1.9.0.js')
        db.add(source)
        db.commit()
        source_id = source.id
    original_list = audio_sources.repo_source_list
    audio_sources.repo_source_list = lambda repo: [{
        'name': 'fish_music', 'path': 'fish_music/1.8.0.js',
        'url': 'https://raw.githubusercontent.com/pdone/'
               'lx-music-source/main/fish_music/1.8.0.js',
        'latest': False, 'version': '1.8.0', 'sha': 'deadbeef'}]
    try:
        with SessionLocal() as db:
            listed = admin_module.list_repo_audio_sources(
                admin_module.AudioSourceRepoList(
                    repo='pdone/lx-music-source'), db=db)
        item = listed['items'][0]
        assert item['update'] is True, item
        assert item['existing_version'] == '1.9.0', item
        assert item['existing_enabled'] is False, item
        assert item['version_downgrade'] is True and item['warning'], item
    finally:
        audio_sources.repo_source_list = original_list
    with SessionLocal() as db:
        admin_module.update_audio_source(
            source_id,
            admin_module.AudioSourceUpdate(
                script=fake_script('fish_music', '1.9.0', '// edited')),
            db=db)
    with SessionLocal() as db:
        assert db.get(AudioSource, source_id).source_url == ''

    # --- 36/40: retired script cannot re-file resolved cache ---
    req = resolve_module.ResolveRequest(title='墓碑歌', artists=['甲'])
    candidate = resolve_module._Candidate(
        {'id': 777, 'name': '旧源', 'script_hash': 'abc123'},
        'wy', 'flac', {'songmid': '1'})
    resolve_module.evict_resolved_for_source(777, 'abc123')
    assert resolve_module._store_resolved(
        req, candidate, 'https://example.invalid/x.flac',
        confirmed=True) is None
    candidate.source['script_hash'] = 'newhash'
    assert resolve_module._store_resolved(
        req, candidate, 'https://example.invalid/x.flac',
        confirmed=True) is not None
    resolve_module.evict_resolved_for_source(777)

    # --- 40: concurrent duplicate source create ----------------
    outcomes = []
    def create_same():
        try:
            with SessionLocal() as db:
                admin_module.create_audio_source(
                    admin_module.AudioSourceCreate(
                        script=fake_script('并发源', '1.0.0')), db=db)
            outcomes.append('ok')
        except HTTPException as exc:
            outcomes.append(exc.status_code)
    threads = [threading.Thread(target=create_same) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert outcomes.count('ok') == 1, outcomes
    assert outcomes.count(409) == 3, outcomes

    # --- 40: pending probes under concurrency ------------------
    # Capacity refuses explicitly (429) instead of silently
    # evicting the oldest token (pass 35).
    tokens, refusals = [], []
    def prepare():
        try:
            tokens.append(audio_sources.create_pending_probe(
                fake_script(), 'n', '1', ''))
        except audio_sources.ScriptError as exc:
            refusals.append(exc.status)
    threads = [threading.Thread(target=prepare) for _ in range(40)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(tokens) + len(refusals) == 40
    assert all(status == 429 for status in refusals)
    assert len(set(tokens)) == len(tokens)
    assert len(audio_sources._pending_probes) <= 32

    # --- 37: health excludes non-verdicts ----------------------
    with SessionLocal() as db:
        uid = db.query(User).first().id
        rows = []
        for i in range(10):
            rows.append(PlaybackLog(
                user_id=uid, title=f'忙歌{i}', artist='甲',
                platform='wy', source_name='忙源',
                source_managed_id=901, result='fail',
                reason='音源繁忙', quality='flac'))
            rows.append(PlaybackLog(
                user_id=uid, title=f'缓存歌{i}', artist='甲',
                platform='wy', source_name='缓存源',
                source_managed_id=902, result='success',
                reason='缓存命中', quality='flac'))
            rows.append(PlaybackLog(
                user_id=uid, title=f'未确认歌{i}', artist='甲',
                platform='wy', source_name='未确认源',
                source_managed_id=903, result='success',
                reason='验活未确认', quality='flac'))
        rows.append(PlaybackLog(
            user_id=uid, title='真歌', artist='甲', platform='wy',
            source_name='真源', source_managed_id=904,
            result='fail', reason='HTTP 410', quality='flac',
            duration_ms=100))
        # Same name, two managed ids: by_source must not merge.
        for managed in (905, 906):
            rows.append(PlaybackLog(
                user_id=uid, title='同名歌', artist='甲', platform='wy',
                source_name='同名源', source_managed_id=managed,
                result='success', reason='', quality='flac',
                duration_ms=50))
        db.add_all(rows)
        db.commit()
        health = {h['source_managed_id']: h
                  for h in playback_logs.source_health(db)}
        assert 901 not in health and 902 not in health, health
        assert 903 not in health, health
        assert health[904]['fail'] == 1
        data = playback_logs.recent(db, 1)
        same_name = [r for r in data['by_source']
                     if r['source_name'] == '同名源']
        assert len(same_name) == 2, same_name
        assert '不计' in data['counting']['source_health']

    # --- 37: log batch keeps one attempt per source first ------
    captured = {}
    original_record = playback_logs.record
    def capture(db, user_id, batch):
        captured['items'] = batch.items
        return len(batch.items)
    playback_logs.record = capture
    try:
        attempts = [
            {'source_name': '甲源', 'source_id': 1, 'platform': 'wy',
             'quality': q, 'result': 'fail', 'reason': 'HTTP 410',
             'duration_ms': 10}
            for q in ('flac', '320k', '128k')] * 8
        attempts.append(
            {'source_name': '乙源', 'source_id': 2, 'platform': 'wy',
             'quality': 'flac', 'result': 'fail', 'reason': 'HTTP 404',
             'duration_ms': 10})
        resolve_module._record_logs(1, req, attempts, None, 100)
        names = [item.source_name for item in captured['items']]
        assert '乙源' in names, names
    finally:
        playback_logs.record = original_record

    # --- 37: attempt duration excludes launch delay ------------
    class FakePool:
        async def call(self, *args, **kwargs):
            return {'url': 'https://example.invalid/x.flac'}
    original_pool = resolve_module.pool
    original_probe = resolve_module._probe
    resolve_module.pool = FakePool()
    async def fake_probe(url, duration_ms, timeout):
        return {'ok': True}
    resolve_module._probe = fake_probe
    try:
        slow = resolve_module._Candidate(
            {'id': 1, 'name': '慢启动源'}, 'wy', 'flac', {'songmid': '1'})
        slow.delay = 0.4
        kind, _url, _reason, ms = asyncio.run(
            resolve_module._run_candidate(
                slow, req, time.monotonic() + 5))
        assert kind == 'live' and ms < 200, (kind, ms)
    finally:
        resolve_module.pool = original_pool
        resolve_module._probe = original_probe

    # --- 40: traffic count/flush race --------------------------
    state = ServiceState()
    class FakeRequest:
        scope = {'route': None}
    stop = threading.Event()
    def counter():
        while not stop.is_set():
            state.count(FakeRequest(), 500)
    def flusher():
        while not stop.is_set():
            try:
                state.flush()
            except Exception:
                pass
    threads = [threading.Thread(target=counter) for _ in range(2)]
    threads += [threading.Thread(target=flusher) for _ in range(2)]
    for t in threads:
        t.start()
    time.sleep(0.5)
    stop.set()
    for t in threads:
        t.join()
    state.flush()
    with SessionLocal() as db:
        from app.ops import Traffic
        total = sum(row.total for row in db.query(Traffic).all())
    assert total > 0
    assert not state.pending


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    exercise()
    print('deep audit 36-40 tests OK')
