"""Round 5 deep audit passes 31-40 regressions.

31 playlist identity-map recheck / with-song dedupe / favorite
merge clearing; 32 token jti / revocation grace / idempotent
logout; 33 rate-limit buckets / signed cache lifetime; 34 backup
mtime rotation / admin reset optimistic lock / settings adoption
ordering / platform pair no-op; 35 repo-list matching / probe
media unknown size / redirect header whitelist / reprobe label /
pending probe capacity; 36 health window / overview error merge /
404-405 noise / by-source p50; 37 extra=forbid / settings type
message / 413 message; 38 remote_id length / script envelope /
config caps / reorder cap; 39 prune lock / admin renewal /
probe persist race / song-cache usage generation / repo
single-flight; 40 DNS timeout / client retry budget / console
abort margins / script timeout cap stated.
"""
import asyncio
import os
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def memory_session(*tables):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from app.db import Base
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False},
        poolclass=StaticPool)
    Base.metadata.create_all(
        engine, tables=[t.__table__ for t in tables])
    return sessionmaker(bind=engine)


class SchemaConfigTest(unittest.TestCase):
    def test_remote_id_overlong_rejected_not_truncated(self):
        from pydantic import ValidationError
        from app.schemas import FavoriteCreate
        base = dict(provider="netease", kind="song", title="x")
        with self.assertRaises(ValidationError):
            FavoriteCreate(remote_id="a" * 257, **base)
        ok = FavoriteCreate(remote_id="a" * 256, **base)
        self.assertEqual(len(ok.remote_id), 256)

    def test_extra_fields_forbidden(self):
        from pydantic import ValidationError
        from app.main import SongCreate
        from app.schemas import Credentials, LoginCredentials
        song = dict(id="1", provider="netease", kind="song", title="x")
        with self.assertRaises(ValidationError):
            SongCreate(duraton_ms=5, **song)
        creds = {"email": "a@example.com", "password": "x" * 12}
        with self.assertRaises(ValidationError):
            Credentials(passwrod="y" * 12, **creds)
        with self.assertRaises(ValidationError):
            LoginCredentials(extra_field=1, **creds)

    def test_config_caps_and_script_envelope(self):
        from pydantic import ValidationError
        from app.config import Settings
        self.assertEqual(Settings().script_body_limit_bytes,
                         16 * 1024 * 1024)
        for kwargs in ({"body_limit_bytes": 10 ** 9},
                       {"script_body_limit_bytes": 10 ** 9},
                       {"max_songs_per_playlist": 10 ** 6},
                       {"max_favorites_per_user": 10 ** 9},
                       {"song_cache_max_bytes": 10 ** 18}):
            with self.assertRaises(ValidationError):
                Settings(**kwargs)

    def test_reorder_cap_follows_playlist_cap(self):
        from pydantic import ValidationError
        from app.config import settings
        from app.main import PlaylistOrder
        pairs = [("netease", str(i)) for i in range(3)]
        with patch.object(settings, "max_songs_per_playlist", 2):
            with self.assertRaises(ValidationError):
                PlaylistOrder(songs=pairs)
        self.assertEqual(len(PlaylistOrder(songs=pairs).songs), 3)

    def test_413_message_states_real_limit(self):
        from app.main import _BodyLimit
        for limit, shown in ((1500, "1.46484 KB"),
                             (16 * 1024 * 1024, "16 MB"),
                             (512, "512 字节")):
            sent = []

            async def send(message):
                sent.append(message)
            asyncio.run(_BodyLimit._reject(send, limit, "/x"))
            self.assertIn(shown, sent[1]["body"].decode())

    def test_signed_cache_lifetime(self):
        from app import song_cache
        self.assertEqual(song_cache.SIGN_SECONDS, 3600)


class AudioSourcesTest(unittest.TestCase):
    def test_pending_probe_capacity_refuses_explicitly(self):
        from app import audio_sources
        saved = dict(audio_sources._pending_probes)
        try:
            audio_sources._pending_probes.clear()
            for i in range(32):
                audio_sources._pending_probes[f"t{i}"] = {
                    "expires": time.monotonic() + 600}
            with self.assertRaises(audio_sources.ScriptError) as ctx:
                audio_sources.create_pending_probe(
                    "/* @name x */ musicUrl", "x", "1", "")
            self.assertEqual(ctx.exception.status, 429)
            self.assertEqual(len(audio_sources._pending_probes), 32)
        finally:
            audio_sources._pending_probes.clear()
            audio_sources._pending_probes.update(saved)

    def test_dns_timeout_frees_caller(self):
        import socket
        from app import audio_sources
        audio_sources._dns_cache.clear()
        audio_sources._dns_failures.clear()

        def slow(host, *args):
            time.sleep(2)
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "",
                     ("93.184.216.34", 0))]
        with patch.object(socket, "getaddrinfo", slow), \
                patch.object(audio_sources, "_DNS_TIMEOUT_SECONDS", 0.2):
            started = time.monotonic()
            with self.assertRaises(OSError):
                audio_sources._resolve_host("slow.example")
            self.assertLess(time.monotonic() - started, 1.5)
            # Failure is cached: the repeat is immediate.
            started = time.monotonic()
            with self.assertRaises(OSError):
                audio_sources._resolve_host("slow.example")
            self.assertLess(time.monotonic() - started, 0.5)
        audio_sources._dns_failures.clear()

    def test_redirect_whitelist_drops_custom_secrets(self):
        from app import audio_sources
        seen = []

        class Response:
            def __init__(self, status, headers, body=b"ok"):
                self.status_code = status
                self.headers = headers
                self._body = body

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def iter_bytes(self, size):
                yield self._body

        class Client:
            def stream(self, method, url, headers=None, content=None,
                       timeout=None):
                seen.append(dict(headers or {}))
                if len(seen) == 1:
                    return Response(302, {
                        "location": "https://other.example/x"})
                return Response(200, {})

        with patch.object(audio_sources, "_probe_http_client",
                          lambda timeout=None: Client()), \
                patch.object(audio_sources, "validate_public_url",
                             lambda url: url):
            audio_sources.fetch_public(
                "https://api.example/x",
                headers={"Authorization": "Bearer s", "X-Api-Key": "k",
                         "X-Sign": "s", "Accept": "application/json",
                         "User-Agent": "ua", "Referer": "https://a/?t=1"})
        second = {k.lower() for k in seen[1]}
        self.assertEqual(second, {"accept", "user-agent"})

    def test_probe_media_unknown_size(self):
        from app import audio_sources
        head = b"fLaC" + b"\x00" * 100
        calls = []

        def fake_fetch(url, method="GET", headers=None, body=None,
                       max_bytes=0, timeout=None, https_only=False):
            calls.append(method)
            if method == "HEAD":
                return {"status": 200, "url": url, "truncated": False,
                        "headers": calls_head_headers, "body": b""}
            return {"status": status, "url": url,
                    "truncated": truncated,
                    "headers": get_headers, "body": head}

        # Chunked 200, no length, tiny body read to the end:
        # the body is the whole file, a placeholder.
        status, truncated = 200, False
        get_headers = {"content-type": "audio/flac"}
        calls_head_headers = {}
        with patch.object(audio_sources, "fetch_public", fake_fetch):
            verdict = audio_sources.probe_media(
                "https://cdn.example/x.flac", 240000)
        self.assertFalse(verdict["ok"])
        self.assertEqual(verdict["kind"], "placeholder")

        # 206 with content-range */*, HEAD declares a real size.
        status, truncated = 206, False
        get_headers = {"content-type": "audio/flac",
                       "content-range": "bytes 0-41/*"}
        calls_head_headers = {"content-length": "10000000"}
        with patch.object(audio_sources, "fetch_public", fake_fetch):
            verdict = audio_sources.probe_media(
                "https://cdn.example/x.flac", 240000)
        self.assertTrue(verdict["ok"], verdict)
        self.assertEqual(verdict["total"], 10000000)

        # Still unknown after HEAD: unverified, not playable.
        calls_head_headers = {}
        with patch.object(audio_sources, "fetch_public", fake_fetch):
            verdict = audio_sources.probe_media(
                "https://cdn.example/x.flac", 240000)
        self.assertFalse(verdict["ok"])
        self.assertEqual(verdict["kind"], "unverified")

    def test_script_timeout_cap_is_stated(self):
        from app import audio_sources

        def fake_fetch(url, method="GET", headers=None, body=None,
                       max_bytes=0, timeout=None, https_only=False):
            return {"status": 200, "url": url, "truncated": False,
                    "headers": {}, "body": b"{}"}
        with patch.object(audio_sources, "fetch_public", fake_fetch):
            result = audio_sources.probe_request(
                "https://cdn.example/api", "GET", {}, None, None,
                timeout_ms=120000)
        self.assertTrue(result["timeout_capped"])
        self.assertEqual(result["timeout_cap_ms"], 30000)

    def test_repo_single_flight(self):
        from app import audio_sources
        audio_sources._repo_cache.clear()
        calls = []

        def slow_tree(repo):
            calls.append(repo)
            time.sleep(0.2)
            return "main", []
        with patch.object(audio_sources, "fetch_repo_tree", slow_tree):
            threads = [threading.Thread(
                target=audio_sources.repo_source_list,
                args=("owner/repo",)) for _ in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual(len(calls), 1)

        audio_sources._repo_cache.clear()
        calls.clear()

        def failing_tree(repo):
            calls.append(repo)
            time.sleep(0.2)
            raise audio_sources.ScriptError("boom", status=502)
        with patch.object(audio_sources, "fetch_repo_tree", failing_tree):
            errors = []

            def attempt():
                try:
                    audio_sources.repo_source_list("owner/repo")
                except audio_sources.ScriptError as exc:
                    errors.append(str(exc))
            threads = [threading.Thread(target=attempt)
                       for _ in range(3)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            # Concurrent waiters share the leader's failure...
            self.assertEqual(len(calls), 1)
            self.assertEqual(errors, ["boom"] * 3)
            # ...but failures are not cached: a later click retries.
            with self.assertRaises(audio_sources.ScriptError):
                audio_sources.repo_source_list("owner/repo")
            self.assertEqual(len(calls), 2)
        audio_sources._repo_cache.clear()


class AdminHelpersTest(unittest.TestCase):
    def test_backups_sorted_by_mtime(self):
        from app import admin
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "backups"
            folder.mkdir()
            old_name = folder / "imun-20200101-000000-aaaaaa.db"
            new_name = folder / "imun-20260101-000000-bbbbbb.db"
            old_name.write_bytes(b"x")
            new_name.write_bytes(b"yy")
            os.utime(old_name, (2000000000, 2000000000))
            os.utime(new_name, (1000000000, 1000000000))
            fake_engine = SimpleNamespace(url=SimpleNamespace(
                database=str(Path(tmp) / "imun.db")))
            with patch.object(admin, "engine", fake_engine):
                _, files = admin.backups()
            self.assertEqual(files[0]["name"], old_name.name)

    def test_repo_existing_row_matching(self):
        from app.admin import _repo_existing_row
        rows = [SimpleNamespace(name="非常刀", source_url=""),
                SimpleNamespace(name="fish_music", source_url=""),
                SimpleNamespace(
                    name="other",
                    source_url="https://raw.githubusercontent.com/o/r/main/knife/1.0.js")]
        self.assertIsNone(_repo_existing_row(rows, {"name": "刀"}))
        self.assertIsNone(_repo_existing_row(rows, {"name": "a"}))
        self.assertIs(_repo_existing_row(rows, {"name": "fish"}), rows[1])
        self.assertIs(_repo_existing_row(rows, {"name": "knife"}), rows[2])
        self.assertIs(
            _repo_existing_row(rows, {"name": "非常刀"}), rows[0])

    def test_song_cache_usage_stale_scan_does_not_overwrite(self):
        from app import admin
        admin._song_cache_usage_cache.update(
            key=None, at=0.0, value=None, seq=0, next_seq=0)
        release = threading.Event()
        entered = threading.Event()
        calls = []

        def scan(path):
            calls.append(path)
            if len(calls) == 1:
                entered.set()
                release.wait(5)
                return {"configured": True, "available": True,
                        "files": 1, "bytes": 1, "partial_files": 0,
                        "partial_bytes": 0}
            return {"configured": True, "available": True,
                    "files": 2, "bytes": 2, "partial_files": 0,
                    "partial_bytes": 0}

        results = {}
        with patch.object(admin, "_scan_song_cache_dir", scan):
            stale = threading.Thread(
                target=lambda: results.update(
                    stale=admin.song_cache_usage(refresh=True)))
            stale.start()
            self.assertTrue(entered.wait(5))
            fresh = admin.song_cache_usage(refresh=True)
            release.set()
            stale.join(5)
        self.assertEqual(fresh["local"]["files"], 2)
        self.assertEqual(results["stale"]["local"]["files"], 2)
        self.assertEqual(
            admin._song_cache_usage_cache["value"]["local"]["files"], 2)

    def test_settings_validation_before_adoption(self):
        from fastapi import HTTPException
        from app import admin
        from app.ops import Audit, Controls, OptionStore, runtime
        factory = memory_session(OptionStore, Audit)
        saved_controls, saved_version = runtime.controls, runtime.version
        try:
            with factory() as db:
                stored = Controls(shelf_seconds=400)
                db.add(OptionStore(id=1, value=stored.model_dump()))
                db.commit()
                runtime.controls = Controls(shelf_seconds=300)
                version = runtime.version
                # Type error: no adoption side effects.
                with self.assertRaises(HTTPException) as ctx:
                    admin._save_settings(SimpleNamespace(
                        changes={"shelf_seconds": "400"},
                        expected={"shelf_seconds": 400}), db)
                self.assertIn("类型不正确", ctx.exception.detail)
                self.assertEqual(runtime.controls.shelf_seconds, 300)
                self.assertEqual(runtime.version, version)
                # Range error message.
                with self.assertRaises(HTTPException) as ctx:
                    admin._save_settings(SimpleNamespace(
                        changes={"shelf_seconds": 10},
                        expected={"shelf_seconds": 400}), db)
                self.assertIn("超出允许范围", ctx.exception.detail)
                self.assertEqual(runtime.controls.shelf_seconds, 300)
                # Single-key platform no-op still needs the pair.
                with self.assertRaises(HTTPException) as ctx:
                    admin._save_settings(SimpleNamespace(
                        changes={"netease": True},
                        expected={"netease": True}), db)
                self.assertIn("请同时提交", ctx.exception.detail)
                self.assertEqual(runtime.controls.shelf_seconds, 300)
                # Valid save adopts then applies.
                result = admin._save_settings(SimpleNamespace(
                    changes={"shelf_seconds": 401},
                    expected={"shelf_seconds": 400}), db)
                self.assertEqual(result["shelf_seconds"], 401)
                self.assertEqual(runtime.controls.shelf_seconds, 401)
        finally:
            runtime.controls, runtime.version = saved_controls, saved_version

    def test_overview_errors_merged_and_noise_filtered(self):
        from app import admin
        from app.db import Favorite, User
        from app.ops import Audit, Traffic
        factory = memory_session(User, Favorite, Traffic, Audit)
        with factory() as db:
            db.add(Traffic(day="2026-12-18", total=10, errors=3,
                           failures={"500 /v1/x": [2, 100],
                                     "404 /v1/*": [9, 200]}))
            db.add(Traffic(day="2026-12-19", total=10, errors=1,
                           failures={"500 /v1/x": [1, 300],
                                     "405 /v1/x": [4, 400]}))
            db.commit()
            with patch.object(admin, "backups", lambda: (None, [])):
                info = admin.overview(db)
        routes = [e for e in info["errors"] if e["route"] == "500 /v1/x"]
        self.assertEqual(len(routes), 1)
        self.assertEqual(routes[0]["count"], 3)
        self.assertFalse(any(e["route"].startswith(("404", "405"))
                             for e in info["errors"]))

    def test_traffic_count_excludes_404_405(self):
        from app.ops import ServiceState
        state = ServiceState()
        request = SimpleNamespace(scope={"route": SimpleNamespace(
            path="/v1/x")})
        state.count(request, 404)
        state.count(request, 405)
        state.count(request, 500)
        row = list(state.pending.values())[0]
        self.assertEqual(row["total"], 3)
        self.assertEqual(row["errors"], 1)
        self.assertEqual(list(row["failures"]), ["500 /v1/x"])

    def test_prune_sessions_waits_for_auth_lock(self):
        from app import ops
        from app.ops import AdminSession, ServiceState, TokenSession
        factory = memory_session(AdminSession, TokenSession)
        with factory() as db:
            db.add(TokenSession(digest="a" * 64, chain="c", user_id=1,
                                origin=0, expires=9999999999,
                                revoked=True))
            db.commit()
        state = ServiceState()
        state.revoked_tokens = {"b" * 64}
        done = threading.Event()

        def prune():
            state.prune_sessions()
            done.set()
        with patch.object(ops, "SessionLocal", factory):
            with ops.AUTH_WRITE_LOCK:
                thread = threading.Thread(target=prune)
                thread.start()
                self.assertFalse(done.wait(0.3))
            thread.join(5)
        self.assertTrue(done.is_set())
        self.assertEqual(state.revoked_tokens, {"a" * 64})

    def test_admin_renewal_and_deleted_session(self):
        from fastapi import HTTPException
        from app import admin_auth
        from app.ops import AdminSession
        factory = memory_session(AdminSession)
        token = secrets.token_urlsafe(24)
        request = SimpleNamespace(
            method="GET",
            cookies={admin_auth.COOKIE: token},
            headers={}, scope={})
        response = SimpleNamespace(
            set_cookie=lambda *a, **k: None,
            delete_cookie=lambda *a, **k: None)
        with factory() as db:
            db.add(AdminSession(
                digest=admin_auth.digest(token),
                expires=int(time.time()) + 60))
            db.commit()
            record = admin_auth.admin_only(request, response, db)
            self.assertGreater(record.expires, time.time() + 3600)
            # Deleted under us: 401, never a stale-data 500.
            db.query(AdminSession).delete()
            db.commit()
            with self.assertRaises(HTTPException) as ctx:
                admin_auth.admin_only(request, response, db)
            self.assertEqual(ctx.exception.status_code, 401)
            # Logout is idempotent without a session.
            request.method = "POST"
            request.headers = {"x-imun-console": "1",
                               "content-type": "application/json"}
            self.assertEqual(
                admin_auth.logout(request, response, db), {"ok": True})
            self.assertEqual(
                admin_auth.logout(request, response, db), {"ok": True})

    def test_probe_persist_rechecks_version(self):
        from fastapi import HTTPException
        from app import admin
        from app.db import AudioSource
        from app.ops import Audit, ProbeRecord, runtime
        factory = memory_session(ProbeRecord, Audit)
        saved_version = runtime.version
        saved_checks = dict(runtime.checks)

        class Adapter:
            async def playlists(self, limit):
                runtime.version += 1  # settings save lands mid-probe
                return []
        try:
            with factory() as db, \
                    patch.object(admin.catalog, "backend",
                                 lambda name: Adapter()), \
                    patch("app.db.SessionLocal", factory):
                with self.assertRaises(HTTPException) as ctx:
                    asyncio.run(admin.probe("netease", db))
                self.assertEqual(ctx.exception.status_code, 409)
            with factory() as db:
                self.assertIsNone(db.get(ProbeRecord, "netease"))
        finally:
            runtime.version = saved_version
            runtime.checks = saved_checks

    def test_reprobe_failure_does_not_write_label(self):
        from datetime import datetime, timedelta
        from app import admin, audio_sources
        from app.db import AudioSource
        from app.ops import Audit
        factory = memory_session(AudioSource, Audit)
        script = "/* @name src @version 1 */ musicUrl inited"
        caps = audio_sources.encode_capabilities(
            {"wy": {"actions": ["musicUrl"], "qualitys": ["128k"]}})
        stamp = datetime.utcnow() - timedelta(days=1)
        with factory() as db:
            source = AudioSource(name="src", script=script, version="1",
                                 enabled=True, capabilities=caps,
                                 created_at=stamp, updated_at=stamp)
            db.add(source)
            db.commit()
            source_id = source.id
            token = audio_sources.create_pending_probe(
                script, "src", "1", "", source_id=source_id)
            result = admin.confirm_audio_source_probe(
                admin.AudioSourceProbeConfirm(
                    token=token, status="failed",
                    capabilities={"tx": {"actions": ["musicUrl"],
                                         "qualitys": ["flac"]}}), db)
            self.assertEqual(result["capabilities"],
                             audio_sources.decode_capabilities(caps))
            row = db.get(AudioSource, source_id, populate_existing=True)
            self.assertEqual(row.updated_at, stamp)


class PlaybackLogsTest(unittest.TestCase):
    def test_window_grouping_and_p50(self):
        from app import playback_logs
        from app.db import PlaybackLog
        factory = memory_session(PlaybackLog)
        with factory() as db:
            # Old verdict rows, then a flood of non-verdict rows:
            # health must describe the same newest-5 window as
            # recent(), not reach back past the flood.
            for i in range(3):
                db.add(PlaybackLog(
                    user_id=1, title=f"old{i}", artist="a",
                    platform="wy", source_name="src",
                    source_managed_id=7, result="success",
                    reason="", duration_ms=100))
            for i in range(5):
                db.add(PlaybackLog(
                    user_id=1, title=f"hit{i}", artist="a",
                    platform="wy", source_name="src",
                    source_managed_id=7, result="success",
                    reason="缓存命中", duration_ms=1))
            db.commit()
            with patch.object(playback_logs, "MAX_ROWS", 5):
                data = playback_logs.recent(db, 1)
            self.assertEqual(data["total"], 5)
            self.assertEqual(data["attempt_total"], 0)

    def test_by_source_renamed_and_median(self):
        from app import playback_logs
        from app.db import PlaybackLog
        factory = memory_session(PlaybackLog)
        with factory() as db:
            for name, ms in (("old-name", 100), ("new-name", 200)):
                db.add(PlaybackLog(
                    user_id=1, title="t" + name, artist="a",
                    platform="wy", source_name=name,
                    source_managed_id=7, result="success",
                    reason="", duration_ms=ms))
            db.commit()
            data = playback_logs.recent(db, 1)
        self.assertEqual(len(data["by_source"]), 1)
        entry = data["by_source"][0]
        self.assertEqual(entry["source_name"], "new-name")
        self.assertEqual(entry["success"], 2)
        self.assertEqual(entry["success_p50_ms"], 150)


class ClientStaticTest(unittest.TestCase):
    def test_retry_budget_and_abort_margins(self):
        root = Path(__file__).resolve().parents[2]
        swift = (root / "Sources/Coda/Core/API/ImunServerAPI.swift"
                 ).read_text()
        self.assertIn("deadline: Date? = nil", swift)
        self.assertIn("deadline.timeIntervalSinceNow > 3", swift)
        console = (root / "server/app/web/app.js").read_text()
        self.assertIn("audio-sources/repo-list'?50000", console)
        self.assertIn("audio-sources/probe-request'?45000", console)
        self.assertIn("backup'?120000", console)


class IntegrationTest(unittest.TestCase):
    def test_isolated_integration(self):
        with tempfile.TemporaryDirectory() as root:
            env = {**os.environ,
                   "DATABASE_URL": f"sqlite:///{root}/test.db",
                   "JWT_SECRET": secrets.token_urlsafe(44),
                   "TEST_R5_DIR": root}
            subprocess.run(
                [sys.executable, "-B", str(Path(__file__).resolve())],
                check=True, cwd=Path(__file__).resolve().parents[1],
                env=env)


def exercise():
    import json
    from datetime import datetime, timedelta, timezone
    import jwt as pyjwt
    from fastapi import HTTPException
    from fastapi.testclient import TestClient
    from app import admin_auth
    from app.config import settings, secret_value
    from app.db import Favorite, Playlist, SessionLocal, User
    from app.main import _fresh_playlist, _token_claims, app
    from app.ops import Operator, TokenSession, runtime
    from app.security import account_binding

    pw = secrets.token_urlsafe(20)
    account = {"email": "r5@example.com", "password": pw}
    with TestClient(app, base_url="https://testserver") as c:
        from app.ops import runtime as _rt7; _rt7.controls.registration = True  # round7 fail-closed
        # Rate-limit buckets: healthz / console GET / password change.
        buckets = []
        real_allowed = runtime.allowed
        runtime.allowed = lambda key, limit: buckets.append(key[0]) or True
        try:
            assert c.get("/healthz").status_code == 200
            assert c.get("/admin/").status_code == 200
        finally:
            runtime.allowed = real_allowed
        assert buckets == ["healthz", "console-get"], buckets

        registered = c.post("/v1/auth/register", json=account)
        assert registered.status_code == 200, registered.text
        # Extra field on credentials is a 422, not silently ignored.
        assert c.post("/v1/auth/login",
                      json={**account, "passwrod": pw}).status_code == 422
        # Two logins in the same second mint distinct tokens (jti).
        one = c.post("/v1/auth/login", json=account).json()
        two = c.post("/v1/auth/login", json=account).json()
        assert one["access_token"] != two["access_token"]
        auth_one = {"Authorization": "Bearer " + one["access_token"]}
        auth_two = {"Authorization": "Bearer " + two["access_token"]}
        claims = _token_claims(one["access_token"])
        assert claims.get("jti")
        with SessionLocal() as db:
            row = db.query(TokenSession).filter_by(
                user_id=one["user_id"]).order_by(
                TokenSession.origin.desc()).first()
            # Revocation row outlives the JWT by a day of grace.
            assert row.expires >= claims["exp"] + 80000, row.expires
        # Logout one device: the other stays in; repeat is ok.
        assert c.post("/v1/auth/logout", headers=auth_one,
                      json={}).status_code == 200
        assert c.post("/v1/auth/logout", headers=auth_one,
                      json={}).status_code == 200
        assert c.get("/v1/me/favorites", headers=auth_one).status_code == 401
        assert c.get("/v1/me/favorites", headers=auth_two).status_code == 200
        # Forged logout token still 401.
        assert c.post("/v1/auth/logout", json={},
                      headers={"Authorization": "Bearer junk"}
                      ).status_code == 401
        # Pre-jti token (old issuance shape) still verifies.
        with SessionLocal() as db:
            user = db.get(User, one["user_id"])
            now = datetime.now(timezone.utc)
            legacy = pyjwt.encode(
                {"sub": str(user.id), "iss": settings.jwt_issuer,
                 "iat": now, "account": account_binding(user),
                 "exp": now + timedelta(days=1)},
                secret_value(settings.jwt_secret), algorithm="HS256")
        assert c.get("/v1/me/favorites", headers={
            "Authorization": "Bearer " + legacy}).status_code == 200
        auth = auth_two

        # Password change rides the auth bucket.
        buckets.clear()
        runtime.allowed = lambda key, limit: buckets.append(key[0]) or True
        try:
            c.post("/v1/me/password", headers=auth, json={
                "current": "wrong-password", "password": "x" * 12})
        finally:
            runtime.allowed = real_allowed
        assert buckets == ["auth"], buckets

        # Favorite merge: unknown keys pruned, empty clears.
        favorite = {"provider": "netease", "kind": "song",
                    "remote_id": "42", "title": "歌",
                    "metadata": {"artist": "甲", "album": "乙"}}
        assert c.post("/v1/me/favorites", headers=auth,
                      json=favorite).status_code == 200
        with SessionLocal() as db:
            row = db.query(Favorite).first()
            payload = json.loads(row.payload)
            payload["legacy_unknown"] = "zzz"
            row.payload = json.dumps(payload)
            db.commit()
        merged = c.post("/v1/me/favorites", headers=auth, json={
            **favorite, "metadata": {"artist": ""}}).json()
        assert merged["payload"] == {"album": "乙"}, merged

        # with-song same-title dedupe does not swallow the song.
        song1 = {"id": "1", "provider": "netease", "kind": "song",
                 "title": "一"}
        song2 = {"id": "2", "provider": "netease", "kind": "song",
                 "title": "二"}
        first = c.post("/v1/me/playlists/with-song", headers=auth,
                       json={"title": "通勤", "song": song1}).json()
        second = c.post("/v1/me/playlists/with-song", headers=auth,
                        json={"title": "通勤", "song": song2}).json()
        assert second["id"] == first["id"]
        songs = c.get(f"/v1/me/playlists/{first['id']}/songs",
                      headers=auth).json()
        assert [s["id"] for s in songs] == ["1", "2"], songs
        # Overlong remote id is a 422 everywhere.
        assert c.post(f"/v1/me/playlists/{first['id']}/songs",
                      headers=auth,
                      json={**song1, "id": "a" * 257}).status_code == 422

        # Identity map: a session that already loaded the playlist
        # must see a concurrent delete as 404, not commit a 500.
        with SessionLocal() as stale, SessionLocal() as other:
            loaded = stale.get(Playlist, first["id"])
            assert loaded is not None
            other.delete(other.get(Playlist, first["id"]))
            other.commit()
            try:
                _fresh_playlist(stale, first["id"])
                raise AssertionError("deleted playlist still visible")
            except HTTPException as exc:
                assert exc.status_code == 404
        assert c.patch(f"/v1/me/playlists/{first['id']}", headers=auth,
                       json={"title": "新名"}).status_code == 404

        # Admin reset optimistic lock.
        code = secrets.token_urlsafe(24)
        admin_pw = secrets.token_urlsafe(20)
        headers = {"X-Imun-Console": "1", "Origin": "https://testserver"}
        with SessionLocal() as db:
            db.add(Operator(
                id=1, password_hash="",
                activation_digest=admin_auth.digest(code),
                valid_until=int(time.time()) + 600))
            db.commit()
        assert c.post("/admin/api/activate", headers=headers, json={
            "code": code, "password": admin_pw}).status_code == 200
        users = c.get("/admin/api/users").json()["items"]
        version = users[0]["password_version"]
        uid = users[0]["id"]
        reset_pw = secrets.token_urlsafe(20)
        assert c.post(f"/admin/api/users/{uid}/password",
                      headers=headers, json={
                          "password": reset_pw,
                          "expected_password_version": "stale"}
                      ).status_code == 409
        assert c.post(f"/admin/api/users/{uid}/password",
                      headers=headers, json={
                          "password": reset_pw,
                          "expected_password_version": version}
                      ).status_code == 200
        # Replaying the same expected version now conflicts.
        assert c.post(f"/admin/api/users/{uid}/password",
                      headers=headers, json={
                          "password": secrets.token_urlsafe(20),
                          "expected_password_version": version}
                      ).status_code == 409
        assert c.post("/v1/auth/login", json={
            "email": account["email"], "password": reset_pw}
        ).status_code == 200
    print("r5 31-40 integration OK")


if __name__ == "__main__" and "TEST_R5_DIR" in os.environ:
    exercise()
elif __name__ == "__main__":
    unittest.main()
