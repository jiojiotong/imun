"""Playlist add / favorite completeness (2026-12-20 user trial).

Production showed "favorite added" but no playlist-add line: the
add-song endpoint logged nothing on either the insert or the
dedupe-merge path, so a landed add was indistinguishable from a
lost one. A favorite re-add merging into the existing row was
likewise silent. Also pinned: an idempotent with-song replay
must leave the song in the list (it may have been removed since
the first attempt), and a Qishui song favorite lists and deletes
under its normalized identity.
"""
import secrets
import tempfile
import unittest

from fastapi.testclient import TestClient


class PlaylistSongLoggingTests(unittest.TestCase):
    def test_isolated(self):
        import subprocess, sys
        from pathlib import Path
        if __name__ != '__main__':
            subprocess.run([sys.executable, str(Path(__file__).resolve())],
                           check=True,
                           cwd=Path(__file__).resolve().parents[1])
            return
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from app.config import settings
        from pydantic import SecretStr
        with tempfile.TemporaryDirectory() as tmp:
            settings.database_url = f'sqlite:///{tmp}/test.db'
            settings.jwt_secret = SecretStr(secrets.token_urlsafe(48))
            settings.song_cache_dir = tmp
            settings.song_cache_nas_dir = f'{tmp}/nas'
            from app.main import app
            from app.db import engine
            self.assertEqual(engine.url.database, f'{tmp}/test.db')
            try:
                with TestClient(app, base_url='https://testserver') as client:
                    from app.ops import runtime as _rt7; _rt7.controls.registration = True  # round7 fail-closed
                    self.check(client)
            finally:
                engine.dispose()

    def check(self, c):
        r = c.post('/v1/auth/register', json={
            'email': 'alice@example.com',
            'password': secrets.token_urlsafe(20)})
        self.assertEqual(r.status_code, 200, r.text)
        a = {'Authorization': 'Bearer ' + r.json()['access_token']}

        playlist = c.post('/v1/me/playlists', headers=a,
                          json={'title': '通勤'}).json()
        songs = f"/v1/me/playlists/{playlist['id']}/songs"
        song = {'id': '0456', 'provider': 'qishui', 'kind': 'song',
                'title': '同一首', 'subtitle': '歌手'}

        # First add lands (normalized id) and logs as added.
        with self.assertLogs('imun.main', level='INFO') as logs:
            added = c.post(songs, headers=a, json=song)
        self.assertEqual(added.status_code, 200, added.text)
        self.assertEqual(added.json()['id'], '456')
        self.assertTrue(any('playlist song added' in line
                            and 'provider=qishui' in line
                            for line in logs.output), logs.output)
        self.assertEqual(
            [(s['provider'], s['id'])
             for s in c.get(songs, headers=a).json()],
            [('qishui', '456')])

        # Re-adding the same song (either id spelling) dedupes,
        # keeps one row, and logs as already present, not added.
        with self.assertLogs('imun.main', level='INFO') as logs:
            again = c.post(songs, headers=a, json=dict(song, id='456'))
        self.assertEqual(again.status_code, 200, again.text)
        self.assertTrue(any('playlist song already present' in line
                            for line in logs.output), logs.output)
        self.assertFalse(any('playlist song added' in line
                             for line in logs.output), logs.output)
        self.assertEqual(len(c.get(songs, headers=a).json()), 1)

        # Idempotent with-song replay re-lands a removed song
        # instead of reporting success for a list without it.
        key = {**a, 'Idempotency-Key': 'create-with-song-1'}
        created = c.post('/v1/me/playlists/with-song', headers=key,
                         json={'title': '新建', 'song': song})
        self.assertEqual(created.status_code, 200, created.text)
        created_songs = f"/v1/me/playlists/{created.json()['id']}/songs"
        self.assertEqual(len(c.get(created_songs, headers=a).json()), 1)
        removed = c.delete(created_songs, headers=a, params={
            'provider': 'qishui', 'remote_id': '456'})
        self.assertEqual(removed.status_code, 204, removed.text)
        self.assertEqual(c.get(created_songs, headers=a).json(), [])
        replay = c.post('/v1/me/playlists/with-song', headers=key,
                        json={'title': '新建', 'song': song})
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json()['id'], created.json()['id'])
        self.assertEqual(
            [(s['provider'], s['id'])
             for s in c.get(created_songs, headers=a).json()],
            [('qishui', '456')])

        # Favorite: add logs, list shows the normalized Qishui
        # identity, a re-add refreshes in place (and logs), and
        # delete removes it for good.
        favorite = {'provider': 'qishui', 'kind': 'song',
                    'remote_id': '0456', 'title': '同一首',
                    'subtitle': '歌手',
                    'metadata': {'album': '专辑', 'duration_ms': '200000'}}
        with self.assertLogs('imun.main', level='INFO') as logs:
            first = c.post('/v1/me/favorites', headers=a, json=favorite)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()['remote_id'], '456')
        self.assertTrue(any('favorite added' in line
                            and 'provider=qishui' in line
                            and 'kind=song' in line
                            for line in logs.output), logs.output)
        listed = c.get('/v1/me/favorites', headers=a).json()
        self.assertEqual([(f['provider'], f['kind'], f['remote_id'])
                          for f in listed],
                         [('qishui', 'song', '456')])
        with self.assertLogs('imun.main', level='INFO') as logs:
            refreshed = c.post('/v1/me/favorites', headers=a,
                               json=dict(favorite, remote_id='456'))
        self.assertEqual(refreshed.json()['id'], first.json()['id'])
        self.assertTrue(any('favorite refreshed' in line
                            for line in logs.output), logs.output)
        self.assertEqual(len(c.get('/v1/me/favorites', headers=a).json()), 1)
        deleted = c.delete(f"/v1/me/favorites/{first.json()['id']}",
                           headers=a)
        self.assertEqual(deleted.status_code, 204, deleted.text)
        self.assertEqual(c.get('/v1/me/favorites', headers=a).json(), [])


if __name__ == '__main__':
    unittest.main()
