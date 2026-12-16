import secrets
import tempfile
import unittest

from fastapi.testclient import TestClient
from pydantic import SecretStr


class PlaylistTests(unittest.TestCase):
    def test_private_playlists(self):
        import os, subprocess, sys
        from pathlib import Path
        if __name__ != '__main__':
            subprocess.run([sys.executable, str(Path(__file__).resolve())], check=True,
                           cwd=Path(__file__).resolve().parents[1])
            return
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from app.config import settings
        with tempfile.TemporaryDirectory() as tmp:
            settings.database_url = f"sqlite:///{tmp}/test.db"
            settings.jwt_secret = SecretStr(secrets.token_urlsafe(42))
            from app.main import app
            from app.db import engine
            self.assertEqual(engine.url.database, f"{tmp}/test.db")
            try:
                with TestClient(app) as client:
                    self.check_playlists(client)
            finally:
                engine.dispose()

    def check_playlists(self, c):
        def register(name):
            account = dict(email=f"{name}@example.com", password=secrets.token_urlsafe(20))
            response = c.post("/v1/auth/register", json=account)
            self.assertEqual(response.status_code, 200)
            return {"Authorization": "Bearer " + response.json()["access_token"]}

        path = "/v1/me/playlists"
        a, b = register("alice"), register("bob")
        self.assertEqual(c.get(path).status_code, 401)
        self.assertEqual(c.post(path, headers=a, json={"title": " "}).status_code, 422)
        playlist = c.post(path, headers=a, json={"title": "通勤"}).json()
        self.assertIsInstance(playlist["id"], int)
        self.assertEqual(playlist, {"id": playlist["id"], "title": "通勤"})
        self.assertEqual(c.get(path, headers=a).json(), [playlist])
        self.assertEqual(c.get(path, headers=b).json(), [])

        songs = f"{path}/{playlist['id']}/songs"
        song = dict(id="123", provider="netease", kind="song", title="风", subtitle="歌手",
                    cover_url="https://example.com/a.jpg", duration_ms=123456, play_count=7,
                    track_count=0, metadata={"album": "春日"})
        self.assertEqual(c.get(songs, headers=a).json(), [])
        self.assertEqual(c.post(songs, headers=a, json=dict(song, kind="album")).status_code, 422)
        for _ in range(2):
            self.assertEqual(c.post(songs, headers=a, json=song).json(), song)
        other = dict(song, provider="qishui")
        self.assertEqual(c.get(songs, headers=b).status_code, 404)
        self.assertEqual(c.post(songs, headers=b, json=other).status_code, 404)
        self.assertEqual(c.get(songs, headers=a).json(), [song])
        self.assertEqual(c.post(songs, headers=a, json=other).json(), other)
        self.assertEqual(c.get(songs, headers=a).json(), [song, other])

        second = c.post(path, headers=b, json={"title": "通勤"}).json()
        own = f"{path}/{second['id']}/songs"
        self.assertEqual(c.get(own, headers=b).json(), [])
        self.assertEqual(c.post(own, headers=b, json=song).json(), song)
        self.assertEqual(c.get(own, headers=b).json(), [song])
        self.assertEqual(c.get(path, headers=a).json(), [playlist])


if __name__ == "__main__":
    unittest.main()
