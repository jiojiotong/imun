"""bug1 (server race/cache): residual bugs reproduced before fix.

- joined file lookup retried a genuine miss: a tap joining a
  prefetch lookup paid a second full local+NAS lookup before its
  race on every genuine miss.
- identity pick on a search-only platform (no musicUrl source)
  was cached 24h and the variant peek handed it back forever, so
  raceable platforms were never searched again.
"""
import asyncio
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
_tmp = tempfile.mkdtemp(prefix="imun-bug1-test-")
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_tmp}/db.sqlite")
os.environ.setdefault("JWT_SECRET", "x" * 44)
os.environ.setdefault("SONG_CACHE_DIR", f"{_tmp}/cache")
os.environ.setdefault("SONG_CACHE_NAS_DIR", f"{_tmp}/nas")

from app import resolve as R  # noqa: E402


def req(**kw):
    data = dict(title="Song", artists=["A"], duration_ms=200000,
                quality="auto")
    data.update(kw)
    return R.ResolveRequest(**data)


class LookupJoinTest(unittest.TestCase):
    def setUp(self):
        R._lookup_inflight.clear()

    def tearDown(self):
        R._lookup_inflight.clear()

    def test_joined_genuine_miss_looks_up_once(self):
        calls = []

        def fake_lookup(digest, quality):
            calls.append(digest)
            time.sleep(0.1)
            return None

        async def run():
            now = time.monotonic()
            leader = asyncio.create_task(R._lookup_file(
                "d" * 16, "auto", deadline=now + 0.3))
            await asyncio.sleep(0.02)
            follower = asyncio.create_task(R._lookup_file(
                "d" * 16, "auto", deadline=now + 1.2))
            return await asyncio.gather(leader, follower)

        with patch.object(R.song_cache, "lookup", fake_lookup):
            self.assertEqual(asyncio.run(run()), [None, None])
        self.assertEqual(len(calls), 1)

    def test_joined_leader_drop_retries_and_hits(self):
        calls = []
        hit = ({"quality": "flac"}, "local")

        def fake_lookup(digest, quality):
            calls.append(digest)
            if len(calls) == 1:
                # Leader dropped at its own deadline (slot wait):
                # answers None only when that deadline arrives.
                time.sleep(0.3)
                return None
            return hit

        async def run():
            now = time.monotonic()
            leader = asyncio.create_task(R._lookup_file(
                "e" * 16, "auto", deadline=now + 0.3))
            await asyncio.sleep(0.02)
            follower = asyncio.create_task(R._lookup_file(
                "e" * 16, "auto", deadline=now + 1.2))
            return await asyncio.gather(leader, follower)

        with patch.object(R.song_cache, "lookup", fake_lookup):
            leader_res, follower_res = asyncio.run(run())
        self.assertIsNone(leader_res)
        self.assertEqual(follower_res, hit)
        self.assertEqual(len(calls), 2)


class UnraceablePickTest(unittest.TestCase):
    def setUp(self):
        self._saved = (dict(R._identity_cache),
                       dict(R._identity_miss_cache),
                       dict(R._identity_inflight),
                       dict(R._resolved_cache),
                       R._health_loaded, R._identity_loaded)
        R._identity_cache.clear()
        R._identity_miss_cache.clear()
        R._identity_inflight.clear()
        R._resolved_cache.clear()
        R._health_loaded = True
        R._identity_loaded = True

    def tearDown(self):
        for timer in (R._health_timer, R._identity_timer):
            if timer is not None:
                timer.cancel()
        (identity, miss, inflight, resolved,
         health_loaded, identity_loaded) = self._saved
        R._identity_cache.clear(); R._identity_cache.update(identity)
        R._identity_miss_cache.clear()
        R._identity_miss_cache.update(miss)
        R._identity_inflight.clear()
        R._identity_inflight.update(inflight)
        R._resolved_cache.clear(); R._resolved_cache.update(resolved)
        R._health_loaded = health_loaded
        R._identity_loaded = identity_loaded

    def test_unraceable_pick_evicted_and_raceable_platform_searched(self):
        kw_only = [{"id": 1, "name": "kwsearch", "script_hash": "a",
                    "capabilities": {"kw": {
                        "actions": ["search"], "qualitys": []}}}]
        with_tx = kw_only + [{"id": 2, "name": "txboth",
                              "script_hash": "b",
                              "capabilities": {"tx": {
                                  "actions": ["search", "musicUrl"],
                                  "qualitys": ["flac"]}}}]
        state = {"sources": kw_only}
        calls = []

        async def fake_call(source, platform, action, info,
                            timeout=None, background=False,
                            yield_wait=True):
            calls.append((platform, action))
            if action == "search":
                return {"results": [{
                    "name": "Song", "singer": "A",
                    "interval": "03:20", "id": f"{platform}1"}]}
            return {"url": "https://x/song.flac"}

        async def fake_worker_for(source):
            return None

        async def fake_probe(url, dur, timeout):
            return {"ok": True, "actual_quality": None}

        async def fake_unwrap(url, timeout, **kw):
            return url

        async def no_lookup(digest, quality, deadline=None):
            return None

        async def no_resolved(request, background=False):
            return None

        async def run():
            first = await R._resolve_track_inner(req(), 1,
                                                 background=True)
            state["sources"] = with_tx
            second = await R._resolve_track_inner(req(), 1,
                                                  background=False)
            return first, second

        with patch.object(R, "_load_sources",
                          lambda: state["sources"]), \
                patch.object(R.pool, "call", fake_call), \
                patch.object(R.pool, "worker_for", fake_worker_for), \
                patch.object(R, "_probe", fake_probe), \
                patch.object(R, "_unwrap_endpoint", fake_unwrap), \
                patch.object(R, "_lookup_file", no_lookup), \
                patch.object(R, "_resolved_cache_hit", no_resolved), \
                patch.object(R.song_cache, "schedule_download",
                             lambda *a, **kw: False):
            (status1, _body1), (status2, body2) = asyncio.run(run())
        self.assertEqual(status1, 404)
        self.assertEqual(status2, 200)
        self.assertEqual(body2["platform"], "tx")
        self.assertIn(("tx", "search"), calls)


if __name__ == "__main__":
    unittest.main()
