"""healthz observability fields + HEAD on healthz/admin static.

Fresh process, isolated temp DB/cache; no lifespan (startup
warm-up tasks are not under test), tables created directly."""
import os
import secrets
import sys
import tempfile
import unittest

_root = tempfile.mkdtemp(prefix="imun-healthz-")
os.environ["DATABASE_URL"] = f"sqlite:///{_root}/test.db"
os.environ.setdefault("JWT_SECRET", secrets.token_urlsafe(44))
os.environ["SONG_CACHE_DIR"] = f"{_root}/cache"
os.environ["SONG_CACHE_NAS_DIR"] = f"{_root}/nas/imun-cache"
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fastapi.testclient import TestClient

from app.db import init_db
from app.main import app


class HealthzHeadTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        cls.client = TestClient(app, raise_server_exceptions=False)

    def test_healthz_observability_fields(self):
        r = self.client.get("/healthz")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertTrue(body["ok"])
        # Temp dir is not a mount point; observability only,
        # the check still passes.
        self.assertIs(body["nas_mounted"], False)
        self.assertIsInstance(body["disk_free_bytes"], int)
        self.assertGreater(body["disk_free_bytes"], 0)
        self.assertEqual(set(body["partners"]),
                         {"netease", "qishui"})
        for status in body["partners"].values():
            self.assertIn(status, ("valid", "expired", "invalid",
                                   "absent", "unknown"))

    def test_head_healthz_and_admin_static(self):
        for path in ("/healthz", "/admin/", "/admin/app.js",
                     "/admin/probe.js", "/admin/probe-worker.js",
                     "/admin/screen.css"):
            get = self.client.get(path)
            head = self.client.head(path)
            self.assertEqual(get.status_code, 200, path)
            self.assertEqual(head.status_code, 200, path)
            self.assertEqual(head.content, b"", path)
            self.assertEqual(
                head.headers.get("content-length"),
                get.headers.get("content-length"), path)
            self.assertEqual(head.headers.get("content-type"),
                             get.headers.get("content-type"), path)

    def test_head_elsewhere_still_405(self):
        r = self.client.head("/admin/api/audio-sources")
        self.assertEqual(r.status_code, 405)


if __name__ == "__main__":
    unittest.main()
