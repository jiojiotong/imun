"""dig-next1b (server race/cache/LX/download): bugs reproduced
before fix.

- LX forward reserve only bounded pending counts: with a FIFO
  forward executor a foreground lx.request admitted under the
  reserve queued behind every queued background forward.
- AIFF: the probe accepts it as lossless and AVPlayer plays
  it, but the file cache refused the container, so an AIFF
  winner never landed and re-downloaded (and failed) forever.
- A shared own race (two taps joining one background leader)
  was cancelled by the first follower whose deadline expired,
  failing a later follower still waiting on it inside its own
  budget -- and own_task being set blocked its fresh race.
- crypto.subtle.digest had no input cap (aes/rsa/buffer all
  cap at MAX_TEXT): one fat digest base64-copied its whole
  input through the bridge and could OOM-kill the worker.
"""
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import Future
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
_tmp = tempfile.mkdtemp(prefix="imun-dig-next1b-test-")
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_tmp}/t.db")
os.environ.setdefault("JWT_SECRET", "x" * 44)
os.environ.setdefault("SONG_CACHE_DIR", f"{_tmp}/cache")
os.environ.setdefault("SONG_CACHE_NAS_DIR", f"{_tmp}/nas")

from app import lx_runtime as LX, resolve as R, song_cache as SC  # noqa: E402


class ForwardPriorityTest(unittest.TestCase):
    def test_foreground_jumps_queued_background(self):
        executor = LX._PriorityExecutor(
            max_workers=1, thread_name_prefix="test-forward")
        starts = []
        release = threading.Event()

        def blocker():
            starts.append("blocker")
            release.wait(5)

        def quick(name):
            starts.append(name)

        first = executor.submit(blocker)
        deadline = time.monotonic() + 5
        while not starts and time.monotonic() < deadline:
            time.sleep(0.01)
        queued = [executor.submit(
            quick, f"bg{i}",
            priority=LX.FORWARD_PRIORITY_BACKGROUND)
            for i in range(4)]
        fg = executor.submit(
            quick, "fg", priority=LX.FORWARD_PRIORITY_FOREGROUND)
        release.set()
        first.result(5)
        fg.result(5)
        for future in queued:
            future.result(5)
        executor.shutdown(wait=True)
        self.assertEqual(starts[1], "fg")
        self.assertEqual(starts[2:], ["bg0", "bg1", "bg2", "bg3"])

    def test_forward_request_passes_background_priority(self):
        seen = {}

        class Recorder:
            def submit(self, fn, *args, priority=0, **kwargs):
                seen["priority"] = priority
                future = Future()
                future.set_result({
                    "status": 200, "statusMessage": "OK",
                    "headers": {}, "url": "https://example.com/",
                    "body": "{}"})
                return future

        worker = object.__new__(LX._Worker)
        sent = []

        async def fake_send(message):
            sent.append(message)

        worker._send = fake_send
        worker.requests = {}
        worker.request_calls = {}
        saved = LX.FORWARD_EXECUTOR
        LX.FORWARD_EXECUTOR = Recorder()
        try:
            asyncio.run(worker._forward_request(
                {"reqId": "1", "url": "https://example.com/",
                 "method": "GET", "headers": {}, "body": None,
                 "form": None, "formData": None, "binary": False,
                 "timeout": 0},
                background=True))
            self.assertEqual(
                seen["priority"], LX.FORWARD_PRIORITY_BACKGROUND)
            asyncio.run(worker._forward_request(
                {"reqId": "2", "url": "https://example.com/",
                 "method": "GET", "headers": {}, "body": None,
                 "form": None, "formData": None, "binary": False,
                 "timeout": 0},
                background=False))
            self.assertEqual(
                seen["priority"], LX.FORWARD_PRIORITY_FOREGROUND)
        finally:
            LX.FORWARD_EXECUTOR = saved
        self.assertEqual(len(sent), 2)


class AiffLandingTest(unittest.TestCase):
    def _head(self, bits=24):
        # FORM/AIFF + COMM chunk: channels(2) frames(4)
        # sampleSize(2) rate(10); _pcm_bits_per_sample reads
        # sampleSize at COMM+14.
        comm = (b"COMM" + (18).to_bytes(4, "big")
                + (2).to_bytes(2, "big") + (44100).to_bytes(4, "big")
                + bits.to_bytes(2, "big") + b"\x40\x0e\xac\x44"
                + b"\x00" * 6)
        return (b"FORM" + (100000).to_bytes(4, "big") + b"AIFF"
                + comm + b"\x00" * 16)

    def test_aiff_magic_ext_and_parse(self):
        head = self._head()
        self.assertEqual(SC._magic_ext(head), "aiff")
        self.assertEqual(
            SC._ext_for("https://cdn.example/song.aiff",
                        "audio/aiff"), "aiff")
        self.assertEqual(
            SC._ext_for("https://cdn.example/song",
                        "audio/x-aiff"), "aiff")
        info = SC._parse("wy_123_flac_0123456789abcdef.aiff")
        self.assertIsNotNone(info)
        self.assertEqual(info["ext"], "aiff")
        self.assertIn("aiff", SC.PLAYABLE_EXTS)

    def test_aiff_actual_quality_lossless_tiers(self):
        self.assertEqual(
            SC._actual_quality("flac", "aiff", self._head(24),
                               60_000_000, 240000),
            "flac24bit")
        self.assertEqual(
            SC._actual_quality("flac", "aiff", self._head(16),
                               40_000_000, 240000),
            "flac")


class SharedOwnRaceTest(unittest.IsolatedAsyncioTestCase):
    async def test_first_follower_deadline_does_not_cancel_shared(self):
        calls = 0

        async def fake_inner(req, user_id, background=False,
                             upgrade=False, budget_seconds=None):
            nonlocal calls
            calls += 1
            if calls == 1:  # background leader loses
                await asyncio.sleep(0.65)
                return 404, {"detail": "x", "attempts": []}
            # Own race wins after follower1's deadline, inside
            # follower2's.
            await asyncio.sleep(1.1)
            return 200, {"url": "https://example.com/a.mp3",
                         "attempts": []}

        saved = (R._resolve_track_inner, R.TOTAL_BUDGET,
                 R.LEADER_GRACE_SECONDS)
        R._resolve_track_inner = fake_inner
        R.TOTAL_BUDGET = 1.0
        R.LEADER_GRACE_SECONDS = 0.05
        req = R.ResolveRequest(title="Song", artists=["A"],
                               duration_ms=200000, quality="auto")
        try:
            leader = asyncio.create_task(R._resolve_track(
                req, 1, log=False, background=True))
            await asyncio.sleep(0.05)
            follower1 = asyncio.create_task(R._resolve_track(
                req, 2, log=False, background=False))
            await asyncio.sleep(0.35)
            follower2 = asyncio.create_task(R._resolve_track(
                req, 3, log=False, background=False))
            status1, _ = await follower1
            status2, _ = await follower2
            status_leader, _ = await leader
        finally:
            (R._resolve_track_inner, R.TOTAL_BUDGET,
             R.LEADER_GRACE_SECONDS) = saved
            R._inflight.clear()
            R._inflight_durations.clear()
            R._own_race_waiters.clear()
        self.assertEqual(status1, 404)
        self.assertEqual(status2, 200)
        self.assertEqual(status_leader, 404)
        self.assertEqual(calls, 2)


class WorkerDigestCapTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node required")
    def test_subtle_digest_input_capped(self):
        script = """
lx.on('request', async () => {
  await crypto.subtle.digest('SHA-256',
    new Uint8Array(5 * 1024 * 1024));
  return 'https://example.com/a.mp3';
});
lx.send('inited', {sources: {wy: {type: 'music',
  actions: ['musicUrl'], qualitys: ['320k']}}});
"""
        worker = Path(__file__).resolve().parents[1] / "app" / \
            "lx_worker.mjs"
        proc = subprocess.Popen(
            ["node", str(worker)], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, text=True)
        try:
            proc.stdin.write(json.dumps(
                {"type": "load", "script": script,
                 "info": {}}) + "\n")
            proc.stdin.flush()
            self.assertIn("inited", proc.stdout.readline())
            proc.stdin.write(json.dumps(
                {"type": "call", "id": "1", "source": "wy",
                 "action": "musicUrl", "info": {}}) + "\n")
            proc.stdin.flush()
            reply = json.loads(proc.stdout.readline())
        finally:
            proc.kill()
            proc.communicate(timeout=5)
        self.assertFalse(reply["ok"])
        self.assertIn("Input too long", reply["error"])


if __name__ == "__main__":
    unittest.main()
