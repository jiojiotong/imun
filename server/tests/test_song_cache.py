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

    audio_sources.probe_media = lambda url, duration_ms=0, timeout_seconds=6.0: {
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
        from app.ops import runtime as _rt7; _rt7.controls.registration = True  # round7 fail-closed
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
        # Upgrade races start UPGRADE_SCHEDULE_DELAY_SECONDS (10s)
        # after scheduling; the default 10s wait raced that delay.
        wait_for(lambda: list(local.glob('wy_song128_flac_*.flac')),
                 '128k upgrade race downloads flac', timeout=20)
        assert downloads['count'] == before_downloads + 1
        response = client.post('/v1/me/resolve', json=low_song,
                               headers=auth)
        assert response.json()['quality'] == 'flac', response.text

        # A failed download backs off per (digest, url): re-ensuring
        # it on every tap/prefetch must not re-hit the CDN, while a
        # different address for the same song retries at once. The
        # failure is logged with its reason (it used to be silent,
        # so prefetch-done with no file landing was invisible).
        import logging as _logging2
        dl_records = []
        dl_handler = _logging2.Handler()
        dl_handler.emit = lambda record: dl_records.append(
            record.getMessage())
        song_cache.log.addHandler(dl_handler)
        old_level = song_cache.log.level
        song_cache.log.setLevel(_logging2.INFO)
        try:
            fail_digest = 'f' * 16
            # duration_ms huge -> bitrate floor failure.
            assert song_cache.schedule_download(
                'https://cdn.example/fail1.flac', fail_digest, 'wy',
                'fail1', 'flac', '失败歌', '甲', 3_600_000, 'src')
            wait_for(lambda: (fail_digest,
                              'https://cdn.example/fail1.flac')
                     in song_cache._download_failed,
                     'download failure recorded')
            count_after_fail = downloads['count']
            assert not song_cache.schedule_download(
                'https://cdn.example/fail1.flac', fail_digest, 'wy',
                'fail1', 'flac', '失败歌', '甲', 3_600_000, 'src')
            time.sleep(0.3)
            assert downloads['count'] == count_after_fail
            assert song_cache.schedule_download(
                'https://cdn.example/fail2.flac', fail_digest, 'wy',
                'fail1', 'flac', '失败歌', '甲', 3_600_000, 'src')
            wait_for(lambda: downloads['count'] > count_after_fail,
                     'different address retries')
            assert any('song download failed' in r
                       and '失败歌' in r and 'bitrate-floor' in r
                       for r in dl_records), dl_records
        finally:
            song_cache.log.removeHandler(dl_handler)
            song_cache.log.setLevel(old_level)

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

        # Expired NAS index: served stale, refreshed in the
        # background. Production NAS listdir takes ~2s; the old
        # synchronous rebuild (no single-flight) made three digest
        # lookups burn 0.8s caps serially in front of every tap
        # (2401ms for a prefetched song).
        nas_digest = cached_file.name.rsplit('_', 1)[1].split('.')[0]
        assert song_cache.lookup(nas_digest, 'auto') is not None
        wait_for(lambda: cached_file.is_file(), 'pull-back before expiry')
        cached_file.unlink()
        song_cache._invalidate_index(local)
        nas_key = str(nas)
        with song_cache._lock:
            _exp, by_digest = song_cache._index[nas_key]
            song_cache._index[nas_key] = (0.0, by_digest)  # TTL expiry
        real_listdir = os.listdir
        listdir_calls = {'nas': 0}

        def slow_listdir(path):
            if str(path) == nas_key:
                listdir_calls['nas'] += 1
                time.sleep(2.0)  # production CIFS relay listdir
            return real_listdir(path)
        os.listdir = slow_listdir
        try:
            started = time.monotonic()
            for _ in range(3):
                assert song_cache.lookup(nas_digest, 'auto') is not None
            elapsed = time.monotonic() - started
        finally:
            os.listdir = real_listdir
        assert elapsed < 0.5, elapsed
        # One background refresh, not one listdir per lookup.
        wait_for(lambda: listdir_calls['nas'] >= 1, 'index refresh')
        time.sleep(0.2)
        assert listdir_calls['nas'] == 1, listdir_calls

        # Incremental add: a just-synced NAS file is findable
        # without invalidating the index into a re-listdir.
        added = nas / 'kw_MUSIC_9_flac_0123456789abcdef.flac'
        added.write_bytes(AUDIO)
        song_cache._index_add(nas, added.name)
        hit = song_cache.lookup('0123456789abcdef', 'auto')
        assert hit is not None and hit[1] == 'nas', hit

        # --- cache/sync/silent-failure audit regressions
        # Magic bytes name the file, not the URL label.
        assert song_cache._magic_ext(b'fLaC' + b'\x00' * 12) == 'flac'
        assert song_cache._magic_ext(b'ID3' + b'\x00' * 13) == 'mp3'
        assert song_cache._magic_ext(
            b'\x00\x00\x00\x18ftypM4A ' + b'\x00' * 4) == 'm4a'
        assert song_cache._magic_ext(b'<html>nope</html>') == ''
        # Index listdir failure keeps the stale index instead of
        # replacing it with an empty one for a full TTL.
        stale_key = str(nas)
        with song_cache._lock:
            _exp, by_digest = song_cache._index[stale_key]
            song_cache._index[stale_key] = (0.0, by_digest)
        real_listdir2 = os.listdir

        def failing_listdir(path):
            if str(path) == stale_key:
                raise OSError('relay hiccup')
            return real_listdir2(path)

        os.listdir = failing_listdir
        try:
            kept = song_cache._build_index(nas, stale_key,
                                           time.monotonic())
        finally:
            os.listdir = real_listdir2
        assert kept is by_digest and kept, 'stale index dropped'
        # Sync failure is recorded with backoff, not swallowed:
        # a missing local source marks the filename failed and
        # schedule_sync refuses until the backoff expires.
        ghost = 'kw_MUSIC_404_flac_aaaaaaaaaaaaaaaa.flac'
        song_cache._sync_failed.pop(('sync', ghost), None)
        song_cache._sync_ok.pop(ghost, None)
        song_cache._sync_to_nas(ghost)
        assert song_cache._sync_backed_off('sync', ghost)
        assert song_cache.schedule_sync(ghost) is False
        song_cache._sync_failed.pop(('sync', ghost), None)
        # Prune spares just-landed files (NAS sync may not have
        # run yet) and sweeps stale .part files.
        fresh = local / 'kw_MUSIC_777_flac_bbbbbbbbbbbbbbbb.flac'
        fresh.write_bytes(AUDIO)
        stale_part = local / 'kw_MUSIC_778_flac_cccccccccccccccc.flac.part'
        stale_part.write_bytes(b'x' * 10)
        old = time.time() - 7200
        os.utime(stale_part, (old, old))
        real_cap = settings.song_cache_max_bytes
        settings.song_cache_max_bytes = 1
        try:
            song_cache._prune_local()
        finally:
            settings.song_cache_max_bytes = real_cap
        assert fresh.is_file(), 'fresh file pruned before sync'
        assert not stale_part.exists(), 'stale part not swept'
        fresh.unlink()

        # Explicit-tier pick never serves above the tier; the
        # download-existing check is exact-or-better.
        _cands = [{'quality': 'flac'}, {'quality': '128k'}]
        assert song_cache._pick(list(_cands), '128k')['quality'] == '128k'
        assert song_cache._pick(
            list(_cands), 'flac', exact_or_better=True)['quality'] == 'flac'
        assert song_cache._pick(
            [{'quality': '320k'}], 'flac', exact_or_better=True) is None
        # Prune counts hardlink aliases once and spares the
        # last local copy the NAS does not hold. Isolated dirs:
        # the shared local dir holds earlier test files.
        _plocal = root / 'prune-local'
        _pnas = root / 'prune-nas'
        _plocal.mkdir(exist_ok=True)
        _pnas.mkdir(exist_ok=True)
        _orig = _plocal / 'kw_MUSIC_888_flac_dddddddddddddddd.flac'
        _alias = _plocal / 'kw_MUSIC_888_flac_eeeeeeeeeeeeeeee.flac'
        _orig.write_bytes(AUDIO)
        os.link(_orig, _alias)
        _old = time.time() - 7200
        os.utime(_orig, (_old, _old))
        _real_dirs = (settings.song_cache_dir,
                      settings.song_cache_nas_dir)
        settings.song_cache_dir = str(_plocal)
        settings.song_cache_nas_dir = str(_pnas)
        try:
            settings.song_cache_max_bytes = len(AUDIO) + 1
            song_cache._prune_local()
            assert _orig.is_file() and _alias.is_file(), \
                'hardlink aliases double-counted by prune'
            settings.song_cache_max_bytes = 1
            song_cache._prune_local()
            assert _orig.is_file() or _alias.is_file(), \
                'pruned the only copy the NAS does not hold'
        finally:
            settings.song_cache_max_bytes = real_cap
            settings.song_cache_dir, settings.song_cache_nas_dir = _real_dirs
            song_cache._invalidate_index(_plocal)
            song_cache._invalidate_index(_pnas)

        # --- 50-pass audit A: explicit-tier file caliber matches
        # race/address (explicit flac never serves flac24bit).
        assert song_cache._pick(
            [{'quality': 'flac24bit'}, {'quality': '320k'}],
            'flac')['quality'] == '320k'
        assert song_cache._pick(
            [{'quality': 'flac24bit'}, {'quality': 'flac'}],
            'flac24bit')['quality'] == 'flac24bit'
        assert song_cache._pick(
            [{'quality': 'flac24bit'}, {'quality': 'flac'}],
            'auto')['quality'] == 'flac'
        assert song_cache._pick(
            [{'quality': 'flac'}], 'flac24bit',
            exact_or_better=True) is None
        assert song_cache._pick(
            [{'quality': 'flac24bit'}], 'flac',
            exact_or_better=True)['quality'] == 'flac24bit'

        # --- download tier verification: container + bitrate +
        # FLAC bits-per-sample decide the landed tier.
        flac24_head = bytearray(64)
        flac24_head[:4] = b'fLaC'
        flac24_head[20] = 0x01
        flac24_head[21] = 0x70  # bps-1 = 23 -> 24-bit (bytes 20/21)
        assert song_cache._actual_quality(
            'flac', 'mp3', b'ID3' + b'\x00' * 61,
            128000 * 20 // 8, 20000) == '128k'
        assert song_cache._actual_quality(
            '128k', 'mp3', b'ID3' + b'\x00' * 61,
            320000 * 20 // 8, 20000) == '320k'
        assert song_cache._actual_quality(
            'flac', 'flac', bytes(flac24_head), 1000000, 20000) \
            == 'flac24bit'
        assert song_cache._actual_quality(
            '320k', 'flac', b'fLaC' + b'\x00' * 60,
            1000000, 20000) == 'flac'
        assert song_cache._actual_quality(
            'flac', 'm4a', b'\x00' * 64, 1000000, 0) == '320k'

        # A claimed-flac download serving MP3 bytes lands as 128k.
        # Realistic MP3 bytes: ID3v2 tag (100-byte body) then
        # frame sync -- ID3 + zeros alone is no container at
        # all and the landing magic now refuses it.
        mp3_audio = (b'ID3\x04\x00\x00\x00\x00\x00\x64'
                     + b'\x00' * 100 + b'\xff\xfb'
                     + b'\x00' * (320000 - 112))
        real_client = audio_sources._shared_probe_client

        def mp3_handler(request):
            return httpx.Response(
                200, content=mp3_audio,
                headers={'content-type': 'audio/mpeg',
                         'content-length': str(len(mp3_audio))})

        audio_sources._shared_probe_client = httpx.Client(
            transport=httpx.MockTransport(mp3_handler),
            follow_redirects=False)
        try:
            assert song_cache._download({
                'url': 'https://cdn.example/fake.flac',
                'digest': 'a' * 16, 'platform': 'wy',
                'song_id': 'fakeflac', 'quality': 'flac',
                'title': '假无损歌', 'artist': '甲',
                'duration_ms': 20000, 'source_name': 'src'})
            landed = list(local.glob('wy_fakeflac_*_aaaaaaaaaaaaaaaa.*'))
            landed = [f for f in landed if f.suffix != '.json']
            assert len(landed) == 1, landed
            assert '_128k_' in landed[0].name, landed[0].name
            assert landed[0].suffix == '.mp3', landed[0].name
            # Download deadline + minimum rate kill a drip-feed.
            saved_deadline = song_cache.DOWNLOAD_DEADLINE_SECONDS
            song_cache.DOWNLOAD_DEADLINE_SECONDS = -1
            try:
                assert not song_cache._download({
                    'url': 'https://cdn.example/slow.flac',
                    'digest': 'b' * 16, 'platform': 'wy',
                    'song_id': 'slowdl', 'quality': 'flac',
                    'title': '慢下载歌', 'artist': '甲',
                    'duration_ms': 20000, 'source_name': 'src'})
            finally:
                song_cache.DOWNLOAD_DEADLINE_SECONDS = saved_deadline
            saved_grace = song_cache.DOWNLOAD_MIN_RATE_GRACE_SECONDS
            saved_rate = song_cache.DOWNLOAD_MIN_RATE_BYTES
            song_cache.DOWNLOAD_MIN_RATE_GRACE_SECONDS = -1
            song_cache.DOWNLOAD_MIN_RATE_BYTES = 10 ** 12
            try:
                assert not song_cache._download({
                    'url': 'https://cdn.example/slow2.flac',
                    'digest': 'c' * 16, 'platform': 'wy',
                    'song_id': 'slowdl2', 'quality': 'flac',
                    'title': '慢下载歌2', 'artist': '甲',
                    'duration_ms': 20000, 'source_name': 'src'})
            finally:
                song_cache.DOWNLOAD_MIN_RATE_GRACE_SECONDS = saved_grace
                song_cache.DOWNLOAD_MIN_RATE_BYTES = saved_rate
        finally:
            audio_sources._shared_probe_client = real_client
            for pattern in ('wy_fakeflac_*', 'wy_slowdl*'):
                for path in local.glob(pattern):
                    path.unlink(missing_ok=True)
            song_cache._invalidate_index(local)

        # --- NAS copy deadline + same-size sidecar sha recopy
        # (sync, pull, alias).
        copy_src = root / 'copy-src.bin'
        copy_dst = root / 'copy-dst.bin'
        copy_src.write_bytes(AUDIO)
        try:
            song_cache._copy_verified(copy_src, copy_dst,
                                      deadline_seconds=-1)
            raise AssertionError('copy deadline not enforced')
        except OSError:
            pass
        assert not copy_dst.exists()
        assert not list(root.glob('copy-dst.bin.*.part'))

        import hashlib as _hashlib
        import json as _json2

        def write_with_sidecar(path, data):
            path.write_bytes(data)
            path.with_suffix('.json').write_text(_json2.dumps({
                'sha256': _hashlib.sha256(data).hexdigest(),
                'duration_ms': 20000}), encoding='utf-8')

        sha_name = 'wy_sha1_flac_1111111111111111.flac'
        good = b'fLaC' + b'\x01' * 100000
        bad = b'fLaC' + b'\x02' * 100000  # same size, other bytes
        write_with_sidecar(local / sha_name, good)
        write_with_sidecar(nas / sha_name, bad)
        song_cache._sync_failed.pop(('sync', sha_name), None)
        song_cache._sync_ok.pop(sha_name, None)
        song_cache._sync_to_nas(sha_name)
        assert (nas / sha_name).read_bytes() == good, 'sync kept bad copy'
        # Pull-back likewise replaces a same-size bad local copy.
        write_with_sidecar(local / sha_name, bad)
        song_cache._sync_failed.pop(('pull', sha_name), None)
        song_cache._pull_back(sha_name)
        assert (local / sha_name).read_bytes() == good, 'pull kept bad copy'
        # Alias target same-size bad copy is replaced too.
        alias_name = 'wy_sha1_flac_2222222222222222.flac'
        write_with_sidecar(local / alias_name, bad)
        song_cache._alias({
            'platform': 'wy', 'song_id': 'sha1', 'quality': 'flac',
            'digest': '2' * 16, 'from_digest': '1' * 16,
            'ext': 'flac', 'filename': sha_name})
        assert (local / alias_name).read_bytes() == good, \
            'alias kept bad copy'
        for name in (sha_name, alias_name):
            for directory in (local, nas):
                (directory / name).unlink(missing_ok=True)
                (directory / name).with_suffix('.json').unlink(
                    missing_ok=True)
        song_cache._invalidate_index()

        # --- alias dedupe key carries quality: a queued low
        # alias does not swallow the high-tier alias.
        import threading as _threading
        alias_gate = _threading.Event()
        real_alias = song_cache._alias

        def blocking_alias(meta):
            alias_gate.wait(5)

        blocking_alias.__name__ = '_alias'
        song_cache._alias = blocking_alias
        try:
            info128 = {'platform': 'wy', 'song_id': 'al1',
                       'quality': '128k', 'digest': '4' * 16,
                       'ext': 'mp3',
                       'filename': 'wy_al1_128k_' + '4' * 16 + '.mp3'}
            info_flac = {**info128, 'quality': 'flac', 'ext': 'flac',
                         'filename': 'wy_al1_flac_' + '4' * 16 + '.flac'}
            assert song_cache.schedule_alias(info128, '3' * 16)
            assert song_cache.schedule_alias(info_flac, '3' * 16), \
                'flac alias swallowed by queued 128k alias'
            assert not song_cache.schedule_alias(info_flac, '3' * 16)
        finally:
            alias_gate.set()
            song_cache._alias = real_alias
            wait_for(lambda: not any(
                name == '_alias' for name, _key
                in list(song_cache._inflight)), 'alias drain')

        # --- auto + only a 320k file triggers an upgrade race
        # (longer spell), landing flac for the next play.
        song320 = {'title': '三二零升档歌', 'artists': ['丁'],
                   'duration_ms': 20000, 'platform': 'wy',
                   'platform_id': 'song320'}
        req320 = resolve_module.ResolveRequest(**song320)
        digest320 = resolve_module._song_digest(req320)
        (local / f'wy_song320_320k_{digest320}.mp3').write_bytes(AUDIO)
        song_cache._invalidate_index()
        response = client.post('/v1/me/resolve', json=song320,
                               headers=auth)
        assert response.status_code == 200, response.text
        assert response.json()['quality'] == '320k', response.text
        wait_for(lambda: list(local.glob('wy_song320_flac_*.flac')),
                 '320k upgrade race downloads flac', timeout=20)
        attempt = resolve_module._upgrade_attempts.get(
            resolve_module._upgrade_digest(req320))
        assert attempt is not None and attempt[1] == \
            resolve_module.UPGRADE_RETRY_SECONDS_320K, attempt
        response = client.post('/v1/me/resolve', json=song320,
                               headers=auth)
        assert response.json()['quality'] == 'flac', response.text

        # --- low-tier primary alias does not shadow a high-tier
        # fallback file.
        shadow_song = {'title': '遮蔽歌', 'artists': ['戊'],
                       'duration_ms': 269000, 'platform': 'wy',
                       'platform_id': 'shadow1'}
        shadow_req = resolve_module.ResolveRequest(**shadow_song)
        shadow_primary = resolve_module._song_digest(shadow_req)
        shadow_fallback = resolve_module._song_digest(
            shadow_req, include_duration=False)
        assert shadow_primary != shadow_fallback
        (local / f'wy_shadow1_128k_{shadow_primary}.mp3') \
            .write_bytes(AUDIO)
        fallback_file = local / f'wy_shadow1_flac_{shadow_fallback}.flac'
        fallback_file.write_bytes(AUDIO)
        fallback_file.with_suffix('.json').write_text(
            '{"duration_ms": 269000}', encoding='utf-8')
        song_cache._invalidate_index()
        response = client.post('/v1/me/resolve', json=shadow_song,
                               headers=auth)
        assert response.status_code == 200, response.text
        assert response.json()['quality'] == 'flac', response.text
        assert response.json()['source_name'] == '缓存', response.text


        # --- round 4 (16): unplayable containers never serve or
        # satisfy the download-existing check; LRU touch inside
        # the prune grace; cap 0 means no cap.
        assert song_cache._pick(
            [{'quality': 'flac', 'ext': 'ape'},
             {'quality': '320k', 'ext': 'mp3'}],
            'auto')['ext'] == 'mp3'
        assert song_cache._pick(
            [{'quality': 'flac', 'ext': 'ape'}], 'flac',
            exact_or_better=True) is None
        touch_name = 'wy_touch1_flac_5555555555555555.flac'
        (local / touch_name).write_bytes(AUDIO)
        aged = time.time() - 400  # past touch, inside prune grace
        os.utime(local / touch_name, (aged, aged))
        song_cache._invalidate_index(local)
        hit = song_cache.lookup('5' * 16, 'auto')
        assert hit and hit[1] == 'local', hit
        assert (local / touch_name).stat().st_mtime \
            > time.time() - 60, 'streamed file not LRU-touched'
        (local / touch_name).unlink()
        (nas / touch_name).unlink(missing_ok=True)
        song_cache._sync_ok.pop(touch_name, None)
        song_cache._invalidate_index()

        # --- round 4 (17): one-sided sidecar sha recopies instead
        # of stamping the source sha onto different bytes; a
        # hardlink alias verifies by inode; a stale sync-ok stamp
        # does not let prune delete the last local copy.
        one_name = 'wy_one1_flac_6666666666666666.flac'
        write_with_sidecar(local / one_name, good)
        (nas / one_name).write_bytes(bad)
        (nas / one_name).with_suffix('.json').unlink(missing_ok=True)
        song_cache._sync_failed.pop(('sync', one_name), None)
        song_cache._sync_ok.pop(one_name, None)
        song_cache._sync_to_nas(one_name)
        assert (nas / one_name).read_bytes() == good, \
            'one-sided sha kept bad NAS copy'
        link_src = local / 'wy_link1_flac_7777777777777777.flac'
        link_dst = local / 'wy_link1_flac_8888888888888888.flac'
        write_with_sidecar(link_src, good)
        link_dst.unlink(missing_ok=True)
        os.link(link_src, link_dst)
        assert song_cache._same_file_verified(link_src, link_dst)
        for name in (one_name, link_src.name, link_dst.name):
            for directory in (local, nas):
                (directory / name).unlink(missing_ok=True)
                (directory / name).with_suffix('.json').unlink(
                    missing_ok=True)
        song_cache._invalidate_index()
        _plocal2 = root / 'prune-local2'
        _pnas2 = root / 'prune-nas2'
        _plocal2.mkdir(exist_ok=True)
        _pnas2.mkdir(exist_ok=True)
        keep_name = 'kw_MUSIC_999_flac_9999999999999999.flac'
        (_plocal2 / keep_name).write_bytes(AUDIO)
        os.utime(_plocal2 / keep_name, (_old, _old))
        settings.song_cache_dir = str(_plocal2)
        settings.song_cache_nas_dir = str(_pnas2)
        try:
            settings.song_cache_max_bytes = 0
            song_cache._prune_local()
            assert (_plocal2 / keep_name).is_file(), \
                'cap 0 pruned the local cache'
            settings.song_cache_max_bytes = 1
            song_cache._sync_ok[keep_name] = \
                time.monotonic() - 7200  # stale stamp, NAS empty
            song_cache._prune_local()
            assert (_plocal2 / keep_name).is_file(), \
                'stale sync-ok stamp let prune delete last copy'
        finally:
            settings.song_cache_max_bytes = real_cap
            settings.song_cache_dir, settings.song_cache_nas_dir = \
                _real_dirs
            song_cache._sync_ok.pop(keep_name, None)
            song_cache._sync_failed.pop(('sync', keep_name), None)
            song_cache._invalidate_index(_plocal2)
            song_cache._invalidate_index(_pnas2)
            wait_for(lambda: not any(
                name == '_sync_to_nas' for name, _key
                in list(song_cache._inflight)), 'sync drain')

        # --- round 4 (18): a full download queue evicts the
        # oldest QUEUED download to admit the newest instead of
        # dropping the newest (the actual next track).
        assert song_cache._pending_count('_download') == 0
        dl_gate = _threading.Event()
        dl_ran = []
        dl_started = []

        def blocking_download(meta):
            dl_started.append(meta['digest'])
            dl_gate.wait(10)
            dl_ran.append(meta['digest'])

        blocking_download.__name__ = '_download'
        for i in range(song_cache._MAX_PENDING_DOWNLOADS):
            assert song_cache._schedule(
                blocking_download,
                {'digest': f'{i:016x}', 'quality': 'flac'},
                executor=song_cache._download_executor,
                max_pending=song_cache._MAX_PENDING_DOWNLOADS)
        # Wait for the 4 workers to actually pop theirs: queued-
        # but-not-popped items are cancellable/evictable by
        # design (dig11-20), so evicting before the pops would
        # take the oldest overall, not the oldest queued.
        wait_for(lambda: len(dl_started) == 4, '4 downloads running')
        assert song_cache._schedule(
            blocking_download,
            {'digest': 'f' * 16, 'quality': 'flac'},
            executor=song_cache._download_executor,
            max_pending=song_cache._MAX_PENDING_DOWNLOADS), \
            'newest download dropped behind stale queue'
        dl_gate.set()
        wait_for(lambda: song_cache._pending_count('_download') == 0,
                 'download drain')
        assert 'f' * 16 in dl_ran, dl_ran
        assert f'{4:016x}' not in dl_ran, \
            f'oldest queued download was not evicted: {dl_ran}'
        assert len(dl_ran) == song_cache._MAX_PENDING_DOWNLOADS

    print('song cache ok')


if __name__ == '__main__':
    if os.environ.get('TEST_CACHE_DIR'):
        exercise()
    else:
        unittest.main()
