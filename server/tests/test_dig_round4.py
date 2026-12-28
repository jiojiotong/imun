"""Dig round 4 (50 passes) regression tests.

Covers: probe round-robin (qs reachable), healthz read-only +
column-only source id sets + disabled state retention,
dead-streak persistence across bench expiry, fake-tier recheck
at candidate entry, weighted download limiter, degraded shelf
SWR / modes SWR, clean_url==image_url bar + cover merge,
search 401/403 stale, maintenance relative-day/cross-year,
probe message key=value redaction + read-side re-redaction,
hotfix anti-overwrite, own-source negative cache classes,
mark-due-now on enable, resolve size_bytes/ext shape.
No network.
"""
import asyncio
import os
import secrets
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

_root = tempfile.mkdtemp(prefix="imun-dig-r4-")
os.environ["DATABASE_URL"] = f"sqlite:///{_root}/test.db"
os.environ["IMUN_SOURCE_UPDATE_STATE_FILE"] = \
    f"{_root}/source-update-state.json"
os.environ.setdefault("JWT_SECRET", secrets.token_urlsafe(44))
os.environ.setdefault("SONG_CACHE_DIR", f"{_root}/cache")
os.environ.setdefault("SONG_CACHE_NAS_DIR", f"{_root}/nas")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app import audio_sources, catalog, own_source, song_cache  # noqa: E402
from app import resolve as R  # noqa: E402
from app import source_updates  # noqa: E402
from app.db import AudioSource, SessionLocal, init_db  # noqa: E402
from app.provider_base import image_url  # noqa: E402
from app.schemas import clean_url, prefer_cover  # noqa: E402
from app.transport import UpstreamProviderError  # noqa: E402

CST = timezone(timedelta(hours=8))
OLD = ("/*\n * @name 测试源\n * @version v1.0.0\n */\n"
       "lx.on('request', () => {}); // musicUrl v1")
HOTFIX = ("/*\n * @name 测试源\n * @version v1.0.0\n */\n"
          "lx.on('request', () => {}); // hotfix")
REMOTE_SAME = ("/*\n * @name 测试源\n * @version v1.0.0\n */\n"
               "lx.on('request', () => {}); // remote same")
REMOTE_NEW = ("/*\n * @name 测试源\n * @version v1.1.0\n */\n"
              "lx.on('request', () => {}); // musicUrl v2")
URL = "https://example.com/source.js"


def _seed(script=OLD, version="v1.0.0", url=URL, enabled=True):
    with SessionLocal() as db:
        row = AudioSource(name="测试源", script=script,
                          version=version, enabled=enabled,
                          source_url=url)
        db.add(row)
        db.commit()
        return row.id


class ProbeRoundRobinTests(unittest.TestCase):
    def test_qs_reached_within_attempt_budget(self):
        calls = []

        class FakeWorker:
            capabilities = {
                p: {"actions": ["musicUrl"], "qualitys": ["320k"]}
                for p in ("wy", "tx", "kw", "kg", "mg", "qs")}

        class FakePool:
            async def worker_for(self, source):
                return FakeWorker()

            async def call(self, source, platform, action, payload,
                           timeout=None, background=False):
                calls.append(platform)
                return {}

            async def shutdown(self):
                pass

        with patch("app.lx_runtime.LXPool", FakePool):
            ok, _caps, _msg = asyncio.run(
                source_updates.probe_script(OLD, "测试源", "v1", 7))
        self.assertFalse(ok)
        self.assertEqual(len(calls),
                         source_updates.PROBE_MAX_ATTEMPTS)
        # Every platform once before any second track; qs is 6th,
        # not 10th past the budget.
        self.assertEqual(calls[:6],
                         ["kg", "wy", "tx", "kw", "mg", "qs"])


class SourceStateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()

    def setUp(self):
        with SessionLocal() as db:
            db.query(AudioSource).delete()
            db.commit()
        source_updates._state_cache = None
        source_updates._state_cache_path = None
        try:
            os.unlink(os.environ["IMUN_SOURCE_UPDATE_STATE_FILE"])
        except OSError:
            pass
        audio_sources._update_state_cache.update(key=None, data={})

    def test_healthz_readonly_and_disabled_retained(self):
        row_id = _seed(enabled=False)
        source_updates._record(
            row_id, status="failed", message="key=abc123 失败",
            now=time.time(), failed=True)
        before = open(
            os.environ["IMUN_SOURCE_UPDATE_STATE_FILE"]).read()
        obs = source_updates.update_observability()
        after = open(
            os.environ["IMUN_SOURCE_UPDATE_STATE_FILE"]).read()
        self.assertEqual(before, after)  # healthz writes nothing
        # Disabled source not counted as tracked/backoff...
        self.assertEqual(obs["sources_tracked"], 0)
        self.assertEqual(obs["sources_in_backoff"], 0)
        # ...but its state is retained, not pruned.
        self.assertIn(str(row_id),
                      source_updates._load_state_locked()["sources"]
                      if False else
                      __import__("json").loads(after)["sources"])
        # Read side re-redacts a message written with a key.
        check = audio_sources.last_update_check(row_id)
        self.assertNotIn("abc123", check["message"])

    def test_prune_only_deleted(self):
        row_id = _seed(enabled=False)
        source_updates._record(
            row_id, status="failed", message="x",
            now=time.time(), failed=True)
        source_updates._next_sleep_seconds()
        entry = source_updates._state_entry(row_id)
        self.assertTrue(entry)  # disabled: retained
        with SessionLocal() as db:
            db.query(AudioSource).delete()
            db.commit()
        source_updates._next_sleep_seconds()
        self.assertEqual(source_updates._state_entry(row_id), {})

    def test_mark_due_now(self):
        row_id = _seed()
        source_updates._record(
            row_id, status="failed", message="x",
            now=time.time(), failed=True)
        source_updates.mark_due_now(row_id)
        entry = source_updates._state_entry(row_id)
        self.assertLessEqual(entry["next_due_at"], time.time() + 1)
        self.assertTrue(source_updates._wake_event.is_set())
        source_updates._wake_event.clear()

    def test_hotfix_not_overwritten_same_version(self):
        row_id = _seed()
        # First check records OLD sha.
        asyncio.run(source_updates.check_one(
            row_id, fetch=lambda url: (url, OLD),
            probe=None, manual=True))
        # Admin pastes a same-version hotfix.
        with SessionLocal() as db:
            row = db.get(AudioSource, row_id)
            row.script = HOTFIX
            db.commit()
        probed = []

        async def probe(*args):
            probed.append(args)
            return True, None, "ok"

        outcome = asyncio.run(source_updates.check_one(
            row_id, fetch=lambda url: (url, REMOTE_SAME),
            probe=probe, manual=True,
            now=time.time() + 3600))
        self.assertEqual(outcome["status"], "skipped")
        self.assertIn("手动粘贴", outcome["message"])
        self.assertEqual(probed, [])
        with SessionLocal() as db:
            self.assertEqual(db.get(AudioSource, row_id).script,
                             HOTFIX)
        # A genuinely newer remote version supersedes it.
        outcome = asyncio.run(source_updates.check_one(
            row_id, fetch=lambda url: (url, REMOTE_NEW),
            probe=probe, manual=True,
            now=time.time() + 7200))
        self.assertEqual(outcome["status"], "updated")
        with SessionLocal() as db:
            self.assertEqual(db.get(AudioSource, row_id).script,
                             REMOTE_NEW)


class MaintenanceTests(unittest.TestCase):
    def test_relative_days_and_cross_year(self):
        f = R._maintenance_bench_seconds
        now = datetime(2026, 12, 28, 9, 0, tzinfo=CST).timestamp()
        self.assertEqual(f("维护，预计12:00完成", now_wall=now),
                         3 * 3600)
        # Tomorrow 14:30 is 29.5h out, capped at 24h -- not
        # today 14:30 (5.5h).
        self.assertEqual(f("维护，预计明天14:30完成", now_wall=now),
                         24 * 3600)
        self.assertEqual(f("维护，预计明天恢复", now_wall=now),
                         24 * 3600)
        now2 = datetime(2026, 12, 31, 20, 0,
                        tzinfo=CST).timestamp()
        self.assertEqual(
            f("维护，预计1月1日12:00完成", now_wall=now2),
            16 * 3600)


class DeadStreakTests(unittest.TestCase):
    def setUp(self):
        R._dead_endpoints.clear()
        R._dead_hosts.clear()
        R._dead_streak.clear()
        R._fake_tier.clear()

    def test_streak_only_row_snapshots_and_restores(self):
        key = (42, "hash42", "wy")
        now = time.monotonic()
        # Bench expired, streak memory alive.
        R._dead_streak[key] = (3, now - 3600)
        payload = R._bench_snapshot()
        rows = [r for r in payload["dead"] if r[0] == 42]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][5], 3)
        self.assertEqual(rows[0][4], "")
        # Restore path accepts the streak-only row.
        R._dead_streak.clear()
        R._bench_loaded = False
        with patch.object(R, "_read_capped",
                          return_value=__import__("json").dumps(
                              payload)), \
                patch.object(R, "_bench_persist_ready",
                             return_value=True):
            R._load_bench()
        self.assertEqual(R._dead_streak.get(key, (0,))[0], 3)
        self.assertNotIn(key, R._dead_endpoints)
        R._bench_loaded = True

    def test_fake_bench_rechecked_at_candidate_entry(self):
        source = {"id": 43, "name": "s", "script_hash": "h43"}
        R._note_fake_tier(source, "qs", "flac24bit", "320k", "a")
        R._note_fake_tier(source, "qs", "flac24bit", "320k", "b")
        self.assertTrue(
            R._fake_tier_benched(source, "qs", "flac24bit"))
        candidate = R._Candidate(
            source, "qs", "flac24bit", {"songmid": "1"})
        req = R.ResolveRequest(title="t", artists=["a"])
        kind, url, _reason, _ms = asyncio.run(
            R._run_candidate(candidate, req,
                             time.monotonic() + 5))
        self.assertEqual(kind, "truncated")
        self.assertEqual(url, "")
        self.assertFalse(candidate.called)


class LimiterTests(unittest.TestCase):
    def test_weighted_split_and_borrowing(self):
        # Both classes backlogged (dig round 5 three classes:
        # next 1.2 / head 0.5 / upgrade remainder ~0.3 of
        # 2MiB/s): next vs upgrade sustained split ~1.2:0.3,
        # total rate still the aggregate.
        limiter = song_cache._RateLimiter()
        granted = {"next": 0, "upgrade": 0}
        stop = time.monotonic() + 3.4

        def worker(cls):
            while time.monotonic() < stop:
                limiter.acquire(64 * 1024, download_class=cls)
                granted[cls] += 64 * 1024

        threads = [threading.Thread(target=worker, args=(cls,))
                   for cls in ("next", "upgrade")]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        total = granted["next"] + granted["upgrade"]
        # ~1s burst + ~3.4s at 2MiB/s, with slack. The burst
        # skews the short-window ratio toward whichever class
        # arrived first; the sustained split is 1.2:0.3.
        self.assertLess(total, 11 * 1024 * 1024)
        self.assertGreater(granted["next"], granted["upgrade"])
        ratio = granted["next"] / max(1, total)
        self.assertGreater(ratio, 0.65)
        self.assertLess(ratio, 0.92)

    def test_single_class_borrows_full_rate(self):
        clock = {"now": 1000.0}

        def sleep(seconds):
            clock["now"] += seconds

        limiter = song_cache._RateLimiter(
            now=lambda: clock["now"], sleep=sleep)
        for _ in range(4):
            limiter.acquire(512 * 1024, rate=1024 * 1024,
                            download_class="upgrade")
        self.assertEqual(clock["now"] - 1000.0, 0.5)


class CatalogCacheTests(unittest.TestCase):
    def setUp(self):
        catalog._cache.clear()
        catalog._pending.clear()
        catalog._refresh_failed.clear()

    def _seed(self, key, value, ttl=-10):
        catalog._cache[(catalog.runtime.version, *key)] = (
            time.monotonic() + ttl, value, time.monotonic() - 400)

    def test_degraded_shelf_revalidates_synchronously(self):
        self._seed(("netease", "list", 30), ([], True))
        fetched = []

        async def fetch():
            fetched.append(1)
            return ["fresh"], False

        result = asyncio.run(catalog._cached(
            ("netease", "list", 30), 300, fetch))
        self.assertEqual(result, (["fresh"], False))
        self.assertEqual(fetched, [1])
        self.assertFalse(hasattr(result, "stale_kind"))

    def test_modes_swr(self):
        self._seed(("qishui", "modes"), (["old"], False))
        release = asyncio.Event()

        async def fetch():
            await release.wait()
            return ["new"], False

        async def run():
            result = await catalog._cached(
                ("qishui", "modes"), 1800, fetch)
            release.set()
            await asyncio.sleep(0.05)
            return result

        result = asyncio.run(run())
        self.assertEqual(list(result), [["old"], False])
        self.assertEqual(result.stale_kind, "swr")

    def test_search_401_403_serves_stale(self):
        for status in (401, 403):
            catalog._cache.clear()
            catalog._refresh_failed.clear()
            self._seed(("netease", "songs", "q", 30, 0),
                       (["page"], False, False))

            async def fetch(status=status):
                raise UpstreamProviderError(
                    "x", status_code=status)

            result = asyncio.run(catalog._cached(
                ("netease", "songs", "q", 30, 0), 300, fetch))
            self.assertEqual(result[0], ["page"])
            self.assertEqual(result.stale_kind, "error")


class CoverUrlTests(unittest.TestCase):
    def test_clean_url_matches_image_url(self):
        cases = [
            "https://cdn.example.com/a.jpg",
            "http://cdn.example.com/a.jpg",
            "http://p1.music.126.net/a.jpg",
            "HTTPS://cdn.example.com/a.jpg",
            "//cdn.example.com/a.jpg",
            "https://user:pass@cdn.example.com/a.jpg",
            "https://cdn.example.com:99999/a.jpg",
            "https:///a.jpg",
        ]
        for case in cases:
            self.assertEqual(clean_url(case), image_url(case), case)

    def test_http_never_overwrites_https(self):
        self.assertEqual(
            prefer_cover("http://cdn.example.com/new.jpg",
                         "https://cdn.example.com/old.jpg"),
            "https://cdn.example.com/old.jpg")
        self.assertEqual(
            prefer_cover("https://cdn.example.com/new.jpg",
                         "https://cdn.example.com/old.jpg"),
            "https://cdn.example.com/new.jpg")


class OwnSourceCacheTests(unittest.TestCase):
    def test_exception_short_cache_explicit_negative_longer(self):
        # TTL choice is inline in the route; pin the constants
        # via the cache after a forced failure is integration-
        # heavy, so assert the source carries the three classes.
        import inspect
        src = inspect.getsource(own_source.qs_music_url)
        self.assertIn("600 if streams else 60 if definitive "
                      "else 5", src)


class SanitizeTests(unittest.TestCase):
    def test_key_value_redaction(self):
        f = audio_sources.sanitize_update_message
        out = f("threw key=abc123 token: xyz "
                "Authorization: Bearer tok9")
        self.assertNotIn("abc123", out)
        self.assertNotIn("xyz", out)
        self.assertNotIn("tok9", out)


if __name__ == "__main__":
    unittest.main()
