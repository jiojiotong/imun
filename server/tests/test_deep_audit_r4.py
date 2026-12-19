"""Deep audit round 4, passes 11-15 regressions.

11 race tier win/loss details, 12 source-health demotion /
probation timing, 13 identity version markers, 14 resolved
address cache TTL / probe dedupe, 15 lx sandbox cancel /
timeout / chained request.
"""
import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from app import audio_sources, lx_runtime
from app import resolve as R
from app.config import settings


def req(**kw):
    data = dict(title="晴天", artists=["周杰伦"], duration_ms=269000,
                platform="wy", platform_id="1")
    data.update(kw)
    return R.ResolveRequest(**data)


def cand(sid, rank, kind="live", token=None):
    tokens = ["flac", "flac24bit", "320k", "128k"]
    return R._Candidate(
        {"id": sid, "name": f"s{sid}", "script_hash": "h"},
        "wy", token or tokens[rank],
        {"kind": kind, "url": f"https://cdn.example/{sid}.flac",
         "songmid": "1"}, rank)


class ResolveStateTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._saved = (
            dict(R._health), R._health_loaded, R._identity_loaded,
            R._last_winner, R._last_winner_platform,
            dict(R._resolved_cache), dict(R._retired_sources),
            settings.song_cache_dir)
        self._tmp = tempfile.TemporaryDirectory()
        settings.song_cache_dir = self._tmp.name
        R._health.clear()
        R._health_loaded = True
        R._identity_loaded = True
        R._resolved_cache.clear()
        R._retired_sources.clear()
        R._resolved_probe_inflight.clear()

    def tearDown(self):
        (health, loaded, id_loaded, winner, winner_platform,
         cache, retired, cache_dir) = self._saved
        R._health.clear()
        R._health.update(health)
        R._health_loaded = loaded
        R._identity_loaded = id_loaded
        R._last_winner = winner
        R._last_winner_platform = winner_platform
        R._resolved_cache.clear()
        R._resolved_cache.update(cache)
        R._retired_sources.clear()
        R._retired_sources.update(retired)
        R._resolved_probe_inflight.clear()
        settings.song_cache_dir = cache_dir
        self._tmp.cleanup()

    # -- pass 11: race win/loss -------------------------------------
    async def test_live_loser_earns_health_credit(self):
        async def fake(candidate, rq, deadline, background=False):
            return ("live", candidate.info["url"], "", 5)
        with patch.object(R, "_run_candidate", fake):
            attempts = []
            outcome = await R._race_buckets(
                {0: [cand(101, 0), cand(102, 0)]}, req(),
                time.monotonic() + 5, attempts)
        # Same-batch tie: health order (first in bucket) wins.
        self.assertEqual(outcome[0].source["id"], 101)
        self.assertEqual(R._health[101]["s"], 1)
        # The loser delivered a verified address too.
        self.assertEqual(R._health[102]["s"], 1)
        self.assertEqual(R._health[102]["streak"], 0)

    async def test_confirmed_low_tier_beats_unconfirmed_high(self):
        async def fake(candidate, rq, deadline, background=False):
            if candidate.rank == 3:
                await asyncio.sleep(0.1)
                return ("live", candidate.info["url"], "", 5)
            return ("unreachable", candidate.info["url"], "", 5)
        with patch.object(R, "_run_candidate", fake):
            outcome = await R._race_buckets(
                {0: [cand(103, 0, "unreachable")],
                 3: [cand(104, 3)]}, req(),
                time.monotonic() + 5, [])
        self.assertEqual(outcome[0].token, "128k")
        self.assertTrue(outcome[2])

    async def test_budget_sliver_pending_no_health_failure(self):
        async def fake(candidate, rq, deadline, background=False):
            candidate.called = True
            candidate.called_at = time.monotonic()
            await asyncio.sleep(10)
            return ("live", candidate.info["url"], "", 5)
        with patch.object(R, "_run_candidate", fake):
            attempts = []
            outcome = await R._race_buckets(
                {0: [cand(105, 0)]}, req(),
                time.monotonic() + 0.2, attempts)
        self.assertIsNone(outcome)
        self.assertEqual(attempts[0]["reason"], "超时未响应")
        self.assertNotIn(105, R._health)

    # -- pass 12: health demotion / probation -----------------------
    def test_probation_retry_not_full_score_or_bonus(self):
        now = time.time()
        R._health[201] = {
            "s": 20, "f": 20, "streak": 9,
            "last_fail": now - R.DEMOTE_PROBATION_SECONDS - 1,
            "last_ok": now - 86400, "ss": 0, "sf": 0,
            "last_search": 0, "hash": "h"}
        R._health[202] = {
            "s": 5, "f": 0, "streak": 0, "last_fail": 0,
            "last_ok": now, "ss": 0, "sf": 0, "last_search": 0,
            "hash": "h"}
        self.assertFalse(R._is_demoted(201, script_hash="h"))
        self.assertLess(R._health_score(201, "h"),
                        R._health_score(202, "h"))
        R._set_last_winner(201, "wy")
        self.assertEqual(R._winner_bonus(201, "wy", "h"), 0)

    def test_demoted_not_first_wave_beside_one_healthy(self):
        now = time.time()
        R._health[201] = {
            "s": 0, "f": 9, "streak": 9, "last_fail": now,
            "last_ok": 0, "ss": 0, "sf": 0, "last_search": 0,
            "hash": "h"}
        R._health[202] = {
            "s": 5, "f": 0, "streak": 0, "last_fail": 0,
            "last_ok": now, "ss": 0, "sf": 0, "last_search": 0,
            "hash": "h"}
        sources = [{"id": 201, "name": "dem", "script_hash": "h"},
                   {"id": 202, "name": "ok", "script_hash": "h"}]
        caps = {sid: {"wy": {"actions": ["musicUrl"],
                             "qualitys": ["flac"]}}
                for sid in (201, 202)}
        buckets = R._build_buckets(req(), sources, caps, {"wy": "1"})
        delays = {c.source["name"]: c.delay
                  for bucket in buckets.values() for c in bucket}
        self.assertEqual(delays["ok"], 0.0)
        self.assertEqual(delays["dem"], R.WAVE_DELAY)

    def test_future_last_fail_and_load_clamp(self):
        now = time.time()
        R._health[201] = {
            "s": 0, "f": 9, "streak": 9,
            "last_fail": now + 30 * 86400, "last_ok": 0,
            "ss": 0, "sf": 0, "last_search": 0, "hash": "h"}
        self.assertFalse(R._is_demoted(201, script_hash="h"))
        path = Path(self._tmp.name) / "source-health.json"
        path.write_text(json.dumps({"version": 1, "sources": {
            "207": {"s": 999, "f": -3, "streak": -1,
                    "last_fail": now + 999999, "last_ok": 0,
                    "ss": 999, "sf": -1, "last_search": 0,
                    "hash": "h"}}}), encoding="utf-8")
        R._health.clear()
        R._health_loaded = False
        R._load_health()
        entry = R._health[207]
        self.assertEqual(entry["s"], R.HEALTH_CAP)
        self.assertEqual(entry["f"], 0)
        self.assertEqual(entry["streak"], 0)
        self.assertLessEqual(entry["last_fail"], time.time())

    # -- pass 13: version markers -----------------------------------
    def test_version_marker_table(self):
        cases = {
            "晴天": "", "晴天 (Live)": "live",
            "晴天 (Remastered 2024)": "remaster+remaster2024",
            "晴天 (重制版)": "remaster", "晴天 (新版)": "newver",
            "晴天 (旧版)": "oldver", "晴天 (完整版)": "full",
            "晴天 (加长版)": "extended",
            "晴天 (Radio Edit)": "edit", "晴天 (剪辑版)": "edit",
            "晴天 (DJ)": "remix", "晴天 (合唱)": "choir",
            "晴天 (女声)": "female", "晴天 (男声)": "male",
            "晴天 (清唱)": "acapella", "晴天 (伴唱)": "ktv",
            "晴天 (弦乐)": "strings", "晴天 (闽南语版)": "minnan",
            "晴天 (法语版)": "french", "晴天 (英语)": "english",
            "晴天 (Unplugged)": "acoustic",
            "晴天 (MR版)": "instrumental",
            "晴天 (混响版)": "reverb", "晴天 (spedup)": "sped",
            "晴天 (8D版)": "eightd", "晴天 (摇滚版)": "rock",
            "晴天 (爵士版)": "jazz", "晴天 (交响版)": "symphony",
            "晴天 (2024版)": "year2024",
            "晴天 (Part 2)": "part2", "晴天 (第2部)": "part2",
            "晴天 (Re-recorded)": "rerecord",
            "Alive": "", "Discovery": "",
            # Marker substrings inside a song title proper are
            # not version takes.
            "案发现场": "", "记忆片段": "", "铃声响起": "",
            "钢琴键上": "", "吉他手": "",
            "晴天 (钢琴)": "piano", "晴天 吉他": "guitar",
            "晴天 1.5倍速": "speed", "晴天 Live版": "live",
        }
        for title, tag in cases.items():
            self.assertEqual(R._version_tag(title), tag, title)

    # -- pass 14: resolved cache probe dedupe / budget --------------
    async def test_probe_budget_exhaustion_still_serves_fresh(self):
        rq = req(quality="flac")
        for sid, token in ((301, "flac24bit"), (302, "flac"),
                           (303, "320k")):
            entry = R._store_resolved(
                rq, cand(sid, 0, token=token),
                f"https://cdn.example/{sid}.flac", True)
            entry["verified_at"] = time.monotonic() - 1000
        R._store_resolved(rq, cand(304, 3),
                          "https://cdn.example/fresh.mp3", True)

        async def slow_timeout(url, duration, timeout):
            await asyncio.sleep(timeout)
            return {"ok": False, "kind": "timeout", "message": "x"}
        with patch.object(R, "_probe", slow_timeout):
            hit = await R._resolved_cache_hit(rq)
        self.assertIsNotNone(hit)
        self.assertEqual(hit[1], "https://cdn.example/fresh.mp3")

    async def test_concurrent_probe_deduped(self):
        rq = req()
        entry = R._store_resolved(
            rq, cand(301, 0), "https://cdn.example/s.flac", True)
        entry["verified_at"] = time.monotonic() - 1000
        calls = 0

        async def counting(url, duration, timeout):
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.1)
            return {"ok": True, "kind": "playable"}
        with patch.object(R, "_probe", counting):
            hits = await asyncio.gather(
                R._resolved_cache_hit(req(quality="auto")),
                R._resolved_cache_hit(req(quality="flac")))
        self.assertEqual(calls, 1)
        self.assertTrue(all(hit for hit in hits))

    async def test_confirm_does_not_resurrect_retired_source(self):
        rq = req()
        candidate = cand(301, 0)
        entry = R._store_resolved(
            rq, candidate, "https://cdn.example/u.flac", False)

        async def ok_probe(url, duration, timeout):
            await asyncio.sleep(0.05)
            return {"ok": True, "kind": "playable"}
        with patch.object(R, "_probe", ok_probe):
            task = asyncio.create_task(R._confirm_unconfirmed(
                rq, candidate, "https://cdn.example/u.flac", entry))
            await asyncio.sleep(0.01)
            R.evict_resolved_for_source(301, "h")
            await task
        self.assertEqual(R._resolved_cache, {})


CHAIN_SCRIPT = """
const {EVENT_NAMES, on, send, request} = globalThis.lx
on(EVENT_NAMES.request, async ({info}) => {
  return await new Promise((resolve, reject) => {
    request('https://a.example/first', {}, (err) => {
      request('https://a.example/chained-after-cancel', {}, () => {})
      reject(err || new Error('x'))
    })
  })
})
send(EVENT_NAMES.inited, {sources: {
  wy: {type: 'music', actions: ['musicUrl'], qualitys: ['flac']}}})
"""


class LxSandboxTest(unittest.IsolatedAsyncioTestCase):
    async def test_chained_request_after_cancel_not_forwarded(self):
        calls = []

        def fake_probe(url, *args, **kwargs):
            calls.append(url)
            if "first" in url:
                time.sleep(1)
            return {"status": 200, "statusMessage": "OK",
                    "headers": {}, "url": url, "body": "{}"}
        pool = lx_runtime.LXPool()
        source = {"id": 1, "name": "t", "script": CHAIN_SCRIPT,
                  "version": "1"}
        with patch.object(audio_sources, "probe_request", fake_probe):
            await pool.worker_for(source)
            task = asyncio.create_task(pool.call(
                source, "wy", "musicUrl",
                {"type": "flac", "musicInfo": {"songmid": "x"}},
                timeout=5, background=True))
            await asyncio.sleep(0.3)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            await asyncio.sleep(0.4)
            await pool.shutdown()
        self.assertEqual(calls, ["https://a.example/first"])

    async def test_forward_slot_released_on_thread_finish(self):
        def slow_probe(url, *args, **kwargs):
            time.sleep(0.3)
            return {"status": 200, "statusMessage": "OK",
                    "headers": {}, "url": url, "body": "{}"}
        worker = lx_runtime._Worker(
            {"id": 2, "name": "t", "script": "", "version": ""})
        saved = lx_runtime._forward_pending
        lx_runtime._forward_pending = 0
        try:
            with patch.object(audio_sources, "probe_request",
                              slow_probe):
                self.assertTrue(worker._handle_request_message(
                    {"reqId": "r1", "callId": None,
                     "url": "https://a.example/x", "method": "GET"}))
                await asyncio.sleep(0.05)
                for task in list(worker.requests.values()):
                    task.cancel()
                await asyncio.sleep(0.05)
                # Task cancelled, fetch thread still running:
                # the counted slot must still be held.
                self.assertEqual(lx_runtime._forward_pending, 1)
                await asyncio.sleep(0.4)
                self.assertEqual(lx_runtime._forward_pending, 0)
        finally:
            lx_runtime._forward_pending = saved

    async def test_pool_call_timeout_covers_worker_start(self):
        pool = lx_runtime.LXPool()

        async def slow_start(source, wait=True):
            await asyncio.sleep(2)
        pool.worker_for = slow_start
        started = time.monotonic()
        with self.assertRaises(lx_runtime.LXError) as caught:
            await pool.call(
                {"id": 3, "name": "t", "script": "", "version": ""},
                "wy", "musicUrl", {}, timeout=0.2)
        self.assertIn("繁忙", str(caught.exception))
        self.assertLess(time.monotonic() - started, 1.0)

    async def test_recent_call_background_attribution(self):
        worker = lx_runtime._Worker(
            {"id": 4, "name": "t", "script": "", "version": ""})
        worker._recent_calls["bg-call"] = (
            True, time.monotonic() + 600)
        saved = lx_runtime._forward_pending
        lx_runtime._forward_pending = (
            lx_runtime.MAX_PENDING_FORWARDS
            - lx_runtime.FOREGROUND_FORWARD_RESERVE)
        try:
            # Background-owned orphan chain may not take the
            # foreground reserve.
            self.assertFalse(worker._handle_request_message(
                {"reqId": "r2", "callId": "bg-call",
                 "url": "https://a.example/x", "method": "GET"}))
            await asyncio.sleep(0.05)
        finally:
            lx_runtime._forward_pending = saved


if __name__ == "__main__":
    unittest.main()
