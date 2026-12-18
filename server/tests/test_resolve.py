"""Server-side LX resolve: real Node workers, fake source scripts.

Isolated temp SQLite in a subprocess, like test_playback_logs. The
network seams (audio_sources.probe_request / probe_media) are patched
except for the SSRF case, which delegates to the real guard.
"""
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import unittest


class ResolveTests(unittest.TestCase):
    def test_isolated_resolve(self):
        with tempfile.TemporaryDirectory() as root:
            subprocess.run(
                [sys.executable, '-B', str(Path(__file__).resolve())], check=True,
                cwd=Path(__file__).resolve().parents[1],
                env={**os.environ,
                     'DATABASE_URL': 'sqlite:///' + root + '/ops.db',
                     'JWT_SECRET': secrets.token_urlsafe(44),
                     'TEST_RESOLVE_DIR': root,
                     'SONG_CACHE_DIR': root + '/cache',
                     'SONG_CACHE_NAS_DIR': root + '/nas'})


FAST = """
const {EVENT_NAMES, on, send, request} = globalThis.lx
on(EVENT_NAMES.request, async ({source, action, info}) => {
  if (action === 'search') {
    await new Promise(r => setTimeout(r, 1200))
    return [{name: '晴天', singer: '周杰伦', id: 'tx123', source: 'tx', interval: '04:29'}]
  }
  const id = info.musicInfo.songmid
  if (id === 'race') await new Promise(r => setTimeout(r, 800))
  if (id === 'bad' || id === 'quick2') throw new Error('wy dead https://secret.example/x')
  if (id === 'count') {
    await new Promise((resolve, reject) => request(
      'https://count.example/hit', {}, (err) => err ? reject(err) : resolve()))
    return 'https://cdn.example/count.flac'
  }
  if (source === 'tx') return 'https://cdn.example/tx.flac'
  return 'https://cdn.example/fast-' + info.type + '.flac'
})
send(EVENT_NAMES.inited, {sources: {
  wy: {type: 'music', actions: ['musicUrl', 'search'], qualitys: ['flac', '320k']},
  tx: {type: 'music', actions: ['musicUrl', 'search'], qualitys: ['flac']},
}})
"""

SLOW = """
const {EVENT_NAMES, on, send, request} = globalThis.lx
on(EVENT_NAMES.request, async ({action, info}) => {
  if (action === 'search') return []
  if (info.musicInfo.songmid === 'quick2') return 'https://cdn.example/slow-quick.flac'
  await new Promise((resolve, reject) => request(
    'https://slow.example/api', {}, (err) => err ? reject(err) : resolve()))
  return 'https://cdn.example/slow.flac'
})
send(EVENT_NAMES.inited, {sources: {
  wy: {type: 'music', actions: ['musicUrl', 'search'], qualitys: ['flac']},
}})
"""

FAILER = """
const {EVENT_NAMES, on, send} = globalThis.lx
on(EVENT_NAMES.request, async () => {
  throw new Error('kw backend down https://secret.example/y')
})
send(EVENT_NAMES.inited, {sources: {
  kw: {type: 'music', actions: ['musicUrl'], qualitys: ['flac']},
}})
"""

TIER = """
const {EVENT_NAMES, on, send} = globalThis.lx
on(EVENT_NAMES.request, async ({info}) => {
  if (info.type === 'flac') return 'https://cdn.example/dead.flac'
  return 'https://cdn.example/live-' + info.type + '.flac'
})
send(EVENT_NAMES.inited, {sources: {
  kg: {type: 'music', actions: ['musicUrl'], qualitys: ['flac', '320k', '128k']},
}})
"""

SSRF = """
const {EVENT_NAMES, on, send, request} = globalThis.lx
on(EVENT_NAMES.request, async ({action}) => {
  if (action === 'search') return []
  const err = await new Promise(resolve => request(
    'http://127.0.0.1/healthz', {}, (e) => resolve(e)))
  throw new Error('blocked: ' + (err && err.message))
})
send(EVENT_NAMES.inited, {sources: {
  mg: {type: 'music', actions: ['musicUrl', 'search'], qualitys: ['flac']},
}})
"""

CRYPTO = """
const {EVENT_NAMES, on, send, utils} = globalThis.lx
on(EVENT_NAMES.request, async () => {
  const md5 = utils.crypto.md5('abc')
  const enc = utils.buffer.bufToString(utils.crypto.aesEncrypt(
    utils.buffer.from('0123456789abcdef'), 'aes-128-ecb',
    utils.buffer.from('0123456789abcdef')), 'hex')
  const globals = [typeof process, typeof require, typeof fetch, typeof Buffer].join('-')
  return 'https://cdn.example/' + md5 + '/' + enc + '/' + globals + '.flac'
})
send(EVENT_NAMES.inited, {sources: {
  mg: {type: 'music', actions: ['musicUrl'], qualitys: ['flac']},
}})
"""

HANG = """
const {EVENT_NAMES, on, send} = globalThis.lx
on(EVENT_NAMES.request, async ({info}) => {
  if (info.musicInfo.songmid === 'hang') { while (true) {} }
  return 'https://cdn.example/qs.flac'
})
send(EVENT_NAMES.inited, {sources: {
  qs: {type: 'music', actions: ['musicUrl'], qualitys: ['flac']},
}})
"""

BROKEN = "throw new Error('boom at load')\n"


def exercise():
    import time
    from types import SimpleNamespace

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from fastapi.testclient import TestClient

    from app import audio_sources, resolve as resolve_module
    from app.db import AudioSource, PlaybackLog, SessionLocal, engine
    from app.main import app

    root = Path(os.environ['TEST_RESOLVE_DIR'])
    assert Path(engine.url.database) == root / 'ops.db'

    # Token order parity with the client.
    assert resolve_module._tokens(
        'auto', ['128k', '320k', 'flac', 'flac24bit']) == \
        ['flac', 'flac24bit', '320k', '128k']
    assert resolve_module._tokens('320k', ['128k', '320k', 'flac']) == ['320k', '128k']
    assert resolve_module._tokens('flac', ['128k', '320k']) == ['320k', '128k']
    assert resolve_module._tokens('auto', []) == ['flac']

    real_probe_request = audio_sources.probe_request
    counters = {'count': 0, 'slow': 0}

    def fake_probe_request(url, method, headers, body, form, form_data=None,
                           binary=False, timeout_ms=0):
        if '127.0.0.1' in str(url):
            return real_probe_request(url, method, headers, body, form,
                                      form_data, binary, timeout_ms)
        if 'slow.example' in str(url):
            counters['slow'] += 1
            time.sleep(6)
        if 'count.example' in str(url):
            counters['count'] += 1
        return {'status': 200, 'statusMessage': 'OK', 'headers': {},
                'body': '{}', 'url': url, 'truncated': False}

    def fake_probe_media(url, duration_ms=0):
        if 'dead' in str(url):
            return {'ok': False, 'kind': 'dead', 'status': 404,
                    'message': '播放地址已失效（HTTP 404）'}
        return {'ok': True, 'kind': 'playable', 'status': 206,
                'total': 10_000_000, 'content_type': 'audio/flac',
                'message': '地址可播'}

    audio_sources.probe_request = fake_probe_request
    audio_sources.probe_media = fake_probe_media

    def add_source(name, script, caps):
        with SessionLocal() as db:
            row = AudioSource(
                name=name, script=script, version='1', enabled=True,
                capabilities=audio_sources.encode_capabilities(caps))
            db.add(row)
            db.commit()
            return row.id

    ids = {}
    with TestClient(app, base_url='https://testserver') as client:
        account = {'email': 'listener@example.com',
                   'password': secrets.token_urlsafe(20)}
        user = client.post('/v1/auth/register', json=account).json()
        auth = {'Authorization': 'Bearer ' + user['access_token']}
        path = '/v1/me/resolve'

        def resolve(payload):
            started = time.monotonic()
            response = client.post(path, json=payload, headers=auth)
            return response, time.monotonic() - started

        song = {'title': '晴天', 'artists': ['周杰伦'], 'duration_ms': 269000,
                'platform': 'wy', 'platform_id': '12345'}

        # Auth and validation.
        assert client.post(path, json=song).status_code == 401
        assert client.post(path, headers=auth,
                           json={**song, 'quality': 'bogus'}).status_code == 422
        assert client.post(path, headers=auth,
                           json={**song, 'url': 'https://x.example'}).status_code == 422

        # The client sends absent handles as explicit null.
        response, _ = resolve({**song, 'platform': 'wy', 'platform_id': None,
                               'qq_mid': None, 'qq_media_mid': None,
                               'kugou_hash': None, 'kugou_album_audio_id': None,
                               'album': None})
        assert response.status_code == 404, response.text

        # No sources yet: 404 with empty attempts.
        response, _ = resolve(song)
        assert response.status_code == 404, response.text
        assert response.json()['attempts'] == []

        ids['fast'] = add_source('fast', FAST, {
            'wy': {'actions': ['musicUrl', 'search'], 'qualitys': ['flac', '320k']},
            'tx': {'actions': ['musicUrl', 'search'], 'qualitys': ['flac']}})
        ids['slow'] = add_source('slow', SLOW, {
            'wy': {'actions': ['musicUrl', 'search'], 'qualitys': ['flac']}})
        ids['failer'] = add_source('failer', FAILER, {
            'kw': {'actions': ['musicUrl'], 'qualitys': ['flac']}})
        ids['tier'] = add_source('tier', TIER, {
            'kg': {'actions': ['musicUrl'], 'qualitys': ['flac', '320k', '128k']}})
        ids['ssrf'] = add_source('ssrf', SSRF, {
            'mg': {'actions': ['musicUrl', 'search'], 'qualitys': ['flac']}})
        ids['crypto'] = add_source('crypto', CRYPTO, {
            'mg': {'actions': ['musicUrl'], 'qualitys': ['flac']}})
        ids['hang'] = add_source('hang', HANG, {
            'qs': {'actions': ['musicUrl'], 'qualitys': ['flac']}})

        # Race: fast wins the flac tier at once, slow's lx.request is
        # abandoned instead of holding the resolve for its 6s fetch.
        response, elapsed = resolve({**song, 'platform_id': 'race'})
        assert response.status_code == 200, response.text
        body = response.json()
        assert body['source_name'] == 'fast' and body['quality'] == 'flac', body
        assert body['platform'] == 'wy' and body['url'].endswith('fast-flac.flac')
        assert elapsed < 3.0, elapsed
        assert counters['slow'] >= 1

        # The cancelled slow worker is not stuck: it serves the next song.
        response, elapsed = resolve({**song, 'title': '另一首', 'platform_id': 'quick2'})
        assert response.status_code == 200, response.text
        assert response.json()['source_name'] == 'slow', response.text
        assert elapsed < 3.0, elapsed

        # Tier order: dead flac falls through to live 320k.
        kg_song = {'title': '层级歌', 'artists': ['甲'], 'platform': 'kg',
                   'platform_id': 'k1', 'kugou_hash': 'ABCDEF'}
        response, _ = resolve(kg_song)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body['quality'] == '320k', body
        flac_fail = [a for a in body['attempts'] if a['quality'] == 'flac']
        assert flac_fail and '404' in flac_fail[0]['reason'], body['attempts']
        # A named quality races that tier downward only.
        response, _ = resolve({**kg_song, 'quality': '128k'})
        assert response.json()['quality'] == '128k', response.text

        # Identity fallback runs concurrently with the carried race:
        # carried wy is dead/slow (6s fetch), the tx search (1.2s)
        # supplies the ID and wins without waiting out phase one.
        # (Different duration bucket so the earlier race's cache entry
        # for the same title/artist does not short-circuit this.)
        response, elapsed = resolve(
            {**song, 'platform_id': 'bad', 'duration_ms': 200000})
        assert response.status_code == 200, response.text
        body = response.json()
        assert body['platform'] == 'tx' and body['url'].endswith('tx.flac'), body
        assert elapsed < 3.0, elapsed

        # All fail: 404, attempts carry sanitized reasons (no URLs).
        response, _ = resolve({'title': '失败歌', 'artists': ['乙'],
                               'platform': 'kw', 'platform_id': 'w1'})
        assert response.status_code == 404, response.text
        attempts = response.json()['attempts']
        kw_fail = [a for a in attempts if a['platform'] == 'kw']
        assert kw_fail and 'kw backend down' in kw_fail[0]['reason'], attempts
        assert all('://' not in a['reason'] and 'secret' not in a['reason']
                   for a in attempts), attempts

        # SSRF: lx.request to loopback is refused by the real guard, the
        # script survives, and the sibling source wins with correct
        # md5/AES vectors and no host globals.
        response, _ = resolve({'title': '内网歌', 'artists': ['丙'],
                               'platform': 'mg', 'platform_id': 'm1'})
        assert response.status_code == 200, response.text
        body = response.json()
        assert '900150983cd24fb0d6963f7d28e17f72' in body['url'], body
        assert '72727e881edcfd0100a718687909b565' in body['url'], body
        assert 'undefined-undefined-undefined-undefined' in body['url'], body
        ssrf_fail = [a for a in body['attempts'] if a['source_name'] == 'ssrf']
        assert ssrf_fail and '内网' in ssrf_fail[0]['reason'], body['attempts']

        # Cache: second resolve of the same song re-probes the cached
        # address instead of asking the source again.
        cache_song = {'title': '缓存歌', 'artists': ['丁'],
                      'platform': 'wy', 'platform_id': 'count'}
        response, _ = resolve(cache_song)
        assert response.status_code == 200, response.text
        assert counters['count'] == 1
        response, elapsed = resolve(cache_song)
        assert response.status_code == 200, response.text
        assert counters['count'] == 1, counters
        assert response.json()['attempts'][-1]['reason'] == '缓存命中'
        assert elapsed < 1.0, elapsed

        # Synchronous hang: candidate timeout cuts it, ping finds the worker
        # stuck, it is restarted and serves the next resolve.
        hang_song = {'title': '挂起歌', 'artists': ['戊'],
                     'platform': 'qs', 'platform_id': 'hang'}
        response, elapsed = resolve(hang_song)
        assert response.status_code == 404, response.text
        assert elapsed < 7.0, elapsed
        deadline = time.monotonic() + 8
        while resolve_module.pool.peek(ids['hang']) is not None:
            assert time.monotonic() < deadline, 'stuck worker not restarted'
            time.sleep(0.2)
        response, _ = resolve({**hang_song, 'platform_id': 'ok'})
        assert response.status_code == 200, response.text
        assert response.json()['source_name'] == 'hang', response.text

        # A script that throws at load is skipped; others still resolve.
        add_source('broken', BROKEN, {
            'wy': {'actions': ['musicUrl'], 'qualitys': ['flac']}})
        response, _ = resolve({**song, 'title': '新歌', 'platform_id': '777'})
        assert response.status_code == 200, response.text
        assert response.json()['source_name'] == 'fast', response.text

        # --- source health: persistence + consecutive-failure demotion
        for _ in range(5):
            resolve_module._record_health(999001, False)
        assert resolve_module._is_demoted(999001)
        resolve_module._last_winner = 4242
        resolve_module._flush_health()
        resolve_module._health.clear()
        resolve_module._health_loaded = False
        resolve_module._last_winner = None
        resolve_module._load_health()
        assert resolve_module._health[999001]['streak'] == 5
        assert resolve_module._is_demoted(999001), 'demotion must survive restart'
        assert resolve_module._last_winner == 4242
        # Probation: no fresh failure for a spell earns a retry.
        resolve_module._health[999001]['last_fail'] = time.time() - 7200
        assert not resolve_module._is_demoted(999001)
        resolve_module._record_health(999001, True)
        assert resolve_module._health[999001]['streak'] == 0
        resolve_module._last_winner = ids['fast']

        # Demoted sources launch in the second wave only; the two
        # best candidates always launch at once.
        req = resolve_module.ResolveRequest(
            title='波次歌', artists=['甲'], platform='wy', platform_id='1')
        fake_sources = [{'id': i, 'name': f's{i}', 'script': '',
                         'version': '', 'capabilities': {}}
                        for i in range(1, 7)]
        fake_caps = {i: {'wy': {'actions': ['musicUrl'],
                                'qualitys': ['flac']}} for i in range(1, 7)}
        for _ in range(5):
            resolve_module._record_health(6, False)
        bucket = resolve_module._build_buckets(
            req, fake_sources, fake_caps, {'wy': '1'})[0]
        delays = {c.source['id']: c.delay for c in bucket}
        assert delays[6] >= resolve_module.WAVE_DELAY, delays
        assert sum(1 for d in delays.values() if d == 0) == 4, delays
        for i in range(1, 6):
            for _ in range(5):
                resolve_module._record_health(i, False)
        bucket = resolve_module._build_buckets(
            req, fake_sources, fake_caps, {'wy': '1'})[0]
        delays = sorted(c.delay for c in bucket)
        assert delays[:2] == [0.0, 0.0] and delays[2] >= resolve_module.WAVE_DELAY, delays
        for i in list(range(1, 7)) + [999001]:
            resolve_module._health.pop(i, None)
        resolve_module._flush_health()

        # --- cache identity normalization
        def digest_of(**kw):
            base = {'title': '晴天', 'artists': ['周杰伦'],
                    'duration_ms': 269000, 'platform': 'wy',
                    'platform_id': '12345'}
            return resolve_module._song_digest(
                resolve_module.ResolveRequest(**{**base, **kw}))
        plain = digest_of()
        # Same recording via another platform's ID: same identity.
        assert digest_of(platform='tx', platform_id='abc',
                         qq_mid='abc') == plain
        # Traditional cataloguing, bracket noise, duration jitter.
        assert digest_of(artists=['周杰倫']) == plain
        assert digest_of(title='晴天【官方MV】') == plain
        assert digest_of(duration_ms=271000) == plain
        # Different take / different song: different identity.
        assert digest_of(title='晴天 (Live)') != plain
        assert digest_of(duration_ms=200000) != plain
        # Artist billing order/format does not matter.
        duet = digest_of(artists=['周杰伦/费玉清'])
        assert digest_of(artists=['费玉清', '周杰伦']) == duet

        # --- prefetch: background resolve fills the cache, no log
        prefetch_song = {'title': '预取歌', 'artists': ['庚'],
                         'platform': 'wy', 'platform_id': 'count'}
        assert client.post('/v1/me/prefetch',
                           json={'items': [prefetch_song]}).status_code == 401
        assert client.post('/v1/me/prefetch', headers=auth,
                           json={'items': [{'title': ''}]}).status_code == 422
        assert client.post('/v1/me/prefetch', headers=auth, json={
            'items': [prefetch_song] * 11}).status_code == 422
        before = counters['count']
        response = client.post('/v1/me/prefetch', headers=auth,
                               json={'items': [prefetch_song]})
        assert response.status_code == 202, response.text
        assert response.json() == {'accepted': 1, 'queued': 1,
                                   'cached': 0, 'inflight': 0}, response.text
        prefetch_req = resolve_module.ResolveRequest(**prefetch_song)
        deadline = time.monotonic() + 10
        while resolve_module._cache_key(prefetch_req) \
                not in resolve_module._resolved_cache:
            assert time.monotonic() < deadline, 'prefetch did not fill cache'
            time.sleep(0.05)
        assert counters['count'] == before + 1
        # Playback is now a cache hit; explicit flac reuses the
        # auto-prefetched address too (dual-key store).
        response, elapsed = resolve(prefetch_song)
        assert response.status_code == 200, response.text
        assert response.json()['attempts'][-1]['reason'] == '缓存命中'
        assert counters['count'] == before + 1
        response, _ = resolve({**prefetch_song, 'quality': 'flac'})
        assert response.json()['attempts'][-1]['reason'] == '缓存命中'
        assert counters['count'] == before + 1
        # Already cached: reported, not re-queued (bare-list shape).
        response = client.post('/v1/me/prefetch', headers=auth,
                               json=[prefetch_song])
        assert response.status_code == 202, response.text
        assert response.json()['cached'] == 1
        assert response.json()['queued'] == 0

        # lx runtime: background calls yield to foreground; a broken
        # script's load failure is negatively cached.
        import asyncio as _asyncio
        from app import lx_runtime
        worker = lx_runtime._Worker(
            {'id': 999002, 'name': 'x', 'script': '', 'version': ''})
        worker._fg_calls = lx_runtime.BACKGROUND_YIELD_AT
        try:
            _asyncio.run(worker.call('wy', 'musicUrl', {}, background=True))
            raise AssertionError('background call should yield')
        except lx_runtime.LXError as exc:
            assert '繁忙' in str(exc)
        assert any('boom' in msg for _h, _u, msg
                   in lx_runtime.pool._load_failures.values()), \
            lx_runtime.pool._load_failures

        # Rate limit seam.
        original_runtime = resolve_module.runtime
        resolve_module.runtime = SimpleNamespace(allowed=lambda key, limit: False)
        try:
            assert client.post(path, json=song, headers=auth).status_code == 429
        finally:
            resolve_module.runtime = original_runtime

        # Playback logs: winner + failures recorded, reasons URL-free.
        with SessionLocal() as db:
            rows = db.query(PlaybackLog).all()
        assert rows, 'no playback logs recorded'
        assert any(r.result == 'success' and r.source_name == 'fast' for r in rows)
        assert any(r.result == 'fail' for r in rows)
        # Only the two real plays (cache hits) logged for 预取歌;
        # the prefetch race itself wrote no playback log.
        assert all(r.reason == '缓存命中' for r in rows
                   if r.title == '预取歌'), \
            [(r.result, r.reason) for r in rows if r.title == '预取歌']
        assert all('://' not in (r.reason or '') for r in rows)


if __name__ == '__main__':
    if os.environ.get('TEST_RESOLVE_DIR'):
        exercise()
        print('resolve exercise ok')
    else:
        unittest.main()
