"""Song file cache: race -> background download -> local hit -> NAS.

Isolated temp SQLite + temp cache/NAS dirs in a subprocess. The
upstream audio fetch is an httpx MockTransport; SSRF validation is
patched only for the fake CDN host.
"""
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import unittest


class SongCacheTests(unittest.TestCase):
    def test_isolated_song_cache(self):
        with tempfile.TemporaryDirectory() as root:
            subprocess.run(
                [sys.executable, '-B', str(Path(__file__).resolve())],
                check=True, cwd=Path(__file__).resolve().parents[1],
                env={**os.environ,
                     'DATABASE_URL': 'sqlite:///' + root + '/ops.db',
                     'JWT_SECRET': secrets.token_urlsafe(44),
                     'TEST_CACHE_DIR': root,
                     'SONG_CACHE_DIR': root + '/cache',
                     'SONG_CACHE_NAS_DIR': root + '/nas/imun-cache',
                     'PUBLIC_BASE_URL': 'https://testserver/imun'})


SCRIPT = """
const {EVENT_NAMES, on, send} = globalThis.lx
on(EVENT_NAMES.request, async ({info}) => {
  return 'https://cdn.example/' + info.musicInfo.songmid + '.flac'
})
send(EVENT_NAMES.inited, {sources: {
  wy: {type: 'music', actions: ['musicUrl'], qualitys: ['flac', '320k']},
}})
"""

AUDIO = b'fLaC' + b'\x00' * (400 * 1024)


def exercise():
    import time
    from urllib.parse import urlsplit

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import httpx
    from fastapi.testclient import TestClient

    from app import audio_sources, resolve as resolve_module, song_cache
    from app.config import settings
    from app.db import AudioSource, SessionLocal
    from app.main import app

    root = Path(os.environ['TEST_CACHE_DIR'])
    local, nas = root / 'cache', root / 'nas' / 'imun-cache'

    audio_sources.probe_media = lambda url, duration_ms=0: {
        'ok': True, 'kind': 'playable', 'status': 206,
        'total': len(AUDIO), 'content_type': 'audio/flac',
        'message': '地址可播'}
    real_validate = audio_sources.validate_public_url
    audio_sources.validate_public_url = (
        lambda url: url if 'cdn.example' in str(url)
        else real_validate(url))
    downloads = {'count': 0}

    def handler(request):
        downloads['count'] += 1
        return httpx.Response(
            200, content=AUDIO,
            headers={'content-type': 'audio/flac',
                     'content-length': str(len(AUDIO))})

    audio_sources._shared_probe_client = httpx.Client(
        transport=httpx.MockTransport(handler), follow_redirects=False)

    def wait_for(predicate, what, timeout=10):
        deadline = time.monotonic() + timeout
        while not predicate():
            assert time.monotonic() < deadline, f'timed out: {what}'
            time.sleep(0.05)

    nas.mkdir(parents=True)  # mounted archive; never fabricated
    song = {'title': '缓存歌', 'artists': ['甲'], 'duration_ms': 20000,
            'platform': 'wy', 'platform_id': 'song1'}
    with TestClient(app, base_url='https://testserver') as client:
        with SessionLocal() as db:
            db.add(AudioSource(
                name='cache-src', script=SCRIPT, version='1', enabled=True,
                capabilities=audio_sources.encode_capabilities(
                    {'wy': {'actions': ['musicUrl'],
                            'qualitys': ['flac', '320k']}})))
            db.commit()
        account = {'email': 'cache@example.com',
                   'password': secrets.token_urlsafe(20)}
        user = client.post('/v1/auth/register', json=account).json()
        auth = {'Authorization': 'Bearer ' + user['access_token']}

        # First play: source race wins, file lands in local + NAS.
        response = client.post('/v1/me/resolve', json=song, headers=auth)
        assert response.status_code == 200, response.text
        assert response.json()['url'] == 'https://cdn.example/song1.flac'
        wait_for(lambda: list(local.glob('wy_song1_flac_*.flac')),
                 'local cache file')
        cached_file = next(local.glob('wy_song1_flac_*.flac'))
        assert cached_file.read_bytes() == AUDIO
        assert cached_file.with_suffix('.json').is_file()
        wait_for(lambda: (nas / cached_file.name).is_file(), 'NAS sync')
        assert (nas / cached_file.name).read_bytes() == AUDIO
        assert downloads['count'] == 1

        # Second play: cache hit, signed stream URL, no new download.
        started = time.monotonic()
        response = client.post('/v1/me/resolve', json=song, headers=auth)
        elapsed = time.monotonic() - started
        assert response.status_code == 200, response.text
        body = response.json()
        assert body['source_name'] == '缓存' and body['quality'] == 'flac'
        assert '/v1/me/cache/' in body['url'], body
        assert elapsed < 1.0, elapsed
        assert downloads['count'] == 1

        stream_path = urlsplit(body['url']).path.removeprefix('/imun') \
            + '?' + urlsplit(body['url']).query
        ranged = client.get(stream_path, headers={'Range': 'bytes=0-99'})
        assert ranged.status_code == 206, ranged.status_code
        assert ranged.content == AUDIO[:100]
        assert ranged.headers['content-range'].endswith(f'/{len(AUDIO)}')
        whole = client.get(stream_path)
        assert whole.status_code == 200 and whole.content == AUDIO
        # Unsigned / tampered URLs are refused.
        assert client.get(stream_path.split('?')[0]).status_code == 404
        assert client.get(
            stream_path[:-2] + 'xx').status_code == 404

        # NAS-only: local copy gone, still a hit, pulled back local.
        cached_file.unlink()
        cached_file.with_suffix('.json').unlink()
        response = client.post('/v1/me/resolve', json=song, headers=auth)
        assert response.json()['source_name'] == '缓存', response.text
        wait_for(lambda: cached_file.is_file(), 'NAS pull-back')
        assert cached_file.read_bytes() == AUDIO

        # Legacy identity: a file cached under the pre-normalization
        # digest is still served and alias-migrated to the new one.
        legacy_song = {'title': '旧缓存歌', 'artists': ['乙'],
                       'duration_ms': 20000, 'platform': 'wy',
                       'platform_id': 'songLegacy'}
        legacy_req = resolve_module.ResolveRequest(**legacy_song)
        legacy_digest = resolve_module._legacy_song_digest(legacy_req)
        new_digest = resolve_module._song_digest(legacy_req)
        assert legacy_digest != new_digest
        legacy_file = local / f'wy_songLegacy_flac_{legacy_digest}.flac'
        legacy_file.write_bytes(AUDIO)
        song_cache._invalidate_index()  # as after a restart
        response = client.post('/v1/me/resolve', json=legacy_song,
                               headers=auth)
        assert response.status_code == 200, response.text
        assert response.json()['source_name'] == '缓存', response.text
        assert downloads['count'] == 1
        alias_file = local / f'wy_songLegacy_flac_{new_digest}.flac'
        wait_for(lambda: alias_file.is_file(), 'legacy alias migration')
        assert alias_file.read_bytes() == AUDIO
        wait_for(lambda: (nas / alias_file.name).is_file(),
                 'legacy alias NAS sync')

        # NAS mount down: _ready must not fabricate the directory
        # on local disk, and the degradation is logged.
        import logging as _logging
        missing_nas = root / 'missing-nas'
        warnings = []
        handler = _logging.Handler()
        handler.emit = lambda record: warnings.append(record.getMessage())
        song_cache.log.addHandler(handler)
        song_cache._ready_warned.clear()
        real_nas_dir = settings.song_cache_nas_dir
        settings.song_cache_nas_dir = str(missing_nas)
        try:
            assert song_cache._nas_ready() is False
            assert not missing_nas.exists(), 'NAS dir fabricated'
            assert warnings and 'NAS' in warnings[0], warnings
        finally:
            settings.song_cache_nas_dir = real_nas_dir
            song_cache.log.removeHandler(handler)
            song_cache._ready_warned.clear()

        # Auto + only a 128k file: served now, but a background
        # upgrade race lands the flac file for the next play
        # (128k used to poison auto forever).
        low_song = {'title': '升档歌', 'artists': ['丙'],
                    'duration_ms': 20000, 'platform': 'wy',
                    'platform_id': 'song128'}
        low_req = resolve_module.ResolveRequest(**low_song)
        low_digest = resolve_module._song_digest(low_req)
        (local / f'wy_song128_128k_{low_digest}.mp3').write_bytes(AUDIO)
        song_cache._invalidate_index()
        before_downloads = downloads['count']
        response = client.post('/v1/me/resolve', json=low_song,
                               headers=auth)
        assert response.status_code == 200, response.text
        assert response.json()['quality'] == '128k', response.text
        assert response.json()['source_name'] == '缓存', response.text
        wait_for(lambda: list(local.glob('wy_song128_flac_*.flac')),
                 '128k upgrade race downloads flac')
        assert downloads['count'] == before_downloads + 1
        response = client.post('/v1/me/resolve', json=low_song,
                               headers=auth)
        assert response.json()['quality'] == 'flac', response.text

        # LRU: cap below two songs, oldest local file is pruned,
        # the NAS archive keeps both.
        other = {**song, 'title': '另一首', 'platform_id': 'song2'}
        response = client.post('/v1/me/resolve', json=other, headers=auth)
        assert response.status_code == 200, response.text
        wait_for(lambda: list(local.glob('wy_song2_flac_*.flac')),
                 'second local file')
        wait_for(lambda: list(nas.glob('wy_song2_flac_*.flac')),
                 'second NAS file')
        old = time.time() - 3600
        os.utime(cached_file, (old, old))
        settings.song_cache_max_bytes = len(AUDIO) + 1024
        song_cache._prune_local()
        assert not cached_file.exists(), 'LRU should prune oldest local'
        assert (nas / cached_file.name).is_file(), 'NAS must keep archive'
        assert list(local.glob('wy_song2_flac_*.flac'))

    print('song cache ok')


if __name__ == '__main__':
    if os.environ.get('TEST_CACHE_DIR'):
        exercise()
    else:
        unittest.main()
