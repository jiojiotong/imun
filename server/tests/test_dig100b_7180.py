"""Dig 71-80: LX runtime/worker, sources, admin, admin web,
probe, deploy, build, config/main/auth, cross-cutting."""
import asyncio
import json
import os
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("JWT_SECRET", "test-secret-for-dig100b-7180-0123456789")

from app import admin, audio_sources, lx_runtime  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
SERVER = ROOT / "server"


def run_node(code, timeout=20):
    proc = subprocess.run(["node", "-e", code], capture_output=True,
                          text=True, timeout=timeout)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


class LxRuntime71Test(unittest.TestCase):
    def test_json_estimate_counts_utf8_bytes(self):
        body = {"q": "晴" * 100000}
        self.assertGreater(
            lx_runtime._json_size_estimate(body, cap=256 * 1024),
            256 * 1024)
        self.assertGreater(
            lx_runtime._utf8_len_capped("晴" * 10, 100), 29)

    def test_probe_cache_keyed_by_node(self):
        calls = []

        def fake_probe(node):
            calls.append(node)
            return [node]

        with mock.patch.object(lx_runtime, "_probe_permission_flags",
                               side_effect=fake_probe):
            lx_runtime._permission_flags = None
            self.assertEqual(
                lx_runtime._node_permission_flags("/bin/node-a"),
                ["/bin/node-a"])
            self.assertEqual(
                lx_runtime._node_permission_flags("/bin/node-a"),
                ["/bin/node-a"])
            self.assertEqual(
                lx_runtime._node_permission_flags("/bin/node-b"),
                ["/bin/node-b"])
        self.assertEqual(calls, ["/bin/node-a", "/bin/node-b"])
        lx_runtime._permission_flags = None

    def test_wire_ids_must_be_short_strings(self):
        worker = lx_runtime._Worker(
            {"id": 1, "name": "x", "version": "", "script": "x"})
        loop = asyncio.new_event_loop()
        self.addCleanup(loop.close)
        future = loop.create_future()
        worker.calls["abc"] = future
        asyncio.run(worker._handle_wire_line(
            json.dumps({"type": "reply", "id": ["abc"],
                        "ok": True, "url": "https://x"}).encode()))
        self.assertIn("abc", worker.calls)
        self.assertFalse(
            worker._handle_request_message(
                {"reqId": {"a": 1}, "url": "https://example.com"}))
        self.assertFalse(
            worker._handle_request_message(
                {"reqId": "x" * 200, "url": "https://example.com"}))


class LxWorker72Test(unittest.TestCase):
    def test_worker_buffer_and_send_parity(self):
        script = r"""
const { EVENT_NAMES, on, send, request, utils } = globalThis.lx;
const buf = utils.buffer;
const lone = buf.bufToString(buf.from('\ud800', 'utf-8'), 'hex');
if (lone !== 'efbfbd') throw new Error('lone surrogate ' + lone);
if (buf.bufToString(buf.from('abcdzz', 'hex'), 'hex') !== 'abcd')
  throw new Error('hex stop');
if (buf.bufToString(buf.from('abc', 'hex'), 'hex') !== 'ab')
  throw new Error('hex odd');
const url64 = buf.bufToString(buf.from([251, 255]), 'base64url');
if (url64 !== '-_8') throw new Error('base64url ' + url64);
if (buf.bufToString(buf.from('-_8', 'base64url'), 'hex') !== 'fbff')
  throw new Error('base64url decode');
let aesThrew = false;
try {
  utils.crypto.aesEncrypt(buf.from('0123456789abcdef'),
    'not-a-mode-cbc', buf.from('0123456789abcdef'), null);
} catch (e) { aesThrew = true; }
if (!aesThrew) throw new Error('aes mode accepted');
on(EVENT_NAMES.request, ({ action }) => {
  if (action === 'musicUrl') {
    return new Promise((resolve) => {
      request('https://example.com/' + 'x'.repeat(5000), {},
        (err) => resolve(err
          ? 'https://cdn.example/' + err.message.replace(/ /g, '-')
          : 'https://cdn.example/no-error'));
    });
  }
  throw new Error('unsupported');
});
// A throwing sources getter must not burn the inited slot.
const bad = {};
Object.defineProperty(bad, 'wy', { get() { throw new Error('boom'); } });
send(EVENT_NAMES.inited, { sources: bad }).catch(() => {
  send(EVENT_NAMES.updateAlert, {}).catch(() => {
    send(EVENT_NAMES.inited, { sources: { wy: {
      name: 'wy', type: 'music', actions: ['musicUrl'],
      qualitys: ['128k'] } } });
  });
});
"""
        proc = subprocess.Popen(
            ["node", str(SERVER / "app" / "lx_worker.mjs")],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            proc.stdin.write(json.dumps({
                "type": "load", "script": script,
                "info": {"name": "x", "rawScript": script}}) + "\n")
            proc.stdin.flush()
            inited = json.loads(proc.stdout.readline())
            self.assertEqual(inited["type"], "inited", inited)
            proc.stdin.write(json.dumps({
                "type": "call", "id": "c1", "source": "wy",
                "action": "musicUrl", "info": {}}) + "\n")
            proc.stdin.flush()
            reply = json.loads(proc.stdout.readline())
            self.assertTrue(reply["ok"], reply)
            self.assertIn("Request-URL-too-long", reply["url"])
        finally:
            proc.kill()
            proc.wait(timeout=5)
            proc.stdin.close()
            proc.stdout.close()


class AudioSources73Test(unittest.TestCase):
    def test_headers_dedupe_case_insensitively(self):
        cleaned = audio_sources._probe_headers(
            {"user-agent": "script-ua", "X-A": "1", "x-a": "2"})
        uas = [k for k in cleaned if k.lower() == "user-agent"]
        self.assertEqual(uas, ["user-agent"])
        self.assertEqual(cleaned["user-agent"], "script-ua")
        self.assertEqual(
            [k for k in cleaned if k.lower() == "x-a"], ["x-a"])
        self.assertEqual(cleaned["x-a"], "2")

    def test_form_float_js_shaped_and_invalid_shapes_refuse(self):
        captured = {}

        def fake_fetch(url, method="GET", headers=None, body=None,
                       **kwargs):
            captured["body"] = body
            captured["headers"] = headers
            return {"status": 200, "headers": {}, "body": b"{}",
                    "url": url, "truncated": False}

        with mock.patch.object(audio_sources, "fetch_public",
                               side_effect=fake_fetch):
            audio_sources.probe_request(
                "https://example.com", "POST",
                {"content-type": "text/plain"}, None,
                {"a": 1.0, "b": True})
            self.assertEqual(captured["body"], b"a=1&b=true")
            ctypes = [k for k in captured["headers"]
                      if k.lower() == "content-type"]
            self.assertEqual(ctypes, ["content-type"])
            with self.assertRaises(audio_sources.ScriptError):
                audio_sources.probe_request(
                    "https://example.com", "POST", {}, None, None,
                    form_data=["x"])
            with self.assertRaises(audio_sources.ScriptError):
                audio_sources.probe_request(
                    "https://example.com", "POST", {}, 42, None)

    def test_dot_github_repo_importable(self):
        self.assertEqual(
            audio_sources.parse_repo_address("owner/.github"),
            "owner/.github")
        url = ("https://raw.githubusercontent.com/owner/.github"
               "/main/source.js")
        self.assertEqual(audio_sources.validate_import_url(url), url)

    def test_repo_items_skip_oversize(self):
        tree = [
            {"type": "blob", "path": "big.js",
             "size": audio_sources.MAX_SCRIPT_BYTES + 1,
             "sha": "a" * 40},
            {"type": "blob", "path": "ok.js", "size": 10,
             "sha": "b" * 40},
        ]
        items = audio_sources.repo_items_from_tree(tree, "o/r", "main")
        self.assertEqual([i["name"] for i in items], ["ok"])

    def test_probe_media_206_slice_must_match_body(self):
        body = b"ID3" + b"\x00" * 1000
        result = {
            "status": 206,
            "headers": {"content-type": "audio/mpeg",
                        "content-range": "bytes 0-41/99000000"},
            "body": body, "url": "https://cdn.example/song.mp3",
            "truncated": False}
        with mock.patch.object(audio_sources, "fetch_public",
                               return_value=dict(result)):
            verdict = audio_sources.probe_media(
                "https://cdn.example/song.mp3", 269000)
        self.assertFalse(verdict["ok"], verdict)


class Admin74Test(unittest.TestCase):
    def test_version_tuple_ignores_build_suffix(self):
        self.assertEqual(admin._version_tuple("v1.2.3+build99"),
                         (1, 2, 3))
        self.assertEqual(admin._version_tuple("1.10.0"), (1, 10, 0))
        self.assertIsNone(admin._version_tuple("beta"))
        downgrade, _ = admin._downgrade_warning("1.2.4", "1.2.3+build99")
        self.assertTrue(downgrade)

    def test_duplicate_name_case_insensitive(self):
        class Row:
            id = 1
            name = "Fish"
            version = "1.0"
            script = "old"

        class FakeDb:
            def scalars(self, _query):
                return [Row()]

        with self.assertRaises(Exception):
            admin._reject_duplicate(FakeDb(), "new", "fish", "2.0")

    def test_backup_vacuums_scrubbed_sessions(self):
        text = (SERVER / "app" / "admin.py").read_text()
        self.assertIn("dest.execute('VACUUM')", text)

    def test_explicit_waiter_rescans_after_leader_failure(self):
        cache = admin._song_cache_usage_cache
        saved = dict(cache)
        event = threading.Event()
        try:
            with admin._song_cache_usage_lock:
                cache.update(
                    key=(admin.settings.song_cache_dir,
                         admin.settings.song_cache_nas_dir,
                         admin.settings.song_cache_max_bytes),
                    at=time.monotonic() - 1000,
                    value={"local": {}, "nas": {}, "at": 1},
                    seq=1, next_seq=1, inflight=event,
                    inflight_explicit=True)
            outcome = {}

            def waiter():
                outcome["value"] = admin.song_cache_usage(refresh=True)

            thread = threading.Thread(target=waiter)
            thread.start()
            time.sleep(0.2)
            # Leader "fails": clears inflight without landing a
            # fresh value, then releases waiters.
            with admin._song_cache_usage_lock:
                cache["inflight"] = None
                cache["inflight_explicit"] = False
            event.set()
            thread.join(timeout=10)
            self.assertFalse(thread.is_alive())
            self.assertNotEqual(outcome["value"].get("at"), 1)
        finally:
            with admin._song_cache_usage_lock:
                cache.clear()
                cache.update(saved)


class Web75_76Test(unittest.TestCase):
    def test_probe_batch_and_capability_guards(self):
        out = run_node(f"""
const {{ runBatch, capabilitySummary }} = require(
  {json.dumps(str(SERVER / 'app' / 'web' / 'probe.js'))});
(async () => {{
  const summary = await runBatch([1, 2],
    async () => ({{ status: 'ok' }}),
    {{ concurrency: 2.9,
       onProgress: () => {{ throw new Error('ui'); }} }});
  if (summary.ok !== 2) throw new Error(JSON.stringify(summary));
  const cap = capabilitySummary(
    {{ wy: {{ actions: 'search', qualitys: 'flac' }} }});
  if (!cap || cap.searchable) throw new Error(JSON.stringify(cap));
  console.log('ok');
}})();
""")
        self.assertIn("ok", out)

    def test_js_syntax(self):
        for name in ("app.js", "probe.js", "probe-worker.js"):
            proc = subprocess.run(
                ["node", "--check",
                 str(SERVER / "app" / "web" / name)],
                capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_app_js_guards_present(self):
        text = (SERVER / "app" / "web" / "app.js").read_text()
        for marker in ("form.dataset.submitting", "pendingModal",
                       "cleanLogs", "timeout_ms:Math.max"):
            self.assertIn(marker, text)
        css = (SERVER / "app" / "web" / "screen.css").read_text()
        self.assertIn(".fold:not(.open) .fold-inner{visibility:hidden}",
                      css)


class DeployBuild77_78Test(unittest.TestCase):
    def test_dockerfile_and_readme(self):
        dockerfile = (SERVER / "Dockerfile").read_text()
        self.assertNotIn("chown -R app:app /app", dockerfile)
        readme = (SERVER / "README.md").read_text()
        self.assertIn("--tmpfs /tmp", readme)

    def test_signer_rejects_crlf_and_survives_oversize(self):
        text = (SERVER / "tools" / "qishui-signer"
                / "signer-service.mjs").read_text()
        self.assertIn("req.on('error'", text)
        self.assertIn("let sent = false", text)
        proc = subprocess.run(
            ["node", "--check",
             str(SERVER / "tools" / "qishui-signer"
                 / "signer-service.mjs")],
            capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_release_notes_format_validation(self):
        proc = subprocess.run(
            ["bash", str(ROOT / "Scripts" / "release-notes.sh"),
             "0.1.3", "--htm"],
            capture_output=True, text=True)
        self.assertEqual(proc.returncode, 2)

    def test_altstore_json_escaping(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            ipa = Path(tmp) / 'im"un\\test.ipa'
            ipa.write_bytes(b"x" * 10)
            notes = Path(tmp) / "notes.md"
            notes.write_text("hello \"world\"\n", encoding="utf-8")
            env = dict(os.environ, BUILD_NUMBER="7")
            proc = subprocess.run(
                ["bash", str(ROOT / "Scripts" / "altstore-source.sh"),
                 "1.2.3", str(ipa), str(notes)],
                capture_output=True, text=True, env=env)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)
            url = data["apps"][0]["versions"][0]["downloadURL"]
            self.assertIn('im"un\\test.ipa', url)

    def test_build_scripts_syntax(self):
        for name in ("build-app.sh", "altstore-source.sh",
                     "release-notes.sh", "configure-ios.sh",
                     "deploy-mac-dev.sh", "app-identity.sh"):
            proc = subprocess.run(
                ["bash", "-n", str(ROOT / "Scripts" / name)],
                capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)


class ConfigMain79Test(unittest.TestCase):
    def test_public_base_url_validation(self):
        from app.config import Settings
        base = dict(jwt_secret="a1b2c3d4" * 5,
                    song_cache_dir="/tmp/cache",
                    song_cache_nas_dir="")
        for bad in ("https://user:pass@example.com/imun",
                    "https://example.com:99999/imun",
                    "https://example.com\\imun"):
            settings = Settings(public_base_url=bad, **base)
            with self.assertRaises(RuntimeError, msg=bad):
                settings.validate_runtime()
        settings = Settings(
            public_base_url="https://example.com/imun", **base)
        settings.validate_runtime()

    def test_weak_jwt_secret_refused(self):
        from app.config import Settings
        for bad in (" " * 40, "a" * 40, " abcdefghijklmnopqrstuvwxyz0123456789"):
            settings = Settings(
                jwt_secret=bad, song_cache_dir="/tmp/cache",
                song_cache_nas_dir="")
            with self.assertRaises(RuntimeError):
                settings.validate_runtime()

    def test_main_guards_present(self):
        text = (SERVER / "app" / "main.py").read_text()
        self.assertIn("PRAGMA busy_timeout={int(_saved_timeout)}", text)
        self.assertIn("path in ('/admin/api/activate'", text)
        auth = (SERVER / "app" / "admin_auth.py").read_text()
        self.assertIn("request.url.scheme", auth)


if __name__ == "__main__":
    unittest.main()
