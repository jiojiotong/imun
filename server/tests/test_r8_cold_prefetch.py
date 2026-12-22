"""2026-12-20 cold-prefetch / dead-source / duplicate-prefetch fixes.

Production shape (02:38 CST log): feed 1.2-1.4s and warm switches
17-32ms were fine, but a cold warm batch took 3.6-12.1s per song,
identity misses burned the full 6s and never negative-cached
(不如当你死掉了就好 answered=2 abandoned=1 negative_cached=False,
then retry-cooldown on every batch), 幻音音源's NXDOMAIN endpoint
(music-dl.sayqz.com) launched first-wave batch after batch, and
53/99 prefetch dones were <200ms address-cache repeats re-queued
by every rewarm (cached=0 on all 24 batches).

Root causes covered here: the hedge launched into a 1.1s cap
window a 1.3-1.5s search cannot answer inside; a slow platform
searcher abandoned at the soft cap blocked every absence proof
forever; the third warm song queued behind a 2-wide identity cap
and the queue wait ate its deadline; a dead candidate was
cancelled by the winner's grace before its verdict could record
health; address-warm repeats held prefetch slots.
"""
import asyncio
import tempfile
import time
import unittest
from unittest.mock import patch

from app import audio_sources
from app import resolve as R
from app.config import settings


def req(title="晴天", artist="周杰伦"):
    return R.ResolveRequest(title=title, artists=[artist] if artist else [],
                            duration_ms=269000, platform="qs",
                            platform_id="1")


def sources(*ids):
    return [{"id": i, "name": f"s{i}", "script_hash": f"h{i}"}
            for i in ids]


def caps(mapping):
    return {i: {p: {"actions": ["search"], "qualitys": ["flac"]}}
            for i, p in mapping.items()}


class ColdPrefetchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._saved = (
            dict(R._health), R._health_loaded, R._identity_loaded,
            dict(R._identity_cache), dict(R._identity_miss_cache),
            dict(R._identity_inflight), dict(R._resolved_cache),
            dict(R._search_slow_until), dict(R._dead_endpoints),
            dict(R._dead_hosts), dict(R._prefetch_satisfied),
            set(R._prefetch_inflight), R._prefetch_semaphore,
            R._background_identity_active,
            settings.song_cache_dir, settings.song_cache_nas_dir)
        settings.song_cache_dir = self._tmp.name + "/cache"
        settings.song_cache_nas_dir = self._tmp.name + "/nas"
        R._health.clear()
        R._health_loaded = True
        R._identity_loaded = True
        R._identity_cache.clear()
        R._identity_miss_cache.clear()
        R._identity_inflight.clear()
        R._resolved_cache.clear()
        R._search_slow_until.clear()
        R._search_unsupported_until.clear()
        R._search_error_until.clear()
        R._search_error_streak.clear()
        R._dead_endpoints.clear()
        R._dead_hosts.clear()
        R._prefetch_satisfied.clear()
        R._prefetch_inflight.clear()
        R._background_identity_active = 0
        R._background_identity_queue.clear()
        R._health[101] = {
            "s": 0, "f": 0, "streak": 0, "last_fail": 0.0,
            "last_ok": 0.0, "ss": 10, "sf": 0,
            "last_search": time.time(), "hash": "h101"}

    def tearDown(self):
        for timer in (R._health_timer, R._identity_timer):
            if timer is not None:
                timer.cancel()
        (health, loaded, id_loaded, identity, miss, inflight,
         resolved, slow, dead_ep, dead_hosts, satisfied,
         prefetch_inflight, semaphore, active,
         cache_dir, nas_dir) = self._saved
        R._health.clear(); R._health.update(health)
        R._health_loaded = loaded
        R._identity_loaded = id_loaded
        R._identity_cache.clear(); R._identity_cache.update(identity)
        R._identity_miss_cache.clear()
        R._identity_miss_cache.update(miss)
        R._identity_inflight.clear()
        R._identity_inflight.update(inflight)
        R._resolved_cache.clear(); R._resolved_cache.update(resolved)
        R._search_slow_until.clear()
        R._search_slow_until.update(slow)
        R._search_unsupported_until.clear()
        R._search_error_until.clear()
        R._search_error_streak.clear()
        R._dead_endpoints.clear(); R._dead_endpoints.update(dead_ep)
        R._dead_hosts.clear(); R._dead_hosts.update(dead_hosts)
        R._prefetch_satisfied.clear()
        R._prefetch_satisfied.update(satisfied)
        R._prefetch_inflight.clear()
        R._prefetch_inflight.update(prefetch_inflight)
        R._prefetch_semaphore = semaphore
        R._background_identity_active = active
        settings.song_cache_dir = cache_dir
        settings.song_cache_nas_dir = nas_dir
        self._tmp.cleanup()

    async def test_hedge_not_launched_into_unanswerable_window(self):
        # Scaled production miss: search answers empty in 0.14
        # (prod 1.4s), soft cap 0.25 (prod 2.5s) leaves 0.11 --
        # less than a search latency. The hedge must not launch.
        calls = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls.append(source["id"])
            await asyncio.sleep(0.14)
            return {"results": [{"name": "别的歌", "singer": "别人",
                                 "id": "x", "interval": "04:29"}]}

        with patch.object(R.pool, "call", fake), \
                patch.object(R, "BACKGROUND_KEYWORD_SOFT_CAP", 0.25), \
                patch.object(R, "HEDGE_MIN_WINDOW_SECONDS", 0.16), \
                patch.object(R, "KEYWORD_LAUNCH_FLOOR_SECONDS", 0.16):
            pick = await R._search_identity(
                req("不如当你死掉了就好(狂暴后朋克版)", "某歌手"),
                sources(101, 102), caps({101: "kw", 102: "kw"}),
                ["kw"], 0.6, background=True)
        self.assertIsNone(pick)
        # Three keywords, one call each, no abandoned hedge.
        self.assertEqual(calls, [101, 101, 101])
        key = R._identity_cache_key(
            req("不如当你死掉了就好(狂暴后朋克版)", "某歌手"), ["kw"])
        self.assertIn(key, R._identity_miss_cache)

    async def test_slow_searcher_benched_and_miss_negative_caches(self):
        # Prod shape: kw answers empty fast, tx searcher hangs past
        # the soft cap and is benched for prefetch. The bench
        # takes effect in the SAME round's absence proof, so the
        # proven kw miss negative-caches in round 1 (it used to
        # wait for a retry-cooldown round that only re-proved
        # it); round 2 hits the negative cache and asks nobody.
        calls = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls.append((source["id"], platform))
            await asyncio.sleep(0.05 if platform == "kw" else 5)
            return {"results": [{"name": "别的歌", "singer": "别人",
                                 "id": "x", "interval": "04:29"}]}

        song = req("不如当你死掉了就好(狂暴后朋克版)", "")
        with patch.object(R.pool, "call", fake), \
                patch.object(R, "BACKGROUND_KEYWORD_SOFT_CAP", 0.2), \
                patch.object(R, "SEARCH_SLOW_FAIR_WINDOW_SECONDS", 0.1), \
                patch.object(R, "KEYWORD_LAUNCH_FLOOR_SECONDS", 0.05):
            pick = await R._search_identity(
                song, sources(101, 103),
                caps({101: "kw", 103: "tx"}),
                ["tx", "kg", "kw"], 2.0, background=True)
            self.assertIsNone(pick)
            self.assertIn((103, "h103", "tx"), R._search_slow_until)
            key = R._identity_cache_key(song, ["tx", "kg", "kw"])
            self.assertIn(key, R._identity_miss_cache)
            calls.clear()
            pick = await R._search_identity(
                song, sources(101, 103),
                caps({101: "kw", 103: "tx"}),
                ["tx", "kg", "kw"], 2.0, background=True)
        self.assertIsNone(pick)
        self.assertEqual(calls, [])
        self.assertIn(key, R._identity_miss_cache)

    async def test_trailing_keyword_skipped_still_negative_caches(self):
        # Two proven keyword rounds, third keyword has less than a
        # search latency left: do not launch it, and the miss
        # negative-caches instead of re-paying after cooldown.
        calls = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls.append(info["keyword"])
            await asyncio.sleep(0.14)
            return {"results": [{"name": "别的歌", "singer": "别人",
                                 "id": "x", "interval": "04:29"}]}

        song = req("不如当你死掉了就好(狂暴后朋克版)", "某歌手")
        with patch.object(R.pool, "call", fake), \
                patch.object(R, "BACKGROUND_KEYWORD_SOFT_CAP", 0.25), \
                patch.object(R, "HEDGE_MIN_WINDOW_SECONDS", 0.16), \
                patch.object(R, "KEYWORD_LAUNCH_FLOOR_SECONDS", 0.16):
            started = time.monotonic()
            pick = await R._search_identity(
                song, sources(101), caps({101: "kw"}), ["kw"], 0.4,
                background=True)
            elapsed = time.monotonic() - started
        self.assertIsNone(pick)
        self.assertEqual(len(calls), 2)
        self.assertLess(elapsed, 0.38)
        key = R._identity_cache_key(song, ["kw"])
        self.assertIn(key, R._identity_miss_cache)

    async def test_identity_cap_matches_prefetch_concurrency(self):
        # Six cold songs: three searches run at once (the old
        # 2-wide cap serialized the warm batch into three waves).
        running = 0
        peak = 0

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0.2)
            running -= 1
            name = info["keyword"].split()[0]
            return {"results": [{"name": name, "singer": "歌手",
                                 "id": "k" + name,
                                 "interval": "04:29"}]}

        with patch.object(R.pool, "call", fake):
            picks = await asyncio.gather(*(
                R._search_identity(
                    req(f"歌{i}", "歌手"), sources(101, 102),
                    caps({101: "kw", 102: "kw"}), ["kw"], 5.0,
                    background=True)
                for i in range(6)))
        self.assertTrue(all(picks))
        self.assertEqual(peak, R.BACKGROUND_IDENTITY_CONCURRENCY)
        self.assertGreaterEqual(R.BACKGROUND_IDENTITY_CONCURRENCY,
                                R.PREFETCH_CONCURRENCY)

    async def test_queued_identity_deadline_starts_at_slot(self):
        # Cap 1: the second search queues a full search latency.
        # Its deadline runs from slot acquisition, so it still
        # answers instead of being truncated into an abandoned
        # miss by the queue wait.
        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            await asyncio.sleep(0.3)
            name = info["keyword"].split()[0]
            return {"results": [{"name": name, "singer": "歌手",
                                 "id": "k" + name,
                                 "interval": "04:29"}]}

        with patch.object(R.pool, "call", fake), \
                patch.object(R, "BACKGROUND_IDENTITY_CONCURRENCY", 1):
            picks = await asyncio.gather(
                R._search_identity(
                    req("歌甲", "歌手"), sources(101),
                    caps({101: "kw"}), ["kw"], 0.35, background=True),
                R._search_identity(
                    req("歌乙", "歌手"), sources(101),
                    caps({101: "kw"}), ["kw"], 0.35, background=True))
        self.assertTrue(all(picks))

    async def test_dead_endpoint_no_race_and_host_shortcut(self):
        srcs = [
            {"id": 201, "name": "幻音音源", "script_hash": "h201",
             "capabilities": {"kw": {"actions": ["musicUrl"],
                                     "qualitys": ["flac"]}}},
            {"id": 202, "name": "healthy", "script_hash": "h202",
             "capabilities": {"kw": {"actions": ["musicUrl"],
                                     "qualitys": ["flac"]}}}]
        bucket_caps = {s["id"]: s["capabilities"] for s in srcs}
        calls = []
        fetches = []
        probes = []

        async def fake(source, platform, action, info,
                       timeout=None, background=False, **kw):
            calls.append(source["id"])
            if source["id"] == 201:
                await asyncio.sleep(0.02)
                return {"url": "https://music-dl.sayqz.com/api/?id=1"}
            await asyncio.sleep(0.05)
            return {"url": "https://cdn.example.com/song.flac"}

        def fake_fetch(url, **kw):
            fetches.append(url)
            raise audio_sources.ScriptError(
                "地址域名不存在", status=502, kind="dead")

        def fake_probe(url, duration_ms, timeout_seconds=6.0):
            probes.append(url)
            if "sayqz" in url:
                return {"ok": False, "kind": "dead",
                        "message": "地址域名不存在"}
            return {"ok": True, "kind": "playable", "message": ""}

        song = req()
        with patch.object(R.pool, "call", fake), \
                patch.object(R.audio_sources, "fetch_public",
                             fake_fetch), \
                patch.object(R.audio_sources, "probe_media",
                             fake_probe):
            buckets = R._build_buckets(song, srcs, bucket_caps,
                                       {"kw": "kw1"})
            outcome = await R._race_buckets(
                buckets, song, time.monotonic() + 5, [],
                background=True)
            self.assertEqual(outcome[0].source["id"], 202)
            await asyncio.sleep(0.1)  # cancelled candidate settles
            # The NXDOMAIN verdict benched the endpoint even though
            # the winner's grace cancelled the candidate.
            self.assertTrue(R._dead_endpoint_benched(srcs[0], "kw"))
            # Next race: the dead-benched source does not race at
            # all (second-wave demotion still launched it whenever
            # the healthy wave took over the wave delay), so it is
            # never even called.
            calls.clear()
            buckets = R._build_buckets(song, srcs, bucket_caps,
                                       {"kw": "kw1"})
            raced = [c.source["id"] for b in buckets.values()
                     for c in b]
            self.assertEqual(raced, [202])
            outcome = await R._race_buckets(
                buckets, song, time.monotonic() + 5, [],
                background=True)
            self.assertEqual(outcome[0].source["id"], 202)
            self.assertEqual(calls, [202])
            # A candidate returning the dead host itself (another
            # source, direct address) short-circuits: no unwrap
            # fetch, no probe.
            fetches.clear(); probes.clear()
            candidate = R._Candidate(
                {"id": 203, "name": "other", "script_hash": "h203"},
                "kw", "flac", {"songmid": "kw1"})

            async def dead_url(source, platform, action, info,
                               timeout=None, background=False, **kw):
                return {"url": "https://music-dl.sayqz.com/a.flac"}

            with patch.object(R.pool, "call", dead_url):
                kind, _url, _reason, _ms = await R._run_candidate(
                    candidate, song, time.monotonic() + 5,
                    background=True)
            self.assertEqual(kind, "dead")
            self.assertEqual(fetches, [])
            self.assertEqual(probes, [])

    async def test_prefetch_warm_repeat_skips_slot_and_satisfied(self):
        song = req()
        candidate = R._Candidate(
            {"id": 202, "name": "healthy", "script_hash": "h202"},
            "kw", "flac", {"songmid": "kw1"})
        R._store_resolved(song, candidate,
                          "https://cdn.example.com/song.flac",
                          confirmed=True)
        self.assertTrue(R._resolved_peek_warm(song))
        # Not satisfied until a prefetch actually resolved it.
        self.assertFalse(R._prefetch_satisfied_warm(song))

        resolved_calls = []

        async def fake_resolve(r, user_id, log=True, background=False):
            resolved_calls.append(r.title)
            return 200, {}

        async def fake_cached(r):
            return False

        # Zero prefetch slots: a cold song would block here, the
        # address-warm repeat must not.
        R._prefetch_semaphore = asyncio.Semaphore(0)
        R._prefetch_inflight.add(R._prefetch_key(song, 7))
        with patch.object(R, "_resolve_track", fake_resolve), \
                patch.object(R, "_already_cached", fake_cached):
            await asyncio.wait_for(R._prefetch_one(song, 7, 0), 2)
        self.assertEqual(resolved_calls, ["晴天"])
        # Now satisfied + warm: rewarm batches count it cached.
        self.assertTrue(R._prefetch_satisfied_warm(song))
        # Address gone stale: no longer satisfied-warm, it queues
        # again and re-ensures.
        for entry in R._resolved_cache.values():
            entry["verified_at"] = time.monotonic() \
                - R.RESOLVED_FRESH_SECONDS - 1
        self.assertFalse(R._prefetch_satisfied_warm(song))


if __name__ == "__main__":
    unittest.main()
