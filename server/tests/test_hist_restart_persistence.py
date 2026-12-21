"""Restart persistence for seen rings + resolve benches.

Historical: familiar repeats after every deploy (seen rings
in-memory only), fake-tier/searcher/dead-endpoint benches
forgotten on restart so the first batch re-paid them.
"""
import json
import tempfile
import time
import unittest
from collections import OrderedDict
from pathlib import Path

from app import resolve as R
from app.config import settings
from app.provider_qishui import QishuiCatalog

SRC = {"id": 7, "script_hash": "h1", "name": "s"}


class RestartPersistenceTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._saved_dir = settings.song_cache_dir
        settings.song_cache_dir = self._tmp.name
        self._saved_bench = (
            dict(R._search_unsupported_until),
            dict(R._search_error_until), dict(R._search_slow_until),
            dict(R._search_error_streak),
            dict(R._search_unsupported_streak),
            dict(R._search_slow_streak),
            dict(R._search_bench_noted_at), dict(R._fake_tier),
            dict(R._dead_endpoints), dict(R._dead_hosts),
            R._bench_loaded, R._bench_pending)
        for table in (R._search_unsupported_until,
                      R._search_error_until, R._search_slow_until,
                      R._search_error_streak,
                      R._search_unsupported_streak,
                      R._search_slow_streak,
                      R._search_bench_noted_at, R._fake_tier,
                      R._dead_endpoints, R._dead_hosts):
            table.clear()
        R._bench_loaded = True  # notes below must not load yet
        R._bench_pending = None
        self._saved_seen_cls = (
            QishuiCatalog._seen_persist_loaded,
            QishuiCatalog._seen_persist_cache)
        QishuiCatalog._seen_persist_loaded = True
        QishuiCatalog._seen_persist_cache = None

    def tearDown(self):
        settings.song_cache_dir = self._saved_dir
        (R._search_unsupported_until, R._search_error_until,
         R._search_slow_until, R._search_error_streak,
         R._search_unsupported_streak, R._search_slow_streak,
         R._search_bench_noted_at, R._fake_tier,
         R._dead_endpoints, R._dead_hosts,
         R._bench_loaded, R._bench_pending) = self._saved_bench
        (QishuiCatalog._seen_persist_loaded,
         QishuiCatalog._seen_persist_cache) = self._saved_seen_cls
        self._tmp.cleanup()

    def _simulate_restart_bench(self):
        for table in (R._search_unsupported_until,
                      R._search_error_until, R._search_slow_until,
                      R._search_error_streak,
                      R._search_unsupported_streak,
                      R._search_slow_streak,
                      R._search_bench_noted_at, R._fake_tier,
                      R._dead_endpoints, R._dead_hosts):
            table.clear()
        R._bench_loaded = False
        R._bench_pending = None

    def test_seen_rings_survive_restart(self):
        catalog = QishuiCatalog()
        catalog._seen_loaded = True
        catalog._feed_sessions["familiar"] = {
            "seen": OrderedDict([("1", 200000), ("2", 210000)]),
            "fill_seen": OrderedDict([("9", 180000)]),
            "scene": "", "account_flag": "acct-a"}
        catalog._radio_sessions["123"] = {
            "seen": OrderedDict([("5", 190000)]),
            "fill_seen": OrderedDict(), "account_flag": "acct-a"}
        catalog._archive_feed_seen("fresh", {
            "seen": OrderedDict([("3", 200000)]),
            "fill_seen": OrderedDict(),
            "scene": "", "account_flag": "acct-b"})
        catalog._schedule_seen_persist()
        catalog._flush_seen_persist()
        self.assertTrue(
            (Path(self._tmp.name) / "feed-seen.json").exists())
        # Restart: new process = class cache reset, new instance.
        QishuiCatalog._seen_persist_loaded = False
        QishuiCatalog._seen_persist_cache = None
        fresh = QishuiCatalog()
        fresh._ensure_seen_loaded()
        feed = fresh._feed_seen_archive[
            ("familiar", "acct-a", "")]
        self.assertEqual(list(feed["seen"]), ["1", "2"])
        self.assertEqual(list(feed["fill_seen"]), ["9"])
        self.assertIn(("fresh", "acct-b", ""),
                      fresh._feed_seen_archive)
        radio = fresh._radio_seen_archive[("123", "acct-a")]
        self.assertEqual(list(radio["seen"]), ["5"])
        # Restored ring is what a new session carries.
        seen, _fill = fresh._archived_rings(
            fresh._feed_seen_archive,
            ("familiar", "acct-a", ""))
        self.assertEqual(list(seen), ["1", "2"])

    def test_seen_obj_identity_and_stale_file_skipped(self):
        catalog = QishuiCatalog()
        catalog._seen_loaded = True
        catalog._feed_sessions["familiar"] = {
            "seen": OrderedDict([("1", 200000)]),
            "fill_seen": OrderedDict(), "scene": "",
            "account_flag": "obj:12345"}
        catalog._schedule_seen_persist()
        catalog._flush_seen_persist()
        data = json.loads((Path(self._tmp.name)
                           / "feed-seen.json").read_text())
        self.assertEqual(data["feed"], [])
        # Month-old file does not restore.
        data = {"version": 1,
                "saved_at": time.time() - 31 * 86400,
                "feed": [["familiar", "a", "", [["1", 1]], []]],
                "radio": []}
        (Path(self._tmp.name) / "feed-seen.json").write_text(
            json.dumps(data))
        QishuiCatalog._seen_persist_loaded = False
        QishuiCatalog._seen_persist_cache = None
        fresh = QishuiCatalog()
        fresh._ensure_seen_loaded()
        self.assertEqual(fresh._feed_seen_archive, {})

    def test_benches_survive_restart(self):
        R._note_search_unsupported(SRC, "kw", "search")
        R._note_search_error(SRC, "kw", "timeout")
        R._note_search_slow(SRC, "tx")
        for i in range(R.FAKE_TIER_STRIKES):
            R._note_fake_tier(SRC, "kw", "flac24bit", "320k",
                              f"song{i}")
        R._note_dead_endpoint(SRC, "kg", "dead.example.com")
        self.assertTrue(R._fake_tier_benched(
            SRC, "kw", "flac24bit"))
        R._flush_bench()
        self.assertTrue(
            (Path(self._tmp.name) / "resolve-bench.json").exists())
        self._simulate_restart_bench()
        self.assertTrue(R._search_unsupported_benched(
            SRC, "kw", "search"))
        self.assertTrue(R._fake_tier_benched(
            SRC, "kw", "flac24bit"))
        self.assertTrue(R._dead_endpoint_benched(SRC, "kg"))
        key = (7, "h1", "kw")
        self.assertGreater(R._search_error_until[key],
                           time.monotonic())
        self.assertEqual(R._search_error_streak[key], 1)
        self.assertGreater(
            R._search_slow_until[(7, "h1", "tx")],
            time.monotonic())
        # Probe age survives: noted_at restored, not fresh.
        self.assertIn(key + ("error",),
                      R._search_bench_noted_at)

    def test_bench_clear_persists_and_corrupt_file_ignored(self):
        R._note_search_error(SRC, "kw", "timeout")
        R._flush_bench()
        R._clear_search_error(SRC, "kw")
        R._flush_bench()
        self._simulate_restart_bench()
        R._load_bench()
        self.assertNotIn((7, "h1", "kw"), R._search_error_until)
        # Corrupt / far-future files never wedge loading.
        (Path(self._tmp.name) / "resolve-bench.json").write_text(
            "{not json")
        self._simulate_restart_bench()
        R._load_bench()
        self.assertEqual(R._search_error_until, {})


if __name__ == "__main__":
    unittest.main()
