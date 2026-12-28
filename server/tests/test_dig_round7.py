"""Dig round 7 fixes: 320k-only rewarm loop (satisfied file-hit
+ upgrade spell), spell persistence/unified digest, maintenance
past-end probe, winner log fields, feed/search login, registration
fail-closed, healthz detail gating, grace-cut per-tier, fake-flac
suffix, idempotent playlist-song delete, update-loop stale +
state-save merge, radios/modes partial-shell floor, clean_url
private hosts."""
import asyncio
import datetime
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
_tmp = tempfile.mkdtemp(prefix="imun-dig-r7-test-")
os.environ["DATABASE_URL"] = f"sqlite:///{_tmp}/t.db"
os.environ.setdefault("JWT_SECRET", "dig7-test-secret-0123456789abcdef")
os.environ["SONG_CACHE_DIR"] = f"{_tmp}/cache"
os.environ["SONG_CACHE_NAS_DIR"] = f"{_tmp}/nas"

from app import resolve as R  # noqa: E402
from app import song_cache as SC  # noqa: E402
from app import source_updates as SU  # noqa: E402
from app.config import settings  # noqa: E402


def req(title="光年之外", artists=("G.E.M. 邓紫棋",), dur=235505,
        quality="auto"):
    return R.ResolveRequest(title=title, artists=list(artists),
                            duration_ms=dur, quality=quality)


class SpellStateMixin:
    def setUp(self):
        self._saved_attempts = dict(R._upgrade_attempts)
        self._saved_satisfied = dict(R._prefetch_satisfied)
        self._saved_satisfied_file = dict(
            R._prefetch_satisfied_file)
        R._upgrade_attempts.clear()
        R._prefetch_satisfied.clear()
        R._prefetch_satisfied_file.clear()
        R._bench_loaded = True

    def tearDown(self):
        R._upgrade_attempts.clear()
        R._upgrade_attempts.update(self._saved_attempts)
        R._prefetch_satisfied.clear()
        R._prefetch_satisfied.update(self._saved_satisfied)
        R._prefetch_satisfied_file.clear()
        R._prefetch_satisfied_file.update(
            self._saved_satisfied_file)


class SatisfiedFileHitTest(SpellStateMixin, unittest.TestCase):
    def test_file_hit_satisfied_inside_spell(self):
        request = req()
        with patch.object(R, "_schedule_bench_flush",
                          lambda: None), \
                patch.object(R, "_resolved_peek_warm",
                             return_value=False):
            R._note_upgrade_attempt(
                R._upgrade_digest(request), 6 * 3600)
            R._note_prefetch_satisfied(request, file_hit=True)
            # No warm address, but the file hit + live spell
            # satisfies: no rewarm re-queue.
            self.assertTrue(R._prefetch_satisfied_warm(request))
            # A duration-variant spelling shares the spell.
            variant = req(dur=235505 + 40000)
            self.assertTrue(R._upgrade_spell_active(variant))
            self.assertTrue(R._prefetch_satisfied_warm(variant))
            # Spell expiry lets the next rewarm re-race.
            R._upgrade_attempts[R._upgrade_digest(request)] = (
                time.monotonic() - 7 * 3600, 6 * 3600)
            self.assertFalse(R._prefetch_satisfied_warm(request))

    def test_file_hit_without_spell_not_satisfied(self):
        request = req()
        with patch.object(R, "_resolved_peek_warm",
                          return_value=False):
            R._note_prefetch_satisfied(request, file_hit=True)
            self.assertFalse(R._prefetch_satisfied_warm(request))


class AlreadyCachedSpellTest(SpellStateMixin,
                           unittest.IsolatedAsyncioTestCase):
    async def test_below_desired_cached_inside_spell(self):
        request = req()
        calls = []

        async def fake_lookup(digest, quality, deadline=None,
                              skip_nas_better=False):
            calls.append(skip_nas_better)
            return ({"quality": "320k", "path": "/nonexistent"},
                    "local")

        with patch.object(R, "_lookup_file", fake_lookup), \
                patch.object(R, "_schedule_bench_flush",
                             lambda: None):
            self.assertFalse(await R._already_cached(request))
            self.assertIn(False, calls)
            calls.clear()
            R._note_upgrade_attempt(
                R._upgrade_digest(request), 6 * 3600)
            self.assertTrue(await R._already_cached(request))
            # Proven-absent: NAS better-pick skipped.
            self.assertTrue(calls)
            self.assertTrue(all(calls))


class SongCacheDesiredSkipTest(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.local = Path(self._tmpdir.name) / "cache"
        self.nas = Path(self._tmpdir.name) / "nas"
        self.local.mkdir(parents=True)
        self.nas.mkdir(parents=True)
        self._saved = (settings.song_cache_dir,
                       settings.song_cache_nas_dir)
        settings.song_cache_dir = str(self.local)
        settings.song_cache_nas_dir = str(self.nas)
        SC._invalidate_index()

    def tearDown(self):
        (settings.song_cache_dir,
         settings.song_cache_nas_dir) = self._saved
        SC._invalidate_index()
        self._tmpdir.cleanup()

    def _put(self, quality, ext):
        name = f"wy_1_{quality}_{'a' * 16}.{ext}"
        (self.local / name).write_bytes(b"fLaC" + b"\x00" * 1000)
        SC._invalidate_index()
        return name

    def test_desired_local_skips_nas_better_pick(self):
        self._put("flac", "flac")
        with patch.object(
                SC, "_nas_better_pick",
                side_effect=AssertionError("NAS stat paid")):
            hit = SC.lookup("a" * 16, "auto")
        self.assertEqual(hit[0]["quality"], "flac")
        self.assertEqual(hit[1], "local")

    def test_skip_flag_skips_below_desired(self):
        self._put("320k", "mp3")
        with patch.object(
                SC, "_nas_better_pick",
                side_effect=AssertionError("NAS stat paid")):
            hit = SC.lookup("a" * 16, "auto",
                            skip_nas_better=True)
        self.assertEqual(hit[0]["quality"], "320k")
        # Without the flag the better-pick still runs.
        with patch.object(SC, "_nas_better_pick",
                          return_value=None) as pick:
            SC.lookup("a" * 16, "auto")
        pick.assert_called()


class UpgradePersistenceTest(SpellStateMixin, unittest.TestCase):
    def test_spell_survives_snapshot_reload(self):
        request = req()
        with patch.object(R, "_schedule_bench_flush",
                          lambda: None):
            R._note_upgrade_attempt(
                R._upgrade_digest(request), 6 * 3600)
        payload = R._bench_snapshot()
        self.assertTrue(payload["upgrade"])
        cache_dir = Path(settings.song_cache_dir)
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / "resolve-bench.json").write_text(
            json.dumps(payload), encoding="utf-8")
        R._upgrade_attempts.clear()
        R._bench_loaded = False
        try:
            self.assertTrue(R._upgrade_spell_active(request))
        finally:
            R._bench_loaded = True


class MaintenanceTest(unittest.TestCase):
    def test_explicit_end_past_short_probe(self):
        tz = datetime.timezone(datetime.timedelta(hours=8))
        now = datetime.datetime(2026, 12, 28, 14, 0,
                                tzinfo=tz).timestamp()
        self.assertEqual(
            R._maintenance_bench_seconds(
                "维护中，预计2026-12-28 12:00恢复", now_wall=now),
            R.MAINTENANCE_PAST_PROBE_SECONDS)
        self.assertTrue(
            300 <= R.MAINTENANCE_PAST_PROBE_SECONDS <= 900)

    def test_date_only_no_hourly_knock(self):
        tz = datetime.timezone(datetime.timedelta(hours=8))
        now = datetime.datetime(2026, 12, 28, 14, 0,
                                tzinfo=tz).timestamp()
        # Tomorrow's date: bench to its end, capped at 24h --
        # not the 1h floor.
        seconds = R._maintenance_bench_seconds(
            "维护中，预计12月29日恢复", now_wall=now)
        self.assertGreater(seconds, 3600)
        self.assertLessEqual(seconds, 24 * 3600)
        # Today's date: until end of today (10h from 14:00).
        self.assertEqual(
            R._maintenance_bench_seconds(
                "维护中，预计12月28日恢复", now_wall=now),
            10 * 3600)
        # Past date: short probe.
        self.assertEqual(
            R._maintenance_bench_seconds(
                "维护中，预计2026-12-20恢复", now_wall=now),
            R.MAINTENANCE_PAST_PROBE_SECONDS)


class WinnerLogTest(SpellStateMixin,
                    unittest.IsolatedAsyncioTestCase):
    BODY = (200, {"hit_kind": "file", "source_name": "缓存",
                  "platform": "wy", "quality": "320k",
                  "attempts": [], "url": "https://x/a.mp3"})

    async def test_resolve_done_winner_fields(self):
        with patch.object(R, "_resolve_track_inner",
                          new=AsyncMock(return_value=self.BODY)):
            with self.assertLogs("imun.resolve",
                                 level="INFO") as logs:
                status, _body = await R._resolve_track(
                    req(), 1, log=True)
        self.assertEqual(status, 200)
        line = "\n".join(logs.output)
        self.assertIn("winner_source=缓存", line)
        self.assertIn("winner_platform=wy", line)
        self.assertIn("winner_quality=320k", line)

    async def test_prefetch_done_winner_fields(self):
        with patch.object(R, "_resolve_track",
                          new=AsyncMock(return_value=self.BODY)), \
                patch.object(R, "_resolved_peek_warm",
                             return_value=False), \
                patch.object(R, "_schedule_bench_flush",
                             lambda: None):
            R._note_upgrade_attempt(
                R._upgrade_digest(req()), 6 * 3600)
            with self.assertLogs("imun.resolve",
                                 level="INFO") as logs:
                await R._prefetch_one(req(), 1)
        line = "\n".join(logs.output)
        self.assertIn("prefetch done", line)
        self.assertIn("winner_platform=wy", line)
        self.assertIn("winner_quality=320k", line)
        # The file-hit 200 noted satisfied for the rewarm check.
        with patch.object(R, "_resolved_peek_warm",
                          return_value=False):
            self.assertTrue(R._prefetch_satisfied_warm(req()))


class CatalogLoginTest(unittest.TestCase):
    def test_feed_search_require_login_shelf_anonymous(self):
        from app import catalog
        from app.security import current_user, optional_user
        deps = {}
        for route in catalog.router.routes:
            calls = [d.call for d in
                     route.dependant.dependencies]
            deps[route.path] = calls
        for path in ("/v1/catalog/search/songs",
                     "/v1/catalog/radios/{remote_id}",
                     "/v1/catalog/modes/{mode_id}"):
            self.assertIn(current_user, deps[path], path)
        for path in ("/v1/catalog/playlists",
                     "/v1/catalog/playlists/{provider}/{remote_id}",
                     "/v1/catalog/radios",
                     "/v1/catalog/modes"):
            self.assertIn(optional_user, deps[path], path)
            self.assertNotIn(current_user, deps[path], path)


class RegistrationFailClosedTest(unittest.TestCase):
    def test_missing_or_corrupt_closed(self):
        from app.ops import sanitize_controls
        self.assertFalse(sanitize_controls(None).registration)
        self.assertFalse(sanitize_controls("garbage").registration)
        self.assertFalse(sanitize_controls({}).registration)
        self.assertFalse(sanitize_controls(
            {"per_minute": 120}).registration)
        self.assertFalse(sanitize_controls(
            {"registration": "maybe"}).registration)
        # Explicit stored true still opens (ANDed with env at
        # the call sites).
        self.assertTrue(sanitize_controls(
            {"registration": True}).registration)


class GraceCutPerTierTest(unittest.TestCase):
    def setUp(self):
        R._grace_cut_until.clear()
        R._grace_cut_streak.clear()
        R._bench_loaded = True

    def tearDown(self):
        R._grace_cut_until.clear()
        R._grace_cut_streak.clear()

    def candidate(self, token="flac"):
        cand = R._Candidate(
            {"id": 99, "name": "s", "script_hash": "h"},
            "kw", token, {}, 0)
        cand.called = True
        cand.called_at = time.monotonic() - 2.0
        return cand

    def test_low_delivery_does_not_clear_flac_streak(self):
        source = {"id": 99, "script_hash": "h"}
        with patch.object(R, "_schedule_bench_flush",
                          lambda: None), \
                patch.object(R, "_load_bench", lambda: None):
            for _ in range(R.GRACE_CUT_BENCH_THRESHOLD):
                R._note_grace_cut(self.candidate("flac"))
            self.assertTrue(
                R._grace_cut_benched(source, "kw", "flac"))
            # The working low tier is not benched by it.
            self.assertFalse(
                R._grace_cut_benched(source, "kw", "320k"))
            # A 320k delivery does not clear the flac bench.
            R._clear_grace_cut(source, "kw", "320k")
            self.assertTrue(
                R._grace_cut_benched(source, "kw", "flac"))
            # A flac delivery does.
            R._clear_grace_cut(source, "kw", "flac")
            self.assertFalse(
                R._grace_cut_benched(source, "kw", "flac"))


class FakeSuffixTest(unittest.TestCase):
    def test_flac_suffix_not_evidence(self):
        cand = R._Candidate(
            {"id": 3, "name": "s", "script_hash": "h"},
            "kw", "flac", {}, 0)
        self.assertTrue(R._demote_unconfirmed(
            cand, req(), "https://cdn.example/a.flac"))
        self.assertEqual(cand.token, "320k")

    def test_stamp_ignores_lossless_suffix(self):
        cand = R._Candidate(
            {"id": 3, "name": "s", "script_hash": "h"},
            "kw", "flac", {}, 0)
        R._stamp_probe_facts(
            cand, {"total": 1000, "content_type": ""},
            "https://cdn.example/a.flac")
        self.assertEqual(cand.ext, "")
        R._stamp_probe_facts(
            cand, {"total": 1000,
                   "content_type": "audio/flac"},
            "https://cdn.example/stream")
        self.assertEqual(cand.ext, "flac")

    def test_unplayable_suffixes(self):
        for suffix in ("ape", "wma", "wv", "dsf", "ogg"):
            self.assertTrue(R._unplayable_suffix(
                f"https://cdn.example/a.{suffix}?x=1"), suffix)
        self.assertFalse(R._unplayable_suffix(
            "https://cdn.example/a.flac"))


class CleanUrlPrivateTest(unittest.TestCase):
    def test_private_hosts_rejected(self):
        from app.schemas import clean_url
        for url in (
                "https://127.0.0.1/cover.jpg",
                "https://localhost/cover.jpg",
                "https://nas.local/cover.jpg",
                "https://192.168.9.2/cover.jpg",
                "https://10.0.0.5/cover.jpg",
                "https://172.16.0.1/cover.jpg",
                "https://[::1]/cover.jpg",
                "https://2130706433/cover.jpg",
                "https://0x7f000001/cover.jpg",
                "https://0177.0.0.1/cover.jpg",
                "https://169.254.1.1/cover.jpg"):
            self.assertEqual(clean_url(url), "", url)

    def test_public_hosts_kept(self):
        from app.schemas import clean_url
        self.assertEqual(
            clean_url("https://p1.music.126.net/a.jpg"),
            "https://p1.music.126.net/a.jpg")
        self.assertEqual(
            clean_url("https://8.8.8.8/a.jpg"),
            "https://8.8.8.8/a.jpg")


class RadiosModesFloorTest(unittest.IsolatedAsyncioTestCase):
    async def test_radios_partial_shell_degraded(self):
        from app import account_qishui
        from app.provider_qishui import QishuiCatalog

        def station(rid):
            return {"type": "radio", "resource_id": rid,
                    "style": {"title": f"电台{rid}",
                              "cover_url_list": [],
                              "link": "https://x/?flow_type=5"
                                      "&trigger_info=t"}}

        account_page = {"inner_block": [{"resources": [
            station("1"), station("2")]}]}
        anon_page = {"inner_block": [{"resources": [
            station("9")]}]}
        catalog = QishuiCatalog()
        catalog._read = AsyncMock(return_value=anon_page)
        with patch.object(account_qishui, "discover_mix",
                          new=AsyncMock(
                              return_value=account_page)):
            rows, degraded = await catalog.radios_with_status()
        # Fuller partial kept, but marked degraded (short TTL),
        # not pinned as a healthy shelf.
        self.assertEqual([r.id for r in rows], ["1", "2"])
        self.assertTrue(degraded)
        self.assertTrue(catalog.degraded_radios)

    async def test_modes_floor(self):
        from app.provider_qishui import QishuiCatalog

        def body(count):
            return {"feed_mode_block": [{"feed_mode": [
                {"text": f"场景{i}", "entity": {
                    "feed_scene_mode": {
                        "sub_queue_type": f"scene{i}",
                        "scene_mode_id": str(10 + i)}}}
                for i in range(count)]}]}

        catalog = QishuiCatalog()
        catalog._read = AsyncMock(return_value=body(2))
        _rows, degraded = await catalog.modes_with_status()
        self.assertTrue(degraded)
        catalog._read = AsyncMock(return_value=body(3))
        _rows, degraded = await catalog.modes_with_status()
        self.assertFalse(degraded)


class UpdateLoopStaleTest(unittest.TestCase):
    def test_running_round_timeout_reports_stale(self):
        saved = (SU._round_started_at, SU._active_round_kind,
                 SU._loop_heartbeat_at)
        try:
            SU._loop_heartbeat_at = time.monotonic()
            SU._set_active_round("timer")
            SU._round_started_at = (
                time.monotonic() - SU.ROUND_STALE_SECONDS - 60)
            SU._check_lock.acquire()
            try:
                info = SU.update_observability()
            finally:
                SU._check_lock.release()
            self.assertTrue(info["running"])
            self.assertTrue(info["loop_stale"])
            self.assertGreater(info["running_seconds"],
                               SU.ROUND_STALE_SECONDS)
        finally:
            (SU._round_started_at, SU._active_round_kind,
             SU._loop_heartbeat_at) = saved


class StateSaveMergeTest(unittest.TestCase):
    def test_save_merges_external_writer(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "state.json")
            with open(path, "w") as fh:
                json.dump({"sources": {
                    "1": {"last_check_at": 100}}}, fh)
            with patch.object(SU.audio_sources,
                              "update_state_path",
                              return_value=path):
                SU._state_cache = None
                SU._state_cache_path = None
                SU._state_cache_stamp = None
                with SU._state_lock:
                    state = SU._load_state_locked()
                    # Our mutation: a newer entry 3.
                    state["sources"]["3"] = {
                        "last_check_at": 300}
                    # Overlapping process writes meanwhile:
                    # entry 1 newer than ours, plus entry 2.
                    with open(path, "w") as fh:
                        json.dump({"sources": {
                            "1": {"last_check_at": 200},
                            "2": {"last_check_at": 200}}}, fh)
                    SU._save_state_locked()
                with open(path) as fh:
                    saved = json.load(fh)["sources"]
                self.assertEqual(
                    saved["1"]["last_check_at"], 200)
                self.assertIn("2", saved)
                self.assertIn("3", saved)
                SU._state_cache = None
                SU._state_cache_path = None
                SU._state_cache_stamp = None


class HttpSurfaceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from fastapi.testclient import TestClient
        from app.db import init_db
        from app.main import app
        init_db()
        cls.public = TestClient(app, raise_server_exceptions=False)
        cls.local = TestClient(
            app, raise_server_exceptions=False,
            client=("127.0.0.1", 50000))

    def test_healthz_public_basic_local_detailed(self):
        body = self.public.get("/healthz").json()
        self.assertEqual(set(body),
                         {"ok", "service", "database"})
        self.assertTrue(body["ok"])
        detailed = self.local.get("/healthz").json()
        self.assertIn("disk_free_bytes", detailed)
        self.assertIn("platforms", detailed)

    def test_feed_search_anonymous_401_shelf_open(self):
        for path in ("/v1/catalog/search/songs?q=x",
                     "/v1/catalog/modes/familiar",
                     "/v1/catalog/radios/123"):
            self.assertEqual(
                self.public.get(path).status_code, 401, path)
        # Shelf list stays anonymous read-only (may 502 on the
        # dead upstream in this sandbox, never 401).
        self.assertNotEqual(
            self.public.get(
                "/v1/catalog/playlists?provider=netease"
            ).status_code, 401)

    def test_delete_song_of_deleted_playlist_204(self):
        r = self.public.post("/v1/auth/register", json={
            "email": "dig7@example.com",
            "password": "password1234",
            "display_name": "dig7"})
        self.assertEqual(r.status_code, 200, r.text)
        auth = {"Authorization":
                "Bearer " + r.json()["access_token"]}
        r = self.public.delete(
            "/v1/me/playlists/999999/songs"
            "?provider=netease&remote_id=123", headers=auth)
        self.assertEqual(r.status_code, 204, r.text)


if __name__ == "__main__":
    unittest.main()
