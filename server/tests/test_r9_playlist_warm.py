"""2026-12-20 playlist cold-start preheat + prefetch priority.

Production shape: opening a playlist warmed nothing, pressing
play resolved the first song cold (3476ms), and only then did the
client warm the next three -- which queued queue_ms=4194/4493
behind earlier FIFO prefetch work. The client now preheats the
playlist head on open (priority=head) and warms the next six in
parallel with the first resolve; the server grants prefetch
slots by priority (next-track window ahead of head/catalog
preheat; the playing song's foreground resolve never queues),
a head batch never supersedes or cancels the next window, and a
head item that enters the next window is promoted in place.
"""
import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app import resolve as R


def item(title):
    return {"title": title, "artists": ["歌手"], "duration_ms": 240000,
            "platform": "wy", "platform_id": title}


class PrefetchGateTests(unittest.IsolatedAsyncioTestCase):
    async def test_next_jumps_queued_head(self):
        gate = R._PrefetchGate(1)
        self.assertTrue(await gate.acquire(0, lambda: False, "run"))
        order = []

        async def waiter(priority, key):
            granted = await gate.acquire(priority, lambda: False, key)
            order.append((key, granted))
            gate.release()

        head = asyncio.create_task(waiter(R.PREFETCH_PRIORITY_HEAD, "h"))
        await asyncio.sleep(0.01)
        nxt = asyncio.create_task(waiter(R.PREFETCH_PRIORITY_NEXT, "n"))
        await asyncio.sleep(0.01)
        gate.release()
        await asyncio.gather(head, nxt)
        self.assertEqual(order, [("n", True), ("h", True)])
        self.assertEqual(gate.running, 0)

    async def test_stale_waiter_dropped_without_slot(self):
        dropped = []
        gate = R._PrefetchGate(1, on_stale_drop=dropped.append)
        self.assertTrue(await gate.acquire(0, lambda: False, "run"))
        stale = {"yes": False}
        task = asyncio.create_task(
            gate.acquire(1, lambda: stale["yes"], "old"))
        await asyncio.sleep(0.01)
        stale["yes"] = True
        gate.drop_stale()
        self.assertFalse(await asyncio.wait_for(task, 1))
        self.assertEqual(dropped, ["old"])
        self.assertEqual(gate.running, 1)
        gate.release()
        self.assertEqual(gate.running, 0)

    async def test_promote_queued_head(self):
        gate = R._PrefetchGate(1)
        self.assertTrue(await gate.acquire(0, lambda: False, "run"))
        order = []

        async def waiter(key):
            await gate.acquire(R.PREFETCH_PRIORITY_HEAD,
                               lambda: False, key)
            order.append(key)
            gate.release()

        first = asyncio.create_task(waiter("a"))
        await asyncio.sleep(0.01)
        second = asyncio.create_task(waiter("b"))
        await asyncio.sleep(0.01)
        gate.promote("b")
        gate.release()
        await asyncio.gather(first, second)
        self.assertEqual(order, ["b", "a"])


class PrefetchBatchClassTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._saved = (dict(R._prefetch_generation),
                       dict(R._prefetch_latest_keys),
                       dict(R._prefetch_head_generation),
                       dict(R._prefetch_head_latest_keys),
                       set(R._prefetch_inflight), R._prefetch_gate)
        R._prefetch_generation.clear()
        R._prefetch_latest_keys.clear()
        R._prefetch_head_generation.clear()
        R._prefetch_head_latest_keys.clear()
        R._prefetch_inflight.clear()
        R._prefetch_gate = None

    def tearDown(self):
        (gen, latest, head_gen, head_latest,
         inflight, gate) = self._saved
        R._prefetch_generation.clear()
        R._prefetch_generation.update(gen)
        R._prefetch_latest_keys.clear()
        R._prefetch_latest_keys.update(latest)
        R._prefetch_head_generation.clear()
        R._prefetch_head_generation.update(head_gen)
        R._prefetch_head_latest_keys.clear()
        R._prefetch_head_latest_keys.update(head_latest)
        R._prefetch_inflight.clear()
        R._prefetch_inflight.update(inflight)
        R._prefetch_gate = gate

    def test_head_batch_never_supersedes_next(self):
        R._prefetch_register_batch(7, {"n1"})
        R._prefetch_register_batch(
            7, {"h1"}, priority=R.PREFETCH_PRIORITY_HEAD)
        self.assertEqual(R._prefetch_generation[7], 1)
        self.assertEqual(R._prefetch_latest_keys[7], {"n1"})
        # A next batch supersedes head items outside its window.
        R._prefetch_register_batch(7, {"n2"})
        self.assertEqual(R._prefetch_head_latest_keys[7], {"n2"})

    async def test_head_payload_priority_and_no_download_cancel(self):
        spawned = []
        cancels = []

        async def fake_prefetch(rq, user_id, generation=0,
                                priority=0):
            spawned.append((rq.title, priority))

        async def not_cached(rq):
            return False

        with patch.object(R, "_prefetch_one", fake_prefetch), \
                patch.object(R, "_already_cached", not_cached), \
                patch.object(R, "_cancel_stale_queued_downloads",
                             lambda reqs: cancels.append(len(reqs))), \
                patch.object(R.runtime, "allowed", lambda *a: True):
            result = await R.prefetch_tracks(
                payload={"priority": "head",
                         "items": [item("甲"), item("乙")]},
                user=SimpleNamespace(id=77002))
            await asyncio.sleep(0.05)
            self.assertEqual(result["queued"], 2, result)
            self.assertEqual(
                spawned,
                [("甲", R.PREFETCH_PRIORITY_HEAD),
                 ("乙", R.PREFETCH_PRIORITY_HEAD)])
            # Browsing a playlist must not cancel queued downloads.
            self.assertEqual(cancels, [])
            R._prefetch_inflight.clear()
            result = await R.prefetch_tracks(
                payload={"items": [item("丙")]},
                user=SimpleNamespace(id=77002))
            await asyncio.sleep(0.05)
            self.assertEqual(result["queued"], 1, result)
            self.assertEqual(spawned[-1],
                             ("丙", R.PREFETCH_PRIORITY_NEXT))
            self.assertEqual(cancels, [1])
