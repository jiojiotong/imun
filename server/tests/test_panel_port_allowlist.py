"""Panel host:port allowance is purpose-scoped, not global.

Only fetch_update_script (stored source_url re-fetch) and the
panel-owning source's own lx.request may reach the Hei panel
IP:5000; other scripts/callers are refused. No network:
fetch_public is stubbed where a fetch would happen."""
import os
import secrets
import sys
import tempfile
import unittest
from unittest.mock import patch

_root = tempfile.mkdtemp(prefix="imun-panel-")
os.environ["DATABASE_URL"] = f"sqlite:///{_root}/test.db"
os.environ.setdefault("JWT_SECRET", secrets.token_urlsafe(44))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app import audio_sources
from app.audio_sources import ScriptError
from app.db import AudioSource, SessionLocal, init_db

PANEL = "http://154.217.245.200:5000"
CONFIG_URL = PANEL + "/api?action=source_runtime_config"


def _seed(name, source_url):
    with SessionLocal() as db:
        row = AudioSource(name=name, script="/* @name x */",
                          version="1", enabled=True,
                          source_url=source_url, capabilities=None)
        db.add(row)
        db.commit()
        return row.id


class PanelPortAllowlistTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        cls.owner_id = _seed("Hei", PANEL + "/key/source/x.js")
        cls.other_id = _seed("Other", "https://example.com/x.js")

    def test_panel_refused_by_default(self):
        with self.assertRaises(ScriptError):
            audio_sources.validate_public_url(CONFIG_URL)

    def test_panel_allowed_with_purpose(self):
        self.assertEqual(
            audio_sources.validate_public_url(CONFIG_URL,
                                              allow_panel=True),
            CONFIG_URL)

    def test_other_nonstandard_ports_still_refused(self):
        for url in (
            "http://154.217.245.200:5001/api",
            "http://8.8.8.8:5000/api",
            "https://8.8.8.8:8443/api",
        ):
            with self.assertRaises(ScriptError, msg=url):
                audio_sources.validate_public_url(url,
                                                  allow_panel=True)

    def test_direct_script_link_still_https_standard_port(self):
        for url in (
            "http://154.217.245.200:5000/key/source/x.js",
            "https://154.217.245.200:5000/key/source/x.js",
        ):
            with self.assertRaises(ScriptError, msg=url):
                audio_sources.validate_direct_script_url(url)

    def _probe(self, url, **kwargs):
        seen = {}

        def fake_fetch(u, **kw):
            seen.update(kw)
            return {"status": 200, "headers": {}, "body": b"{}",
                    "url": u, "truncated": False}

        with patch.object(audio_sources, "fetch_public",
                          fake_fetch):
            result = audio_sources.probe_request(
                url, "GET", {}, None, None, **kwargs)
        return result, seen

    def test_owner_source_lx_request_allowed(self):
        result, seen = self._probe(CONFIG_URL,
                                   source_id=self.owner_id)
        self.assertEqual(result["status"], 200)
        self.assertTrue(seen["allow_panel"])

    def test_other_source_lx_request_refused(self):
        for url in (CONFIG_URL, PANEL + "/api?action=admin",
                    PANEL + "/key/source/x.js"):
            with self.assertRaises(ScriptError, msg=url):
                self._probe(url, source_id=self.other_id)

    def test_no_identity_only_runtime_config_shape(self):
        # Admin browser-probe sandbox: Hei must still init.
        result, seen = self._probe(CONFIG_URL)
        self.assertEqual(result["status"], 200)
        self.assertTrue(seen["allow_panel"])
        for url in (PANEL + "/api?action=admin",
                    PANEL + "/key/source/x.js",
                    PANEL + "/api"):
            with self.assertRaises(ScriptError, msg=url):
                self._probe(url)

    def test_worker_identity_from_forwarding_frame(self):
        # lx_runtime does not pass source_id yet; the forwarding
        # worker is identified from the call stack.
        owner_id, other_id = self.owner_id, self.other_id
        probe = self._probe

        class FakeWorker:
            __module__ = "app.lx_runtime"

            def __init__(self, source_id):
                self.source_id = source_id
                self.script = "/* @name x */"

            def forward(self, url):
                return probe(url)

        result, _seen = FakeWorker(owner_id).forward(CONFIG_URL)
        self.assertEqual(result["status"], 200)
        with self.assertRaises(ScriptError):
            FakeWorker(other_id).forward(CONFIG_URL)


if __name__ == "__main__":
    unittest.main()
