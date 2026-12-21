"""bug-next1 (server race/cache/prefetch/LX): residual bugs
reproduced before fix.

- displaced/losing unconfirmed fallback deliverer was still
  health-failed for a sibling candidate's death.
- NAS low-tier hit beside an above-ceiling NAS file never
  scheduled the tier alias (local combination did), pinning
  explicit-tier plays at the low tier; same for local low +
  NAS above-ceiling.
- cancelling _resolve_track_inner orphaned its phase tasks:
  the carried race kept running and the identity search even
  started after the cancellation.
- _prefetch_one handed its slot back every round when a new
  leader appeared during the queue wait; after 3 rounds x 2
  attempts it gave up without ever racing itself (status None,
  done-log %d TypeError).
- LX worker request-timeout timer shared the script 1000-timer
  cap: a script holding 1000 timers made the timeout arm fail,
  leaking the pending request slot the timeout exists to free.
"""
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
_tmp = tempfile.mkdtemp(prefix="imun-bug-next1-test-")
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_tmp}/db.sqlite")
os.environ.setdefault("JWT_SECRET", "x" * 44)
os.environ.setdefault("SONG_CACHE_DIR", f"{_tmp}/cache")
os.environ.setdefault("SONG_CACHE_NAS_DIR", f"{_tmp}/nas")

from app import resolve as R, song_cache as SC  # noqa: E402

SERVER = Path(__file__).resolve().parent.parent


def req(**kw):
    data = dict(title="Song", artists=["A"], duration_ms=200000,
                quality="auto")
    data.update(kw)
    return R.ResolveRequest(**data)


class DisplacedFallbackHealthTest(unittest.TestCase):
    def test_displaced_fallback_not_health_failed(self):
        def cand(sid, token, rank):
            c = R._Candidate(
                {"id": sid, "name": f"s{sid}", "script_hash": "h"},
                "wy", token, {}, rank)
            c.called = True
            c.called_at = time.monotonic()
            return c

        buckets = {0: [cand(1, "flac", 0), cand(2, "flac", 0)],
                   2: [cand(1, "320k", 2)]}

        async def fake_run(candidate, req_, deadline,
                           background=False):
            key = (candidate.source["id"], candidate.token)
            if key == (1, "320k"):
                return ("unreachable", "https://x/320",
                        "验活未确认", 10)
            if key == (1, "flac"):
                await asyncio.sleep(0.05)
                return ("dead", "", "后端错误", 10)
            await asyncio.sleep(0.1)
            return ("unreachable", "https://x/flac",
                    "验活未确认", 10)

        health = []
        attempts = []

        async def run():
            return await R._race_buckets(
                buckets, req(), time.monotonic() + 2, attempts)

        with patch.object(R, "_run_candidate", fake_run), \
                patch.object(
                    R, "_record_health",
                    lambda sid, ok, kind="music", script_hash=None:
                    health.append((sid, ok))):
            out = asyncio.run(run())
        # Source 2's flac fallback displaced source 1's 320k.
        self.assertEqual((out[0].source["id"], out[0].token),
                         (2, "flac"))
        # Source 1 delivered an unconfirmed address: its dead
        # flac sibling must not health-fail it.
        self.assertNotIn((1, False), health)
        self.assertEqual(health, [])


class NasTierAliasTest(unittest.TestCase):
    def setUp(self):
        self.local = Path(_tmp) / "cache"
        self.nas = Path(_tmp) / "nas"
        for directory in (self.local, self.nas):
            directory.mkdir(parents=True, exist_ok=True)
            for path in directory.glob("wy_123_*"):
                path.unlink()
        SC._invalidate_index()

    def tearDown(self):
        SC._invalidate_index()

    def _write(self, directory, quality, digest):
        (directory
         / f"wy_123_{quality}_{digest}.mp3").write_bytes(
             b"x" * 1000)

    def test_nas_low_plus_above_schedules_alias(self):
        digest = "a" * 16
        self._write(self.nas, "320k", digest)
        self._write(self.nas, "flac24bit", digest)
        SC._invalidate_index()
        scheduled = []
        with patch.object(
                SC, "schedule_tier_alias",
                lambda info, q: scheduled.append(
                    (info["filename"], q)) or True), \
                patch.object(SC, "schedule_pull_back",
                             lambda f: True), \
                patch.object(SC, "schedule_sync", lambda f: True):
            hit = SC.lookup(digest, "flac")
        self.assertEqual((hit[0]["quality"], hit[1]),
                         ("320k", "nas"))
        self.assertEqual(
            scheduled,
            [(f"wy_123_flac24bit_{digest}.mp3", "flac")])

    def test_local_low_plus_nas_above_schedules_alias(self):
        digest = "b" * 16
        self._write(self.local, "320k", digest)
        self._write(self.nas, "flac24bit", digest)
        SC._invalidate_index()
        SC._index_for(self.nas)  # warm the cached NAS index
        scheduled = []
        with patch.object(
                SC, "schedule_tier_alias",
                lambda info, q: scheduled.append(
                    (info["filename"], q)) or True), \
                patch.object(SC, "schedule_pull_back",
                             lambda f: True), \
                patch.object(SC, "schedule_sync", lambda f: True):
            hit = SC.lookup(digest, "flac")
        self.assertEqual((hit[0]["quality"], hit[1]),
                         ("320k", "local"))
        self.assertEqual(
            scheduled,
            [(f"wy_123_flac24bit_{digest}.mp3", "flac")])


class PhaseCancellationTest(unittest.TestCase):
    def test_inner_cancel_cancels_phases(self):
        events = []

        async def fake_race(buckets, req_, budget_end, attempts,
                            background=False, **kw):
            events.append("race-start")
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                events.append("race-cancelled")
                raise

        async def fake_search(*a, **kw):
            events.append("search-start")
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                events.append("search-cancelled")
                raise

        async def fake_lookup(*a, **kw):
            return None

        async def fake_resolved(*a, **kw):
            return None

        source = {"id": 1, "name": "s", "script": "x",
                  "script_hash": "h",
                  "capabilities": {
                      "wy": {"actions": ["musicUrl"],
                             "qualitys": ["flac"]},
                      "tx": {"actions": ["search"],
                             "qualitys": []}}}

        async def run():
            task = asyncio.create_task(R._resolve_track_inner(
                req(platform="wy", platform_id="123"), 1))
            await asyncio.sleep(0.3)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            await asyncio.sleep(0.3)

        with patch.object(R, "_lookup_file", fake_lookup), \
                patch.object(R, "_resolved_cache_hit",
                             fake_resolved), \
                patch.object(R, "_load_sources",
                             lambda: [source]), \
                patch.object(R, "_race_buckets", fake_race), \
                patch.object(R, "_search_identity", fake_search), \
                patch.object(R.pool, "peek", lambda sid: None):
            asyncio.run(run())
        self.assertIn("race-cancelled", events)
        # The identity search must not start (or keep running)
        # after the inner resolve was cancelled.
        if "search-start" in events:
            self.assertIn("search-cancelled", events)


class PrefetchSlotRoundsTest(unittest.TestCase):
    def test_leader_churn_still_races_itself(self):
        request = req()
        R._inflight.clear()
        R._inflight_durations.clear()
        gate = R._PrefetchGate(
            3, on_stale_drop=R._prefetch_stale_drop)
        orig_acquire = gate.acquire
        calls = {"resolve": 0, "acquire": 0}

        async def acquire(priority, stale, key):
            granted = await orig_acquire(priority, stale, key)
            calls["acquire"] += 1

            async def leader():
                await asyncio.sleep(0.01)
                return (404, {})

            dk = R._dedupe_key(request)
            R._inflight[dk] = (asyncio.create_task(leader()),
                               True, time.monotonic(), {})
            R._inflight_durations[dk] = request.duration_ms
            return granted

        gate.acquire = acquire

        async def fake_resolve(*a, **kw):
            calls["resolve"] += 1
            return (200, {})

        async def run():
            with patch.object(R, "_get_prefetch_gate",
                              lambda: gate), \
                    patch.object(R, "_resolve_track",
                                 fake_resolve), \
                    patch.object(R, "_resolved_peek_warm",
                                 lambda r: False):
                await R._prefetch_one(request, 7, generation=0)

        asyncio.run(run())
        # Every grant saw a fresh leader; the final round must
        # still run this item's own race instead of giving up.
        self.assertEqual(calls["resolve"], 1)
        self.assertEqual(gate.running, 0)
        R._inflight.clear()
        R._inflight_durations.clear()


class LxRequestTimeoutTimerTest(unittest.TestCase):
    def test_request_timeout_arms_at_timer_cap(self):
        if shutil.which("node") is None:
            self.skipTest("node unavailable")
        script = (
            "for (let i = 0; i < 1000; i++)"
            " setInterval(() => {}, 600000);"
            "lx.on(lx.EVENT_NAMES.request,"
            " ({action, info}) => new Promise((resolve, reject) => {"
            "  lx.request('https://example.com/x', {timeout: 1},"
            "   (err, resp, body) => {"
            "     if (err) reject(err);"
            "     else resolve('https://example.com/a.mp3'); });"
            " }));"
            "lx.send(lx.EVENT_NAMES.inited, {sources: {wy: {"
            " type: 'music', actions: ['musicUrl'],"
            " qualitys: ['flac']}}});")
        code = f"""
const {{spawn}} = require('child_process');
const p = spawn('node', [{json.dumps(str(SERVER / 'app' / 'lx_worker.mjs'))}],
  {{stdio: ['pipe', 'pipe', 'pipe']}});
let buf = '', msgs = [];
p.stdout.on('data', d => {{ buf += d; let i;
  while ((i = buf.indexOf('\\n')) >= 0) {{
    msgs.push(JSON.parse(buf.slice(0, i))); buf = buf.slice(i + 1);
    if (msgs.some(m => m.type === 'reply')) {{
      console.log(JSON.stringify(msgs)); p.kill(); process.exit(0);
    }}
  }} }});
p.stdin.write(JSON.stringify({{type: 'load',
  script: {json.dumps(script)}, info: {{name: 't'}}}}) + '\\n');
setTimeout(() => p.stdin.write(JSON.stringify(
  {{type: 'call', id: 'c1', source: 'wy', action: 'musicUrl',
    info: {{}}}}) + '\\n'), 300);
// Parent never answers the forwarded request: the worker-side
// timeout (1ms script timeout + 5s grace) must still fire
// even though the script holds all 1000 timer slots.
setTimeout(() => {{ console.log(JSON.stringify(msgs)); p.kill(); }}, 8000);
"""
        proc = subprocess.run(["node", "-e", code],
                              capture_output=True, text=True,
                              timeout=30)
        self.assertEqual(proc.returncode, 0,
                         proc.stderr + proc.stdout)
        msgs = json.loads(proc.stdout.strip().splitlines()[-1])
        replies = [m for m in msgs if m["type"] == "reply"]
        self.assertEqual(len(replies), 1, msgs)
        self.assertFalse(replies[0]["ok"], replies)
        self.assertIn("request timeout", replies[0]["error"])


if __name__ == "__main__":
    unittest.main()
