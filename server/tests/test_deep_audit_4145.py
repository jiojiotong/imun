"""Deep audit round 4, passes 41-45 regressions.

41 timeout/retry alignment, 42 silent-error logging points,
43 settings switches, 44 migration/old-data/startup recovery,
45 offline/429/transport presentation (server side).
"""
import asyncio
import json
import os
import tempfile
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("JWT_SECRET", "x" * 40)


class DeepAudit4145Tests(unittest.TestCase):
    def test_fetch_public_total_deadline(self):
        # 41: redirect hops and body drip share one budget; a 0.5s
        # timeout used to take 1.6s (4 hops) / 2s (drip).
        import httpx
        from app import audio_sources as A

        class Resp:
            status_code = 302
            headers = {"location": "https://example.com/next"}

            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass

            def iter_bytes(self, n):
                yield b"x"

        class Client:
            def stream(self, *a, **k):
                time.sleep(0.4)
                return Resp()

        with patch.object(A, "_probe_http_client",
                          lambda timeout=None: Client()), \
                patch.object(A, "validate_public_url", lambda u: u):
            started = time.monotonic()
            with self.assertRaises(A.ScriptError):
                A.fetch_public("https://example.com/a",
                               timeout=httpx.Timeout(0.5, connect=0.5))
            self.assertLess(time.monotonic() - started, 1.2)

        class Drip(Resp):
            status_code = 200
            headers = {}

            def iter_bytes(self, n):
                for _ in range(10):
                    time.sleep(0.2)
                    yield b"x" * 10

        class DripClient:
            def stream(self, *a, **k):
                return Drip()

        with patch.object(A, "_probe_http_client",
                          lambda timeout=None: DripClient()), \
                patch.object(A, "validate_public_url", lambda u: u):
            started = time.monotonic()
            with self.assertRaises(A.ScriptError):
                A.fetch_public("https://example.com/a",
                               timeout=httpx.Timeout(0.5, connect=0.5))
            self.assertLess(time.monotonic() - started, 1.2)

    def test_catalog_budgets_under_client_caps(self):
        # 41: search budget leaves margin under the client's 32s;
        # legs still fit inside the budget.
        from app import catalog
        self.assertLessEqual(
            catalog._SEARCH_ACCOUNT_TIMEOUT
            + catalog._SEARCH_UPSTREAM_TIMEOUT + 2,
            catalog._SEARCH_BUDGET)
        self.assertLess(catalog._SEARCH_BUDGET, 32)

    def test_mode_feed_builtin_skips_list_and_caps_total(self):
        # 41/44: built-in mode must not wait on the modes list
        # (18s) before drawing; total stays inside 25s.
        from app import catalog
        from fastapi import Response

        async def slow_modes(*a, **k):
            raise AssertionError("builtin mode fetched the list")

        async def feed(adapter, base, mode=None, **k):
            return [], False

        with patch.object(catalog, "modes", slow_modes), \
                patch.object(catalog, "_fetch_status", feed), \
                patch.object(catalog, "public_feeds",
                             lambda: object()):
            rows = asyncio.run(
                catalog.mode_feed(Response(), "familiar"))
        self.assertEqual(rows, [])

    def test_health_and_identity_survive_nonfinite(self):
        # 44: JSON 1e999 -> inf used to raise OverflowError out of
        # _load_health on every resolve; identity picks with inf
        # expiry never expired and re-flushed as Infinity.
        from app import resolve
        from app.config import settings
        with tempfile.TemporaryDirectory() as tmp:
            old = settings.song_cache_dir
            settings.song_cache_dir = tmp
            try:
                with open(tmp + "/source-health.json", "w") as f:
                    f.write('{"sources":{"1":{"s":1e999,"f":0},'
                            '"2":{"s":"bad"},"3":{"s":5}}}')
                resolve._health.clear()
                resolve._health_loaded = False
                resolve._health_loading = False
                resolve._load_health()  # must not raise
                self.assertTrue(resolve._health_loaded)
                self.assertIn(1, resolve._health)
                self.assertIn(3, resolve._health)
                self.assertNotIn(2, resolve._health)

                with open(tmp + "/identity-cache.json", "w") as f:
                    json.dump({"version": 2, "picks": {
                        "a‖b|c": {"expires": float("inf"),
                                  "pick": {"platform": "wy",
                                           "id": "1",
                                           "singer": "b"}}}}, f)
                resolve._identity_cache.clear()
                resolve._identity_loaded = False
                resolve._identity_loading = False
                resolve._load_identity_cache()
                self.assertEqual(resolve._identity_cache, {})
            finally:
                settings.song_cache_dir = old
                resolve._health_loaded = False
                resolve._identity_loaded = False

    def test_retry_after_reflects_bucket(self):
        # 45: Retry-After is the real wait, not a flat 60.
        from app.ops import ServiceState
        state = ServiceState()
        for _ in range(3):
            self.assertTrue(state.allowed(("k", "1.2.3.4"), 3))
        self.assertFalse(state.allowed(("k", "1.2.3.4"), 3))
        wait = state.retry_after(("k", "1.2.3.4"), 3)
        self.assertGreaterEqual(wait, 55)
        self.assertLessEqual(wait, 60)
        # Age the oldest hit: wait shrinks accordingly.
        state.hits[("k", "1.2.3.4")][0] -= 50
        self.assertLessEqual(
            state.retry_after(("k", "1.2.3.4"), 3), 11)

    def test_resolve_429_carries_retry_after(self):
        # 45: resolve/prefetch 429s carry Retry-After like the
        # middleware bucket does.
        from types import SimpleNamespace
        from fastapi import HTTPException
        from app import resolve
        from app.ops import runtime
        key = ("resolve", 987654)
        runtime.hits[key] = __import__("collections").deque(
            [time.monotonic()] * 60)
        try:
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(resolve.resolve_track(
                    SimpleNamespace(), user=SimpleNamespace(id=987654)))
            self.assertEqual(ctx.exception.status_code, 429)
            self.assertIn("Retry-After", ctx.exception.headers)
        finally:
            runtime.hits.pop(key, None)


if __name__ == "__main__":
    unittest.main()
