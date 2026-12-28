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
                    from app.ops import runtime as _rt7; _rt7.controls.registration = True  # round7 fail-closed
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

        # QQ/KuGou/Bodian songs save under their own provider (with
        # playback handles in metadata) and replay unchanged; an
        # unknown provider is still rejected.
        extra = [
            dict(song, id="0039MnYb0qxYhV", provider="qq",
                 metadata={"qq_mid": "0039MnYb0qxYhV", "qq_media_mid": "media1"}),
            dict(song, id="a" * 32, provider="kugou",
                 metadata={"kugou_hash": "a" * 32, "kugou_album_audio_id": "42"}),
            dict(song, id="228908", provider="bodian",
                 metadata={"bodian_music_id": "228908"}),
        ]
        created = c.post(f"{path}/with-song", headers=a,
                         json={"title": "跨平台", "song": extra[0]})
        self.assertEqual(created.status_code, 200)
        mixed = f"{path}/{created.json()['id']}/songs"
        for item in extra[1:]:
            self.assertEqual(c.post(mixed, headers=a, json=item).json(), item)
        # Re-adding is idempotent, and replay returns every provider.
        self.assertEqual(c.post(mixed, headers=a, json=extra[0]).json(), extra[0])
        self.assertEqual(c.get(mixed, headers=a).json(), extra)
        self.assertEqual(
            c.post(mixed, headers=a, json=dict(song, provider="migu")).status_code, 422)

        # Titles cap at 512 characters on both create routes.
        self.assertEqual(
            c.post(path, headers=a, json={"title": "x" * 512}).status_code, 200)
        self.assertEqual(
            c.post(path, headers=a, json={"title": "x" * 513}).status_code, 422)
        self.assertEqual(
            c.post(f"{path}/with-song", headers=a,
                   json={"title": "x" * 513, "song": song}).status_code, 422)


if __name__ == "__main__":
    unittest.main()
