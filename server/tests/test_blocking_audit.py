"""Regressions for the synchronous-blocking audit: work that used to
sit on the event loop / response path / start path stays off it."""
import asyncio
import socket
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from app import audio_sources, catalog, lx_runtime, song_cache
from app.provider_netease import NeteaseCatalog
from app.provider_qishui import QishuiCatalog
from app.schemas import CatalogItem


class LxRuntimeTests(unittest.TestCase):
    def test_json_size_estimate_caps_without_serializing(self):
        self.assertLess(lx_runtime._json_size_estimate({"a": [1, 2]}), 100)
        big = {"x": "y" * 300_000}
        self.assertGreater(lx_runtime._json_size_estimate(big), 256 * 1024)

    def test_worker_for_reuses_warm_hash(self):
        pool = lx_runtime.LXPool()
        source = {"id": 7, "name": "s", "version": "", "script": "x" * 1000}
        worker = lx_runtime._Worker(source, "deadbeef")
        worker.dead = False
        pool._workers[7] = worker
        # Same script text: the warm worker's hash is reused, no
        # re-hash and no respawn.
        got = asyncio.run(pool.worker_for(dict(source)))
        self.assertIs(got, worker)


class DnsNegativeCacheTests(unittest.TestCase):
    def test_failure_is_cached_briefly(self):
        audio_sources._dns_failures.clear()
        calls = []

        def boom(host, port):
            calls.append(host)
            raise OSError("nope")

        with patch.object(socket, "getaddrinfo", boom):
            for _ in range(3):
                with self.assertRaises(OSError):
                    audio_sources._resolve_host("dead.invalid")
        self.assertEqual(calls, ["dead.invalid"])

    def test_nxdomain_is_dead_not_network(self):
        # 2026-12-19: a source backend host vanished (NXDOMAIN);
        # probe classified it "network", so the instant dead
        # address won every race as the unconfirmed fallback.
        audio_sources._dns_failures.clear()
        audio_sources._dns_cache.clear()

        def nxdomain(host, port):
            raise socket.gaierror(socket.EAI_NONAME, "Name unknown")

        with patch.object(socket, "getaddrinfo", nxdomain):
            verdict = audio_sources.probe_media(
                "https://music-dl.example/api/?type=url")
            self.assertEqual(verdict["kind"], "dead", verdict)
            # Cached failure keeps the definitive verdict.
            verdict = audio_sources.probe_media(
                "https://music-dl.example/api/?type=url")
            self.assertEqual(verdict["kind"], "dead", verdict)


class SongCacheReadyTests(unittest.TestCase):
    def test_nas_readiness_is_cached(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            song_cache._ready_cache.clear()
            self.assertTrue(song_cache._ready(directory, create=False))
            # Mount "dies": verdict is cached, no CIFS stat per lookup.
            directory.rmdir()
            self.assertTrue(song_cache._ready(directory, create=False))
            song_cache._ready_cache.clear()
            self.assertFalse(song_cache._ready(directory, create=False))


class CatalogStoreTests(unittest.IsolatedAsyncioTestCase):
    async def test_store_does_not_block_response(self):
        started = asyncio.Event()

        async def slow_store(*args):
            started.set()
            await asyncio.sleep(0.2)

        with patch.object(catalog.library, "run", slow_store):
            begin = time.monotonic()
            catalog._store_later("netease", "songs", [])
            self.assertLess(time.monotonic() - begin, 0.05)
            await asyncio.wait_for(started.wait(), 1)
            await asyncio.gather(*catalog._store_tasks)


class ProviderConcurrencyTests(unittest.IsolatedAsyncioTestCase):
    async def test_netease_playlist_batches_run_concurrently(self):
        catalog_provider = NeteaseCatalog()
        # 1000 ids: at the 200-id batch size this is 5 batches;
        # 200 ids is a single batch now (peak 1 is the win).
        ids = list(range(1, 1001))
        inflight = 0
        peak = 0

        async def fake_get(_self, path, cookies=None, **params):
            nonlocal inflight, peak
            if path == "/v6/playlist/detail":
                return {"code": 200, "playlist": {
                    "id": 9, "name": "p", "trackCount": len(ids),
                    "tracks": [], "trackIds": [{"id": i} for i in ids]}}
            inflight += 1
            peak = max(peak, inflight)
            await asyncio.sleep(0.05)
            inflight -= 1
            import json
            batch = [row["id"] for row in json.loads(params["c"])]
            return {"code": 200, "songs": [
                {"id": i, "name": f"s{i}", "ar": [{"name": "a"}],
                 "al": {"name": "al"}, "dt": 1000} for i in batch]}

        with patch.object(NeteaseCatalog, "_get", fake_get):
            detail = await catalog_provider.playlist("9")
        self.assertEqual([item.id for item in detail.items],
                         [str(i) for i in ids])
        self.assertGreater(peak, 1)

    async def test_qishui_stale_corpus_serves_without_waiting(self):
        provider = QishuiCatalog()
        song = CatalogItem(id="1", provider="qishui", kind="song",
                           title="晴天", subtitle="周杰伦")
        provider._songs["1"] = (time.monotonic(), song, "晴天周杰伦")
        provider._seeded = time.monotonic() - 3600
        release = asyncio.Event()

        async def slow_seed(_self):
            await release.wait()

        with patch.object(QishuiCatalog, "_seed_corpus", slow_seed):
            begin = time.monotonic()
            rows = await provider.search_songs("晴天", 10, 0)
            self.assertLess(time.monotonic() - begin, 0.2)
        self.assertEqual([row.id for row in rows], ["1"])
        release.set()
        await provider._seed_task

    async def test_qishui_account_page_failure_cools_down(self):
        provider = QishuiCatalog()
        provider._account_page_failed_at = time.monotonic()
        page = await provider.account_feed_page(
            {"id": "familiar", "scene": ""}, {})
        self.assertIsNone(page)


class AccountCooldownTests(unittest.IsolatedAsyncioTestCase):
    async def test_restore_failure_cools_down(self):
        from app import account_qishui
        account = account_qishui.QishuiAccount()
        account.restore = AsyncMock(return_value={"connected": False,
                                                  "status": "expired"})
        old_default = account_qishui._default
        old_failed = account_qishui._restore_failed_at
        account_qishui._default = account
        account_qishui._restore_failed_at = -3600.0
        try:
            self.assertIsNone(await account_qishui._ensure_account())
            self.assertIsNone(await account_qishui._ensure_account())
            account.restore.assert_awaited_once()
        finally:
            account_qishui._default = old_default
            account_qishui._restore_failed_at = old_failed

    async def test_signer_failure_cools_down(self):
        from app import account_qishui
        account = account_qishui.QishuiAccount()
        account._sign_failed_at = time.monotonic()
        with self.assertRaises(RuntimeError):
            await account._sign("https://example.test", {})


class DbPragmaTests(unittest.TestCase):
    def test_sqlite_pragmas_applied(self):
        # Importing app.db binds the configured engine; verify the
        # listener shape on a fresh engine with the same pragmas by
        # checking the module registered a connect listener.
        from app import db
        self.assertTrue(db.event.contains(db.engine, "connect",
                                          db._sqlite_pragmas))


if __name__ == "__main__":
    unittest.main()
