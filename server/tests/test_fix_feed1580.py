"""Familiar feed soft-stop 1580ms (2026-12-20, after fix-log-a).

One upstream page is the whole batch (soft target 6), so the
1580ms is a single signed page: context.cookies() Playwright IPC
+ signer POST + upstream POST + add_cookies IPC on rotation.
fix-log-a shared the httpx clients, but httpx's default
keepalive_expiry is 5s and a refill lands minutes later, so the
shared client still paid a fresh TCP+TLS handshake per draw.
"""
import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from app import account_qishui


def track(i):
    return {"track": {"id": str(i), "name": f"歌{i}",
                      "artists": [{"name": "歌手"}],
                      "duration": 200000}}


class FeedPagePathTests(unittest.IsolatedAsyncioTestCase):
    def _account(self):
        account = account_qishui.QishuiAccount()
        account._logged_in = True
        calls = {"cookies": 0, "add_cookies": 0}

        class Context:
            async def cookies(self):
                calls["cookies"] += 1
                return [{"name": "sessionid", "value": "x"},
                        {"name": "ttwid", "value": "y"}]

            async def add_cookies(self, cookies):
                calls["add_cookies"] += 1

            async def storage_state(self, path=None):
                pass

        account.context = Context()
        sign_headers = []

        async def fake_sign(url, headers, method="GET", body=""):
            sign_headers.append(headers["Cookie"])
            return {"x-helios": "h", "x-medusa": "m"}

        account._sign = fake_sign
        return account, calls, sign_headers

    async def test_cookie_ipc_once_and_rotation_merged(self):
        account, calls, sign_headers = self._account()
        sent = []

        def handler(request):
            sent.append(request.headers["cookie"])
            return httpx.Response(
                200, json={"items": [track(i) for i in range(1, 7)],
                           "has_more": True},
                headers={"set-cookie": "sessionid=rotated; Path=/"})

        real_client = httpx.AsyncClient
        with patch.object(
                httpx, "AsyncClient",
                lambda **kw: real_client(
                    transport=httpx.MockTransport(handler),
                    trust_env=False)):
            for _ in range(3):
                rows = await account.mode_feed_page(
                    {"feed_preference":
                     {"preference_mode": "familiar"}})
                self.assertEqual(len(rows), 6)
            await asyncio.gather(*account._persist_tasks)
        # One jar read for three pages; pages 2-3 present the
        # rotated session merged into the cache, not a re-read.
        self.assertEqual(calls["cookies"], 1)
        self.assertIn("sessionid=x", sent[0])
        self.assertIn("sessionid=rotated", sent[1])
        self.assertIn("sessionid=rotated", sign_headers[1])
        # Jar absorb still happens, just off the response path.
        self.assertEqual(calls["add_cookies"], 3)

    async def test_absorb_returns_before_jar_ipc(self):
        account, calls, _ = self._account()
        await account._cookie_header()
        gate = asyncio.Event()
        added = []

        async def slow_add(cookies):
            await gate.wait()
            added.extend(cookies)

        account.context.add_cookies = slow_add
        persisted = []

        async def fake_persist(keep_cookie_cache=False):
            persisted.append(keep_cookie_cache)

        account._persist_throttled = fake_persist
        response = SimpleNamespace(cookies={"sessionid": "rotated"})
        await asyncio.wait_for(
            account._absorb_response_cookies(response), 1)
        self.assertEqual(added, [])
        # Cache already carries the rotation for the next page.
        self.assertIn("sessionid=rotated",
                      await account._cookie_header())
        gate.set()
        await asyncio.gather(*account._persist_tasks)
        self.assertEqual([c["name"] for c in added], ["sessionid"])
        self.assertEqual(persisted, [True])

    async def test_persist_throttled_invalidates_cache(self):
        account, calls, _ = self._account()
        account._last_persist_at = 1e18  # throttled: no dump
        await account._cookie_header()
        await account._cookie_header()
        self.assertEqual(calls["cookies"], 1)
        # A context.request account page may have rotated the jar.
        await account._persist_throttled()
        await account._cookie_header()
        self.assertEqual(calls["cookies"], 2)
        # The absorb path merged the rotation itself: keep it.
        await account._persist_throttled(keep_cookie_cache=True)
        await account._cookie_header()
        self.assertEqual(calls["cookies"], 2)

    async def test_context_swap_invalidates_cache(self):
        account, calls, _ = self._account()
        await account._cookie_header()
        other = SimpleNamespace(
            cookies=account.context.cookies)
        account.context = other
        await account._cookie_header()
        self.assertEqual(calls["cookies"], 2)


class SharedClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_keepalive_covers_refill_cadence(self):
        account = account_qishui.QishuiAccount()
        captured = {}
        real_client = httpx.AsyncClient

        def factory(**kwargs):
            captured.update(kwargs)
            return real_client(trust_env=False)

        with patch.object(httpx, "AsyncClient", factory):
            client = account._shared_client(
                "_feed_client", timeout=12, trust_env=False)
        try:
            limits = captured["limits"]
            # httpx default is 5s; a refill is minutes later.
            self.assertGreaterEqual(limits.keepalive_expiry, 120)
        finally:
            await client.aclose()

    async def test_signer_client_never_uses_env_proxy(self):
        account = account_qishui.QishuiAccount()
        seen = {}

        class FakeResponse:
            def raise_for_status(self):
                pass

            def json(self):
                return {"headers": {"x-helios": "h",
                                    "x-medusa": "m"}}

        class FakeClient:
            async def post(self, url, json=None, headers=None):
                return FakeResponse()

        def fake_shared(slot, **kwargs):
            seen.update(kwargs)
            return FakeClient()

        account._shared_client = fake_shared
        signed = await account._sign("https://api.qishui.com/x", {})
        self.assertEqual(signed["x-helios"], "h")
        self.assertIs(seen.get("trust_env"), False)


class EnsureAccountFastPathTests(unittest.IsolatedAsyncioTestCase):
    async def test_logged_in_skips_restore_lock(self):
        account = account_qishui.QishuiAccount()
        account._logged_in = True
        saved = account_qishui._default
        account_qishui._default = account
        try:
            async with account_qishui._restore_lock:
                # Would deadlock/timeout if it queued on the lock.
                got = await asyncio.wait_for(
                    account_qishui._ensure_account(), 1)
            self.assertIs(got, account)
        finally:
            account_qishui._default = saved


if __name__ == "__main__":
    unittest.main()
