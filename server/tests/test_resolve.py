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

    from app import audio_sources, resolve as resolve_module, song_cache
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
    # No declared tier: ask only 128k (never flac), unaccounted.
    assert resolve_module._tokens('auto', []) == ['128k']
    assert resolve_module._tokens('flac', []) == ['128k']
    # Explicit tier never races above itself, rank is absolute
    # across sources, and launch stagger is relative to the
    # best tier present (a 128k-only field is not delayed).
    assert resolve_module._tokens('128k', ['flac']) == []
    _req = resolve_module.ResolveRequest(
        title='t', artists=['a'], quality='flac')
    _caps = {1: {'kw': {'actions': ['musicUrl'],
                        'qualitys': ['128k', '320k', 'flac']}},
             2: {'kw': {'actions': ['musicUrl'], 'qualitys': ['128k']}}}
    _buckets = resolve_module._build_buckets(
        _req, [{'id': 1, 'name': 'A'}, {'id': 2, 'name': 'B'}],
        _caps, {'kw': '1'})
    _ranks = {(c.source['name'], c.token): (rank, c.delay)
              for rank, bucket in _buckets.items() for c in bucket}
    assert _ranks[('A', 'flac')][0] < _ranks[('B', '128k')][0], _ranks
    assert _ranks[('A', 'flac')][1] == 0.0
    _req128 = resolve_module.ResolveRequest(
        title='t', artists=['a'], quality='auto')
    _only128 = resolve_module._build_buckets(
        _req128, [{'id': 2, 'name': 'B'}], _caps, {'kw': '1'})
    assert [c.delay for b in _only128.values() for c in b] == [0.0]
    # Version markers are word-boundary for ASCII; short artist
    # names do not substring-confirm identity.
    assert resolve_module._version_tag('Alive') == ''
    assert resolve_module._version_tag('Discovery') == ''
    assert resolve_module._version_tag('Alive (Live)') == 'live'
    assert not resolve_module._artist_matches(['李荣'], '李荣浩')
    assert resolve_module._artist_key(['Soft']) == 'soft'
    assert resolve_module._hit_duration_ms({'interval': '1:04:29'}) == 3869000
    # Search health never resets the musicUrl streak; a script
    # update (same id, new hash) resets both.
    resolve_module._health[990001] = {
        's': 0, 'f': 9, 'streak': 9, 'last_fail': 0.0, 'last_ok': 0.0,
        'ss': 0, 'sf': 0, 'last_search': 0.0, 'hash': 'old'}
    resolve_module._record_health(
        990001, True, kind='search', script_hash='old')
    assert resolve_module._health[990001]['streak'] == 9
    assert abs(resolve_module._search_health_score(990001, 'old') - 2) < 0.01
    resolve_module._health_entry(990001, 'new')
    assert resolve_module._health[990001]['streak'] == 0
    del resolve_module._health[990001]

    # probe_media: a non-audio 200 (HTML/JSON error page, even
    # mislabelled audio/* or padded past the placeholder floor)
    # is refused by mime whitelist + magic; real audio heads pass.
    probe_case = {}
    real_fetch_public = audio_sources.fetch_public
    audio_sources.fetch_public = lambda url, **kw: {
        'status': 200, 'url': url, 'truncated': True,
        'headers': {'content-type': probe_case['mime'],
                    'content-length': '10000000'},
        'body': probe_case['body']}
    try:
        for mime, body, ok in [
                ('text/html', b'<html>error</html>' + b'x' * 100, False),
                ('audio/mpeg', b'<html>error</html>' + b'x' * 100, False),
                ('application/json', b'{"error": "nope"}' + b' ' * 100, False),
                ('audio/ogg', b'OggS' + b'\x00' * 100, False),
                ('application/octet-stream', b'fLaC' + b'\x00' * 100, True),
                ('audio/mpeg', b'\xff\xfb\x90\x00' + b'\x00' * 100, True),
                ('audio/mp4', b'\x00\x00\x00\x18ftypM4A ' + b'\x00' * 100, True),
                ('audio/flac', b'', False)]:
            probe_case.update(mime=mime, body=body)
            verdict = audio_sources.probe_media('https://cdn.example/x.flac')
            assert verdict['ok'] is ok, (mime, verdict)
    finally:
        audio_sources.fetch_public = real_fetch_public

    # probe_request: dict/form/formData bodies share the size cap.
    for kwargs in ({'body': {'x': 'y' * 300000}},
                   {'body': ['y' * 300000]},
                   {'form': {'x': 'y' * 300000}},
                   {'form_data': 'x=' + 'y' * 300000}):
        try:
            audio_sources.probe_request(
                'https://cdn.example/api', 'POST', {},
                kwargs.get('body'), kwargs.get('form'),
                form_data=kwargs.get('form_data'))
            raise AssertionError(f'oversized body accepted: {list(kwargs)}')
        except audio_sources.ScriptError as exc:
            assert '过大' in str(exc), exc

    # SSRF: NAT64-embedded and IPv4-mapped private addresses refused
    # (64:ff9b::/96 reads as global to ipaddress).
    for url in ('http://[64:ff9b::7f00:1]/healthz',
                'http://[64:ff9b::a9fe:a9fe]/latest/meta-data/',
                'http://[64:ff9b:1::7f00:1]/',
                'http://[::ffff:127.0.0.1]/'):
        try:
            audio_sources.validate_public_url(url)
            raise AssertionError(f'SSRF address accepted: {url}')
        except audio_sources.ScriptError:
            pass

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

    def fake_probe_media(url, duration_ms=0, timeout_seconds=6.0):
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
                                   'cached': 0, 'inflight': 0,
                                   'dropped': 0, 'invalid': 0}, response.text
        prefetch_req = resolve_module.ResolveRequest(**prefetch_song)
        deadline = time.monotonic() + 10
        while resolve_module._cache_key(prefetch_req, quality='flac') \
                not in resolve_module._resolved_cache:
            assert time.monotonic() < deadline, 'prefetch did not fill cache'
            time.sleep(0.05)
        assert counters['count'] == before + 1
        # Stored only under the won tier, never under "auto" (a low
        # tier filed there would poison later auto requests).
        assert resolve_module._cache_key(prefetch_req) \
            not in resolve_module._resolved_cache
        # Playback is now a cache hit; explicit flac reuses the
        # auto-prefetched address via the won-tier key.
        response, elapsed = resolve(prefetch_song)
        assert response.status_code == 200, response.text
        assert response.json()['attempts'][-1]['reason'] == '缓存命中'
        assert counters['count'] == before + 1
        response, _ = resolve({**prefetch_song, 'quality': 'flac'})
        assert response.json()['attempts'][-1]['reason'] == '缓存命中'
        assert counters['count'] == before + 1
        # Address-only repeat prefetch: the song just prefetched
        # 200 and its address is still fresh, so the rewarm counts
        # it cached instead of re-queueing (production 2026-12-20:
        # most prefetch dones were <200ms repeats holding slots
        # ahead of cold songs; the download layer dedupes and
        # backs off failures for the same 600s window, so the
        # skipped re-ensure would have been a no-op). Once the
        # satisfied window lapses it queues again -- the resolve
        # hits the address cache without re-racing and re-ensures
        # the file download, so address-only never becomes forever.
        response = client.post('/v1/me/prefetch', headers=auth,
                               json=[prefetch_song])
        assert response.status_code == 202, response.text
        assert response.json()['cached'] == 1, response.text
        assert response.json()['queued'] == 0, response.text
        resolve_module._prefetch_satisfied.clear()
        download_calls = []
        real_schedule = song_cache.schedule_download
        song_cache.schedule_download = (
            lambda *a, **kw: download_calls.append(a) or True)
        try:
            response = client.post('/v1/me/prefetch', headers=auth,
                                   json=[prefetch_song])
            assert response.status_code == 202, response.text
            assert response.json()['cached'] == 0, response.text
            assert response.json()['queued'] == 1, response.text
            deadline = time.monotonic() + 5
            while not download_calls:
                assert time.monotonic() < deadline, \
                    'address hit did not re-ensure the file download'
                time.sleep(0.05)
            assert download_calls[0][5] == '预取歌', download_calls
            assert counters['count'] == before + 1  # still no re-race
        finally:
            song_cache.schedule_download = real_schedule

        # lx runtime: background calls yield to foreground; a broken
        # script's load failure is negatively cached.
        import asyncio as _asyncio
        from app import lx_runtime
        worker = lx_runtime._Worker(
            {'id': 999002, 'name': 'x', 'script': '', 'version': ''})
        worker._fg_calls = lx_runtime.BACKGROUND_YIELD_AT
        try:
            # Yielding means waiting for the foreground race to
            # drain, bounded by the call timeout — not dying on the
            # spot (that starved every prefetch identity search,
            # since one foreground resolve holds _fg_calls at 4).
            _asyncio.run(worker.call('wy', 'musicUrl', {}, timeout=0.3,
                                     background=True))
            raise AssertionError('background call should yield')
        except lx_runtime.LXError as exc:
            assert '繁忙' in str(exc)
        # ...and once foreground drains inside the wait, the
        # background call proceeds instead of failing.
        async def _drain_and_call():
            async def _send(message):
                for fut in list(worker.calls.values()):
                    if not fut.done():
                        fut.set_result({'url': 'https://cdn.example/a.flac'})
            worker._send = _send
            async def _drain():
                await _asyncio.sleep(0.2)
                worker._fg_calls = 0
            _asyncio.create_task(_drain())
            return await worker.call('wy', 'musicUrl', {}, timeout=5,
                                     background=True)
        worker._fg_calls = lx_runtime.BACKGROUND_YIELD_AT
        reply = _asyncio.run(_drain_and_call())
        assert reply['url'].endswith('a.flac'), reply
        # The load failure lands asynchronously (the worker start
        # is its own task); poll instead of racing it.
        deadline = time.monotonic() + 8
        while not any('boom' in msg for _h, _u, msg
                      in lx_runtime.pool._load_failures.values()):
            assert time.monotonic() < deadline, \
                lx_runtime.pool._load_failures
            time.sleep(0.05)


        # --- clean_reason strips every scheme; log batch survives
        cleaned = resolve_module._clean_reason(
            'down ftp://a.example/x ws://b.example file:///etc/passwd '
            'data:text/plain;base64,AAAA magnet:?xt=urn:btih:abc')
        assert '://' not in cleaned and 'a.example' not in cleaned, cleaned
        with SessionLocal() as db:
            any_log = db.query(PlaybackLog).first()
        log_req = resolve_module.ResolveRequest(
            title='日志歌', artists=['甲' * 600, '乙' * 600],
            platform='wy', platform_id='log1')
        resolve_module._record_logs(
            any_log.user_id, log_req,
            [{'source_name': '源' * 300, 'source_id': ids['fast'],
              'platform': 'wy', 'quality': 'flac', 'result': 'fail',
              'reason': 'down ftp://secret.example/x',
              'duration_ms': 999999}],
            {'source_name': 'fast', 'source_id': ids['fast'],
             'platform': 'wy', 'quality': 'flac', 'result': 'success',
             'reason': '', 'duration_ms': 10}, 999999)
        with SessionLocal() as db:
            log_rows = [r for r in db.query(PlaybackLog).all()
                        if r.title == '日志歌']
        assert len(log_rows) == 2, log_rows  # batch not dropped whole
        assert all(len(r.artist) <= 512 for r in log_rows)
        assert all('://' not in (r.reason or '') for r in log_rows)

        # --- resolved-cache tier gate (low-tier poison refused)
        auto_req = resolve_module.ResolveRequest(
            title='档位歌', artists=['甲'], platform='wy', platform_id='1')
        flac_req = resolve_module.ResolveRequest(
            title='档位歌', artists=['甲'], platform='wy',
            platform_id='1', quality='flac')
        low = {'quality': '128k'}
        assert not resolve_module._resolved_entry_acceptable(auto_req, low)
        # Explicit tier is at-or-below: a cached 320k/128k serves a
        # flac tap, a cached flac never serves a 320k request.
        assert resolve_module._resolved_entry_acceptable(flac_req, low)
        assert resolve_module._resolved_entry_acceptable(
            flac_req, {'quality': '320k'})
        assert resolve_module._resolved_entry_acceptable(
            auto_req, {'quality': '320k'})
        assert resolve_module._resolved_entry_acceptable(
            flac_req, {'quality': 'flac'})
        req_320 = resolve_module.ResolveRequest(
            title='档位歌', artists=['甲'], platform='wy',
            platform_id='1', quality='320k')
        assert not resolve_module._resolved_entry_acceptable(
            req_320, {'quality': 'flac'})
        flac_keys = resolve_module._resolved_probe_keys(flac_req)
        assert resolve_module._cache_key(flac_req, quality='320k') \
            in flac_keys
        assert resolve_module._cache_key(flac_req, quality='128k') \
            in flac_keys
        assert resolve_module._cache_key(flac_req, quality='flac24bit') \
            not in flac_keys
        keys_320 = resolve_module._resolved_probe_keys(req_320)
        assert resolve_module._cache_key(req_320, quality='128k') \
            in keys_320
        assert resolve_module._cache_key(req_320, quality='flac') \
            not in keys_320

        # --- identity pick gate + search health + busy exemption
        real_pool = resolve_module.pool
        search_hits = {}

        async def fake_search_call(source, platform, action, info,
                                   timeout=None, background=False, **_kwargs):
            if source['id'] == 9101:
                raise resolve_module.LXError('音源繁忙')
            if source['id'] == 9102:
                raise resolve_module.LXError('search down')
            return {'results': search_hits.get(source['id'], [])}

        def search_source(sid):
            return {'id': sid, 'name': f's{sid}', 'script': '',
                    'version': '', 'capabilities': {}}

        search_caps = {sid: {'tx': {'actions': ['search'],
                                    'qualitys': ['flac']}}
                       for sid in (9101, 9102, 9103)}
        resolve_module.pool = SimpleNamespace(call=fake_search_call)
        try:
            # Same title, wrong artist, far duration: no pick, and
            # nothing cached under the identity key.
            search_hits[9103] = [{'name': '同名歌', 'singer': '别人',
                                  'id': 'tx999', 'interval': '01:00'}]
            gate_req = resolve_module.ResolveRequest(
                title='同名歌', artists=['甲'], duration_ms=269000,
                platform='wy', platform_id='w9')
            pick = _asyncio.run(resolve_module._search_identity(
                gate_req, [search_source(9103)], search_caps, ['tx'], 2.0))
            assert pick is None, pick
            assert not any('同名歌' in k or 'tx' in k and '9103' in k
                           for k in resolve_module._identity_cache)
            # Search answered with hits: SEARCH-healthy; the
            # musicUrl counters/streak are untouched by search.
            assert resolve_module._health[9103]['ss'] >= 1
            assert resolve_module._health[9103]['s'] == 0
            # Wrong artist but duration close: NO pick. Duration
            # alone used to pass a wrong singer (production
            # 天地龙鳞/王力宏 picked the 童声版 by another singer
            # and cached it 24h); it only substitutes for a
            # missing singer now.
            search_hits[9103] = [{'name': '同名歌', 'singer': '别人',
                                  'id': 'tx998', 'interval': '04:30'}]
            pick = _asyncio.run(resolve_module._search_identity(
                gate_req, [search_source(9103)], search_caps, ['tx'], 2.0))
            assert pick is None, pick
            # Child-voice take of the right title, wrong singer,
            # close duration: no pick (version tag + singer gate).
            search_hits[9103] = [{'name': '同名歌 (童声版)',
                                  'singer': '别人', 'id': 'tx996',
                                  'interval': '04:30'}]
            pick = _asyncio.run(resolve_module._search_identity(
                gate_req, [search_source(9103)], search_caps, ['tx'], 2.0))
            assert pick is None, pick
            # Missing singer but duration close: pick accepted,
            # and cacheable (duration confirms it).
            search_hits[9103] = [{'name': '同名歌', 'singer': '',
                                  'id': 'tx995', 'interval': '04:30'}]
            pick = _asyncio.run(resolve_module._search_identity(
                gate_req, [search_source(9103)], search_caps, ['tx'], 2.0))
            assert pick is not None and pick['id'] == 'tx995', pick
            # Artist matches, duration far: pick accepted.
            search_hits[9103] = [{'name': '另一首同名', 'singer': '甲',
                                  'id': 'tx997', 'interval': '01:00'}]
            pick = _asyncio.run(resolve_module._search_identity(
                resolve_module.ResolveRequest(
                    title='另一首同名', artists=['甲'], duration_ms=269000,
                    platform='wy', platform_id='w8'),
                [search_source(9103)], search_caps, ['tx'], 2.0))
            assert pick is not None and pick['id'] == 'tx997', pick
            # Busy/yield search is not a health failure; a real
            # search error is.
            pick = _asyncio.run(resolve_module._search_identity(
                resolve_module.ResolveRequest(
                    title='繁忙歌', artists=['甲'], platform='wy',
                    platform_id='w7'),
                [search_source(9101), search_source(9102)],
                search_caps, ['tx'], 2.0))
            assert pick is None
            assert resolve_module._health.get(9101, {}).get('f', 0) == 0
            assert resolve_module._health[9102]['sf'] >= 1

            # Busy musicUrl candidate: attempt logged, no health fail.
            async def busy_call(source, platform, action, info,
                                timeout=None, background=False, **_kwargs):
                raise resolve_module.LXError('音源繁忙')
            resolve_module.pool = SimpleNamespace(call=busy_call)
            busy_attempts = []
            busy_candidate = resolve_module._Candidate(
                {'id': 9105, 'name': 'busy-src'}, 'wy', 'flac', {})
            outcome = _asyncio.run(resolve_module._race_buckets(
                {0: [busy_candidate]}, auto_req,
                time.monotonic() + 2, busy_attempts))
            assert outcome is None
            assert busy_attempts and busy_attempts[0]['reason'] == '音源繁忙'
            assert resolve_module._health.get(9105, {}).get('f', 0) == 0
        finally:
            resolve_module.pool = real_pool
            for sid in (9101, 9102, 9103, 9105):
                resolve_module._health.pop(sid, None)
            resolve_module._flush_health()

        # --- identity negative cache: catalog absence is not
        # re-searched by prefetch, but a tap always searches fresh
        search_calls = {'n': 0}

        async def counting_search(source, platform, action, info,
                                  timeout=None, background=False, **_kwargs):
            search_calls['n'] += 1
            return {'results': search_hits.get(source['id'], [])}
        resolve_module.pool = SimpleNamespace(call=counting_search)
        try:
            search_hits[9103] = [{'name': '负缓存歌', 'singer': '别人',
                                  'id': 'tx900', 'interval': '01:00'}]
            miss_req = resolve_module.ResolveRequest(
                title='负缓存歌', artists=['甲'], duration_ms=269000,
                platform='wy', platform_id='w10')
            pick = _asyncio.run(resolve_module._search_identity(
                miss_req, [search_source(9103)], search_caps, ['tx'], 2.0))
            assert pick is None and search_calls['n'] > 0
            calls_after_miss = search_calls['n']
            pick = _asyncio.run(resolve_module._search_identity(
                miss_req, [search_source(9103)], search_caps, ['tx'],
                2.0, background=True))
            assert pick is None
            assert search_calls['n'] == calls_after_miss, search_calls
            # Foreground ignores the negative cache.
            search_hits[9103] = [{'name': '负缓存歌', 'singer': '甲',
                                  'id': 'tx901', 'interval': '04:29'}]
            pick = _asyncio.run(resolve_module._search_identity(
                miss_req, [search_source(9103)], search_caps, ['tx'], 2.0))
            assert pick is not None and pick['id'] == 'tx901', pick
            assert search_calls['n'] > calls_after_miss
        finally:
            resolve_module.pool = real_pool
            resolve_module._health.pop(9103, None)
            resolve_module._flush_health()

        # Winner tracking actually reaches the global (the nested
        # finish() used to assign a local, so _last_winner stayed
        # None forever and winner ordering never applied).
        assert isinstance(resolve_module._last_winner, int), \
            resolve_module._last_winner

        # --- a tap does not wait out an old background leader:
        # it races its own resolve alongside (production: a tap
        # joined a starved prefetch leader, waited out its losing
        # budget, then raced again -- resolve_ms=10456)
        real_inner = resolve_module._resolve_track_inner

        async def slow_leader():
            await _asyncio.sleep(5)
            return 404, {'detail': 'leader lost', 'attempts': []}

        async def fast_inner(req, user_id, background=False,
                             upgrade=False, budget_seconds=None):
            return 200, {'url': 'https://cdn.example/own.flac',
                         'attempts': []}
        leader_req = resolve_module.ResolveRequest(
            title='老领队歌', artists=['甲'], platform='wy',
            platform_id='leader1', quality='flac')
        leader_key = resolve_module._dedupe_key(leader_req)

        async def old_leader_pair():
            leader_task = _asyncio.create_task(slow_leader())
            resolve_module._inflight[leader_key] = (
                leader_task, True, time.monotonic() - 10)
            resolve_module._resolve_track_inner = fast_inner
            try:
                started = time.monotonic()
                status, body = await resolve_module._resolve_track(
                    leader_req, any_log.user_id, log=False)
                return status, body, time.monotonic() - started
            finally:
                resolve_module._resolve_track_inner = real_inner
                resolve_module._inflight.pop(leader_key, None)
                leader_task.cancel()
        status, body, elapsed = _asyncio.run(old_leader_pair())
        assert status == 200 and body['url'].endswith('own.flac'), body
        assert elapsed < 2.0, elapsed

        # --- fallback phase: sibling gets a grace, not the 9s budget
        real_search = resolve_module._search_identity
        real_build = resolve_module._build_buckets
        real_race = resolve_module._race_buckets
        real_load = resolve_module._load_sources
        real_grace = resolve_module.FALLBACK_GRACE
        real_phase_grace = resolve_module.PHASE_FALLBACK_GRACE
        real_download = song_cache.schedule_download
        fb_candidate = resolve_module._Candidate(
            {'id': 9201, 'name': 'fb-src'}, 'wy', '128k', {})

        async def fake_identity(*args, **kwargs):
            return {'platform': 'tx', 'id': 'tx1', 'extra': {}}

        async def fake_race(buckets, req, budget_end, attempts,
                            wait_cap=None, background=False):
            if buckets == 'carried':
                return (fb_candidate, 'https://cdn.example/fb.flac',
                        False, 10)
            await _asyncio.sleep(5)
            return (fb_candidate, 'https://cdn.example/late.flac',
                    True, 10)

        resolve_module._search_identity = fake_identity
        resolve_module._build_buckets = (
            lambda req, sources, caps, ids, extra_by_platform=None:
            'carried' if 'wy' in ids else 'identity')
        resolve_module._race_buckets = fake_race
        resolve_module._load_sources = lambda: [{
            'id': 9201, 'name': 'fb-src', 'script': '', 'version': '',
            'capabilities': {'wy': {'actions': ['musicUrl'],
                                    'qualitys': ['128k']}}}]
        resolve_module.FALLBACK_GRACE = 0.3
        resolve_module.PHASE_FALLBACK_GRACE = 0.3
        song_cache.schedule_download = lambda *a, **kw: False

        async def fake_warm(source):
            return None
        resolve_module.pool = SimpleNamespace(
            peek=lambda sid: None, worker_for=fake_warm)
        try:
            started = time.monotonic()
            status, body = _asyncio.run(resolve_module._resolve_track(
                resolve_module.ResolveRequest(
                    title='回落歌', artists=['甲'], platform='wy',
                    platform_id='fb1'),
                any_log.user_id, log=False))
            elapsed = time.monotonic() - started
        finally:
            resolve_module._search_identity = real_search
            resolve_module._build_buckets = real_build
            resolve_module._race_buckets = real_race
            resolve_module._load_sources = real_load
            resolve_module.FALLBACK_GRACE = real_grace
            resolve_module.PHASE_FALLBACK_GRACE = real_phase_grace
            song_cache.schedule_download = real_download
            resolve_module.pool = real_pool
        assert status == 200 and body['url'].endswith('fb.flac'), body
        assert elapsed < 2.0, elapsed
        # The unconfirmed winner is in the resolved cache at once
        # (short TTL), not only after a background confirmation.
        fb_req = resolve_module.ResolveRequest(
            title='回落歌', artists=['甲'], platform='wy',
            platform_id='fb1')
        assert resolve_module._cache_key(fb_req, quality='128k') \
            in resolve_module._resolved_cache

        # --- lookup off the event loop with a timeout cap
        real_lookup = song_cache.lookup
        real_lookup_timeout = resolve_module.LOOKUP_TIMEOUT
        song_cache.lookup = lambda digest, quality: (
            time.sleep(3), ({'quality': 'flac'}, 'local'))[1]
        resolve_module.LOOKUP_TIMEOUT = 0.2
        try:
            started = time.monotonic()
            assert _asyncio.run(
                resolve_module._lookup_file('x' * 16, 'auto')) is None
            assert time.monotonic() - started < 1.5
        finally:
            song_cache.lookup = real_lookup
            resolve_module.LOOKUP_TIMEOUT = real_lookup_timeout

        # --- a warm address does not wait out slow file lookups:
        # three capped NAS lookups in front of a resolved hit cost
        # 2401ms in production, indistinguishable from no prefetch.
        warm_req = resolve_module.ResolveRequest(
            title='暖地址歌', artists=['甲'], platform='wy',
            platform_id='warm1', quality='flac')
        resolve_module._store_resolved(
            warm_req,
            resolve_module._Candidate(
                {'id': 9301, 'name': 'warm-src'}, 'wy', 'flac',
                {'songmid': 'warm1'}),
            'https://cdn.example/warm.flac', confirmed=True)
        song_cache.lookup = lambda digest, quality: (
            time.sleep(2), None)[1]
        real_schedule = song_cache.schedule_download
        song_cache.schedule_download = lambda *a, **kw: True
        try:
            started = time.monotonic()
            status, body = _asyncio.run(resolve_module._resolve_track(
                warm_req, any_log.user_id, log=False))
            elapsed = time.monotonic() - started
        finally:
            song_cache.lookup = real_lookup
            song_cache.schedule_download = real_schedule
        assert status == 200, body
        assert body['url'] == 'https://cdn.example/warm.flac', body
        assert elapsed < 1.0, elapsed

        # --- prefetch queue is bounded, overflow dropped + reported
        fakes = {f'fake-{i}' for i in range(
            resolve_module.PREFETCH_QUEUE_LIMIT)}
        resolve_module._prefetch_inflight.update(fakes)
        try:
            response = client.post('/v1/me/prefetch', headers=auth, json={
                'items': [{'title': '队列歌', 'artists': ['甲'],
                           'platform': 'wy', 'platform_id': 'queue1'}]})
            assert response.status_code == 202, response.text
            assert response.json()['dropped'] == 1, response.text
            assert response.json()['queued'] == 0, response.text
        finally:
            resolve_module._prefetch_inflight.difference_update(fakes)

        # --- inflight dedupe: prefetch leader + tap follower, one race
        dedupe_calls = {'n': 0}

        async def counting_call(source, platform, action, info,
                                timeout=None, background=False, **_kwargs):
            if action == 'musicUrl':
                dedupe_calls['n'] += 1
                await _asyncio.sleep(0.4)
                return {'url': 'https://cdn.example/dedupe.flac'}
            return {'results': []}

        resolve_module.pool = SimpleNamespace(
            call=counting_call, peek=lambda sid: None,
            worker_for=fake_warm)
        try:
            dedupe_req = resolve_module.ResolveRequest(
                title='合并歌', artists=['甲'], platform='wy',
                platform_id='dedupe1', quality='flac')

            async def dedupe_pair():
                pair = await _asyncio.gather(
                    resolve_module._resolve_track(
                        dedupe_req, any_log.user_id, log=False,
                        background=True),
                    resolve_module._resolve_track(
                        dedupe_req, any_log.user_id, log=True))
                # Playback logging is fire-and-forget; let it land
                # before this loop closes (production loop lives).
                if resolve_module._spawned:
                    await _asyncio.gather(
                        *list(resolve_module._spawned),
                        return_exceptions=True)
                return pair
            (s1, b1), (s2, b2) = _asyncio.run(dedupe_pair())
        finally:
            resolve_module.pool = real_pool
        assert s1 == s2 == 200 and b1['url'] == b2['url'], (b1, b2)
        # One race between both callers, not one per caller: the
        # three wy flac candidates (fast/slow/broken) plus fast's
        # 320k, whose 150ms stagger lands before the 400ms win.
        assert dedupe_calls['n'] == 4, dedupe_calls
        # Playback logging is fire-and-forget off the response
        # path; poll briefly for the row to land.
        dedupe_logs = []
        for _ in range(50):
            with SessionLocal() as db:
                dedupe_logs = [r for r in db.query(PlaybackLog).all()
                               if r.title == '合并歌']
            if dedupe_logs:
                break
            time.sleep(0.1)
        # The tap logged its play; the prefetch leader logged none:
        # exactly one winner row (live losers row as success with
        # the 未胜出 reason, dig100b-a pass 5).
        winners = [r for r in dedupe_logs
                   if r.result == 'success'
                   and '未胜出' not in (r.reason or '')]
        assert len(winners) == 1, dedupe_logs

        # purpose=prefetch resolve: same pipeline, no playback log.
        response, _ = resolve({'title': '填充歌', 'artists': ['甲'],
                               'platform': 'wy', 'platform_id': 'count',
                               'purpose': 'prefetch'})
        assert response.status_code == 200, response.text
        with SessionLocal() as db:
            assert not [r for r in db.query(PlaybackLog).all()
                        if r.title == '填充歌']

        # Fresh resolved-cache entry: served without a re-probe.
        probe_calls = {'n': 0}
        real_probe = resolve_module._probe

        async def counting_probe(url, duration_ms, timeout):
            probe_calls['n'] += 1
            return {'ok': True}
        resolve_module._probe = counting_probe
        try:
            fresh_req = resolve_module.ResolveRequest(
                title='合并歌', artists=['甲'], platform='wy',
                platform_id='dedupe1', quality='flac')
            outcome = _asyncio.run(
                resolve_module._resolved_cache_hit(fresh_req))
            assert outcome is not None and probe_calls['n'] == 0, outcome
            key = resolve_module._cache_key(fresh_req, quality='flac')
            resolve_module._resolved_cache[key]['verified_at'] = (
                time.monotonic()
                - resolve_module.RESOLVED_FRESH_SECONDS - 1)
            outcome = _asyncio.run(
                resolve_module._resolved_cache_hit(fresh_req))
            assert outcome is not None and probe_calls['n'] == 1, outcome
        finally:
            resolve_module._probe = real_probe

        # --- unconfirmed winner: short-TTL cache, confirm or evict
        unc_req = resolve_module.ResolveRequest(
            title='未确认歌', artists=['甲'], duration_ms=269000,
            platform='wy', platform_id='unc1', quality='flac')
        unc_candidate = resolve_module._Candidate(
            {'id': 9301, 'name': 'unc-src'}, 'wy', '320k', {})
        unc_entry = resolve_module._store_resolved(
            unc_req, unc_candidate, 'https://cdn.example/unc.flac',
            confirmed=False)
        assert unc_entry['confirmed'] is False
        assert 0 < unc_entry['expires'] - time.monotonic() <= 180
        unc_primary = resolve_module._cache_key(unc_req, quality='320k')
        unc_alias = resolve_module._cache_key(
            unc_req, quality='320k', include_duration=False)
        assert unc_alias != unc_primary
        assert resolve_module._resolved_cache[unc_primary] is unc_entry
        assert resolve_module._resolved_cache[unc_alias] is unc_entry
        # Served at once (at-or-below the flac request), and via
        # the no-duration alias for a differently-bucketed duration.
        hit = _asyncio.run(resolve_module._resolved_cache_hit(unc_req))
        assert hit is not None and hit[0].token == '320k', hit
        # Bucket-boundary jitter (262s vs 269s, different 15s
        # buckets) hits via the alias; a far-off duration is a
        # different take and must not.
        variant_req = resolve_module.ResolveRequest(
            title='未确认歌', artists=['甲'], duration_ms=262000,
            platform='wy', platform_id='unc1', quality='flac')
        hit = _asyncio.run(
            resolve_module._resolved_cache_hit(variant_req))
        assert hit is not None \
            and hit[1].endswith('unc.flac'), hit
        far_req = resolve_module.ResolveRequest(
            title='未确认歌', artists=['甲'], duration_ms=200000,
            platform='wy', platform_id='unc1', quality='flac')
        assert _asyncio.run(
            resolve_module._resolved_cache_hit(far_req)) is None
        real_probe = resolve_module._probe
        try:
            async def dead_probe(url, duration_ms, timeout):
                return {'ok': False, 'kind': 'dead'}
            resolve_module._probe = dead_probe
            _asyncio.run(resolve_module._confirm_unconfirmed(
                unc_req, unc_candidate,
                'https://cdn.example/unc.flac', unc_entry))
            # Failure evicts primary and alias keys alike.
            assert unc_primary not in resolve_module._resolved_cache
            assert unc_alias not in resolve_module._resolved_cache

            unc_entry = resolve_module._store_resolved(
                unc_req, unc_candidate, 'https://cdn.example/unc.flac',
                confirmed=False)

            async def live_probe(url, duration_ms, timeout):
                return {'ok': True}
            resolve_module._probe = live_probe
            _asyncio.run(resolve_module._confirm_unconfirmed(
                unc_req, unc_candidate,
                'https://cdn.example/unc.flac', unc_entry))
            # Confirmation upgrades to the full TTL in place.
            assert unc_entry['confirmed'] is True
            assert unc_entry['expires'] - time.monotonic() > \
                resolve_module.CACHE_TTL - 60
            assert unc_entry['verified_at'] > 0
        finally:
            resolve_module._probe = real_probe
            resolve_module._evict_resolved(unc_entry)

        # --- background (prefetch) probe timeout is 2s, not 1s
        probe_timeouts = []

        async def capture_probe(url, duration_ms, timeout):
            probe_timeouts.append(timeout)
            return {'ok': True}

        async def url_call(source, platform, action, info,
                           timeout=None, background=False, **_kwargs):
            return {'url': 'https://cdn.example/probe.flac'}
        resolve_module._probe = capture_probe
        resolve_module.pool = SimpleNamespace(call=url_call)
        try:
            for background in (False, True):
                outcome = _asyncio.run(resolve_module._run_candidate(
                    unc_candidate, unc_req, time.monotonic() + 9,
                    background=background))
                assert outcome[0] == 'live', outcome
        finally:
            resolve_module._probe = real_probe
            resolve_module.pool = real_pool
        assert probe_timeouts == [
            resolve_module.PROBE_TIMEOUT,
            resolve_module.BACKGROUND_PROBE_TIMEOUT], probe_timeouts
        assert resolve_module.BACKGROUND_PROBE_TIMEOUT == 2.0

        # --- file cache: no-duration-bucket fallback + alias
        alias_song = {'title': '别名歌', 'artists': ['甲'],
                      'duration_ms': 269000, 'platform': 'wy',
                      'platform_id': 'alias1', 'quality': 'flac'}
        alias_req = resolve_module.ResolveRequest(**alias_song)
        alias_primary = resolve_module._song_digest(alias_req)
        alias_no_duration = resolve_module._song_digest(
            alias_req, include_duration=False)
        assert alias_primary != alias_no_duration
        cache_dir = root / 'cache'
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / f'wy_alias1_flac_{alias_no_duration}.flac') \
            .write_bytes(b'fLaC' + b'\x00' * 1000)
        (cache_dir / f'wy_alias1_flac_{alias_no_duration}.json') \
            .write_text('{"duration_ms": 269000}', encoding='utf-8')
        song_cache._invalidate_index()
        # Prefetch already-cached check sees the alias file too.
        assert _asyncio.run(
            resolve_module._already_cached(alias_req)) is True
        response, _ = resolve(alias_song)
        assert response.status_code == 200, response.text
        assert response.json()['source_name'] == '缓存', response.text
        assert response.json()['quality'] == 'flac', response.text
        # The fallback hit alias-migrates to the primary digest.
        deadline = time.monotonic() + 5
        while not (cache_dir
                   / f'wy_alias1_flac_{alias_primary}.flac').is_file():
            assert time.monotonic() < deadline, 'alias not created'
            time.sleep(0.05)
        # Bucket-boundary jitter hits the same file; a far-off
        # duration (different take, sidecar says 269s) does not.
        response, _ = resolve({**alias_song, 'duration_ms': 262000})
        assert response.json()['source_name'] == '缓存', response.text
        response, _ = resolve({**alias_song, 'duration_ms': 200000})
        assert response.json()['source_name'] != '缓存', response.text

        # --- prefetch endpoint logs its outcome counts
        import logging as _logging
        log_records = []
        log_handler = _logging.Handler()
        log_handler.emit = lambda record: log_records.append(
            record.getMessage())
        resolve_module.log.addHandler(log_handler)
        old_log_level = resolve_module.log.level
        resolve_module.log.setLevel(_logging.INFO)
        try:
            response = client.post('/v1/me/prefetch', headers=auth,
                                   json={'items': [alias_song]})
            assert response.status_code == 202, response.text
            assert response.json()['cached'] == 1, response.text
        finally:
            resolve_module.log.removeHandler(log_handler)
            resolve_module.log.setLevel(old_log_level)
        assert any('prefetch accepted=1' in record
                   and 'cached=1' in record
                   and '别名歌' in record
                   for record in log_records), log_records

        # Identity picks persist across a restart (deploy).
        # Short picks (acceptable but not 24h-cacheable) are a
        # prefetch-to-tap bridge and deliberately never persist.
        resolve_module._flush_identity_cache()
        saved_identity = {
            key: entry for key, entry
            in resolve_module._identity_cache.items()
            if not entry[1].get('_short')}
        assert saved_identity, 'identity cache should hold the tx pick'
        resolve_module._identity_cache.clear()
        resolve_module._identity_loaded = False
        resolve_module._load_identity_cache()
        assert resolve_module._identity_cache.keys() == saved_identity.keys()

        # Rate limit seam.
        original_runtime = resolve_module.runtime
        resolve_module.runtime = SimpleNamespace(allowed=lambda key, limit: False, retry_after=lambda key, limit: 7)
        try:
            assert client.post(path, json=song, headers=auth).status_code == 429
        finally:
            resolve_module.runtime = original_runtime

        # Playback logs: winner + failures recorded, reasons URL-free.
        rows = []
        for _ in range(50):
            with SessionLocal() as db:
                rows = db.query(PlaybackLog).all()
            if rows:
                break
            time.sleep(0.1)
        assert rows, 'no playback logs recorded'
        assert any(r.result == 'success' and r.source_name == 'fast' for r in rows)
        assert any(r.result == 'fail' for r in rows)
        # Only the two real plays (cache hits) logged for 预取歌;
        # the prefetch race itself wrote no playback log.
        assert all(r.reason == '缓存命中' for r in rows
                   if r.title == '预取歌'), \
            [(r.result, r.reason) for r in rows if r.title == '预取歌']
        assert all('://' not in (r.reason or '') for r in rows)

        # --- cache/prefetch/silent-failure audit regressions
        # Version takes do not share identity or pick-cache keys.
        studio = resolve_module.ResolveRequest(
            title='天地龙鳞', artists=['王力宏'], duration_ms=197000)
        child = resolve_module.ResolveRequest(
            title='天地龙鳞 (童声版)', artists=['王力宏'],
            duration_ms=197000)
        assert resolve_module._version_tag(child.title) == 'child'
        assert resolve_module._identity_key(studio) != \
            resolve_module._identity_key(child)
        assert resolve_module._identity_cache_key(studio, ['kw']) != \
            resolve_module._identity_cache_key(child, ['kw'])
        # Prefetch inflight is per quality, not per song alone.
        assert resolve_module._prefetch_key(studio) != \
            resolve_module._prefetch_key(
                studio.model_copy(update={'quality': '128k'}))
        # v1 identity cache (duration-gated picks) is dropped.
        import json as _json
        from pathlib import Path as _Path
        identity_path = _Path(
            resolve_module.settings.song_cache_dir) \
            / 'identity-cache.json'
        identity_path.parent.mkdir(parents=True, exist_ok=True)
        identity_path.write_text(_json.dumps({'version': 1, 'picks': {
            '天地龙鳞‖王力宏|tx,kg,kw': {
                'expires': time.time() + 3600,
                'pick': {'platform': 'kw', 'id': 'MUSIC_472573414',
                         'name': '天地龙鳞 (童声版)',
                         'singer': '胡义南&君正樱跃下的我们'}}}}),
            encoding='utf-8')
        resolve_module._identity_cache.clear()
        resolve_module._identity_loaded = False
        resolve_module._load_identity_cache()
        assert resolve_module._identity_cache == {}
        # Unconfirmed address: probe timeout does not evict,
        # definitive death does.
        unc_req2 = resolve_module.ResolveRequest(
            title='未确认歌', artists=['甲'], duration_ms=200000)
        unc_cand2 = resolve_module._Candidate(
            {'id': 9301, 'name': 'unc'}, 'wy', 'flac',
            {'songmid': 'u1'})
        entry = resolve_module._store_resolved(
            unc_req2, unc_cand2, 'https://cdn.example/u.flac',
            confirmed=False)
        real_probe2 = resolve_module._probe

        async def timeout_probe(url, duration_ms, timeout):
            return {'ok': False, 'kind': 'timeout'}

        async def dead_probe(url, duration_ms, timeout):
            return {'ok': False, 'kind': 'dead'}

        try:
            resolve_module._probe = timeout_probe
            _asyncio.run(resolve_module._confirm_unconfirmed(
                unc_req2, unc_cand2, 'https://cdn.example/u.flac',
                entry))
            assert entry in resolve_module._resolved_cache.values()
            resolve_module._probe = dead_probe
            # The timeout scheduled the one delayed re-probe
            # (attempt=1); a definitive verdict there evicts.
            _asyncio.run(resolve_module._confirm_unconfirmed(
                unc_req2, unc_cand2, 'https://cdn.example/u.flac',
                entry, _attempt=1))
            assert entry not in resolve_module._resolved_cache.values()
        finally:
            resolve_module._probe = real_probe2
        # Unconfirmed fallback winner is not a health failure.
        fb_cand = resolve_module._Candidate(
            {'id': 9302, 'name': 'fb'}, 'wy', 'flac',
            {'songmid': 'f1'})
        real_run_candidate = resolve_module._run_candidate

        async def unreachable_candidate(candidate, req, deadline_at,
                                        background=False):
            return ('unreachable', 'https://cdn.example/f.flac',
                    '后端无响应（超时）', 5)

        try:
            resolve_module._run_candidate = unreachable_candidate
            outcome = _asyncio.run(resolve_module._race_buckets(
                {0: [fb_cand]}, unc_req2, time.monotonic() + 5, []))
            assert outcome is not None and outcome[2] is False
            health = resolve_module._health.get(9302) or {}
            assert health.get('streak', 0) == 0, health
        finally:
            resolve_module._run_candidate = real_run_candidate
        # --- 50-pass audit A: version markers / artist identity
        for title, tag in [
                ('晴天 (粤语版)', 'cantonese'), ('晴天 (国语版)', 'mandarin'),
                ('晴天 (英文版)', 'english'), ('晴天 (日语版)', 'japanese'),
                ('晴天 (韩语版)', 'korean'), ('晴天 (女版)', 'female'),
                ('晴天 (男版)', 'male'), ('晴天 (钢琴)', 'piano'),
                ('晴天 吉他', 'guitar'), ('晴天 (小提琴)', 'violin'),
                ('晴天 KTV版', 'ktv'), ('晴天 1.5倍速', 'speed'),
                ('晴天 (铃声)', 'ringtone'), ('晴天 (片段)', 'clip'),
                ('晴天 Live版', 'live')]:
            assert resolve_module._version_tag(title) == tag, title
        assert resolve_module._version_tag('晴天 (粤语版)') != \
            resolve_module._version_tag('晴天 (国语版)')
        # English singer matching is token-boundary, not substring.
        assert not resolve_module._artist_matches(['Ann Lee'], 'Ann Leech')
        assert not resolve_module._artist_matches(['Al'], 'Alan Walker')
        assert resolve_module._artist_matches(['Al'], 'Al Green')
        assert resolve_module._artist_matches(
            ['Taylor Swift'], 'Taylor Swift feat. Ed Sheeran')
        assert resolve_module._artist_matches(['周杰伦'], '周杰伦 Jay Chou')
        # Multi-artist coverage: one of two is not coverage.
        assert resolve_module._artist_matches(['甲', '乙'], '甲')
        assert not resolve_module._artist_coverage(['甲', '乙'], '甲')
        assert resolve_module._artist_coverage(['甲', '乙'], '乙/甲')

        # --- winner boost: same platform only, never demoted;
        # search health decays with age.
        saved_winner = (resolve_module._last_winner,
                        resolve_module._last_winner_platform)
        try:
            resolve_module._health[9401] = {
                's': 5, 'f': 0, 'streak': 0, 'last_fail': 0.0,
                'last_ok': time.time(), 'ss': 10.0, 'sf': 0.0,
                'last_search': time.time() - 14 * 86400, 'hash': 'h1'}
            # Two half-lives: ss 10 -> score ~5, not 20.
            assert abs(resolve_module._search_health_score(9401, 'h1')
                       - 5.0) < 0.2
            resolve_module._set_last_winner(9401, 'wy')
            assert resolve_module._winner_bonus(9401, 'wy', 'h1') == 1000
            assert resolve_module._winner_bonus(9401, 'tx', 'h1') == 0
            resolve_module._health[9401].update(
                streak=9, last_fail=time.time())
            assert resolve_module._winner_bonus(9401, 'wy', 'h1') == 0
        finally:
            resolve_module._health.pop(9401, None)
            (resolve_module._last_winner,
             resolve_module._last_winner_platform) = saved_winner
            resolve_module._flush_health()

        # --- identity cacheable: far duration / partial duet
        # serve once but never cache; dead pick eviction.
        id_hits = {}

        async def id_search_call(source, platform, action, info,
                                 timeout=None, background=False, **_kwargs):
            return {'results': id_hits.get(source['id'], [])}

        resolve_module.pool = SimpleNamespace(call=id_search_call)
        try:
            far_req = resolve_module.ResolveRequest(
                title='远时长歌', artists=['甲'], duration_ms=269000,
                platform='wy', platform_id='far1')
            id_hits[9103] = [{'name': '远时长歌', 'singer': '甲',
                              'id': 'txFar', 'interval': '01:00'}]
            pick = _asyncio.run(resolve_module._search_identity(
                far_req, [search_source(9103)], search_caps, ['tx'], 2.0))
            assert pick is not None and pick['id'] == 'txFar', pick
            # Far-duration pick: at most a short bridge entry,
            # never a 24h-cacheable one.
            far_entry = resolve_module._identity_cache.get(
                resolve_module._identity_cache_key(far_req, ['tx']))
            assert far_entry is None or far_entry[1].get('_short'), far_entry
            duet_req = resolve_module.ResolveRequest(
                title='合唱歌', artists=['甲', '乙'], duration_ms=269000,
                platform='wy', platform_id='duet1')
            id_hits[9103] = [{'name': '合唱歌', 'singer': '甲',
                              'id': 'txDuet', 'interval': '04:29'}]
            pick = _asyncio.run(resolve_module._search_identity(
                duet_req, [search_source(9103)], search_caps, ['tx'], 2.0))
            assert pick is not None, pick
            duet_entry = resolve_module._identity_cache.get(
                resolve_module._identity_cache_key(duet_req, ['tx']))
            assert duet_entry is None or duet_entry[1].get('_short'), duet_entry
            # Unknown hit duration + known request duration:
            # serves once, never poisons the 24h cache. Drop the
            # short bridge pick first: a tap would reuse it, this
            # leg exercises a fresh search.
            resolve_module._identity_cache.pop(
                resolve_module._identity_cache_key(duet_req, ['tx']), None)
            id_hits[9103] = [{'name': '合唱歌', 'singer': '甲/乙',
                              'id': 'txDuet2', 'interval': ''}]
            pick = _asyncio.run(resolve_module._search_identity(
                duet_req, [search_source(9103)], search_caps, ['tx'], 2.0))
            assert pick is not None and pick['id'] == 'txDuet2', pick
            duet_entry = resolve_module._identity_cache.get(
                resolve_module._identity_cache_key(duet_req, ['tx']))
            assert duet_entry is None or duet_entry[1].get('_short'), duet_entry
            id_hits[9103] = [{'name': '合唱歌', 'singer': '甲/乙',
                              'id': 'txDuet2', 'interval': '04:29'}]
            pick = _asyncio.run(resolve_module._search_identity(
                duet_req, [search_source(9103)], search_caps, ['tx'], 2.0))
            assert pick is not None and pick['id'] == 'txDuet2', pick
            assert resolve_module._identity_cache_key(
                duet_req, ['tx']) in resolve_module._identity_cache
            # Dead-pick eviction drops only the exact pick.
            assert not resolve_module._evict_identity_pick(
                duet_req, ['tx'], {'platform': 'tx', 'id': 'other'})
            assert resolve_module._evict_identity_pick(
                duet_req, ['tx'], {'platform': 'tx', 'id': 'txDuet2'})
            assert resolve_module._identity_cache_key(
                duet_req, ['tx']) not in resolve_module._identity_cache
        finally:
            resolve_module.pool = real_pool
            resolve_module._health.pop(9103, None)
            resolve_module._flush_health()

        # --- resolved-cache stale probe: per-entry dedupe and
        # one total foreground budget across tiers.
        probe_req = resolve_module.ResolveRequest(
            title='探活歌', artists=['甲'], duration_ms=269000,
            platform='wy', platform_id='probe1', quality='flac')
        stale_cand = resolve_module._Candidate(
            {'id': 9402, 'name': 'stale-src'}, 'wy', 'flac',
            {'songmid': 'probe1'})
        stale_entry = resolve_module._store_resolved(
            probe_req, stale_cand, 'https://cdn.example/stale.flac',
            confirmed=True)
        stale_entry['verified_at'] = (
            time.monotonic() - resolve_module.RESOLVED_FRESH_SECONDS - 1)
        probe_calls = {'n': 0, 'timeouts': []}

        async def timeout_probe2(url, duration_ms, timeout):
            probe_calls['n'] += 1
            probe_calls['timeouts'].append(timeout)
            return {'ok': False, 'kind': 'timeout'}

        real_probe3 = resolve_module._probe
        resolve_module._probe = timeout_probe2
        try:
            hit = _asyncio.run(
                resolve_module._resolved_cache_hit(probe_req))
            assert hit is None, hit
            # Primary + alias keys point at one entry: one probe.
            assert probe_calls['n'] == 1, probe_calls
            assert probe_calls['timeouts'][0] <= 1.0
            # Three stale tiers, slow probes: total budget caps
            # the serial probing (third tier never probed).
            for token in ('320k', '128k'):
                entry = resolve_module._store_resolved(
                    probe_req,
                    resolve_module._Candidate(
                        {'id': 9402, 'name': 'stale-src'}, 'wy', token,
                        {'songmid': 'probe1'}),
                    f'https://cdn.example/stale-{token}.flac',
                    confirmed=True)
                entry['verified_at'] = (
                    time.monotonic()
                    - resolve_module.RESOLVED_FRESH_SECONDS - 1)
            probe_calls.update(n=0, timeouts=[])

            async def slow_timeout_probe(url, duration_ms, timeout):
                probe_calls['n'] += 1
                probe_calls['timeouts'].append(timeout)
                await _asyncio.sleep(min(timeout, 0.8))
                return {'ok': False, 'kind': 'timeout'}

            resolve_module._probe = slow_timeout_probe
            started = time.monotonic()
            hit = _asyncio.run(
                resolve_module._resolved_cache_hit(probe_req))
            elapsed = time.monotonic() - started
            assert hit is None, hit
            assert probe_calls['n'] in (2, 3), probe_calls
            assert elapsed <= resolve_module.RESOLVED_PROBE_BUDGET + 0.4, \
                elapsed
        finally:
            resolve_module._probe = real_probe3
            for entry in list(resolve_module._resolved_cache.values()):
                if (entry.get('source') or {}).get('id') == 9402:
                    resolve_module._evict_resolved(entry)

        # --- LRU + expiry: resolved and identity caches.
        saved_limit = resolve_module.CACHE_LIMIT
        resolve_module.CACHE_LIMIT = 4
        try:
            lru_reqs = []
            for index in range(3):
                req = resolve_module.ResolveRequest(
                    title=f'LRU歌{index}', artists=['甲'],
                    duration_ms=200000 + index * 60000,
                    platform='wy', platform_id=f'lru{index}',
                    quality='flac')
                lru_reqs.append(req)
                if index < 2:
                    resolve_module._store_resolved(
                        req,
                        resolve_module._Candidate(
                            {'id': 9403, 'name': 'lru'}, 'wy', 'flac', {}),
                        f'https://cdn.example/lru{index}.flac',
                        confirmed=True)
            # Touch the first entry; storing the third must
            # evict the second (LRU), not the first.
            hit = _asyncio.run(
                resolve_module._resolved_cache_hit(lru_reqs[0]))
            assert hit is not None and hit[2] is True, hit
            resolve_module._store_resolved(
                lru_reqs[2],
                resolve_module._Candidate(
                    {'id': 9403, 'name': 'lru'}, 'wy', 'flac', {}),
                'https://cdn.example/lru2.flac', confirmed=True)
            assert resolve_module._cache_key(
                lru_reqs[0], quality='flac') in resolve_module._resolved_cache
            assert resolve_module._cache_key(
                lru_reqs[1], quality='flac') not in resolve_module._resolved_cache
            # Expired entries are pruned, not left to evict live ones.
            expired_req = lru_reqs[2]
            key = resolve_module._cache_key(expired_req, quality='flac')
            resolve_module._resolved_cache[key]['expires'] = (
                time.monotonic() - 1)
            resolve_module._prune_resolved()
            assert key not in resolve_module._resolved_cache
            # Identity peek deletes expired picks.
            id_req = resolve_module.ResolveRequest(
                title='过期歌', artists=['甲'], duration_ms=200000)
            id_key = resolve_module._identity_cache_key(id_req, ['tx'])
            resolve_module._identity_cache[id_key] = (
                time.monotonic() - 1,
                {'platform': 'tx', 'id': 'x', 'singer': '甲'})
            assert resolve_module._identity_cache_peek(
                id_req, ['tx']) is None
            assert id_key not in resolve_module._identity_cache
        finally:
            resolve_module.CACHE_LIMIT = saved_limit
            for entry in list(resolve_module._resolved_cache.values()):
                if (entry.get('source') or {}).get('id') == 9403:
                    resolve_module._evict_resolved(entry)
        # --- unconfirmed hit continues confirm + download, and
        # only the confirmation makes its source the winner.
        unc_hit_req = resolve_module.ResolveRequest(
            title='续确认歌', artists=['甲'], duration_ms=200000,
            platform='wy', platform_id='unc-hit', quality='flac')
        unc_hit_cand = resolve_module._Candidate(
            {'id': 9404, 'name': 'unc-hit-src'}, 'wy', '320k',
            {'songmid': 'unc-hit'})
        unc_hit_entry = resolve_module._store_resolved(
            unc_hit_req, unc_hit_cand,
            'https://cdn.example/unc-hit.flac', confirmed=False)
        saved_winner = (resolve_module._last_winner,
                        resolve_module._last_winner_platform)
        resolve_module._last_winner = None
        resolve_module._last_winner_platform = None
        download_calls = []
        real_schedule_dl = song_cache.schedule_download
        song_cache.schedule_download = (
            lambda *a, **kw: download_calls.append(a) or True)
        real_probe4 = resolve_module._probe

        async def live_probe2(url, duration_ms, timeout):
            return {'ok': True}

        resolve_module._probe = live_probe2
        try:
            async def unc_hit_run():
                status, body = await resolve_module._resolve_track(
                    unc_hit_req, any_log.user_id, log=False,
                    background=True)
                if resolve_module._spawned:
                    await _asyncio.gather(
                        *list(resolve_module._spawned),
                        return_exceptions=True)
                return status, body
            status, body = _asyncio.run(unc_hit_run())
            assert status == 200, body
            # Served as unconfirmed, not dressed up as confirmed.
            assert body['attempts'][-1]['reason'] == '验活未确认', body
            assert download_calls, 'unconfirmed hit did not re-ensure download'
            assert unc_hit_entry['confirmed'] is True
            assert resolve_module._last_winner == 9404
            assert resolve_module._last_winner_platform == 'wy'
        finally:
            song_cache.schedule_download = real_schedule_dl
            resolve_module._probe = real_probe4
            resolve_module._evict_resolved(unc_hit_entry)
            (resolve_module._last_winner,
             resolve_module._last_winner_platform) = saved_winner
            resolve_module._flush_health()

        # --- confirm timeout: one delayed re-probe, then stop.
        retry_req = resolve_module.ResolveRequest(
            title='重探歌', artists=['甲'], duration_ms=200000,
            platform='wy', platform_id='retry1', quality='flac')
        retry_cand = resolve_module._Candidate(
            {'id': 9405, 'name': 'retry-src'}, 'wy', 'flac',
            {'songmid': 'retry1'})
        retry_entry = resolve_module._store_resolved(
            retry_req, retry_cand, 'https://cdn.example/retry.flac',
            confirmed=False)
        verdicts = [{'ok': False, 'kind': 'timeout'}, {'ok': True}]
        real_probe5 = resolve_module._probe
        real_delay = resolve_module.CONFIRM_RETRY_DELAY
        resolve_module.CONFIRM_RETRY_DELAY = 0.01

        async def sequence_probe(url, duration_ms, timeout):
            return verdicts.pop(0) if verdicts else {'ok': False,
                                                      'kind': 'timeout'}

        resolve_module._probe = sequence_probe
        try:
            async def retry_run():
                await resolve_module._confirm_unconfirmed(
                    retry_req, retry_cand,
                    'https://cdn.example/retry.flac', retry_entry)
                if resolve_module._spawned:
                    await _asyncio.gather(
                        *list(resolve_module._spawned),
                        return_exceptions=True)
            _asyncio.run(retry_run())
            assert retry_entry['confirmed'] is True
            assert verdicts == [], 'delayed re-probe did not run'
        finally:
            resolve_module._probe = real_probe5
            resolve_module.CONFIRM_RETRY_DELAY = real_delay
            resolve_module._evict_resolved(retry_entry)

        # --- candidate that never issued pool.call records no
        # health failure; one that did and hung does.
        never_cand = resolve_module._Candidate(
            {'id': 9406, 'name': 'never'}, 'wy', 'flac', {})
        never_cand.delay = 5.0
        outcome = _asyncio.run(resolve_module._race_buckets(
            {0: [never_cand]}, unc_req2, time.monotonic() + 0.2, []))
        assert outcome is None
        assert resolve_module._health.get(9406, {}).get('f', 0) == 0

        async def hanging_call(source, platform, action, info,
                               timeout=None, background=False, **_kwargs):
            await _asyncio.sleep(5)
            return {'url': 'https://cdn.example/hang.flac'}

        resolve_module.pool = SimpleNamespace(call=hanging_call)
        try:
            hang_cand = resolve_module._Candidate(
                {'id': 9407, 'name': 'hang-src'}, 'wy', 'flac', {})
            # Budget above the 1s truncated-exposure floor: a
            # candidate that was actually asked and hung records a
            # health failure (sub-1s budgets are truncated, see
            # test_deep_audit_r4).
            outcome = _asyncio.run(resolve_module._race_buckets(
                {0: [hang_cand]}, unc_req2,
                time.monotonic() + 1.5, []))
            assert outcome is None and hang_cand.called
            assert resolve_module._health.get(9407, {}).get('f', 0) >= 1
        finally:
            resolve_module.pool = real_pool
            for sid in (9406, 9407):
                resolve_module._health.pop(sid, None)
            resolve_module._flush_health()

        # --- prefetch inflight key carries the user.
        assert resolve_module._prefetch_key(studio, 1) != \
            resolve_module._prefetch_key(studio, 2)
        assert resolve_module._prefetch_key(studio, 1) != \
            resolve_module._prefetch_key(
                studio.model_copy(update={'quality': '128k'}), 1)

        # --- slow background leader: follower races its own
        # after the grace, capped to its remaining budget.
        grace_budgets = []

        async def grace_inner(req, user_id, background=False,
                              upgrade=False, budget_seconds=None):
            grace_budgets.append(budget_seconds)
            return 200, {'url': 'https://cdn.example/grace.flac',
                         'attempts': []}

        real_grace_seconds = resolve_module.LEADER_GRACE_SECONDS
        resolve_module.LEADER_GRACE_SECONDS = 0.2
        grace_req = resolve_module.ResolveRequest(
            title='慢领队歌', artists=['甲'], platform='wy',
            platform_id='grace1', quality='flac')
        grace_key = resolve_module._dedupe_key(grace_req)

        async def grace_pair():
            leader_task = _asyncio.create_task(slow_leader())
            resolve_module._inflight[grace_key] = (
                leader_task, True, time.monotonic())
            resolve_module._resolve_track_inner = grace_inner
            try:
                started = time.monotonic()
                status, body = await resolve_module._resolve_track(
                    grace_req, any_log.user_id, log=False)
                return status, body, time.monotonic() - started
            finally:
                resolve_module._resolve_track_inner = real_inner
                resolve_module._inflight.pop(grace_key, None)
                leader_task.cancel()
        try:
            status, body, elapsed = _asyncio.run(grace_pair())
        finally:
            resolve_module.LEADER_GRACE_SECONDS = real_grace_seconds
        assert status == 200 and body['url'].endswith('grace.flac'), body
        assert elapsed < 2.0, elapsed
        assert grace_budgets and grace_budgets[0] is not None \
            and grace_budgets[0] <= resolve_module.TOTAL_BUDGET

        # --- lx worker: foreground pending reserve, bounded
        # forwards with foreground reserve, _starting own-entry.
        reserve_worker = lx_runtime._Worker(
            {'id': 999010, 'name': 'reserve', 'script': '',
             'version': ''})
        for index in range(lx_runtime.MAX_PENDING_CALLS
                           - lx_runtime.FOREGROUND_RESERVE_CALLS):
            reserve_worker.calls[f'bg{index}'] = SimpleNamespace(
                done=lambda: True)
        try:
            _asyncio.run(reserve_worker.call(
                'wy', 'musicUrl', {}, timeout=1, background=True))
            raise AssertionError('background took foreground reserve')
        except lx_runtime.LXError as exc:
            assert '繁忙' in str(exc)

        async def reserve_fg():
            async def _send(message):
                for fut in list(reserve_worker.calls.values()):
                    if not fut.done():
                        fut.set_result(
                            {'url': 'https://cdn.example/fg.flac'})
            reserve_worker._send = _send
            return await reserve_worker.call(
                'wy', 'musicUrl', {}, timeout=5)
        reply = _asyncio.run(reserve_fg())
        assert reply['url'].endswith('fg.flac'), reply

        async def forward_bound():
            worker = lx_runtime._Worker(
                {'id': 999011, 'name': 'fwd', 'script': '',
                 'version': ''})
            sent = []

            async def capture_send(message):
                sent.append(message)
            worker._send_quiet = capture_send
            for index in range(
                    lx_runtime.MAX_PENDING_REQUESTS_PER_WORKER):
                worker.requests[str(index)] = _asyncio.Future()
            accepted = worker._handle_request_message(
                {'reqId': 'overflow', 'callId': None})
            await _asyncio.sleep(0.05)
            assert accepted is False
            assert sent and sent[0]['error'] == '上游请求过多', sent
            # Global bound: background-owned forwards stop at the
            # reserve line, foreground-owned still accepted.
            worker.requests.clear()
            worker.call_background['bg-call'] = True
            saved_pending = lx_runtime._forward_pending
            lx_runtime._forward_pending = (
                lx_runtime.MAX_PENDING_FORWARDS
                - lx_runtime.FOREGROUND_FORWARD_RESERVE)
            try:
                assert worker._handle_request_message(
                    {'reqId': 'bg1', 'callId': 'bg-call'}) is False
                await _asyncio.sleep(0.05)
                # Foreground acceptance would spawn a real
                # forward; stub it to a no-op coroutine.
                async def noop_forward(message, counted=False,
                                       background=False):
                    if counted:
                        lx_runtime._forward_pending = max(
                            0, lx_runtime._forward_pending - 1)
                worker._forward_request = noop_forward
                assert worker._handle_request_message(
                    {'reqId': 'fg1', 'callId': 'fg-call'}) is True
                await _asyncio.sleep(0.05)
            finally:
                lx_runtime._forward_pending = saved_pending
        _asyncio.run(forward_bound())

        async def starting_own_entry():
            pool = lx_runtime.LXPool()

            class StubWorker:
                source_id = 999012
                script_hash = 'stub'

                async def start(self):
                    return self
            newer = _asyncio.create_task(_asyncio.sleep(5))
            pool._starting[999012] = newer
            try:
                await pool._start(StubWorker())
                # The finishing old start must not pop the newer
                # worker's starting entry.
                assert pool._starting.get(999012) is newer
            finally:
                newer.cancel()
                pool._starting.pop(999012, None)
        _asyncio.run(starting_own_entry())

        # --- chained lx.request attribution: the second request
        # (issued from the first response callback) belongs to
        # the same call, so cancelling the call abandons it.
        chain_script = """
const {EVENT_NAMES, on, send, request} = globalThis.lx
on(EVENT_NAMES.request, async () => {
  await new Promise((resolve, reject) => request(
    'https://chain.example/a', {}, (err) => err ? reject(err) : resolve()))
  await new Promise((resolve, reject) => request(
    'https://chain.example/b', {}, (err) => err ? reject(err) : resolve()))
  return 'https://cdn.example/chain.flac'
})
send(EVENT_NAMES.inited, {sources: {
  wy: {type: 'music', actions: ['musicUrl'], qualitys: ['flac']}}})
"""
        real_probe_request2 = audio_sources.probe_request

        def chain_probe_request(url, method, headers, body, form,
                                form_data=None, binary=False,
                                timeout_ms=0):
            if str(url).endswith('/b'):
                time.sleep(3)
            return {'status': 200, 'statusMessage': 'OK',
                    'headers': {}, 'body': '{}', 'url': url,
                    'truncated': False}

        audio_sources.probe_request = chain_probe_request
        try:
            async def chain_run():
                worker = await lx_runtime.pool.worker_for({
                    'id': 999013, 'name': 'chain',
                    'script': chain_script, 'version': ''})
                call_task = _asyncio.create_task(worker.call(
                    'wy', 'musicUrl', {}, timeout=10))
                deadline = time.monotonic() + 5
                while len(worker.requests) < 1 or not any(
                        owner for owner
                        in worker.request_calls.values()):
                    assert time.monotonic() < deadline, \
                        worker.request_calls
                    await _asyncio.sleep(0.05)
                # Wait for the chained /b request specifically:
                # it is the one still pending after /a answered.
                await _asyncio.sleep(0.5)
                owners = list(worker.request_calls.values())
                assert owners and all(owners), owners
                call_task.cancel()
                try:
                    await call_task
                except _asyncio.CancelledError:
                    pass
                await _asyncio.sleep(0.2)
                assert not worker.requests, worker.requests
                await worker.kill()
                lx_runtime.pool._forget(worker)
            _asyncio.run(chain_run())
        finally:
            audio_sources.probe_request = real_probe_request2

        # --- round 4 (20): valued version discriminators and the
        # feat boundary. Part/Explicit/上-下 takes shared one
        # identity; Defeat/Gift/Soft lost their tails to feat/ft.
        def _req(title):
            return resolve_module.ResolveRequest(
                title=title, artists=['甲'], duration_ms=200000,
                platform='wy', platform_id='id1')
        for left, right in [('Song (Part 1)', 'Song (Part 2)'),
                            ('Song [Explicit]', 'Song [Clean]'),
                            ('歌 (上)', '歌 (下)'),
                            ('Song (Intro)', 'Song'),
                            ('Song Pt. 2', 'Song')]:
            assert resolve_module._identity_key(_req(left)) != \
                resolve_module._identity_key(_req(right)), (left, right)
        assert resolve_module._identity_key(_req('Song (Part 1)')) == \
            resolve_module._identity_key(_req('Song Part 1'))
        for title in ('Defeat', 'Gift', 'Soft'):
            assert resolve_module._title_core_raw(title) == title
        assert resolve_module._title_core_raw(
            'Song feat. 乙') == 'Song'

        # --- round 4 (19): an all-dropped prefetch batch still
        # supersedes queued stale items; a same-window rewarm
        # does not stale-drop its own queued items.
        gen_before = sum(resolve_module._prefetch_generation.values())
        fakes2 = {f'fake2-{i}' for i in range(
            resolve_module.PREFETCH_QUEUE_LIMIT)}
        resolve_module._prefetch_inflight.update(fakes2)
        try:
            response = client.post('/v1/me/prefetch', headers=auth,
                                   json={'items': [{
                                       'title': '新窗口歌',
                                       'artists': ['甲'],
                                       'platform': 'wy',
                                       'platform_id': 'newwin1'}]})
            assert response.json()['dropped'] == 1, response.text
        finally:
            resolve_module._prefetch_inflight.difference_update(fakes2)
        assert sum(resolve_module._prefetch_generation.values()) \
            > gen_before, 'all-dropped batch did not supersede'
        stale_req = _req('旧窗口歌')
        resolve_module._prefetch_generation[999001] = 5
        resolve_module._prefetch_latest_keys[999001] = {
            resolve_module._prefetch_key(_req('新窗口歌'), 999001)}
        resolve_calls = []

        async def fake_cached(req):
            return True

        async def fake_resolve(req, user_id, log=True,
                               background=False):
            resolve_calls.append(req.title)
            return 200, {}

        real_cached = resolve_module._already_cached
        real_resolve_track = resolve_module._resolve_track
        resolve_module._already_cached = fake_cached
        resolve_module._resolve_track = fake_resolve
        try:
            # Superseded and no longer in the window: stale-drop
            # before any cache check or race.
            _asyncio.run(resolve_module._prefetch_one(
                stale_req, 999001, generation=4))
            assert not resolve_calls
            # Same window, older generation: still wanted, runs
            # instead of stale-dropping. No in-slot _already_cached
            # duplicate scan any more: the resolve's own file_hit
            # serves a landed file without racing sources.
            _asyncio.run(resolve_module._prefetch_one(
                _req('新窗口歌'), 999001, generation=4))
            assert resolve_calls == ['新窗口歌']
        finally:
            resolve_module._already_cached = real_cached
            resolve_module._resolve_track = real_resolve_track
            resolve_module._prefetch_generation.pop(999001, None)
            resolve_module._prefetch_latest_keys.pop(999001, None)

        # Fire-and-forget tasks keep a strong reference.
        async def _spawn_check():
            async def noop():
                return 1
            task = resolve_module._spawn(noop())
            assert task in resolve_module._spawned
            assert await task == 1
        _asyncio.run(_spawn_check())


if __name__ == '__main__':
    if os.environ.get('TEST_RESOLVE_DIR'):
        exercise()
        print('resolve exercise ok')
    else:
        unittest.main()
