"""Deep audit passes 46-48 regressions.

46 leak ceilings (index/session tables), 47 healthz true health +
log throttling, 48 upstream malformed shapes per provider.
DB-touching checks run in an isolated subprocess like
test_hardening_c; pure parser checks run in-process.
"""
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import unittest


class MalformedShapeTests(unittest.TestCase):
    def test_unwrap_non_dict(self):
        from app.provider_qishui_data import unwrap
        self.assertEqual(unwrap([1, 2]), {})
        self.assertEqual(unwrap("x"), {})
        self.assertEqual(unwrap(None), {})
        self.assertEqual(unwrap({"data": {"a": 1}}), {"a": 1})
        self.assertEqual(unwrap({"data": [1]}), {"data": [1]})

    def test_bounded_int_and_string_caps(self):
        from app.provider_base import bounded_int, string
        self.assertEqual(bounded_int(1e308), 10 ** 15)
        self.assertEqual(bounded_int(float("inf")), 0)
        self.assertEqual(bounded_int(-3), 0)
        self.assertEqual(len(string("x" * 100000)), 4096)
        self.assertEqual(string({"a": 1}), "")

    def test_catalog_item_truncation(self):
        from app.schemas import CatalogDetail, CatalogItem
        item = CatalogItem(
            id="1" * 1000, provider="netease", kind="song",
            title="x" * 100000, subtitle="y" * 5000,
            metadata={"a": "z" * 5000}, duration_ms=10 ** 30,
            play_count=-5)
        self.assertEqual(
            (len(item.id), len(item.title), len(item.subtitle),
             len(item.metadata["a"]), item.duration_ms, item.play_count),
            (256, 512, 1024, 1024, 10 ** 15, 0))
        detail = CatalogDetail(
            id="2", provider="qishui", title="t" * 9999,
            track_count=10 ** 20, cover_url="javascript:x")
        self.assertEqual(
            (len(detail.title), detail.track_count, detail.cover_url),
            (512, 10 ** 15, ""))
        inf = CatalogItem(id="1", provider="netease", kind="song",
                          title="t", duration_ms=float("inf"))
        self.assertEqual(inf.duration_ms, 10 ** 15)

    def test_qishui_song_id_and_artists_caps(self):
        from app.provider_qishui_data import discover_playlists, qishui_song
        self.assertIsNone(qishui_song({"id": "a" * 100000, "name": "x"}))
        self.assertIsNone(qishui_song({"id": "a b!", "name": "x"}))
        song = qishui_song({
            "id": "123", "name": "x",
            "artists": [{"name": "y" * 100}] * 10000})
        self.assertLessEqual(len(song.subtitle), 1024)
        found = discover_playlists({"inner_block": [{"resources": [
            {"entity": {"playlist": {"id": str(i + 1), "title": "t"}}}
            for i in range(5000)]}]})
        self.assertLessEqual(len(found), 256)

    def test_account_netease_shapes(self):
        from app import account_netease as an
        song = an._song({"id": 1, "name": "x", "ar": 123})
        self.assertIsNotNone(song)
        self.assertEqual(song.subtitle, "")
        self.assertIsNone(an._song({"id": 1, "name": {"a": 1}}))
        self.assertIsNone(an._song({"id": "9" * 5000, "name": "x"}))
        self.assertEqual(an._playlist({"id": 1, "name": {"a": 1}}).title, "")

    def test_netease_song_artists_cap(self):
        from app.provider_netease import _song
        song = _song({"id": 1, "name": "x",
                      "ar": [{"name": "y" * 100, "id": 1}] * 10000})
        self.assertLessEqual(len(song.subtitle), 1024)


class IsolatedDbTests(unittest.TestCase):
    def test_isolated(self):
        with tempfile.TemporaryDirectory() as root:
            secret = secrets.token_urlsafe(32)
            subprocess.run(
                [sys.executable, "-B", str(Path(__file__).resolve())],
                check=True, cwd=Path(__file__).resolve().parents[1],
                env={**os.environ,
                     "PYTHONPATH": str(Path(__file__).resolve().parents[1]) + os.pathsep + os.environ.get("PYTHONPATH", ""),
                     "DATABASE_URL": f"sqlite:///{root}/test.db",
                     "JWT_SECRET": secret,
                     "SONG_CACHE_DIR": root,
                     "TEST_4650_DIR": root})


def exercise():
    import time

    from fastapi.testclient import TestClient
    from sqlalchemy import text

    from app.db import SessionLocal, engine, init_db
    from app.main import _log_throttle, _log_throttled, app
    from app import music_index
    from app.ops import AdminSession, TokenSession, runtime

    init_db()
    with TestClient(app, base_url="https://testserver",
                    client=("127.0.0.1", 50000)) as c:
        health = c.get("/healthz")
        assert health.status_code == 200, health.text
        body = health.json()
        assert body["database"] == "ok" and "uptime_seconds" in body
        assert body["song_cache_writable"] is True

        # Empty recreated DB file must read unhealthy, not green.
        with engine.begin() as conn:
            conn.execute(text("DROP TABLE favorites"))
        health = c.get("/healthz")
        assert health.status_code == 503, health.text
        assert health.json()["ok"] is False
    init_db()  # restore dropped table for the checks below

    # Log throttle: 100 calls, one emitted line, count folded later.
    import logging
    records = []

    class Capture(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    logger = logging.getLogger("imun.main")
    handler = Capture()
    logger.addHandler(handler)
    try:
        _log_throttle.clear()
        for _ in range(100):
            _log_throttled("test-key", "flood %s", "x")
        assert len(records) == 1, records
        _log_throttle["test-key"][0] -= 61
        _log_throttled("test-key", "flood %s", "x")
        assert "suppressed 99" in records[-1], records
    finally:
        logger.removeHandler(handler)

    # Session prune: expired rows + revoked digests leave memory.
    now = int(time.time())
    with SessionLocal() as db:
        db.add(TokenSession(digest="a" * 64, chain="c", user_id=1,
                            origin=now - 100, expires=now - 1,
                            revoked=True))
        db.add(TokenSession(digest="b" * 64, chain="c", user_id=1,
                            origin=now, expires=now + 3600,
                            revoked=True))
        db.add(AdminSession(digest="c" * 64, expires=now - 1))
        db.commit()
    runtime.revoked_tokens = {"a" * 64, "b" * 64}
    runtime.prune_sessions()
    assert runtime.revoked_tokens == {"b" * 64}, runtime.revoked_tokens
    with SessionLocal() as db:
        assert db.get(AdminSession, "c" * 64) is None
        assert db.get(TokenSession, "a" * 64) is None

    # Music index prune: ancient entry/snapshot dropped on store,
    # fresh ones kept.
    from app.schemas import CatalogItem
    old = now - 200 * 86400
    with SessionLocal.begin() as db:
        db.add(music_index.Entry(
            provider="netease", kind="song", remote="old1",
            payload={"id": "old1"}, words="old", updated=old))
        db.add(music_index.Snapshot(
            provider="netease", remote="oldpl",
            payload={"ids": []}, updated=old))
    music_index._last_prune = 0.0
    music_index.store("netease", "songs", [CatalogItem(
        id="42", provider="netease", kind="song", title="新歌")])
    with SessionLocal() as db:
        assert db.get(music_index.Entry,
                      ("netease", "song", "old1")) is None
        assert db.get(music_index.Snapshot,
                      ("netease", "oldpl")) is None
        assert db.get(music_index.Entry,
                      ("netease", "song", "42")) is not None


if __name__ == "__main__":
    if os.environ.get("TEST_4650_DIR"):
        exercise()
        print("4650 isolated checks ok")
    else:
        unittest.main()
