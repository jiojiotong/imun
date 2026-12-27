"""Source auto-update: unchanged writes nothing, a changed script
is stored only after probe passes, failures keep the old script,
and the http exception stays limited to the exact panel host:port.
Isolated temp SQLite, fetch/probe injected, no network.
"""
import asyncio
import os
import secrets
import sys
import tempfile
import unittest

_root = tempfile.mkdtemp(prefix="imun-source-updates-")
os.environ["DATABASE_URL"] = f"sqlite:///{_root}/test.db"
os.environ.setdefault("JWT_SECRET", secrets.token_urlsafe(44))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app import audio_sources, source_updates
from app.audio_sources import ScriptError
from app.db import AudioSource, SessionLocal, init_db

OLD = ("/*\n * @name 测试源\n * @version v1.0.0\n */\n"
       "lx.on('request', () => {}); // musicUrl v1")
NEW = ("/*\n * @name 测试源\n * @version v1.1.0\n */\n"
       "lx.on('request', () => {}); // musicUrl v2")
URL = "https://example.com/source.js"


def _seed(script=OLD, version="v1.0.0", url=URL, enabled=True):
    with SessionLocal() as db:
        row = AudioSource(name="测试源", script=script,
                          version=version, enabled=enabled,
                          source_url=url, capabilities=None)
        db.add(row)
        db.commit()
        return row.id


def _row(row_id):
    with SessionLocal() as db:
        row = db.get(AudioSource, row_id)
        return (row.script, row.version, row.enabled,
                row.source_url, row.capabilities, row.updated_at)


class SourceUpdateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()

    def setUp(self):
        with SessionLocal() as db:
            db.query(AudioSource).delete()
            db.commit()

    def test_unchanged_writes_nothing(self):
        row_id = _seed()
        before = _row(row_id)
        probe_calls = []

        async def probe(*args):
            probe_calls.append(args)
            return True, None, "ok"

        outcome = asyncio.run(source_updates.check_all(
            fetch=lambda url: (url, OLD), probe=probe))
        self.assertEqual(outcome["results"][0]["status"], "unchanged")
        self.assertEqual(probe_calls, [])
        self.assertEqual(_row(row_id), before)

    def test_changed_updates_only_after_probe_passes(self):
        row_id = _seed()

        async def probe(script, name, version, source_id):
            self.assertEqual(script, NEW)
            caps = '{"kg":{"actions":["musicUrl"],"qualitys":["128k"]}}'
            return True, caps, "kg《晴天》地址验活通过"

        outcome = asyncio.run(source_updates.check_all(
            fetch=lambda url: (url, NEW), probe=probe))
        result = outcome["results"][0]
        self.assertEqual(result["status"], "updated")
        self.assertEqual(result["version"], "v1.1.0")
        script, version, enabled, url, caps, _ = _row(row_id)
        self.assertEqual((script, version, enabled, url),
                         (NEW, "v1.1.0", True, URL))
        self.assertIn("kg", caps)

    def test_probe_failure_keeps_old_script(self):
        row_id = _seed()

        async def probe(*args):
            return False, None, "拿不到播放地址"

        outcome = asyncio.run(source_updates.check_all(
            fetch=lambda url: (url, NEW), probe=probe))
        self.assertEqual(outcome["results"][0]["status"], "failed")
        script, version, enabled, url, caps, _ = _row(row_id)
        self.assertEqual((script, version), (OLD, "v1.0.0"))

    def test_fetch_failure_keeps_old_script(self):
        row_id = _seed()

        def fetch(url):
            raise ScriptError("下载音源失败（HTTP 502）", status=502)

        outcome = asyncio.run(source_updates.check_all(fetch=fetch))
        self.assertEqual(outcome["results"][0]["status"], "failed")
        self.assertEqual(_row(row_id)[:2], (OLD, "v1.0.0"))

    def test_disabled_and_urlless_sources_skipped(self):
        _seed(enabled=False)
        _seed(url="")
        outcome = asyncio.run(source_updates.check_all(
            fetch=lambda url: (url, NEW)))
        self.assertEqual(outcome["results"], [])

    def test_remote_older_version_never_downgrades(self):
        newer = OLD.replace("v1.0.0", "2.4.0")
        older = NEW.replace("v1.1.0", "v2.3.4")
        row_id = _seed(script=newer, version="2.4.0")
        probe_calls = []

        async def probe(*args):
            probe_calls.append(args)
            return True, None, "ok"

        outcome = asyncio.run(source_updates.check_all(
            fetch=lambda url: (url, older), probe=probe))
        result = outcome["results"][0]
        self.assertEqual(result["status"], "unchanged")
        self.assertIn("更旧", result["message"])
        self.assertEqual(probe_calls, [])
        self.assertEqual(_row(row_id)[:2], (newer, "2.4.0"))

    def test_version_compare_edges(self):
        is_down = source_updates._is_downgrade
        self.assertTrue(is_down("2.4.0", "v2.3.9"))
        self.assertTrue(is_down("v5", "4.9"))
        self.assertFalse(is_down("2.4", "2.4.0"))       # equal
        self.assertFalse(is_down("2.4.0", "2.4.0-beta"))
        self.assertFalse(is_down("2.4.0", "2.10.0"))    # numeric
        self.assertFalse(is_down("春·清明", "1.0"))      # unparseable
        self.assertFalse(is_down("2.4.0", "最新版"))     # unparseable
        self.assertFalse(is_down("", "0.1"))

    def test_unparseable_remote_version_still_updates(self):
        row_id = _seed()
        weird = NEW.replace("v1.1.0", "春·清明")

        async def probe(*args):
            return True, None, "ok"

        outcome = asyncio.run(source_updates.check_all(
            fetch=lambda url: (url, weird), probe=probe))
        self.assertEqual(outcome["results"][0]["status"], "updated")
        self.assertEqual(_row(row_id)[1], "春·清明")

    def test_http_non_allowlisted_still_refused(self):
        for url in ("http://example.com/source.js",
                    "http://8.8.8.8:5000/key/source/x.js",
                    "http://154.217.245.200:5001/key/source/x.js",
                    "http://154.217.245.200/key/source/x.js"):
            with self.assertRaises(ScriptError, msg=url):
                audio_sources.fetch_update_script(url)


if __name__ == "__main__":
    unittest.main()
