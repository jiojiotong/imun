"""Deep audit round 5, passes 1-10 regressions.

1 dedupe bucket boundary, 2 prefetch vs foreground inflight,
3 undeclared quality tier, 4 health accounting (confirm /
cancelled race / search keywords / flush dirty), 5 identity
recognition (mixed billing, hit id/duration, version suffix,
Part One), 6 unknown-duration identity pick, 7 resolved entry
source slimming, 8 explicit-tier upgrade + NAS==local prune,
9 lx.request body caps + permission fallback warning,
10 claimed-vs-actual download, gzip size check, startup
NAS sync batches.
"""
import asyncio
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app import lx_runtime, song_cache
from app import resolve as R
from app.config import settings


def req(**kw):
    data = dict(title="晴天", artists=["周杰伦"], duration_ms=269000,
                platform="wy", platform_id="1")
    data.update(kw)
    return R.ResolveRequest(**data)


def cand(sid, token="flac", rank=0, undeclared=False):
    candidate = R._Candidate(
        {"id": sid, "name": f"s{sid}", "script_hash": "h",
         "script": "x" * 1000, "capabilities": {}},
        "wy", token, {"songmid": "1"}, rank)
    candidate.undeclared = undeclared
    return candidate


class Round5Test(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._saved = (
            dict(R._health), R._health_loaded, R._identity_loaded,
            R._last_winner, R._last_winner_platform,
            dict(R._resolved_cache), dict(R._identity_cache),
            dict(R._identity_miss_cache), dict(R._inflight),
            set(R._prefetch_inflight), dict(R._prefetch_generation),
            dict(R._prefetch_latest_keys), dict(R._upgrade_attempts),
            settings.song_cache_dir, settings.song_cache_nas_dir,
            settings.song_cache_max_bytes,
            dict(song_cache._download_actual),
            dict(song_cache._download_failed))
        settings.song_cache_dir = self._tmp.name + "/cache"
        settings.song_cache_nas_dir = self._tmp.name + "/nas"
        R._health.clear()
        R._health_loaded = True
        R._identity_loaded = True
        R._resolved_cache.clear()
        R._identity_cache.clear()
        R._identity_miss_cache.clear()
        R._inflight.clear()
        R._prefetch_inflight.clear()
        R._upgrade_attempts.clear()
        song_cache._download_actual.clear()
        song_cache._download_failed.clear()
        song_cache._invalidate_index()
        song_cache._nas_alias_checked.clear()
        song_cache._nas_alias_warned.clear()

    def tearDown(self):
        for timer in (R._health_timer, R._identity_timer):
            if timer is not None:
                timer.cancel()
        (health, loaded, id_loaded, winner, winner_platform,
         cache, identity, miss, inflight, prefetch, generation,
         latest, upgrades, cache_dir, nas_dir, max_bytes,
         actual, failed) = self._saved
        R._health.clear(); R._health.update(health)
        R._health_loaded = loaded
        R._identity_loaded = id_loaded
        R._last_winner = winner
        R._last_winner_platform = winner_platform
        R._resolved_cache.clear(); R._resolved_cache.update(cache)
        R._identity_cache.clear(); R._identity_cache.update(identity)
        R._identity_miss_cache.clear()
        R._identity_miss_cache.update(miss)
        R._inflight.clear(); R._inflight.update(inflight)
        R._prefetch_inflight.clear()
        R._prefetch_inflight.update(prefetch)
        R._prefetch_generation.clear()
        R._prefetch_generation.update(generation)
        R._prefetch_latest_keys.clear()
        R._prefetch_latest_keys.update(latest)
        R._upgrade_attempts.clear(); R._upgrade_attempts.update(upgrades)
        settings.song_cache_dir = cache_dir
        settings.song_cache_nas_dir = nas_dir
        settings.song_cache_max_bytes = max_bytes
        song_cache._download_actual.clear()
        song_cache._download_actual.update(actual)
        song_cache._download_failed.clear()
        song_cache._download_failed.update(failed)
        song_cache._invalidate_index()
        song_cache._nas_alias_checked.clear()
        song_cache._nas_alias_warned.clear()
        self._tmp.cleanup()

    # -- pass 1: dedupe bucket boundary ---------------------------
    def test_dedupe_key_ignores_duration_bucket(self):
        a = req(duration_ms=217400)
        b = req(duration_ms=217600)
        self.assertNotEqual(R._identity_key(a), R._identity_key(b))
        self.assertEqual(R._dedupe_key(a), R._dedupe_key(b))
        self.assertEqual(R._prefetch_key(a, 1), R._prefetch_key(b, 1))

    # -- pass 2: prefetch vs foreground inflight ------------------
    async def test_prefetch_queues_behind_foreground_leader(self):
        queued = []

        async def fake_prefetch(rq, user_id, generation=0, **kw):
            queued.append(rq.title)

        async def cached(rq):
            return False

        leader = asyncio.create_task(asyncio.sleep(10))
        try:
            R._inflight[R._dedupe_key(req())] = (
                leader, False, time.monotonic())
            with patch.object(R, "_prefetch_one", fake_prefetch), \
                    patch.object(R, "_already_cached", cached), \
                    patch.object(R.runtime, "allowed",
                                 lambda *a: True):
                result = await R.prefetch_tracks(
                    payload={"items": [{
                        "title": "晴天", "artists": ["周杰伦"],
                        "duration_ms": 269000, "platform": "wy",
                        "platform_id": "1"}]},
                    user=SimpleNamespace(id=77001))
                await asyncio.sleep(0.05)
            self.assertEqual(result["queued"], 1, result)
            self.assertEqual(result["inflight"], 0, result)
            self.assertEqual(queued, ["晴天"])
            # A background leader still dedupes the queueing.
            R._prefetch_inflight.clear()
            R._inflight[R._dedupe_key(req())] = (
                leader, True, time.monotonic())
            with patch.object(R, "_prefetch_one", fake_prefetch), \
                    patch.object(R, "_already_cached", cached), \
                    patch.object(R.runtime, "allowed",
                                 lambda *a: True):
                result = await R.prefetch_tracks(
                    payload={"items": [{
                        "title": "晴天", "artists": ["周杰伦"],
                        "duration_ms": 269000, "platform": "wy",
                        "platform_id": "1"}]},
                    user=SimpleNamespace(id=77001))
            self.assertEqual(result["inflight"], 1, result)
            self.assertEqual(result["queued"], 0, result)
        finally:
            leader.cancel()

    # -- pass 3: undeclared quality tier --------------------------
    async def test_undeclared_tier_asked_128k_unaccounted(self):
        self.assertEqual(R._tokens("auto", []), ["128k"])
        self.assertEqual(R._tokens("flac", []), ["128k"])
        caps = {1: {"wy": {"actions": ["musicUrl"], "qualitys": []}}}
        buckets = R._build_buckets(
            req(quality="flac"), [{"id": 1, "name": "A"}], caps,
            {"wy": "1"})
        candidates = [c for bucket in buckets.values() for c in bucket]
        self.assertEqual([c.token for c in candidates], ["128k"])
        self.assertTrue(candidates[0].undeclared)

        async def dead(candidate, rq, deadline, background=False):
            candidate.called = True
            return ("dead", "", "down", 5)
        with patch.object(R, "_run_candidate", dead):
            outcome = await R._race_buckets(
                {3: [cand(301, "128k", 3, undeclared=True)]}, req(),
                time.monotonic() + 5, [])
        self.assertIsNone(outcome)
        self.assertNotIn(301, R._health)

        async def live(candidate, rq, deadline, background=False):
            return ("live", "https://cdn.example/x.mp3", "", 5)
        with patch.object(R, "_run_candidate", live):
            outcome = await R._race_buckets(
                {3: [cand(302, "128k", 3, undeclared=True)]}, req(),
                time.monotonic() + 5, [])
        self.assertIsNotNone(outcome)
        self.assertNotIn(302, R._health)

    # -- pass 4: health accounting --------------------------------
    async def test_confirm_success_records_health(self):
        candidate = cand(401)
        entry = R._store_resolved(
            req(), candidate, "https://cdn.example/x.flac",
            confirmed=False)
        self.assertIsNotNone(entry)

        async def probe(url, duration_ms, timeout):
            return {"ok": True}
        with patch.object(R, "_probe", probe):
            await R._confirm_unconfirmed(
                req(), candidate, "https://cdn.example/x.flac", entry)
        self.assertTrue(entry["confirmed"])
        self.assertEqual(R._health[401]["s"], 1)
        self.assertEqual(R._last_winner, 401)

    async def test_cancelled_race_records_completed_failure(self):
        async def fake(candidate, rq, deadline, background=False):
            candidate.called = True
            candidate.called_at = time.monotonic()
            if candidate.source["id"] == 402:
                return ("dead", "", "down", 5)
            await asyncio.sleep(10)
            return ("live", "https://cdn.example/x.flac", "", 5)
        with patch.object(R, "_run_candidate", fake):
            task = asyncio.create_task(R._race_buckets(
                {0: [cand(402), cand(403)]}, req(),
                time.monotonic() + 30, []))
            await asyncio.sleep(0.2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(R._health[402]["f"], 1)
        self.assertNotIn(403, R._health)

    async def test_search_health_once_per_search(self):
        calls = {"n": 0}

        async def fake_call(source, platform, action, info,
                            timeout=None, background=False, **_kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return {"results": [{
                    "name": "别的歌", "singer": "周杰伦",
                    "id": "x1", "interval": "04:29"}]}
            raise lx_runtime.LXError("search down")
        sources = [{"id": 404, "name": "S", "script_hash": "h"}]
        caps = {404: {"tx": {"actions": ["search"],
                             "qualitys": ["flac"]}}}
        with patch.object(R.pool, "call", fake_call):
            pick = await R._search_identity(
                req(), sources, caps, ["tx"], 5.0)
        self.assertIsNone(pick)
        self.assertEqual(calls["n"], 2)
        # One observation: the success outweighs the failure.
        self.assertEqual(R._health[404]["ss"], 1)
        self.assertEqual(R._health[404]["sf"], 0)

        calls["n"] = 0

        async def always_dead(source, platform, action, info,
                              timeout=None, background=False, **_kwargs):
            calls["n"] += 1
            raise lx_runtime.LXError("search down")
        sources = [{"id": 405, "name": "S", "script_hash": "h"}]
        caps = {405: {"tx": {"actions": ["search"],
                             "qualitys": ["flac"]}}}
        with patch.object(R.pool, "call", always_dead):
            pick = await R._search_identity(
                req(title="另一首"), sources, caps, ["tx"], 5.0)
        self.assertIsNone(pick)
        self.assertEqual(R._health[405]["sf"], 1)

    def test_flush_records_during_write_rearm(self):
        R._record_health(406, True, script_hash="h")
        if R._health_timer is not None:
            R._health_timer.cancel()
        long_timer = threading.Timer(0, R._flush_health)
        long_timer.daemon = True
        R._health_timer = long_timer
        real_write = Path.write_text
        fired = {"done": False}

        def write_during(path, *args, **kwargs):
            if not fired["done"]:
                fired["done"] = True
                R._record_health(407, True, script_hash="h")
            return real_write(path, *args, **kwargs)
        try:
            with patch.object(Path, "write_text", write_during):
                long_timer.start()
                long_timer.join(5)
            self.assertTrue(R._health_dirty)
            self.assertIsNot(R._health_timer, long_timer)
            self.assertTrue(R._health_timer.is_alive())
        finally:
            long_timer.cancel()
            if R._health_timer is not None:
                R._health_timer.cancel()

    def test_identity_flush_records_during_write_rearm(self):
        long_timer = threading.Timer(0, R._flush_identity_cache)
        long_timer.daemon = True
        R._identity_timer = long_timer
        real_write = Path.write_text
        fired = {"done": False}

        def write_during(path, *args, **kwargs):
            if not fired["done"]:
                fired["done"] = True
                R._schedule_identity_flush()
            return real_write(path, *args, **kwargs)
        try:
            with patch.object(Path, "write_text", write_during):
                long_timer.start()
                long_timer.join(5)
            self.assertTrue(R._identity_dirty)
            self.assertIsNot(R._identity_timer, long_timer)
            self.assertTrue(R._identity_timer.is_alive())
        finally:
            long_timer.cancel()
            if R._identity_timer is not None:
                R._identity_timer.cancel()

    # -- pass 5: identity recognition -----------------------------
    def test_mixed_billing_and_hit_fields(self):
        self.assertTrue(R._artist_matches(["王菲"], "王菲 Faye Wong"))
        self.assertTrue(R._artist_matches(["王菲 Faye Wong"], "王菲"))
        self.assertTrue(
            R._artist_matches(["王菲 Faye Wong"], "Faye Wong"))
        self.assertFalse(R._artist_matches(["李荣"], "李荣浩"))
        self.assertFalse(R._artist_matches(["王菲"], "王菲娜"))
        self.assertEqual(R._hit_id("tx", {"id": True}), "")
        self.assertEqual(R._hit_id("tx", {"id": 123}), "123")
        self.assertEqual(R._hit_duration_ms({"interval": 269}), 269000)
        self.assertEqual(
            R._hit_duration_ms({"interval": "269"}), 269000)
        self.assertEqual(
            R._hit_duration_ms({"interval": 269000}), 269000)
        self.assertEqual(R._hit_duration_ms({"interval": -269}), 0)
        self.assertEqual(
            R._hit_duration_ms({"interval": "-04:29"}), 0)
        self.assertEqual(
            R._hit_duration_ms({"interval": "04:-29"}), 0)

    def test_version_suffix_identity_keys(self):
        def key(title):
            return R._identity_key(req(title=title), )
        self.assertEqual(key("晴天 现场版"), key("晴天（现场版）"))
        self.assertEqual(key("晴天现场版"), key("晴天（现场版）"))
        self.assertNotEqual(key("晴天 现场版"), key("晴天"))
        self.assertEqual(key("Song Part One"), key("Song (Part 1)"))
        self.assertNotEqual(key("Song (Part One)"),
                            key("Song (Part Two)"))
        self.assertEqual(key("晴天 第一部分"), key("晴天（第1部分）"))
        self.assertEqual(key("晴天 上"), key("晴天（上）"))
        self.assertEqual(key("晴天 2024版"), key("晴天（2024版）"))

    # -- pass 6: unknown-duration pick ----------------------------
    async def test_unknown_duration_pick_not_cached(self):
        async def fake_call(source, platform, action, info,
                            timeout=None, background=False, **_kwargs):
            return {"results": [{
                "name": "晴天", "singer": "周杰伦", "id": "tx1",
                "interval": ""}]}
        sources = [{"id": 601, "name": "S", "script_hash": "h"}]
        caps = {601: {"tx": {"actions": ["search"],
                             "qualitys": ["flac"]}}}
        with patch.object(R.pool, "call", fake_call):
            pick = await R._search_identity(
                req(), sources, caps, ["tx"], 5.0)
        self.assertIsNotNone(pick)
        self.assertEqual(R._identity_cache, {})
        # A legacy poisoned pick is not served to a request
        # whose duration is known.
        cache_key = R._identity_cache_key(req(), ["tx"])
        R._identity_cache[cache_key] = (
            time.monotonic() + 3600,
            {"platform": "tx", "id": "tx1", "duration_ms": 0})
        self.assertIsNone(R._identity_cache_peek(req(), ["tx"]))
        self.assertIsNotNone(R._identity_cache_peek(
            req(duration_ms=0), ["tx"]))

    # -- pass 7: resolved entry holds no script -------------------
    def test_resolved_entry_source_slim(self):
        entry = R._store_resolved(
            req(), cand(701), "https://cdn.example/x.flac",
            confirmed=True)
        self.assertEqual(set(entry["source"]),
                         {"id", "name", "script_hash"})

    # -- pass 8: explicit upgrade + NAS==local --------------------
    async def test_explicit_flac_low_file_schedules_upgrade(self):
        info = {"quality": "320k", "platform": "wy",
                "song_id": "1", "filename": "wy_1_320k_x.mp3",
                "digest": "0123456789abcdef", "ext": "mp3",
                "path": Path(self._tmp.name) / "wy_1_320k_x.mp3"}

        async def lookup(digest, quality):
            return info, "local"

        async def no_resolved(rq, background=False):
            return None
        upgrades = []
        with patch.object(R, "_lookup_file", lookup), \
                patch.object(R, "_resolved_cache_hit", no_resolved), \
                patch.object(R, "_schedule_upgrade",
                             lambda *a, **k: upgrades.append(a)), \
                patch.object(song_cache, "schedule_download",
                             lambda *a: False), \
                patch.object(song_cache, "schedule_alias",
                             lambda *a: False):
            status, body = await R._resolve_track_inner(
                req(quality="flac"), 1)
        self.assertEqual(status, 200)
        self.assertEqual(body["quality"], "320k")
        self.assertEqual(len(upgrades), 1)

        async def lookup_file(digest, quality):
            return info, "local"
        with patch.object(R, "_lookup_file", lookup_file):
            self.assertFalse(
                await R._already_cached(req(quality="flac")))

    def test_nas_same_as_local_prune_spares_only_copy(self):
        local = Path(self._tmp.name) / "cache"
        local.mkdir(parents=True, exist_ok=True)
        settings.song_cache_dir = str(local)
        settings.song_cache_nas_dir = str(local)
        settings.song_cache_max_bytes = 1
        name = "wy_1_flac_0123456789abcdef.flac"
        path = local / name
        path.write_bytes(b"x" * 1000)
        old = time.time() - 100000
        os.utime(path, (old, old))
        self.assertIsNone(song_cache._nas_dir())
        song_cache._prune_local()
        self.assertTrue(path.exists())

    # -- pass 9: lx.request caps ----------------------------------
    async def test_worker_body_cap_and_parent_oversized(self):
        script = """
const {EVENT_NAMES, on, send, request} = globalThis.lx
on(EVENT_NAMES.request, async ({info}) => {
  if (info.musicInfo.songmid === 'big') {
    const err = await new Promise(resolve => request(
      'https://api.example/x',
      {method: 'POST', body: 'x'.repeat(300000)},
      (e) => resolve(e)))
    return 'https://cdn.example/' +
      encodeURIComponent(err ? err.message : 'no-error') + '.flac'
  }
  if (info.musicInfo.songmid === 'bigobj') {
    const err = await new Promise(resolve => request(
      'https://api.example/x',
      {method: 'POST', body: {x: 'y'.repeat(300000)}},
      (e) => resolve(e)))
    return 'https://cdn.example/' +
      encodeURIComponent(err ? err.message : 'no-error') + '.flac'
  }
  return 'https://cdn.example/ok.flac'
})
send(EVENT_NAMES.inited, {sources: {
  wy: {type: 'music', actions: ['musicUrl'], qualitys: ['flac']}}})
"""
        source = {"id": 901001, "name": "big", "version": "",
                  "script": script}
        worker = await lx_runtime.pool.worker_for(source)
        try:
            for songmid in ("big", "bigobj"):
                reply = await worker.call(
                    "wy", "musicUrl",
                    {"type": "flac",
                     "musicInfo": {"songmid": songmid}},
                    timeout=10)
                self.assertIn("Request%20body%20too%20large",
                              reply["url"])
            self.assertFalse(worker.dead)
            reply = await worker.call(
                "wy", "musicUrl",
                {"type": "flac", "musicInfo": {"songmid": "ok"}},
                timeout=10)
            self.assertEqual(reply["url"],
                             "https://cdn.example/ok.flac")
        finally:
            lx_runtime.pool._forget(worker)
            await worker.kill()

        # Parent: an oversized wire line is discarded, the
        # following pong still lands, worker not killed.
        worker = lx_runtime._Worker(
            {"id": 901002, "name": "w", "script": ""})
        worker.dead = True   # keep _read_loop finally from killing
        future = asyncio.get_running_loop().create_future()
        worker.pongs["p1"] = future
        chunks = [b"x" * 5000 + b"\n",
                  b'{"type":"pong","id":"p1"}\n', b""]

        class Reader:
            async def read(self, n):
                return chunks.pop(0)
        worker.proc = SimpleNamespace(stdout=Reader())
        with patch.object(lx_runtime, "_MAX_WIRE_LINE_BYTES", 1024):
            await worker._read_loop()
        self.assertTrue(future.done())

        # Parent forward: string body over cap errors the
        # request, does not kill the worker.
        sent = []

        async def send_quiet(message):
            sent.append(message)
        worker.dead = False
        with patch.object(worker, "_send_quiet", send_quiet):
            await worker._forward_request({
                "reqId": "r1", "url": "https://api.example/x",
                "method": "POST", "body": "x" * 300000})
        self.assertEqual(sent[0]["error"], "请求体过大")
        self.assertFalse(worker.dead)

    def test_permission_fallback_warns(self):
        with patch.object(lx_runtime.subprocess, "run",
                          return_value=SimpleNamespace(
                              returncode=1)):
            with self.assertLogs("imun.lx_runtime",
                                 level="WARNING"):
                flags = lx_runtime._probe_permission_flags("node")
        self.assertEqual(flags, [])

    # -- pass 10: actual tier / gzip / startup batches ------------
    def test_claimed_flac_actual_128k_not_redownloaded(self):
        local = Path(settings.song_cache_dir)
        local.mkdir(parents=True, exist_ok=True)
        digest = "0123456789abcdef"
        url = "https://cdn.example/claimed.flac"
        song_cache._download_actual[(digest, url)] = (
            "128k", time.monotonic() + 3600)
        (local / f"wy_1_128k_{digest}.mp3").write_bytes(b"x" * 10)
        song_cache._invalidate_index()
        self.assertFalse(song_cache.schedule_download(
            url, digest, "wy", "1", "flac", "t", "a", 269000, "s"))
        # File gone (pruned): the download may land it again.
        (local / f"wy_1_128k_{digest}.mp3").unlink()
        song_cache._invalidate_index()
        with patch.object(song_cache, "_schedule",
                          return_value=True) as schedule:
            self.assertTrue(song_cache.schedule_download(
                url, digest, "wy", "1", "flac", "t", "a",
                269000, "s"))
            self.assertTrue(schedule.called)

    def test_gzip_download_not_size_mismatch(self):
        local = Path(settings.song_cache_dir)
        local.mkdir(parents=True, exist_ok=True)
        body = b"\xff\xfb\x90\x00" + b"\x00" * 400000

        class Response:
            status_code = 200
            headers = {"content-type": "audio/mpeg",
                       "content-length": "12345",
                       "content-encoding": "gzip"}

            def iter_bytes(self, n):
                yield body

        class Stream:
            def __enter__(self):
                return Response()

            def __exit__(self, *args):
                return False

        class Client:
            def stream(self, *args, **kwargs):
                return Stream()
        meta = {"url": "https://cdn.example/gz.flac",
                "digest": "abcdef0123456789", "platform": "wy",
                "song_id": "9", "quality": "flac", "title": "t",
                "artist": "a", "duration_ms": 10000,
                "source_name": "s"}
        with patch.object(song_cache.audio_sources,
                          "validate_public_url",
                          lambda url: url), \
                patch.object(song_cache.audio_sources,
                             "_probe_http_client",
                             lambda: Client()), \
                patch.object(song_cache.audio_sources,
                             "_probe_headers", lambda h: h), \
                patch.object(song_cache, "schedule_sync",
                             lambda name: False):
            self.assertTrue(song_cache._download(meta))
        landed = list(local.glob("wy_9_*_abcdef0123456789.mp3"))
        self.assertEqual(len(landed), 1)
        # Claimed flac, measured 320k: recorded for the
        # re-ensure backoff.
        record = song_cache._download_actual.get(
            (meta["digest"], meta["url"]))
        self.assertIsNotNone(record)
        self.assertEqual(record[0], "320k")

    def test_startup_sync_batches_past_cap(self):
        names = [f"wy_{i}_flac_{i:016x}.flac" for i in range(130)]
        scheduled = []
        polls = {"n": 0}

        def pending_count(name):
            polls["n"] += 1
            return 64 if polls["n"] <= 3 else 0

        def schedule_sync(name):
            scheduled.append(name)
            return True
        song_cache._startup_sync_running = True
        with patch.object(song_cache, "_pending_count",
                          pending_count), \
                patch.object(song_cache, "schedule_sync",
                             schedule_sync), \
                patch.object(song_cache, "_nas_dir",
                             lambda: Path(self._tmp.name)), \
                patch.object(song_cache, "_nas_ready",
                             lambda: True), \
                patch.object(song_cache,
                             "_STARTUP_SYNC_POLL_SECONDS", 0.01):
            song_cache._sync_missing_worker(names)
        self.assertEqual(scheduled, names)
        self.assertFalse(song_cache._startup_sync_running)


if __name__ == "__main__":
    unittest.main()
