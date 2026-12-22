"""2026-12-22 19:31-19:34 production shape: the same song ran
prefetch at priority 0 AND priority 1 (catalog warm under user 0 /
head vs the client's next window under the real user -- the
per-user prefetch key never matched), each copy holding a gate
slot, queue_ms to 9.6s; identity misses dragged 4.3s on a
depleted 1-2 searcher pool re-asked serially per keyword.

Fixes covered: one song, one queued prefetch (later requests
merge + promote + protect from stale-drop), and a background
identity search on a depleted pool stops after a slow first
keyword round every platform answered, instead of serially
re-asking the same searchers for the remaining variants.
"""
import asyncio
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app import resolve as R


def req(title="后会无期", artist="邓紫棋"):
    return R.ResolveRequest(title=title, artists=[artist],
                            duration_ms=239000, platform="qs",
                            platform_id="1")


def item(title="后会无期"):
    return {"title": title, "artists": ["邓紫棋"],
            "duration_ms": 239000, "platform": "qs",
            "platform_id": "1"}


class StateMixin(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._saved = (
            set(R._prefetch_inflight),
            dict(R._prefetch_inflight_owners),
            dict(R._prefetch_song_inflight),
            dict(R._prefetch_generation),
            dict(R._prefetch_latest_keys),
            dict(R._prefetch_head_generation),
            dict(R._prefetch_head_latest_keys),
            R._prefetch_gate,
            dict(R._identity_cache),
            dict(R._identity_miss_cache),
            dict(R._identity_inflight),
            R._background_identity_active,
            list(R._background_identity_queue))
        R._prefetch_inflight.clear()
        R._prefetch_inflight_owners.clear()
        R._prefetch_song_inflight.clear()
        R._prefetch_generation.clear()
        R._prefetch_latest_keys.clear()
        R._prefetch_head_generation.clear()
        R._prefetch_head_latest_keys.clear()
        R._prefetch_gate = None
        R._identity_cache.clear()
        R._identity_miss_cache.clear()
        R._identity_inflight.clear()
        R._background_identity_active = 0
        R._background_identity_queue.clear()

    def tearDown(self):
        (inflight, owners, songs, gen, latest, head_gen,
         head_latest, gate, id_cache, miss_cache, id_inflight,
         active, queue) = self._saved
        R._prefetch_inflight.clear()
        R._prefetch_inflight.update(inflight)
        R._prefetch_inflight_owners.clear()
        R._prefetch_inflight_owners.update(owners)
        R._prefetch_song_inflight.clear()
        R._prefetch_song_inflight.update(songs)
        R._prefetch_generation.clear()
        R._prefetch_generation.update(gen)
        R._prefetch_latest_keys.clear()
        R._prefetch_latest_keys.update(latest)
        R._prefetch_head_generation.clear()
        R._prefetch_head_generation.update(head_gen)
        R._prefetch_head_latest_keys.clear()
        R._prefetch_head_latest_keys.update(head_latest)
        R._prefetch_gate = gate
        R._identity_cache.clear()
        R._identity_cache.update(id_cache)
        R._identity_miss_cache.clear()
        R._identity_miss_cache.update(miss_cache)
        R._identity_inflight.clear()
        R._identity_inflight.update(id_inflight)
        R._background_identity_active = active
        R._background_identity_queue.clear()
        R._background_identity_queue.extend(queue)


class PrefetchMergeTests(StateMixin):
    async def test_warm_then_next_merges_one_race(self):
        # Catalog warm (user 0, head) queues first; the client's
        # next-track batch for the same song must merge into it
        # (inflight=1, queued=0), not queue a second race.
        races = []
        release = asyncio.Event()

        async def fake_resolve(rq, user_id, log=True,
                               background=False, **kw):
            races.append((rq.title, user_id))
            await release.wait()
            return 200, {}

        async def not_cached(rq):
            return False

        warm_req = req()
        generation = R._prefetch_register_batch(
            0, {R._prefetch_key(warm_req, 0)},
            priority=R.PREFETCH_PRIORITY_HEAD)
        with patch.object(R, "_resolve_track", fake_resolve), \
                patch.object(R, "_resolved_peek_warm",
                             lambda rq: False), \
                patch.object(R, "_already_cached", not_cached), \
                patch.object(R, "_cancel_stale_queued_downloads",
                             lambda reqs: None), \
                patch.object(R.runtime, "allowed",
                             lambda *a: True):
            R._queue_prefetch(warm_req, 0, generation,
                              R.PREFETCH_PRIORITY_HEAD)
            await asyncio.sleep(0.05)
            result = await R.prefetch_tracks(
                payload={"items": [item()]},
                user=SimpleNamespace(id=77003))
            self.assertEqual(result["queued"], 0, result)
            self.assertEqual(result["inflight"], 1, result)
            entry = R._prefetch_song_entry(req())
            self.assertIsNotNone(entry)
            self.assertEqual(entry["priority"],
                             R.PREFETCH_PRIORITY_NEXT)
            release.set()
            await asyncio.sleep(0.05)
        # Exactly one race ran for the song.
        self.assertEqual(races, [("后会无期", 0)])
        self.assertIsNone(R._prefetch_song_entry(req()))

    async def test_next_then_warm_merges(self):
        # Reverse order: next window first, catalog warm of the
        # same song merges instead of queueing at head.
        release = asyncio.Event()
        races = []

        async def fake_resolve(rq, user_id, log=True,
                               background=False, **kw):
            races.append(user_id)
            await release.wait()
            return 200, {}

        async def not_cached(rq):
            return False

        with patch.object(R, "_resolve_track", fake_resolve), \
                patch.object(R, "_resolved_peek_warm",
                             lambda rq: False), \
                patch.object(R, "_already_cached", not_cached), \
                patch.object(R, "_cancel_stale_queued_downloads",
                             lambda reqs: None), \
                patch.object(R.runtime, "allowed",
                             lambda *a: True):
            result = await R.prefetch_tracks(
                payload={"items": [item()]},
                user=SimpleNamespace(id=77003))
            self.assertEqual(result["queued"], 1, result)
            await asyncio.sleep(0.05)
            warm_items = [SimpleNamespace(
                title="后会无期", subtitle="邓紫棋", id="1",
                duration_ms=239000,
                metadata={"artists": "邓紫棋"})]
            self.assertEqual(R.warm_catalog_songs(warm_items), 0)
            release.set()
            await asyncio.sleep(0.05)
        self.assertEqual(races, [77003])

    async def test_merged_item_survives_feed_refill_stale_drop(self):
        # The merged warm item is governed by user 0's head
        # generations; a feed refill (new head batch without the
        # song) must not stale-drop it while it sits in the
        # listener's latest next window.
        gate = R._get_prefetch_gate()
        holders = [asyncio.create_task(
            gate.acquire(0, lambda: False, f"hold{i}"))
            for i in range(R.PREFETCH_CONCURRENCY)]
        await asyncio.sleep(0.02)
        warm_req = req()
        generation = R._prefetch_register_batch(
            0, {R._prefetch_key(warm_req, 0)},
            priority=R.PREFETCH_PRIORITY_HEAD)
        races = []

        async def fake_resolve(rq, user_id, log=True,
                               background=False, **kw):
            races.append(user_id)
            return 200, {}

        async def not_cached(rq):
            return False

        with patch.object(R, "_resolve_track", fake_resolve), \
                patch.object(R, "_resolved_peek_warm",
                             lambda rq: False), \
                patch.object(R, "_already_cached", not_cached), \
                patch.object(R, "_cancel_stale_queued_downloads",
                             lambda reqs: None), \
                patch.object(R.runtime, "allowed",
                             lambda *a: True):
            R._queue_prefetch(warm_req, 0, generation,
                              R.PREFETCH_PRIORITY_HEAD)
            await asyncio.sleep(0.02)
            result = await R.prefetch_tracks(
                payload={"items": [item()]},
                user=SimpleNamespace(id=77003))
            self.assertEqual(result["inflight"], 1, result)
            # Feed refill: user 0 head batch without the song.
            R._prefetch_register_batch(
                0, set(), priority=R.PREFETCH_PRIORITY_HEAD)
            gate.drop_stale()
            await asyncio.sleep(0.02)
            # Still queued (promoted to next), not dropped.
            self.assertIsNotNone(R._prefetch_song_entry(req()))
            for i in range(R.PREFETCH_CONCURRENCY):
                gate.release(0, f"hold{i}")
            await asyncio.sleep(0.05)
        self.assertEqual(races, [0])
        for holder in holders:
            holder.cancel()


def sources(*ids):
    return [{"id": i, "name": f"s{i}", "script_hash": f"h{i}"}
            for i in ids]


def caps(mapping):
    return {i: {p: {"actions": ["search"], "qualitys": ["flac"]}}
            for i, p in mapping.items()}


class IdentityMissBudgetTests(StateMixin):
    async def test_slow_first_round_depleted_pool_stops(self):
        # Scaled production miss: one searcher answers empty in
        # 0.2s (prod ~2.1s under contention, slow-round bound
        # scaled to 0.1). The core-only keyword must not re-ask
        # it serially; the miss takes the retry cooldown, never
        # the negative cache (the unlaunched keyword might have
        # found it; a tap still searches it).
        calls = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls.append(info["keyword"])
            await asyncio.sleep(0.2)
            return {"results": [{"name": "别的歌", "singer": "别人",
                                 "id": "x", "interval": "03:59"}]}

        song = req()
        with patch.object(R.pool, "call", fake), \
                patch.object(
                    R, "BACKGROUND_IDENTITY_SLOW_ROUND_SECONDS",
                    0.1):
            started = time.monotonic()
            pick = await R._search_identity(
                song, sources(101), caps({101: "kw"}), ["kw"],
                2.0, background=True)
            elapsed = time.monotonic() - started
        self.assertIsNone(pick)
        self.assertEqual(len(calls), 1, calls)
        self.assertLess(elapsed, 0.35)
        key = R._identity_cache_key(song, ["kw"])
        self.assertNotIn(key, R._identity_miss_cache)

    async def test_healthy_first_round_still_searches_variants(self):
        # A fast first round (healthy searcher) keeps the full
        # keyword chain: the core-only keyword finds the pick
        # the core+artist keyword missed.
        calls = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls.append(info["keyword"])
            await asyncio.sleep(0.02)
            if "邓紫棋" in info["keyword"]:
                return {"results": [
                    {"name": "别的歌", "singer": "别人", "id": "x",
                     "interval": "03:59"}]}
            return {"results": [
                {"name": "后会无期", "singer": "邓紫棋", "id": "k1",
                 "interval": "03:59"}]}

        with patch.object(R.pool, "call", fake):
            pick = await R._search_identity(
                req(), sources(101), caps({101: "kw"}), ["kw"],
                2.0, background=True)
        self.assertIsNotNone(pick)
        self.assertEqual(pick["id"], "k1")
        self.assertEqual(len(calls), 2, calls)

    async def test_foreground_never_early_stops(self):
        # A tap searches every keyword even on a depleted pool
        # after a slow first round.
        calls = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls.append(info["keyword"])
            await asyncio.sleep(0.2)
            return {"results": [{"name": "别的歌", "singer": "别人",
                                 "id": "x", "interval": "03:59"}]}

        with patch.object(R.pool, "call", fake), \
                patch.object(
                    R, "BACKGROUND_IDENTITY_SLOW_ROUND_SECONDS",
                    0.1):
            pick = await R._search_identity(
                req(), sources(101), caps({101: "kw"}), ["kw"],
                2.0, background=False)
        self.assertIsNone(pick)
        self.assertEqual(len(calls), 2, calls)
