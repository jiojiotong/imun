import tempfile
import unittest


class ProfileTests(unittest.TestCase):
    def test_display_name_and_avatar(self):
        import os, subprocess, sys
        from pathlib import Path
        if __name__ != '__main__':
            subprocess.run([sys.executable, str(Path(__file__).resolve())],
                           check=True,
                           cwd=Path(__file__).resolve().parents[1])
            return
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from app.config import settings
        with tempfile.TemporaryDirectory() as tmp:
            settings.database_url = f"sqlite:///{tmp}/test.db"
            from pydantic import SecretStr
            settings.jwt_secret = SecretStr("x" * 32 + "abcdef12")
            from app.main import app
            from app.db import engine, init_db
            init_db()
            try:
                from fastapi.testclient import TestClient
                with TestClient(app) as client:
                    from app.ops import runtime as _rt7; _rt7.controls.registration = True  # round7 fail-closed
                    self.check_profile(client)
            finally:
                engine.dispose()

    def check_profile(self, client):
        # Registration carries the name; token response echoes it.
        r = client.post('/v1/auth/register', json={
            'email': 'a@b.com', 'password': 'password1234',
            'display_name': ' 小明 '})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()['display_name'], '小明')
        self.assertFalse(r.json()['has_avatar'])
        h = {'Authorization': f"Bearer {r.json()['access_token']}"}
        # Rename, empty refused.
        r = client.patch('/v1/me/profile',
                         json={'display_name': '阿明'}, headers=h)
        self.assertEqual(r.json()['display_name'], '阿明')
        self.assertEqual(client.patch(
            '/v1/me/profile', json={'display_name': '  '},
            headers=h).status_code, 422)
        # Avatar: decoded format decides, round-trip, delete restores 404.
        import base64 as _b64
        jpg = _b64.b64decode(
            '/9j/4AAQSkZJRgABAQEASABIAAD/2wBDAP//////////////////////////////////////////////////////////////////////////////////////2wBDAf//////////////////////////////////////////////////////////////////////////////////////wAARCAABAAEDASIAAhEBAxEB/8QAFAABAAAAAAAAAAAAAAAAAAAACf/EABQQAQAAAAAAAAAAAAAAAAAAAAD/xAAUAQEAAAAAAAAAAAAAAAAAAAAA/8QAFBEBAAAAAAAAAAAAAAAAAAAAAP/aAAwDAQACEQMRAD8AvwH/2Q==')
        r = client.put('/v1/me/avatar', content=jpg, headers=h)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()['has_avatar'])
        r = client.get('/v1/me/avatar', headers=h)
        self.assertEqual((r.status_code, r.content), (200, jpg))
        self.assertEqual(client.put(
            '/v1/me/avatar', content=b'GIF89a' + b'0' * 10,
            headers=h).status_code, 422)
        r = client.delete('/v1/me/avatar', headers=h)
        self.assertFalse(r.json()['has_avatar'])
        self.assertEqual(client.get('/v1/me/avatar', headers=h).status_code, 404)
        # Login returns the stored name; old clients register nameless.
        r = client.post('/v1/auth/login', json={
            'email': 'a@b.com', 'password': 'password1234'})
        self.assertEqual(r.json()['display_name'], '阿明')
        r = client.post('/v1/auth/register', json={
            'email': 'c@d.com', 'password': 'password1234'})
        self.assertEqual((r.status_code, r.json()['display_name']), (200, ''))


if __name__ == '__main__':
    unittest.main()
