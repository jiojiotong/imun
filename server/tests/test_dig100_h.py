"""Dig 92-100: LX runtime/worker, source management, admin web,
probe, deploy scripts and build configuration."""
import asyncio
import base64
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("JWT_SECRET", "test-secret-for-dig100-h-0123456789")

from app import audio_sources, lx_runtime  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]


class FlacBitsTest(unittest.TestCase):
    def head(self, bps, sample_rate=44100):
        packed = (sample_rate << 44) | (1 << 41) | ((bps - 1) << 36)
        return (b"fLaC" + bytes([0x80, 0, 0, 34]) + b"\x00" * 10
                + packed.to_bytes(8, "big") + b"\x00" * 22)

    def test_bps_comes_from_bytes_20_21_not_sample_rate(self):
        for bps in (8, 16, 20, 24):
            for rate in (44100, 48000, 96000, 192000):
                self.assertEqual(
                    audio_sources.flac_bits_per_sample(
                        self.head(bps, rate)), bps, (bps, rate))

    def test_quality_tier(self):
        self.assertEqual(audio_sources.probe_actual_quality(
            self.head(24), None, 0), "flac24bit")
        self.assertEqual(audio_sources.probe_actual_quality(
            self.head(16, 48000), None, 0), "flac")


class AudioSourcesTest(unittest.TestCase):
    def test_direct_link_status_beats_truncation(self):
        result = {"status": 404, "headers": {}, "body": b"x" * 10,
                  "url": "https://example.com/x.js", "truncated": True}
        with mock.patch.object(audio_sources, "fetch_public",
                               return_value=result):
            with self.assertRaises(audio_sources.ScriptError) as ctx:
                audio_sources.fetch_direct_script(
                    "https://example.com/x.js")
        self.assertEqual(ctx.exception.status, 404)

    def test_repo_item_sha_must_be_a_blob_sha(self):
        tree = [
            {"type": "blob", "path": "a.js", "sha": "z" * 500},
            {"type": "blob", "path": "b.js", "sha": "a" * 40},
        ]
        items = audio_sources.repo_items_from_tree(tree, "o/r", "main")
        by_name = {i["name"]: i["sha"] for i in items}
        self.assertEqual(by_name, {"a": "", "b": "a" * 40})

    def test_dns_busy_is_not_cached_against_the_host(self):
        audio_sources._dns_failures.clear()
        held = [audio_sources._dns_slots.acquire(timeout=0)
                for _ in range(8)]
        try:
            with self.assertRaises(audio_sources._DnsBusy):
                audio_sources._resolve_host("busy.example")
        finally:
            for _ in held:
                audio_sources._dns_slots.release()
        self.assertNotIn("busy.example", audio_sources._dns_failures)

    def test_probe_form_scalars_are_js_shaped(self):
        captured = {}

        def fake_fetch(url, method="GET", headers=None, body=None,
                       **kwargs):
            captured["body"] = body
            captured["headers"] = headers
            return {"status": 200, "headers": {}, "body": b"{}",
                    "url": url, "truncated": False}

        with mock.patch.object(audio_sources, "fetch_public", fake_fetch):
            audio_sources.probe_request(
                "https://example.com/", "POST",
                {"X-Flag": True},
                None,
                {"flag": True, "off": False, "nested": {"a": 1},
                 "none": None, "n": 3})
        self.assertEqual(captured["body"],
                         b"flag=true&off=false&n=3")
        self.assertEqual(captured["headers"]["X-Flag"], "true")


class LXRuntimeTest(unittest.TestCase):
    def test_death_is_noted_once_per_worker(self):
        pool = lx_runtime.LXPool()
        source = {"id": 7, "name": "s", "version": "1",
                  "script": "musicUrl"}
        worker = lx_runtime._Worker(source)
        worker._pool = pool
        worker._note_unexpected_death()
        worker._note_unexpected_death()
        self.assertEqual(len(pool._deaths[7][1]), 1)

    def test_rename_only_change_restarts_worker(self):
        async def run():
            pool = lx_runtime.LXPool()
            script = (
                "const {EVENT_NAMES,on,send}=globalThis.lx;"
                "on(EVENT_NAMES.request,()=>Promise.resolve("
                "'https://cdn.example/a.mp3'));"
                "send(EVENT_NAMES.inited,{sources:{wy:{name:'wy',"
                "type:'music',actions:['musicUrl'],"
                "qualitys:['128k']}}});")
            first = await pool.worker_for(
                {"id": 9, "name": "old", "version": "1",
                 "script": script})
            again = await pool.worker_for(
                {"id": 9, "name": "old", "version": "1",
                 "script": script})
            self.assertIs(first, again)
            renamed = await pool.worker_for(
                {"id": 9, "name": "new", "version": "1",
                 "script": script})
            self.assertIsNot(first, renamed)
            await pool.shutdown()
        asyncio.run(run())


class LXWorkerTest(unittest.TestCase):
    def test_worker_globals_and_binary_helpers(self):
        script = r"""
const { EVENT_NAMES, on, send, utils } = globalThis.lx
on(EVENT_NAMES.request, ({ action }) => {
  if (action !== 'musicUrl') throw new Error('unsupported')
  const enc = new TextEncoder().encode('héllo')
  const dec = new TextDecoder().decode(enc)
  if (dec !== 'héllo') throw new Error('text codec ' + dec)
  if (atob(btoa('abc')) !== 'abc') throw new Error('b64 codec')
  const view = new DataView(new Uint8Array([9, 1, 2, 3, 9]).buffer, 1, 3)
  const hex = utils.buffer.bufToString(view, 'hex')
  if (hex !== '010203') throw new Error('dataview ' + hex)
  const bad = utils.buffer.bufToString(new Uint8Array([0xff, 0xfe, 65]))
  if (bad !== '��A') throw new Error('utf8 replacement ' + JSON.stringify(bad))
  try {
    utils.buffer.bufToString([256], 'base64')
    throw new Error('byte range not checked')
  } catch (e) {
    if (!/Invalid byte/.test(e.message)) throw e
  }
  return Promise.resolve('https://cdn.example/a.mp3')
})
send(EVENT_NAMES.inited, { sources: { wy: { name: 'wy', type: 'music',
  actions: ['musicUrl'], qualitys: ['128k'] } } })
"""
        async def run():
            pool = lx_runtime.LXPool()
            try:
                reply = await pool.call(
                    {"id": 11, "name": "w", "version": "1",
                     "script": script},
                    "wy", "musicUrl", {"type": "128k", "musicInfo": {}})
                self.assertEqual(reply["url"],
                                 "https://cdn.example/a.mp3")
            finally:
                await pool.shutdown()
        asyncio.run(run())


class BuildAndDeployConfigTest(unittest.TestCase):
    def test_build_app_product_matches_package(self):
        build = (ROOT / "Scripts/build-app.sh").read_text()
        self.assertIn("--product \"$SWIFT_PRODUCT\"", build)
        self.assertNotIn("--product \"$APP_NAME\"", build)
        deploy = (ROOT / "Scripts/deploy-mac-dev.sh").read_text()
        self.assertNotIn("Coda.app", deploy)
        self.assertNotIn("MacOS/Coda", deploy)

    def test_altstore_notes_escape_control_characters(self):
        with tempfile.TemporaryDirectory() as tmp:
            ipa = Path(tmp) / "imun.ipa"
            ipa.write_bytes(b"ipa")
            notes = Path(tmp) / "notes.md"
            notes.write_bytes(b"line\x01\x0b\x1f end\n")
            env = dict(os.environ, BUILD_NUMBER="42")
            out = subprocess.run(
                ["bash", str(ROOT / "Scripts/altstore-source.sh"),
                 "1.2.3", str(ipa), str(notes)],
                capture_output=True, text=True, env=env)
            self.assertEqual(out.returncode, 0, out.stderr)
            import json
            data = json.loads(out.stdout)
            desc = data["apps"][0]["versions"][0][
                "localizedDescription"]
            self.assertIn("\x01\x0b\x1f", desc)

    def test_readme_deploy_port_matches_healthcheck(self):
        readme = (ROOT / "server/README.md").read_text()
        dockerfile = (ROOT / "server/Dockerfile").read_text()
        self.assertIn("127.0.0.1:18123:18123", readme)
        self.assertIn("--port 18123", readme)
        self.assertIn("127.0.0.1:18123/healthz", dockerfile)
        self.assertIn("--init", readme)

    def test_ci_runs_server_tests(self):
        ci = (ROOT / ".github/workflows/ci.yml").read_text()
        self.assertIn("python -m unittest discover -s tests", ci)
        ios = (ROOT / ".github/workflows/ios-phone-login.yml"
               ).read_text()
        self.assertIn('"ios/**"', ios)
        self.assertNotIn('CURRENT_PROJECT_VERSION="1000"', ios)

    def test_probe_request_binary_body_round_trip(self):
        # The admin endpoint decodes body_base64 to real bytes
        # before probe_request; pin the field name end to end.
        app_js = (ROOT / "server/app/web/app.js").read_text()
        worker = (ROOT / "server/app/web/probe-worker.js").read_text()
        admin = (ROOT / "server/app/admin.py").read_text()
        self.assertIn("bodyBase64", worker)
        self.assertIn("body_base64:req.bodyBase64", app_js)
        self.assertIn("body_base64", admin)
        self.assertEqual(
            base64.b64decode(base64.b64encode(b"\x01\x02")),
            b"\x01\x02")


if __name__ == "__main__":
    unittest.main()
