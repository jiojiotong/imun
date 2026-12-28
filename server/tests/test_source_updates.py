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
os.environ["IMUN_SOURCE_UPDATE_STATE_FILE"] = \
    f"{_root}/source-update-state.json"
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


def _seed(script=OLD, version="v1.0.0", url=URL, enabled=True,
          capabilities=None):
    with SessionLocal() as db:
        row = AudioSource(name="测试源", script=script,
                          version=version, enabled=enabled,
                          source_url=url,
                          capabilities=capabilities)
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
        # Fresh backoff/history state per test.
        source_updates._state_cache = None
        source_updates._state_cache_path = None
        try:
            os.unlink(os.environ["IMUN_SOURCE_UPDATE_STATE_FILE"])
        except OSError:
            pass
        audio_sources._update_state_cache.update(key=None, data={})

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

    def test_failure_backoff_and_manual_cooldown(self):
        row_id = _seed()
        calls = []

        def fetch(url):
            calls.append(url)
            raise ScriptError("下载音源失败（HTTP 503）", status=502)

        t0 = 1_700_000_000.0
        outcome = asyncio.run(source_updates.check_all(
            fetch=fetch, manual=False, now=t0))
        result = outcome["results"][0]
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["consecutive_failures"], 1)
        self.assertEqual(len(calls), 1)
        # Restart first round (+300s) and any auto round inside
        # the 1h backoff: skipped, upstream untouched.
        for now in (t0 + 300, t0 + 3599):
            outcome = asyncio.run(source_updates.check_all(
                fetch=fetch, manual=False, now=now))
            self.assertEqual(outcome["results"][0]["status"],
                             "skipped")
        self.assertEqual(len(calls), 1)
        # Manual check inside 60s: cooldown. After 60s it may
        # retry despite backoff (admin fixed the panel).
        # A 503 is transient (dig round 8): the backoff stays
        # capped at 1h however often it repeats, so recovery
        # is picked up within the hour the outage ends.
        outcome = asyncio.run(source_updates.check_all(
            fetch=fetch, manual=True, now=t0 + 30))
        self.assertEqual(outcome["results"][0]["status"], "skipped")
        outcome = asyncio.run(source_updates.check_all(
            fetch=fetch, manual=True, now=t0 + 61))
        result = outcome["results"][0]
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["consecutive_failures"], 2)
        self.assertEqual(len(calls), 2)
        entry = source_updates._state_entry(row_id)
        self.assertAlmostEqual(entry["next_due_at"],
                               t0 + 61 + 3600)
        # Persisted: dropping the in-memory cache (restart)
        # still sees the failure and honours the backoff.
        source_updates._state_cache = None
        outcome = asyncio.run(source_updates.check_all(
            fetch=fetch, manual=False, now=t0 + 3600))
        self.assertEqual(outcome["results"][0]["status"], "skipped")
        self.assertEqual(len(calls), 2)
        # Admin list visibility via serialize.
        with SessionLocal() as db:
            item = audio_sources.serialize(
                db.get(AudioSource, row_id), admin=True)
            plain = audio_sources.serialize(
                db.get(AudioSource, row_id))
        self.assertEqual(item["update_check"]["status"], "failed")
        self.assertEqual(
            item["update_check"]["consecutive_failures"], 2)
        self.assertIn("503", item["update_check"]["message"])
        self.assertNotIn("update_check", plain)

    def test_backoff_caps_at_24h(self):
        row_id = _seed()
        now = 1_700_000_000.0
        entry = None
        for _ in range(10):
            entry = source_updates._record(
                row_id, status="failed", message="x", now=now,
                failed=True)
        self.assertEqual(entry["next_due_at"] - now, 24 * 3600)

    def test_success_resets_failures_and_first_check_skips(self):
        _seed()
        t0 = 1_700_000_000.0

        def fetch(url):
            raise ScriptError("下载音源失败（HTTP 503）", status=502)

        asyncio.run(source_updates.check_all(
            fetch=fetch, manual=False, now=t0))
        outcome = asyncio.run(source_updates.check_all(
            fetch=lambda url: (url, OLD), manual=True, now=t0 + 61))
        result = outcome["results"][0]
        self.assertEqual(result["status"], "unchanged")
        self.assertEqual(result["consecutive_failures"], 0)
        # Auto round <1h after a successful check: skipped.
        outcome = asyncio.run(source_updates.check_all(
            fetch=lambda url: (url, NEW), manual=False,
            now=t0 + 61 + 1800))
        self.assertEqual(outcome["results"][0]["status"], "skipped")

    def test_url_change_resets_backoff(self):
        row_id = _seed()

        def fetch(url):
            raise ScriptError("下载音源失败（HTTP 503）", status=502)

        t0 = 1_700_000_000.0
        asyncio.run(source_updates.check_all(
            fetch=fetch, manual=False, now=t0))
        with SessionLocal() as db:
            row = db.get(AudioSource, row_id)
            row.source_url = "https://example.com/other.js"
            db.commit()
        outcome = asyncio.run(source_updates.check_all(
            fetch=lambda url: (url, OLD), manual=False, now=t0 + 10))
        self.assertEqual(outcome["results"][0]["status"],
                         "unchanged")

    def test_capability_shrink_rejected(self):
        old_caps = ('{"wy":{"actions":["musicUrl","search"],'
                    '"qualitys":["128k","320k","flac"]},'
                    '"kg":{"actions":["musicUrl"],'
                    '"qualitys":["128k","320k","flac"]}}')
        row_id = _seed(capabilities=old_caps)

        async def probe_lost_platform(*args):
            caps = ('{"wy":{"actions":["musicUrl","search"],'
                    '"qualitys":["128k","320k","flac"]}}')
            return True, caps, "ok"

        outcome = asyncio.run(source_updates.check_all(
            fetch=lambda url: (url, NEW), probe=probe_lost_platform))
        result = outcome["results"][0]
        self.assertEqual(result["status"], "failed")
        self.assertIn("缩水", result["message"])
        self.assertIn("kg", result["message"])
        self.assertEqual(_row(row_id)[:2], (OLD, "v1.0.0"))

        async def probe_lost_flac(*args):
            caps = ('{"wy":{"actions":["musicUrl","search"],'
                    '"qualitys":["128k","320k"]},'
                    '"kg":{"actions":["musicUrl"],'
                    '"qualitys":["128k","320k"]}}')
            return True, caps, "ok"

        # Different candidate bytes: the identical NEW sha is
        # now skipped by its recorded shrink verdict without
        # re-probing (dig round 2), so the lost-flac branch
        # needs a fresh candidate to judge.
        outcome = asyncio.run(source_updates.check_all(
            fetch=lambda url: (url, NEW + "// v2b"),
            probe=probe_lost_flac,
            manual=True, now=2_000_000_000.0))
        self.assertEqual(outcome["results"][0]["status"], "failed")
        self.assertIn("最高音质", outcome["results"][0]["message"])
        self.assertEqual(_row(row_id)[:2], (OLD, "v1.0.0"))

    def test_same_version_flip_flop_hysteresis(self):
        row_id = _seed()
        v2 = NEW  # v1.1.0
        # Same version label as v2, different bytes: remote
        # alternating v2 <-> v2-alt must not churn.
        v2_alt = NEW.replace("musicUrl v2", "musicUrl v2-alt")
        scripts = [v2, v2_alt, v2, v2_alt]
        calls = []

        def fetch(url):
            script = scripts[min(len(calls), len(scripts) - 1)]
            calls.append(script)
            return url, script

        async def probe(*args):
            return True, None, "ok"

        t0 = 1_700_000_000.0
        statuses = []
        for i in range(4):
            outcome = asyncio.run(source_updates.check_all(
                fetch=fetch, probe=probe, manual=True,
                now=t0 + i * 3600))
            statuses.append(outcome["results"][0]["status"])
        # v2 accepted; v2-alt accepted once (new bytes); then
        # v2 again is a known previous build -> hysteresis skip,
        # and the stored script stays v2-alt.
        self.assertEqual(statuses,
                         ["updated", "updated", "skipped",
                          "unchanged"])
        self.assertEqual(_row(row_id)[0], v2_alt)

    def test_http_non_allowlisted_still_refused(self):
        for url in ("http://example.com/source.js",
                    "http://8.8.8.8:5000/key/source/x.js",
                    "http://154.217.245.200:5001/key/source/x.js",
                    "http://154.217.245.200/key/source/x.js"):
            with self.assertRaises(ScriptError, msg=url):
                audio_sources.fetch_update_script(url)


if __name__ == "__main__":
    unittest.main()
