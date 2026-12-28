"""Playback-log storage + admin summary, isolated temp SQLite.

Verdicts are recorded server-side by the resolve pipeline; there is
no client report endpoint (it let any user forge source health).
This test seeds through playback_logs.record, the same entry point
resolve uses, and asserts the old POST route is gone."""
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import unittest


class PlaybackLogTests(unittest.TestCase):
    def test_isolated_playback_logs(self):
        with tempfile.TemporaryDirectory() as root:
            subprocess.run(
                [sys.executable, '-B', str(Path(__file__).resolve())], check=True,
                cwd=Path(__file__).resolve().parents[1],
                env={**os.environ,
                     'DATABASE_URL': 'sqlite:///' + root + '/ops.db',
                     'JWT_SECRET': secrets.token_urlsafe(44),
                     'TEST_PLAYBACK_DIR': root})


def entry(**overrides):
    value = {'title': '晴天', 'artist': '周杰伦', 'platform': 'wy',
             'source_name': 'fish_music', 'source_managed_id': 3,
             'result': 'success', 'reason': '', 'quality': 'flac'}
    value.update(overrides)
    return value


def exercise():
    from datetime import datetime, timedelta
    from time import time

    from fastapi.testclient import TestClient

    from app.admin_auth import digest
    from app.db import PlaybackLog, SessionLocal, engine
    from app.main import app
    from app.ops import Operator
    from app import playback_logs
    from app.playback_logs import MAX_ROWS, PlaybackLogBatch
    from pydantic import ValidationError

    root = Path(os.environ['TEST_PLAYBACK_DIR'])
    assert Path(engine.url.database) == root / 'ops.db'
    code = secrets.token_urlsafe(24)
    admin_secret = secrets.token_urlsafe(9)[:12]
    headers = {'X-Imun-Console': '1', 'Origin': 'https://testserver'}
    with TestClient(app, base_url='https://testserver') as c:
        from app.ops import runtime as _rt7; _rt7.controls.registration = True  # round7 fail-closed
        account = {'email': 'listener@example.com',
                   'password': secrets.token_urlsafe(20)}
        user = c.post('/v1/auth/register', json=account).json()
        auth = {'Authorization': 'Bearer ' + user['access_token']}
        path = '/v1/me/playback-logs'

        # The forgeable client-report endpoint is gone, logged in or not.
        assert c.post(path, json={'items': [entry()]}).status_code == 404
        assert c.post(path, json={'items': [entry()]},
                      headers=auth).status_code == 404

        def record(items):
            with SessionLocal() as db:
                return playback_logs.record(
                    db, user['user_id'],
                    PlaybackLogBatch(items=items))

        # A mixed batch records both verdicts.
        assert record([
            entry(),
            entry(source_name='非常刀', source_managed_id=5,
                  result='fail', reason='HTTP 410'),
        ]) == 2

        # Nothing URL-shaped or oversized can be stored, and a managed
        # id beyond SQLite int64 is a validation error, not a 500.
        for bad in ([entry(url='https://cdn.example/song.mp3')],
                    [entry(result='fail', reason='https://cdn.example/x')],
                    [entry(result='ok')],
                    [entry(title='x' * 513)],
                    [entry(source_managed_id=2**63)],
                    [entry()] * 21,
                    []):
            try:
                PlaybackLogBatch(items=bad)
            except ValidationError:
                pass
            else:
                raise AssertionError(f'accepted bad batch: {bad!r}')

        # Admin summary: totals, per-source counts, newest first.
        with SessionLocal() as db:
            db.add(Operator(id=1, password_hash='',
                            activation_digest=digest(code),
                            valid_until=int(time()) + 600))
            db.commit()
        assert c.get('/admin/api/playback-logs').status_code == 401
        assert c.post('/admin/api/activate', headers=headers,
                      json={'code': code, 'password': admin_secret}).status_code == 200
        data = c.get('/admin/api/playback-logs').json()
        assert data['total'] == 2 and data['success'] == 1 and data['fail'] == 1
        # Counting bases are labelled: raw rows vs deduped attempts.
        assert '原始日志行数' in data['counting']['total']
        assert '歌曲尝试' in data['counting']['source_health']
        assert data['attempt_total'] == 2
        by_source = {row['source_name']: row for row in data['by_source']}
        assert by_source['fish_music'] == {
            'source_name': 'fish_music', 'source_managed_id': 3,
            'success': 1, 'fail': 0, 'success_p50_ms': None}
        assert by_source['非常刀']['fail'] == 1
        assert data['items'][0]['source_name'] == '非常刀'
        assert data['items'][0]['reason'] == 'HTTP 410'
        assert 'url' not in data['items'][0]

        # Health counts song attempts, not quality tiers: one song
        # tried at flac/320k/128k through the same source is one
        # attempt (successful, timed by the successful tier), and a
        # song failing every tier is one failure, not two.
        tiers = {'items': [
            entry(title='稻香', quality='flac', result='fail',
                  reason='HTTP 410', duration_ms=9000),
            entry(title='稻香', quality='320k', result='fail',
                  reason='超时', duration_ms=8000),
            entry(title='稻香', quality='128k', result='success',
                  duration_ms=300),
            entry(title='另一首', quality='flac', result='fail',
                  reason='HTTP 404', duration_ms=700),
            entry(title='另一首', quality='128k', result='fail',
                  reason='HTTP 404', duration_ms=500),
        ]}
        assert record(tiers['items']) == 5
        health = {row['source_name']: row for row in
                  c.get('/admin/api/playback-logs').json()['source_health']}
        fish = health['fish_music']
        # 晴天 + 稻香 + 另一首 = 3 attempts from 6 log rows.
        assert (fish['total'], fish['success'], fish['fail']) == (3, 2, 1), fish
        assert fish['success_rate'] == round(2 / 3, 4)
        assert fish['success_avg_ms'] == 300 and fish['avg_ms'] == 400
        assert fish['consecutive_fails'] == 1
        # A replay of the same song outside the dedupe window is a
        # fresh attempt and counts again.
        with SessionLocal() as db:
            db.add(PlaybackLog(
                user_id=user['user_id'], title='稻香', artist='周杰伦',
                platform='wy', source_name='fish_music',
                source_managed_id=3, result='fail', reason='超时',
                quality='flac',
                created_at=datetime.utcnow() + timedelta(minutes=10)))
            db.commit()
        fish = {row['source_name']: row for row in
                c.get('/admin/api/playback-logs').json()['source_health']
                }['fish_music']
        assert (fish['total'], fish['success'], fish['fail']) == (4, 2, 2), fish
        assert fish['consecutive_fails'] == 2

        # Renamed settings sections + the new playback card.
        app_js = c.get('/admin/app.js').text
        for label in ('本地歌单', '异常接口', '操作日志', '播放日志'):
            assert label in app_js, label
        for label in ('本地曲库', '近 7 天接口异常', '管理操作记录'):
            assert label not in app_js, label

        # Retention: old rows and overflow are pruned on write.
        with SessionLocal() as db:
            db.add(PlaybackLog(
                user_id=user['user_id'], title='旧歌', source_name='old',
                result='success',
                created_at=datetime.utcnow() - timedelta(days=31)))
            for n in range(MAX_ROWS + 5):
                db.add(PlaybackLog(user_id=user['user_id'], title=f'歌{n}',
                                   source_name='bulk', result='fail',
                                   reason='超时'))
            db.commit()
        assert record([entry(title='新歌')]) == 1
        data = c.get('/admin/api/playback-logs').json()
        assert data['total'] == MAX_ROWS, data['total']
        assert data['items'][0]['title'] == '新歌'
        assert all(row['source_name'] != 'old' for row in data['by_source'])


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    exercise()
    print('playback log tests OK')
