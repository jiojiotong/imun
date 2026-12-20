"""Round 6 deep audit passes 46-50 regressions.

46 lx sandbox variants: external-memory (ArrayBuffer) cap,
cancel-before-start forward-slot leak, malformed envelope
(unhashable callId, second inited, ok="false"), dead-loop call
recovery, crash-loop respawn backoff.
47 429/Retry-After combos: naive HTTP-date, absurd digit count,
fractional/joined hints, 503 hint honoured, per-endpoint
cooldown so following taps do not re-hit the limiter.
48 malformed transport: streamed size cap aborts early, error
bodies never read, slow-drip total budget, gzip/chunked errors,
TLS failure not retried, redirect-to-file not retried, deep JSON.
49 prior-round reverify (variant probes, unrelated to this
round): r5 netease string code, r5 provider_base bool/nan
helpers, r4 bool duration_ms, SSRF integer/NAT64 URL forms,
r4 legacy favorite payload cleaning.
50 startup/shutdown/migration: malformed config fails loud,
migration half-failure converges on rerun + registry self-heal,
pool shutdown with in-flight call / still-starting worker.
"""
import asyncio
import json
import os
import secrets
import ssl
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault(
    'DATABASE_URL',
    'sqlite:///' + tempfile.mkdtemp() + '/r6-10.db')
os.environ.setdefault('JWT_SECRET', secrets.token_urlsafe(44))

GOOD_SCRIPT = """
const {EVENT_NAMES, on, send} = globalThis.lx
on(EVENT_NAMES.request, async () => 'https://example.com/a.mp3')
send(EVENT_NAMES.inited, {sources: {
  kw: {type: 'music', actions: ['musicUrl'], qualitys: ['128k']}}})
"""


def source(script, source_id=9101):
    return {"id": source_id, "name": "t", "version": "1",
            "script": script}


class LxSandboxVariantTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancel_before_start_releases_forward_slot(self):
        from app import lx_runtime as lx
        worker = lx._Worker(source("x", 9102))
        before = lx._forward_pending
        self.assertTrue(worker._handle_request_message(
            {"reqId": "r1", "callId": None,
             "url": "https://example.com", "method": "GET"}))
        task = worker.requests["r1"]
        task.cancel()  # before its first run: finally never entered
        with self.assertRaises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0)
        self.assertEqual(lx._forward_pending, before)
        self.assertEqual(worker.requests, {})
        self.assertEqual(worker.request_calls, {})

    async def test_malformed_envelope_variants(self):
        from app import lx_runtime as lx
        worker = lx._Worker(source("x", 9103))
        worker.ready.set()
        worker.capabilities = {"kw": {}}
        sent = []

        async def fake_send(message):
            sent.append(message)
        worker._send = fake_send
        # Unhashable callId used to TypeError out of the reader
        # loop and kill the worker.
        self.assertFalse(worker._handle_request_message(
            {"reqId": "r9", "callId": ["bad"],
             "url": "https://example.com"}))
        await asyncio.sleep(0.05)
        self.assertEqual(sent[-1]["error"], "请求无效")
        # Second inited must not rewrite capabilities.
        await worker._handle_wire_line(json.dumps(
            {"type": "inited", "sources": {
                "tx": {"type": "music", "actions": ["musicUrl"],
                       "qualitys": []}}}).encode() + b"\n")
        self.assertEqual(worker.capabilities, {"kw": {}})
        # ok="false" (truthy string) and ok=True with no usable
        # payload are errors, not results.
        for reply in ({"type": "reply", "id": "c1", "ok": "false",
                       "url": "https://example.com/a.mp3"},
                      {"type": "reply", "id": "c2", "ok": True},
                      {"type": "reply", "id": "c3", "ok": True,
                       "url": {"href": "https://example.com"}}):
            future = asyncio.get_running_loop().create_future()
            worker.calls[reply["id"]] = future
            await worker._handle_wire_line(
                json.dumps(reply).encode() + b"\n")
            with self.assertRaises(lx.LXError):
                future.result()

    async def test_external_memory_capped(self):
        from app import lx_runtime as lx
        if not lx.node_available():
            self.skipTest("node unavailable")
        if lx._node_memory_limit(lx._node_binary()) is None:
            self.skipTest("memory cap unavailable on this host")
        script = """
const {EVENT_NAMES, on, send} = globalThis.lx
let keep = []
on(EVENT_NAMES.request, async () => {
  for (let i = 0; i < 40; i++) {
    const b = new ArrayBuffer(32 * 1024 * 1024)
    new Uint8Array(b).fill(1); keep.push(b)
  }
  return 'https://example.com/a.mp3'
})
send(EVENT_NAMES.inited, {sources: {
  kw: {type: 'music', actions: ['musicUrl'], qualitys: ['128k']}}})
"""
        pool = lx.LXPool()
        try:
            worker = await pool.worker_for(source(script, 9104))
            with self.assertRaises(lx.LXError):
                await worker.call(
                    "kw", "musicUrl",
                    {"type": "128k", "musicInfo": {}}, timeout=15)
            self.assertFalse(worker.dead)
            status = Path(
                f"/proc/{worker.proc.pid}/status").read_text()
            rss_kb = int(status.split("VmRSS:")[1].split()[0])
            # Uncapped this measured 1.33GB; cap keeps it bounded.
            self.assertLess(rss_kb, 700 * 1024)
        finally:
            await pool.shutdown()

    async def test_dead_loop_call_recovers_with_new_script(self):
        from app import lx_runtime as lx
        if not lx.node_available():
            self.skipTest("node unavailable")
        loop_script = GOOD_SCRIPT.replace(
            "async () => 'https://example.com/a.mp3'",
            "async () => { while (true) {} }")
        pool = lx.LXPool()
        try:
            worker = await pool.worker_for(source(loop_script, 9105))
            with self.assertRaises(lx.LXTimeout):
                await worker.call(
                    "kw", "musicUrl",
                    {"type": "128k", "musicInfo": {}}, timeout=2)
            for _ in range(50):
                if worker.dead:
                    break
                await asyncio.sleep(0.1)
            self.assertTrue(worker.dead)
            reply = await pool.call(
                source(GOOD_SCRIPT, 9105), "kw", "musicUrl",
                {"type": "128k", "musicInfo": {}}, timeout=10)
            self.assertEqual(reply["url"],
                             "https://example.com/a.mp3")
        finally:
            await pool.shutdown()

    async def test_crash_loop_backoff_is_busy_not_health(self):
        from app import lx_runtime as lx
        pool = lx.LXPool()
        src = source(GOOD_SCRIPT, 9106)
        worker = lx._Worker(src)
        worker._pool = pool
        for _ in range(lx.CRASH_LOOP_DEATHS):
            pool._note_death(worker)
        with self.assertRaises(lx.LXError) as caught:
            await pool.worker_for(src)
        self.assertEqual(str(caught.exception), "音源繁忙")
        await pool.shutdown()


class RetryAfterVariantTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from app import transport
        transport._cooldowns.clear()

    def test_parse_variants(self):
        from email.utils import formatdate
        from app.transport import parse_retry_after
        self.assertEqual(parse_retry_after("9" * 5000), 300)
        self.assertEqual(parse_retry_after("-" + "9" * 5000), 1)
        self.assertEqual(parse_retry_after("1.5"), 2)
        self.assertEqual(parse_retry_after("5, 10"), 5)
        self.assertEqual(parse_retry_after("+7"), 7)
        # Naive HTTP-date is GMT, not server-local: under
        # Asia/Shanghai this parsed as already-past (1s) before.
        naive = formatdate(time.time() + 120,
                           usegmt=True).replace(" GMT", "")
        with patch.dict(os.environ, {"TZ": "Asia/Shanghai"}):
            time.tzset()
            try:
                self.assertIn(parse_retry_after(naive),
                              (119, 120))
            finally:
                time.tzset()

    async def _run(self, handler, url, timeout=2):
        import httpx
        from app.transport import request_json
        async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler),
                timeout=timeout) as client:
            return await request_json(
                client, "netease", "GET", url)

    async def test_503_hint_not_retried_and_cools_down(self):
        import httpx
        from app.transport import UpstreamProviderError
        calls = []

        def handler(request):
            calls.append(1)
            return httpx.Response(
                503, json={}, headers={"Retry-After": "60"})
        url = "https://up-503.example/x"
        with self.assertRaises(UpstreamProviderError) as caught:
            await self._run(handler, url)
        self.assertEqual(caught.exception.status_code, 503)
        self.assertEqual(caught.exception.retry_after, 60)
        self.assertEqual(len(calls), 1)  # no 0.4s retry into it
        # Second strike inside the window engages the cooldown;
        # following taps fail fast with the remaining wait.
        with self.assertRaises(UpstreamProviderError):
            await self._run(handler, url)
        self.assertEqual(len(calls), 2)
        with self.assertRaises(UpstreamProviderError) as caught:
            await self._run(handler, url)
        self.assertEqual(caught.exception.status_code, 503)
        self.assertGreaterEqual(caught.exception.retry_after, 55)
        self.assertEqual(len(calls), 2)

    async def test_long_429_cooldown_and_short_429_retry(self):
        import httpx
        from app.transport import UpstreamProviderError
        calls = []

        def limited(request):
            calls.append(1)
            return httpx.Response(
                429, json={}, headers={"Retry-After": "120"})
        url = "https://up-429.example/search"
        with self.assertRaises(UpstreamProviderError):
            await self._run(limited, url)
        with self.assertRaises(UpstreamProviderError):
            await self._run(limited, url)  # second strike
        with self.assertRaises(UpstreamProviderError) as caught:
            await self._run(limited, url)
        self.assertEqual(caught.exception.retry_after, 120)
        self.assertEqual(len(calls), 2)

        # Short hint: retried after at least the hint (jitter on
        # top), success leaves no cooldown behind.
        sleeps = []

        async def fake_sleep(seconds):
            sleeps.append(seconds)
        state = {"n": 0}

        def flaky(request):
            state["n"] += 1
            if state["n"] == 1:
                return httpx.Response(
                    429, json={}, headers={"Retry-After": "1"})
            return httpx.Response(200, json={"ok": True})
        with patch("app.transport.asyncio.sleep", fake_sleep):
            result = await self._run(
                flaky, "https://up-429b.example/search")
        self.assertEqual(result, {"ok": True})
        self.assertEqual(len(sleeps), 1)
        self.assertGreaterEqual(sleeps[0], 1)
        self.assertLessEqual(sleeps[0], 1.5)


class MalformedTransportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from app import transport
        transport._cooldowns.clear()

    async def _run(self, handler, url="https://up.example/x",
                   timeout=2, follow=False):
        import httpx
        from app.transport import request_json
        async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler),
                timeout=timeout,
                follow_redirects=follow) as client:
            return await request_json(
                client, "netease", "GET", url)

    async def test_oversized_body_aborts_early(self):
        import httpx
        from app import transport
        from app.transport import UpstreamProviderError
        yielded = []

        async def gen():
            for i in range(100):
                yielded.append(i)
                yield b"x" * 8192
        with patch.object(transport, "_MAX_BODY_BYTES", 4096):
            with self.assertRaises(UpstreamProviderError):
                await self._run(
                    lambda r: httpx.Response(200, content=gen()),
                    "https://up-big.example/x")
        # Aborted at the cap, not after the full 800KB body
        # (httpx coalesces to 64KB aiter chunks).
        self.assertLess(len(yielded), 20)

    async def test_error_body_never_read(self):
        import httpx
        from app.transport import UpstreamProviderError
        yielded = []

        async def gen():
            yielded.append(1)
            yield b"x" * 1024
        with self.assertRaises(UpstreamProviderError):
            await self._run(
                lambda r: httpx.Response(
                    429, content=gen(),
                    headers={"Retry-After": "120"}),
                "https://up-errbody.example/x")
        self.assertEqual(yielded, [])

    async def test_slow_drip_total_budget(self):
        import httpx
        from app.transport import UpstreamProviderError
        calls = []

        async def gen():
            yield b'{"a":"'
            for _ in range(30):
                await asyncio.sleep(0.2)
                yield b"x"
            yield b'"}'

        def handler(request):
            calls.append(1)
            return httpx.Response(200, content=gen())
        started = time.monotonic()
        with self.assertRaises(UpstreamProviderError):
            await self._run(handler, "https://up-drip.example/x",
                            timeout=httpx.Timeout(0.5))
        elapsed = time.monotonic() - started
        # Two attempts at 1.5s budget + backoff; unbounded drip
        # would have taken >12s and succeeded.
        self.assertEqual(len(calls), 2)
        self.assertLess(elapsed, 6)

    async def test_gzip_and_chunked_errors_retried_once(self):
        import httpx
        from app.transport import UpstreamProviderError
        for make in (
                lambda r: httpx.DecodingError(
                    "gzip truncated", request=r),
                lambda r: httpx.RemoteProtocolError(
                    "chunked malformed", request=r)):
            calls = []

            def handler(request, make=make):
                calls.append(1)
                raise make(request)
            with self.assertRaises(UpstreamProviderError):
                await self._run(
                    handler,
                    f"https://up-{len(calls)}-{id(make)}.example/x")
            self.assertEqual(len(calls), 2)

    async def test_tls_and_file_redirect_not_retried(self):
        import httpx
        from app.transport import UpstreamProviderError
        calls = []

        def tls_handler(request):
            calls.append(1)
            try:
                raise ssl.SSLCertVerificationError("bad cert")
            except ssl.SSLCertVerificationError as cause:
                raise httpx.ConnectError(
                    "tls", request=request) from cause
        with self.assertRaises(UpstreamProviderError):
            await self._run(tls_handler,
                            "https://up-tls.example/x")
        self.assertEqual(len(calls), 1)

        calls.clear()

        def redirect_handler(request):
            calls.append(1)
            if request.url.scheme not in ("http", "https"):
                # What the real transport raises; MockTransport
                # would otherwise happily serve file://.
                raise httpx.UnsupportedProtocol(
                    "file", request=request)
            return httpx.Response(
                302, headers={"Location": "file:///etc/passwd"})
        with self.assertRaises(UpstreamProviderError):
            await self._run(redirect_handler,
                            "https://up-redir.example/x",
                            follow=True)
        # One attempt: https hit + file:// refused, no retry.
        self.assertEqual(len(calls), 2)

        with self.assertRaises(UpstreamProviderError):
            await self._run(redirect_handler, "file:///etc/passwd")
        self.assertEqual(len(calls), 2)  # direct file:// never hit

    async def test_deep_json_is_invalid_not_500(self):
        import httpx
        from app.transport import UpstreamProviderError
        body = b'{"a":' + b"[" * 10000 + b"]" * 10000 + b"}"
        with self.assertRaises(UpstreamProviderError):
            await self._run(
                lambda r: httpx.Response(200, content=body),
                "https://up-deep.example/x")


class PriorRoundReverifyTests(unittest.TestCase):
    """49: variant probes of r3-r5 fixes unrelated to 46-48/50."""

    def test_r5_netease_string_code_variants(self):
        from app.provider_netease import _code
        self.assertEqual(_code("200"), 200)
        self.assertEqual(_code(" 200 "), 200)
        self.assertEqual(_code(200.0), 200)
        self.assertIsNone(_code(True))
        self.assertIsNone(_code("２００"))  # fullwidth digits
        self.assertIsNone(_code(200.5))

    def test_r5_provider_base_bool_nan_helpers(self):
        from app.provider_base import (
            bounded_int, is_private_row, is_true, string)
        self.assertEqual(string(True), "")
        self.assertEqual(string(123), "123")
        self.assertTrue(is_true(" TRUE "))
        self.assertFalse(is_true(2))
        self.assertTrue(is_private_row({"is_private": "yes"}))
        self.assertFalse(is_private_row({"privacy": "00"}))
        self.assertEqual(bounded_int(float("nan")), 0)
        self.assertEqual(bounded_int(True), 0)

    def test_r4_bool_duration_rejected(self):
        from pydantic import ValidationError
        from app.schemas import CatalogItem
        for value in (True, False, 1.0, "123"):
            with self.assertRaises(ValidationError):
                CatalogItem(id="1", title="t", duration_ms=value)

    def test_ssrf_integer_and_nat64_forms_refused(self):
        from app.audio_sources import ScriptError, validate_public_url
        for url in ("https://[64:ff9b::7f00:1]/x",
                    "https://[::ffff:127.0.0.1]/x",
                    "https://2130706433/x",
                    "https://0x7f000001/x"):
            with self.assertRaises(ScriptError):
                validate_public_url(url)

    def test_r4_legacy_favorite_payload_cleaning(self):
        from app.schemas import clean_payload
        cleaned = clean_payload({
            "title": "晴天", "count": 3, "flag": True,
            "nested": {"a": 1}, "items": [1], "empty": "  "})
        self.assertEqual(cleaned, {"title": "晴天", "count": "3"})


class StartupShutdownMigrationTests(unittest.IsolatedAsyncioTestCase):
    def test_malformed_config_fails_loud(self):
        from app.config import Settings
        base = dict(jwt_secret=secrets.token_urlsafe(44))
        Settings(**base).validate_runtime()  # defaults are sane
        # Empty NAS dir is the documented no-archive config.
        Settings(**{**base, "song_cache_nas_dir": ""}).validate_runtime()
        for bad in (dict(public_base_url="not a url"),
                    dict(public_base_url="ftp://x/"),
                    dict(public_base_url="https://x/p?y=1"),
                    dict(song_cache_dir=""),
                    dict(song_cache_dir="relative/path"),
                    dict(song_cache_nas_dir="relative/path"),
                    dict(jwt_issuer=""),
                    dict(database_url="oracle://x")):
            with self.assertRaises(RuntimeError, msg=str(bad)):
                Settings(**{**base, **bad}).validate_runtime()

    def test_migration_half_failure_converges(self):
        from sqlalchemy import create_engine, inspect, text
        from app import db
        with tempfile.TemporaryDirectory() as root:
            engine = create_engine(f"sqlite:///{root}/m.db")
            db.init_db(engine)
            # Simulate a half-applied 0002 + lost column with the
            # registry row surviving: rerun must self-heal.
            with engine.begin() as conn:
                conn.execute(text(
                    "ALTER TABLE playback_logs "
                    "DROP COLUMN resolve_ms"))
            columns = {c["name"] for c in
                       inspect(engine).get_columns("playback_logs")}
            self.assertNotIn("resolve_ms", columns)
            db.init_db(engine)
            columns = {c["name"] for c in
                       inspect(engine).get_columns("playback_logs")}
            self.assertIn("resolve_ms", columns)
            # A step that raises mid-migration leaves the DB
            # rerunnable: next init_db completes it.
            def boom(bind):
                db._add_column(bind, "playlists", "r6_probe",
                               "r6_probe TEXT")
                raise RuntimeError("killed mid-migration")
            with patch.object(db, "MIGRATIONS",
                              db.MIGRATIONS + (("9999_probe", boom),)):
                with self.assertRaises(RuntimeError):
                    db.init_db(engine)
            db.init_db(engine)  # converges, no crash loop
            engine.dispose()

    async def test_shutdown_fails_inflight_and_starting(self):
        from app import lx_runtime as lx
        if not lx.node_available():
            self.skipTest("node unavailable")
        hang_script = GOOD_SCRIPT.replace(
            "async () => 'https://example.com/a.mp3'",
            "async () => new Promise(() => {})")
        pool = lx.LXPool()
        await pool.worker_for(source(hang_script, 9107))
        call = asyncio.create_task(pool.call(
            source(hang_script, 9107), "kw", "musicUrl",
            {"type": "128k", "musicInfo": {}}, timeout=30))
        await asyncio.sleep(0.3)
        started = time.monotonic()
        await pool.shutdown()
        self.assertLess(time.monotonic() - started, 5)
        with self.assertRaises(lx.LXError):
            await call

        # Still-starting worker (never inits): shutdown returns
        # bounded and leaves no registered worker behind.
        no_init = GOOD_SCRIPT.replace(
            "send(EVENT_NAMES.inited", "void(EVENT_NAMES.inited")
        pool2 = lx.LXPool()
        result = await pool2.worker_for(
            source(no_init, 9108), wait=False)
        self.assertIsNone(result)
        started = time.monotonic()
        await pool2.shutdown()
        self.assertLess(time.monotonic() - started, 6)
        self.assertEqual(pool2._workers, {})
        self.assertEqual(pool2._starting, {})


if __name__ == "__main__":
    unittest.main()
