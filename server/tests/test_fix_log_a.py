"""2026-12-20 production log fix A.

Prefetch queue_ms=14804/14827/14851: a head/catalog-warm wave
held all three gate slots for a whole cold race while next-track
items queued (priority only reorders queued waiters; running
races are not preempted). Catalog-warm items also never went
stale (generation 0), duplicates joined the dedupe leader inside
a gate slot, and upgrade races bypassed the gate uncapped,
taking background identity slots ahead of prefetch.

Familiar feed 1788ms: every signed page built a fresh httpx
client (new TLS handshake) and awaited the cookie-rotation
storage_state dump serially after the upstream page.
"""
import asyncio
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app import account_qishui
from app import resolve as R
from app.schemas import CatalogItem


def req(title="歌"):
    return R.ResolveRequest(title=title, artists=["歌手"],
                            duration_ms=240000, platform="qs",
                            platform_id=title)


class GateReserveTests(unittest.IsolatedAsyncioTestCase):
    async def test_head_wave_cannot_take_reserved_slot(self):
        gate = R._PrefetchGate(3)
        heads = [asyncio.create_task(gate.acquire(
            R.PREFETCH_PRIORITY_HEAD, lambda: False, f"h{i}"))
            for i in range(3)]
        await asyncio.sleep(0.02)
        # Two head races run; the third is held out of the
        # reserved slot even though it is free.
        self.assertEqual(gate.running, 2)
        self.assertEqual(gate.running_head, 2)
        self.assertFalse(heads[2].done())
        # A next-track item takes the reserved slot at once
        # instead of queueing behind the head wave.
        nxt = asyncio.create_task(gate.acquire(
            R.PREFETCH_PRIORITY_NEXT, lambda: False, "n1"))
        await asyncio.wait_for(nxt, 1)
        self.assertTrue(nxt.result())
        self.assertFalse(heads[2].done())
        gate.release(R.PREFETCH_PRIORITY_NEXT, "n1")
        await asyncio.sleep(0.02)
        self.assertFalse(heads[2].done())  # still reserved
        gate.release(R.PREFETCH_PRIORITY_HEAD, "h0")
        await asyncio.wait_for(heads[2], 1)
        self.assertTrue(heads[2].result())
        gate.release(R.PREFETCH_PRIORITY_HEAD, "h1")
        gate.release(R.PREFETCH_PRIORITY_HEAD, "h2")
        self.assertEqual((gate.running, gate.running_head), (0, 0))

    async def test_promoted_head_releases_as_next(self):
        gate = R._PrefetchGate(3)
        for key in ("h0", "h1"):
            self.assertTrue(await gate.acquire(
                R.PREFETCH_PRIORITY_HEAD, lambda: False, key))
        promoted = asyncio.create_task(gate.acquire(
            R.PREFETCH_PRIORITY_HEAD, lambda: False, "h2"))
        await asyncio.sleep(0.02)
        self.assertFalse(promoted.done())
        gate.promote("h2")
        await asyncio.wait_for(promoted, 1)
        self.assertEqual(gate.running_head, 2)
        # Caller still releases at its queued (head) priority;
        # the gate must account the granted (next) priority, or
        # running_head leaks and head work starves.
        gate.release(R.PREFETCH_PRIORITY_HEAD, "h2")
        self.assertEqual(gate.running_head, 2)
        gate.release(R.PREFETCH_PRIORITY_HEAD, "h0")
        gate.release(R.PREFETCH_PRIORITY_HEAD, "h1")
        self.assertEqual((gate.running, gate.running_head), (0, 0))


class PrefetchQueueHygieneTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._saved = (R._prefetch_gate, set(R._prefetch_inflight),
                       dict(R._prefetch_head_generation),
                       dict(R._prefetch_head_latest_keys),
                       dict(R._inflight), dict(R._inflight_durations),
                       set(R._upgrade_inflight),
                       dict(R._upgrade_attempts))
        R._prefetch_inflight.clear()
        R._prefetch_head_generation.clear()
        R._prefetch_head_latest_keys.clear()
        R._inflight.clear()
        R._inflight_durations.clear()
        R._upgrade_inflight.clear()
        R._upgrade_attempts.clear()

    def tearDown(self):
        (gate, inflight, head_gen, head_keys, leaders, durations,
         upgrades, attempts) = self._saved
        R._prefetch_gate = gate
        R._prefetch_inflight.clear()
        R._prefetch_inflight.update(inflight)
        R._prefetch_head_generation.clear()
        R._prefetch_head_generation.update(head_gen)
        R._prefetch_head_latest_keys.clear()
        R._prefetch_head_latest_keys.update(head_keys)
        R._inflight.clear()
        R._inflight.update(leaders)
        R._inflight_durations.clear()
        R._inflight_durations.update(durations)
        R._upgrade_inflight.clear()
        R._upgrade_inflight.update(upgrades)
        R._upgrade_attempts.clear()
        R._upgrade_attempts.update(attempts)

    async def test_duplicate_joins_leader_outside_slot(self):
        # The only slot is held; a duplicate of a song already
        # racing as dedupe leader must still complete by joining
        # the leader, without waiting for (or holding) a slot.
        gate = R._PrefetchGate(1)
        R._prefetch_gate = gate
        self.assertTrue(await gate.acquire(
            R.PREFETCH_PRIORITY_NEXT, lambda: False, "busy"))
        request = req("重复歌")
        R._prefetch_inflight.add(R._prefetch_key(request, 7))

        async def leader():
            await asyncio.sleep(0.02)
            return 200, {"quality": "flac"}

        task = asyncio.create_task(leader())
        R._inflight[R._dedupe_key(request)] = (
            task, True, time.monotonic(), {})
        R._inflight_durations[R._dedupe_key(request)] = 240000
        called = []

        async def forbidden(*args, **kwargs):
            called.append(args)
            return 404, {}

        with patch.object(R, "_resolve_track", forbidden):
            await asyncio.wait_for(
                R._prefetch_one(request, 7, 0), 2)
        self.assertEqual(called, [])
        self.assertNotIn(R._prefetch_key(request, 7),
                         R._prefetch_inflight)
        gate.release(R.PREFETCH_PRIORITY_NEXT, "busy")

    async def test_catalog_warm_batch_supersedes_previous(self):
        spawned = []

        def fake_spawn(coro):
            spawned.append(coro)
            coro.close()

        def items(start):
            rows = []
            for i in range(start, start + 6):
                item = CatalogItem(
                    id=str(i), provider="qishui", kind="song",
                    title=f"歌{i}", subtitle="歌手",
                    duration_ms=200000)
                item.metadata = {"artists": "歌手"}
                rows.append(item)
            return rows

        with patch.object(R, "_spawn", fake_spawn):
            self.assertEqual(R.warm_catalog_songs(items(1)), 6)
            first_generation = R._prefetch_head_generation[0]
            self.assertEqual(R.warm_catalog_songs(items(101)), 6)
        self.assertGreater(R._prefetch_head_generation[0],
                           first_generation)
        # A queued item from the first draw now stale-drops at
        # the gate instead of racing a song out of the window.
        R._prefetch_gate = R._PrefetchGate(3)
        stale_req = R.ResolveRequest(
            title="歌1", artists=["歌手"], duration_ms=200000,
            platform="qs", platform_id="1")
        called = []

        async def forbidden(*args, **kwargs):
            called.append(args)
            return 404, {}

        with patch.object(R, "_resolve_track", forbidden):
            await asyncio.wait_for(R._prefetch_one(
                stale_req, 0, first_generation,
                priority=R.PREFETCH_PRIORITY_HEAD), 2)
        self.assertEqual(called, [])

    def test_upgrade_concurrency_cap_stamps_no_spell(self):
        R._upgrade_inflight.update({"a", "b"})
        request = req("升级歌")
        digest = R._song_digest(request)
        self.assertFalse(R._schedule_upgrade(request, 7, digest))
        # Refused for concurrency, not attempted: no spell is
        # stamped, so the next play/hit re-asks.
        self.assertNotIn(digest, R._upgrade_attempts)
        self.assertNotIn(digest, R._upgrade_inflight)


class FamiliarFeedPathTests(unittest.IsolatedAsyncioTestCase):
    async def test_shared_client_reused_and_recreated(self):
        account = account_qishui.QishuiAccount()
        first = account._shared_client("_feed_client", timeout=12,
                                       trust_env=False)
        second = account._shared_client("_feed_client", timeout=12,
                                        trust_env=False)
        self.assertIs(first, second)
        await first.aclose()
        third = account._shared_client("_feed_client", timeout=12,
                                       trust_env=False)
        self.assertIsNot(first, third)
        await third.aclose()

    async def test_cookie_persist_off_response_path(self):
        account = account_qishui.QishuiAccount()
        account._logged_in = True
        added = []

        class Context:
            async def add_cookies(self, cookies):
                added.extend(cookies)

        account.context = Context()
        gate = asyncio.Event()
        persisted = []

        async def slow_persist(keep_cookie_cache=False):
            await gate.wait()
            persisted.append(True)

        account._persist_throttled = slow_persist
        response = SimpleNamespace(cookies={"sessionid": "rotated"})
        # Returns while the storage_state dump is still blocked.
        # Since fix-feed1580 the jar absorb is background too;
        # the next page presents the rotated cookie from the
        # merged header cache instead of the jar.
        await asyncio.wait_for(
            account._absorb_response_cookies(response), 1)
        self.assertEqual(added, [])
        self.assertEqual(persisted, [])
        gate.set()
        await asyncio.gather(*account._persist_tasks)
        self.assertEqual([c["name"] for c in added], ["sessionid"])
        self.assertEqual(persisted, [True])


if __name__ == "__main__":
    unittest.main()
