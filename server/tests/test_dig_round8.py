"""Dig round 8 (2026-12-28): qs-gate health, upgrade
proven-absent blind spots, flac24bit rewarm, registration
revival, catalog degraded shell, download reprioritize,
source-update backoff/seed/progress/probe, admin list
lightweight, and the small items. Isolated temp state.
"""
import asyncio
import json
import os
import secrets
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

_root = tempfile.mkdtemp(prefix="imun-dig8-")
os.environ["DATABASE_URL"] = "sqlite:///" + _root + "/t.db"
os.environ["IMUN_SOURCE_UPDATE_STATE_FILE"] = \
    _root + "/source-update-state.json"
os.environ.setdefault("JWT_SECRET", secrets.token_urlsafe(44))
os.environ["SONG_CACHE_DIR"] = _root + "/cache"
os.environ["SONG_CACHE_NAS_DIR"] = _root + "/nas"
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app import (admin, audio_sources, catalog, resolve as R,
                 song_cache, source_updates)
from app.config import settings
from app.db import AudioSource, SessionLocal, init_db


def req(**kw):
    base = dict(title="晴天", artists=["周杰伦"],
                duration_ms=269000, platform="qs",
                platform_id="1")
    base.update(kw)
    return R.ResolveRequest(**base)


class ResolveStateMixin:
    def setUp(self):
        self._saved = (R._bench_loaded, R._health_loaded,
                       R._identity_loaded)
        R._bench_loaded = R._health_loaded = True
        R._identity_loaded = True
        for table in (R._health, R._maintenance_until,
                      R._dead_endpoints, R._dead_hosts,
                      R._fake_tier, R._grace_cut_until,
                      R._prefetch_satisfied,
                      R._prefetch_satisfied_file,
                      R._prefetch_satisfied_desired):
            table.clear()

    def tearDown(self):
        for timer in (R._health_timer, R._bench_timer):
            if timer is not None:
                timer.cancel()
        (R._bench_loaded, R._health_loaded,
         R._identity_loaded) = self._saved


class GateHealthTests(ResolveStateMixin,
                      unittest.IsolatedAsyncioTestCase):
    async def test_gate_waiter_never_called(self):
        source = {"id": 7, "name": "墨澜", "script": "x"}
        candidate = R._Candidate(source, "qs", "flac", {})
        async def no_admit(*args):
            return False
        with patch.object(R, "_qs_gate_acquire", no_admit):
            kind, _url, reason, _ms = await R._run_candidate(
                candidate, req(), time.monotonic() + 5)
        self.assertEqual((kind, reason), ("busy", "音源繁忙"))
        self.assertFalse(candidate.called)
        self.assertIsNone(candidate.called_at)

    def test_maintenance_and_identity_rows_inconclusive(self):
        for reason in ("音源维护中", "认歌未确认",
                       "地址域名不存在",
                       "服务器维护中，预计2小时"):
            body = {"quality": "320k", "attempts": [
                {"quality": "flac", "result": "fail",
                 "reason": reason}]}
            self.assertTrue(
                R._upgrade_inconclusive(req(), body), reason)

    def test_bucket_skips_collect_non_verdicts(self):
        source = {"id": 9, "name": "维护源", "script": "x"}
        R._note_maintenance(source, "服务器维护中")
        caps = {9: {"qs": {"actions": ["musicUrl"],
                           "qualitys": ["flac"]}}}
        skipped = []
        R._build_buckets(req(), [source], caps, {"qs": "1"},
                         skipped=skipped)
        self.assertTrue(any(
            row["reason"] == "音源维护中"
            and row["quality"] == "flac" for row in skipped),
            skipped)

    def test_desired_file_satisfied_without_warm_address(self):
        R._note_prefetch_satisfied(req(), desired_file=True)
        self.assertTrue(R._prefetch_satisfied_warm(req()))
        R._prefetch_satisfied.clear()
        R._prefetch_satisfied_desired.clear()
        R._note_prefetch_satisfied(req())
        self.assertFalse(R._prefetch_satisfied_warm(req()))


class SongCacheTests(unittest.TestCase):
    def test_local_flac24bit_skips_nas_pick(self):
        hit = {"quality": "flac24bit", "path": "/x.flac",
               "filename": "x.flac", "mtime": time.time()}
        with patch.object(song_cache, "_nas_better_pick",
                          side_effect=AssertionError("NAS stat")), \
                patch.object(song_cache, "_local_readable",
                             return_value=True), \
                patch.object(song_cache, "_indexed_pick",
                             return_value=dict(hit)), \
                patch.object(song_cache, "schedule_sync"):
            got, where = song_cache.lookup("d", "auto")
        self.assertEqual((got["quality"], where),
                         ("flac24bit", "local"))

    def test_reprioritize_promotes_queued(self):
        pool = song_cache._PriorityExecutor(1, 'test8')
        started = []
        import threading
        gate = threading.Event()
        def blocker():
            gate.wait(5)
        def job(name):
            started.append(name)
        first = pool.submit(blocker, 0)
        low = pool.submit(lambda: job("upgrade"), 10)
        mid = pool.submit(lambda: job("head"), 5)
        self.assertTrue(pool.reprioritize(low, 0))
        self.assertFalse(pool.reprioritize(first, 0))
        gate.set()
        first.result(5); low.result(5); mid.result(5)
        pool.shutdown(wait=True)
        self.assertEqual(started, ["upgrade", "head"])

    def test_nas_pending_counts_only_unexpired(self):
        now = time.monotonic()
        with patch.dict(song_cache._sync_failed,
                        {("sync", "a"): (now + 600, "x"),
                         ("sync", "b"): (now - 1, "x")},
                        clear=True), \
                patch.object(song_cache, "_sync_deferred",
                             set()), \
                patch.object(song_cache, "_pending_count",
                             return_value=0):
            obs = song_cache.observability()
        self.assertEqual(obs["nas_pending"], 1)

    def test_tier_alias_patches_both_sidecars(self):
        with tempfile.TemporaryDirectory() as tmp:
            local = os.path.join(tmp, "local")
            nas = os.path.join(tmp, "nas")
            for folder in (local, nas):
                os.makedirs(folder)
                with open(os.path.join(folder, "alias.json"),
                          "w") as fh:
                    json.dump({"quality": "flac24bit"}, fh)
            with patch.object(settings, "song_cache_dir",
                              local), \
                    patch.object(settings,
                                 "song_cache_nas_dir", nas), \
                    patch.object(song_cache, "_alias"):
                song_cache._tier_alias(
                    {"target_filename": "alias.flac",
                     "quality": "flac"})
            for folder in (local, nas):
                with open(os.path.join(
                        folder, "alias.json")) as fh:
                    self.assertEqual(
                        json.load(fh)["quality"], "flac")


class CatalogTests(unittest.IsolatedAsyncioTestCase):
    async def test_degraded_empty_shell_uses_snapshot(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        adapter = catalog.PROVIDERS["netease"]
        shell = SimpleNamespace(items=[], track_count=0)
        previous = SimpleNamespace(items=[1], track_count=1)
        async def degraded_fetch():
            return shell, True
        with patch.object(catalog.library, "run",
                          new=AsyncMock(
                              return_value=previous)):
            got, degraded = await catalog.indexed(
                adapter, "detail", degraded_fetch,
                fresh_local=False)
        self.assertIs(got, previous)
        self.assertTrue(degraded)
        async def healthy_fetch():
            return shell, False
        with patch.object(catalog.library, "run",
                          new=AsyncMock(
                              side_effect=AssertionError)):
            got, degraded = await catalog.indexed(
                adapter, "detail", healthy_fetch,
                fresh_local=False)
        self.assertIs(got, shell)
        self.assertFalse(degraded)


class AdminTests(unittest.TestCase):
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
            os.unlink(os.environ[
                "IMUN_SOURCE_UPDATE_STATE_FILE"])
        except OSError:
            pass

    def test_list_lightweight_detail_has_script(self):
        with SessionLocal() as db:
            row = AudioSource(
                name="面板源", script="lx.on('request',()=>{})",
                version="1", enabled=True,
                source_url="http://panel.example:5000"
                           "/x.js?key=panelkeyvalue")
            db.add(row)
            db.commit()
            row_id = row.id
        with SessionLocal() as db:
            listed = admin.list_audio_sources(db)
            detail = admin.get_audio_source(row_id, db)
        self.assertEqual(len(listed), 1)
        self.assertNotIn("script", listed[0])
        self.assertNotIn("source_url", listed[0])
        self.assertNotIn("panelkeyvalue", json.dumps(listed))
        self.assertEqual(listed[0]["source_origin"],
                         "panel.example:5000")
        self.assertTrue(listed[0]["has_source_url"])
        self.assertIn("script", detail)

    def test_deleted_controls_row_no_registration_revival(self):
        from types import SimpleNamespace
        from app.ops import Controls, OptionStore, runtime
        saved = (runtime.controls, runtime.version)
        try:
            runtime.controls = Controls(registration=True)
            with SessionLocal() as db:
                db.query(OptionStore).delete()
                db.commit()
                default = Controls(registration=False)
                result = admin._save_settings(
                    SimpleNamespace(
                        changes={"shelf_seconds":
                                 default.shelf_seconds + 1},
                        expected={"shelf_seconds":
                                  default.shelf_seconds}), db)
                stored = db.get(OptionStore, 1)
            self.assertFalse(result["registration"])
            self.assertFalse(stored.value["registration"])
            self.assertFalse(runtime.controls.registration)
        finally:
            runtime.controls, runtime.version = saved

    def test_aiff_regex_and_backup_rotation_sidecars(self):
        self.assertTrue(admin._SONG_CACHE_FILE.match(
            "qs_1_flac_0123456789abcdef.aiff"))
        import inspect
        source = inspect.getsource(admin)
        self.assertIn("'-wal','-shm'", source)


OLD = ("/*\n * @name 墨澜音乐源v2.4.0\n * @version v2.4.0\n */\n"
       "lx.on('request', () => {}); // musicUrl v1")
NEW = ("/*\n * @name 墨澜音乐源v2.5.0\n * @version v2.5.0\n */\n"
       "lx.on('request', () => {}); // musicUrl v2")
URL = "https://example.com/molan.js"


class SourceUpdateTests(unittest.TestCase):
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
            os.unlink(os.environ[
                "IMUN_SOURCE_UPDATE_STATE_FILE"])
        except OSError:
            pass
        audio_sources._update_state_cache.update(
            key=None, data={})

    def _seed(self, name="墨澜音乐源v2.4.0", script=OLD):
        with SessionLocal() as db:
            row = AudioSource(name=name, script=script,
                              version="v2.4.0", enabled=True,
                              source_url=URL)
            db.add(row)
            db.commit()
            return row.id

    def test_backoff_classification(self):
        self.assertEqual(source_updates.failure_backoff_kind(
            "拉取更新失败：HTTP 503"), "transient")
        self.assertEqual(source_updates.failure_backoff_kind(
            "音源维护中"), "transient")
        self.assertEqual(source_updates.failure_backoff_kind(
            "新脚本名称与已导入音源不一致"), "deterministic")
        now = 1_000_000.0
        for i in range(4):
            entry = source_updates._record(
                41, status="failed", message="HTTP 503",
                now=now, failed=True, backoff="transient")
        self.assertEqual(entry["next_due_at"] - now, 3600)
        for i in range(4):
            entry = source_updates._record(
                42, status="failed", message="校验失败",
                now=now, failed=True,
                backoff="deterministic")
        self.assertGreater(entry["next_due_at"] - now, 3600)

    def test_seed_imported_and_hotfix(self):
        row_id = self._seed()
        source_updates.seed_imported(
            row_id, script=OLD, source_url=URL,
            version="v2.4.0", fetched_from_url=True)
        with open(os.environ[
                "IMUN_SOURCE_UPDATE_STATE_FILE"]) as fh:
            entry = json.load(fh)["sources"][str(row_id)]
        self.assertGreater(entry["next_due_at"], time.time())
        self.assertEqual(entry["admin_hotfix_sha256"], "")
        source_updates.seed_imported(
            row_id, script=NEW, source_url=URL,
            version="v2.5.0", fetched_from_url=False)
        with open(os.environ[
                "IMUN_SOURCE_UPDATE_STATE_FILE"]) as fh:
            entry = json.load(fh)["sources"][str(row_id)]
        self.assertEqual(
            entry["admin_hotfix_sha256"],
            audio_sources.script_sha256(NEW))
        self.assertLessEqual(entry["next_due_at"],
                             time.time() + 1)

    def test_versioned_name_renames_same_url(self):
        row_id = self._seed()
        async def probe(*args, **kwargs):
            return True, None, "ok"
        outcome = asyncio.run(source_updates.check_all(
            fetch=lambda url: (url, NEW), probe=probe))
        self.assertEqual(outcome["results"][0]["status"],
                         "updated")
        with SessionLocal() as db:
            self.assertEqual(db.get(AudioSource, row_id).name,
                             "墨澜音乐源v2.5.0")

    def test_manual_progress_incremental(self):
        self._seed(name="源甲", script=OLD.replace(
            "墨澜音乐源v2.4.0", "源甲"))
        seen = {}
        real_check = source_updates.check_one
        async def spy(row_id, **kw):
            seen.update(source_updates.manual_check_status())
            return await real_check(row_id, **kw)
        async def probe(*args, **kwargs):
            return True, None, "ok"
        with patch.object(source_updates, "check_one", spy):
            outcome = asyncio.run(source_updates.check_all(
                fetch=lambda url: (url, OLD.replace(
                    "墨澜音乐源v2.4.0", "源甲")),
                probe=probe))
        self.assertEqual((outcome["done"], outcome["total"]),
                         (1, 1))
        self.assertEqual(seen["total"], 1)
        self.assertEqual(seen["current"], "源甲")

    def test_probe_budget_and_high_tier(self):
        self.assertEqual(source_updates.PROBE_MAX_ATTEMPTS, 12)
        self.assertEqual(
            source_updates._old_top_token(
                {"kg": {"qualitys": ["128k", "flac"]}}),
            "flac")
        import inspect
        source = inspect.getsource(source_updates.probe_script)
        self.assertIn("min(6.0, remaining)", source)
        self.assertIn("高档抽验未通过", source)


class SmallItemsTests(unittest.TestCase):
    def test_frontend_no_source_url_or_path_leak(self):
        path = os.path.join(os.path.dirname(__file__), "..",
                            "app", "web", "app.js")
        with open(path, encoding="utf-8") as fh:
            js = fh.read()
        self.assertNotIn("s.source_url", js)
        self.assertNotIn("source.script", js)
        self.assertNotIn("parts.slice(-2)", js)
        self.assertIn("resumeSourceUpdatePoll", js)
        self.assertIn("done/total/current".split("/")[0], js)

    def test_log_level_and_healthz_manual_backup(self):
        import inspect
        from app import config, main
        self.assertIn("LOG_LEVEL", inspect.getsource(config))
        self.assertIn("imun-*.db", inspect.getsource(main))
        self.assertIn("limit", inspect.signature(
            main.favorites).parameters)

    def test_nas_backup_mode_warning(self):
        path = os.path.join(os.path.dirname(__file__), "..",
                            "tools", "imun-db-backup.py")
        with open(path, encoding="utf-8") as fh:
            tool = fh.read()
        self.assertIn("WARNING nas backup mode", tool)

    def test_names_match_modulo_version(self):
        self.assertTrue(audio_sources.names_match_modulo_version(
            "墨澜音乐源v2.4.0", "墨澜音乐源v2.5.0"))
        self.assertFalse(audio_sources.names_match_modulo_version(
            "墨澜音乐源v2.4.0", "野花音乐源v2.4.0"))
        self.assertEqual(
            audio_sources.source_origin_label(
                "https://raw.githubusercontent.com/a/b.js"
                "?token=x"),
            "GitHub")


if __name__ == "__main__":
    unittest.main()
