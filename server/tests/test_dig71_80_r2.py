"""Dig 71-80 round 2: LX runtime/worker, sources, admin,
admin web, probe, build scripts, CI, signer, integration."""
import asyncio
import ipaddress
import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("JWT_SECRET", "test-secret-for-dig71-80-r2-0123456789")

from app import admin, admin_auth, audio_sources, lx_runtime  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
SERVER = ROOT / "server"


def run_node(code, timeout=30):
    proc = subprocess.run(["node", "-e", code], capture_output=True,
                          text=True, timeout=timeout)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


class LxRuntime71Test(unittest.IsolatedAsyncioTestCase):
    async def test_dead_workers_do_not_fill_pool(self):
        pool = lx_runtime.LXPool()
        for i in range(lx_runtime.MAX_WORKERS):
            worker = lx_runtime._Worker(
                {"id": f"s{i}", "name": "n", "version": "", "script": "x"})
            worker.dead = True
            worker._pool = pool
            pool._workers[f"s{i}"] = worker
        result = await pool.worker_for(
            {"id": "new", "name": "n", "version": "",
             "script": "lx.on('request',()=>{});"
                       "lx.send('inited',{sources:{kw:{type:'music',"
                       "actions:['musicUrl'],qualitys:['128k']}}})"},
            wait=True)
        self.assertIsNotNone(result)
        await pool.shutdown()

    async def test_send_lone_surrogate(self):
        worker = lx_runtime._Worker(
            {"id": "s", "name": "n", "version": "", "script": "x"})
        sent = []

        class Stdin:
            def write(self, data):
                sent.append(data)

            async def drain(self):
                pass

        class Proc:
            stdin = Stdin()
            returncode = None
            pid = 1

        worker.proc = Proc()
        await worker._send({"type": "load", "script": "\ud800"})
        self.assertIn(b"\\ud800", sent[0])

    async def test_forward_finally_keeps_reused_req_id(self):
        worker = lx_runtime._Worker(
            {"id": "s", "name": "n", "version": "", "script": "x"})
        worker._send = mock.AsyncMock()
        new_task = asyncio.create_task(asyncio.sleep(10))
        worker.requests["7"] = new_task
        worker.request_calls["7"] = "newcall"
        await worker._forward_request(
            {"reqId": "7", "bodyBase64": "!!!"})
        self.assertIs(worker.requests.get("7"), new_task)
        self.assertEqual(worker.request_calls.get("7"), "newcall")
        new_task.cancel()

    async def test_huge_owner_refused(self):
        worker = lx_runtime._Worker(
            {"id": "s", "name": "n", "version": "", "script": "x"})
        worker._send = mock.AsyncMock()
        ok = worker._handle_request_message(
            {"reqId": "1", "callId": "x" * 100000,
             "url": "https://example.com"})
        self.assertFalse(ok)
        await asyncio.sleep(0.05)

    def test_deep_body_over_cap(self):
        deep = []
        cur = deep
        for _ in range(5000):
            nxt = []
            cur.append(nxt)
            cur = nxt
        self.assertGreater(
            lx_runtime._json_size_estimate(deep, cap=256 * 1024),
            256 * 1024)
        self.assertGreater(audio_sources._json_body_size(deep),
                           audio_sources.PROBE_BODY_MAX_BYTES)


class LxWorker72Test(unittest.TestCase):
    def probe(self, body):
        script = (
            "lx.on('request',async()=>{ " + body + " });"
            "lx.send('inited',{sources:{kw:{type:'music',"
            "actions:['musicUrl'],qualitys:['128k']}}})")
        code = f"""
const {{spawn}} = require('child_process');
const p = spawn('node', [{json.dumps(str(SERVER / 'app' / 'lx_worker.mjs'))}],
  {{stdio:['pipe','pipe','pipe']}});
let buf='', msgs=[];
p.stdout.on('data', d => {{ buf += d; let i;
  while ((i = buf.indexOf('\\n')) >= 0) {{
    msgs.push(JSON.parse(buf.slice(0, i))); buf = buf.slice(i + 1);
    if (msgs.some(m => m.type === 'reply')) {{
      console.log(JSON.stringify(msgs)); p.kill(); process.exit(0);
    }}
  }} }});
p.stdin.write(JSON.stringify({{type:'load',
  script:{json.dumps(script)}, info:{{name:'t'}}}}) + '\\n');
setTimeout(() => p.stdin.write(JSON.stringify(
  {{type:'call',id:'c1',source:'kw',action:'musicUrl',info:{{}}}}) + '\\n'), 600);
setTimeout(() => {{ console.log(JSON.stringify(msgs)); p.kill(); }}, 8000);
"""
        return json.loads(run_node(code))

    def reply(self, body):
        msgs = self.probe(body)
        return [m for m in msgs if m["type"] == "reply"][0]

    def test_url_global(self):
        reply = self.reply(
            "const u=new URL('https://Example.com:8443/a/b?x=1&x=2#h');"
            "u.searchParams.set('y','a b');"
            "return 'https://x/'+u.hostname+'-'+u.port+'-'+"
            "u.searchParams.getAll('x').length+'-'+u.search")
        self.assertTrue(reply["ok"], reply)
        self.assertIn("example.com-8443-2-", reply["url"])

    def test_aes_mode_key_mismatch_and_encoding_case(self):
        reply = self.reply(
            "try{lx.utils.crypto.aesEncrypt(new Uint8Array(16),"
            "'aes-128-ecb',new Uint8Array(32));return 'https://x/bad'}"
            "catch(e){return 'https://x/'+"
            "lx.utils.buffer.bufToString("
            "lx.utils.buffer.from('aGVsbG8=','BASE64'))}")
        self.assertEqual(reply["url"], "https://x/hello")

    def test_getter_throw_goes_to_callback(self):
        reply = self.reply(
            "return new Promise(resolve=>{"
            "lx.request('https://example.com',"
            "{get headers(){throw new Error('boom')}},"
            "(err)=>resolve('https://x/'+(err?'cb-'+err.message:'no')))})")
        self.assertEqual(reply["url"], "https://x/cb-boom")

    def test_atob_invalid_and_decoder_fatal(self):
        reply = self.reply(
            "let a='ok';try{atob('!!!aGVs')}catch(e){a='throw'}"
            "let d='ok';try{new TextDecoder('utf-8',{fatal:true})"
            ".decode(new Uint8Array([255]))}catch(e){d='throw'}"
            "return 'https://x/'+a+'-'+d")
        self.assertEqual(reply["url"], "https://x/throw-throw")

    def test_wider_view_underlying_bytes(self):
        reply = self.reply(
            "return 'https://x/'+lx.utils.buffer.bufToString("
            "new Uint16Array([0x0201]),'hex')")
        # Little-endian host layout, same as probe worker.
        self.assertIn(reply["url"], ("https://x/0102", "https://x/0201"))


class AudioSources73Test(unittest.TestCase):
    def test_import_url_case_and_tree_repo(self):
        self.assertTrue(audio_sources.validate_import_url(
            "HTTPS://RAW.GITHUBUSERCONTENT.COM/o/r/main/x.JS"))
        self.assertEqual(audio_sources.parse_repo_address(
            "https://github.com/o/r/tree/main/sub"), "o/r")

    def test_header_after_banner(self):
        self.assertEqual(audio_sources.parse_header(
            "// banner\n/*\n@name Foo\n*/\nmusicUrl"), {"name": "Foo"})
        self.assertEqual(audio_sources.parse_header(
            "#!/usr/bin/env node\n/*\n@name Foo\n*/"), {"name": "Foo"})

    def test_special_ips_not_public(self):
        for ip in ("ff02::1", "fec0::1", "3fff::1", "5f00::1"):
            self.assertFalse(audio_sources._is_public_ip(
                ipaddress.ip_address(ip)), ip)
        self.assertTrue(audio_sources._is_public_ip(
            ipaddress.ip_address("8.8.8.8")))

    def test_dns_thread_start_failure_releases_slot(self):
        audio_sources._dns_cache.clear()
        audio_sources._dns_failures.clear()
        before = audio_sources._dns_slots._value

        class BadThread:
            def __init__(self, *a, **k):
                pass

            def start(self):
                raise RuntimeError("can't start")

        with mock.patch.object(audio_sources.threading, "Thread",
                               BadThread):
            with self.assertRaises(OSError):
                audio_sources._resolve_host("example.org")
        self.assertEqual(audio_sources._dns_slots._value, before)

    def test_probe_request_surrogate_and_nonascii_header(self):
        with self.assertRaises(audio_sources.ScriptError):
            audio_sources.probe_request(
                "https://example.com", "POST", {}, "\ud800", None)
        cleaned = audio_sources._probe_headers({"X-Name": "中文"})
        self.assertNotIn("X-Name", cleaned)

    def test_pending_token_type(self):
        self.assertIsNone(audio_sources.peek_pending_probe(["x"]))
        self.assertIsNone(audio_sources.take_pending_probe(None))


class Admin74Test(unittest.TestCase):
    def test_version_tuple_huge(self):
        self.assertEqual(
            admin._downgrade_warning("1.0", "9" * 5000 + ".0"),
            (False, ""))
        self.assertIsNone(admin._version_tuple(
            ".".join(["1"] * 100)))

    def test_repo_match_casefold_and_percent(self):
        class Row:
            name = "STRASSE"
            source_url = ("https://raw.githubusercontent.com/o/r/"
                          "main/fish%20music/1.js")
            version = "1"
            enabled = True

        row, any_candidate = admin._repo_match(
            [Row()], {"name": "straße", "path": "x.js"})
        self.assertTrue(any_candidate)
        row, any_candidate = admin._repo_match(
            [Row()], {"name": "fish music", "path": "fish music/1.js"})
        self.assertTrue(any_candidate)

    def test_backup_future_mtime_not_rate_limited(self):
        from pathlib import Path as P
        with mock.patch.object(
                admin, "backups",
                return_value=(P("/nonexistent-imun-test"),
                              [{"name": "imun-x.db", "bytes": 1,
                                "at": int(time.time()) + 3600}])):
            # Past the rate-limit gate it fails on mkdir/open,
            # not with the 429.
            with self.assertRaises(Exception) as ctx:
                admin._backup(None)
            self.assertNotIn("429", str(ctx.exception))

    def test_probe_schema_strict(self):
        with self.assertRaises(Exception):
            admin.AudioSourceProbeRequest(
                url="https://x", binary="yes")
        with self.assertRaises(Exception):
            admin.AudioSourceProbeRequest(
                url="https://x", timeout_ms=True)


class AdminAuth75Test(unittest.TestCase):
    def _request(self, origin, host, scheme="https"):
        class Req:
            method = "POST"
            headers = {"x-imun-console": "1",
                       "content-type": "application/json",
                       "origin": origin, "host": host}
            scope = {}

            class url:
                pass

        Req.url.scheme = scheme
        return Req()

    def test_origin_default_port_and_ipv6(self):
        admin_auth.write_request(
            self._request("https://example.com:443", "example.com"))
        admin_auth.write_request(
            self._request("http://[::1]:8080", "[::1]:8080",
                          scheme="http"))
        with self.assertRaises(Exception):
            admin_auth.write_request(
                self._request("https://evil.example", "example.com"))

    def test_cookie_secure_lan_http(self):
        req = self._request("http://192.168.1.2:8080",
                            "192.168.1.2:8080", scheme="http")
        self.assertFalse(admin_auth.cookie_secure(req))
        req = self._request("http://localhost:8080",
                            "localhost:8080", scheme="http")
        self.assertTrue(admin_auth.cookie_secure(req))

    def test_app_js_modal_queue_and_restore_cleaning(self):
        text = (SERVER / "app" / "web" / "app.js").read_text()
        self.assertIn("pendingModals.push", text)
        self.assertIn("imported:item.imported===true", text)
        self.assertIn("batchDisabled", text)


class Probe76Test(unittest.TestCase):
    def harness(self, script):
        code = f"""
const fs=require('fs'),path=require('path'),vm=require('vm');
const root={json.dumps(str(SERVER))};
global.Worker=class{{constructor(){{
  const code=fs.readFileSync(path.join(root,'app/web/probe-worker.js'),'utf8');
  const self={{setTimeout,clearTimeout,setInterval,clearInterval,
    TextEncoder,TextDecoder,atob,btoa,crypto:global.crypto,navigator:{{}},
    console,postMessage:m=>this.onmessage&&this.onmessage({{data:m}})}};
  self.self=self;self.globalThis=self;this.self=self;
  this.context=vm.createContext(self);vm.runInContext(code,this.context);}}
  postMessage(m){{this.self.onmessage&&this.self.onmessage({{data:m}})}}
  terminate(){{}}}};
global.window=global;
const {{probeScript}}=require(path.join(root,'app/web/probe.js'));
const deps={{proxy:async()=>({{status:200,headers:{{}},body:'{{}}'}}),
  media:async()=>({{ok:true,message:'ok'}}),catalog:async()=>null}};
probeScript({json.dumps(script)},deps,{{}}).then(v=>{{
  console.log(JSON.stringify(v));process.exit(0);}});
"""
        return json.loads(run_node(code))

    def wrap(self, body):
        return ("lx.on('request',async({action})=>{"
                "if(action==='musicUrl'){" + body + "}"
                "return[{name:'晴天',id:'1',interval:'04:29'}]});"
                "lx.send('inited',{sources:{wy:{type:'music',"
                "actions:['search','musicUrl'],qualitys:['128k']}}})")

    def test_envelope_and_protocol_relative(self):
        verdict = self.harness(self.wrap(
            "return {url:'//cdn.example/a.mp3'}"))
        self.assertEqual(verdict["status"], "ok", verdict)

    def test_random_bytes_over_quota(self):
        verdict = self.harness(self.wrap(
            "return 'https://x/'+lx.utils.crypto.randomBytes(100000).length"))
        self.assertEqual(verdict["status"], "ok", verdict)

    def test_forged_reply_ignored(self):
        verdict = self.harness(
            "lx.on('request',async()=>{throw new Error('real dead')});"
            "lx.send('inited',{sources:{wy:{type:'music',"
            "actions:['musicUrl'],qualitys:['128k']}}});"
            "setInterval(()=>self.postMessage({type:'reply',id:'1',"
            "ok:true,url:'https://cdn.example/a.mp3'}),5)")
        self.assertEqual(verdict["status"], "failed", verdict)


class Build77Test(unittest.TestCase):
    def test_altstore_url_encode_and_control_json(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            ipa = Path(tmp) / "my app+1.ipa"
            ipa.write_bytes(b"ipa")
            notes = Path(tmp) / "notes.md"
            notes.write_text("notes\x01\n")
            # A repository override that is not owner/name is
            # refused (dig351-400) instead of publishing a
            # source whose download/icon URLs cannot resolve;
            # control characters in the notes still JSON-escape.
            bad = subprocess.run(
                ["bash", str(ROOT / "Scripts" / "altstore-source.sh"),
                 "1.2.3", str(ipa), str(notes)],
                capture_output=True, text=True,
                env=dict(os.environ, BUILD_NUMBER="7",
                         GITHUB_REPOSITORY="o/r\x01x"))
            self.assertNotEqual(bad.returncode, 0)
            env = dict(os.environ, BUILD_NUMBER="7",
                       GITHUB_REPOSITORY="o/r")
            proc = subprocess.run(
                ["bash", str(ROOT / "Scripts" / "altstore-source.sh"),
                 "1.2.3", str(ipa), str(notes)],
                capture_output=True, text=True, env=env)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)
            url = data["apps"][0]["versions"][0]["downloadURL"]
            self.assertIn("my%20app%2B1.ipa", url)

    def test_release_notes_first_section_only(self):
        text = (ROOT / "Scripts" / "release-notes.sh").read_text()
        self.assertIn("if (on) done = 1", text)


class CiSigner78Test(unittest.TestCase):
    def test_workflows(self):
        ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
        self.assertIn('"server/**"', ci)
        ios = (ROOT / ".github" / "workflows"
               / "ios-phone-login.yml").read_text()
        self.assertIn("AppIcon.icon/**", ios)
        self.assertIn("github.ref == 'refs/heads/main'", ios)
        release = (ROOT / ".github" / "workflows"
                   / "release.yml").read_text()
        self.assertIn("grep -Eq '^[0-9]+", release)
        for name in ("ci.yml", "ios-phone-login.yml", "pages.yml",
                     "release.yml"):
            text = (ROOT / ".github" / "workflows" / name).read_text()
            self.assertIn("persist-credentials: false", text, name)

    def test_signer_rejects_underscore_header(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            stub = Path(tmp) / "bdms.cjs"
            stub.write_text(
                "exports.init=()=>{};"
                "exports.generateHttpSignatureHeaders=()=>"
                "'X-Helios\\r\\na\\r\\nX-Medusa\\r\\nb'")
            env = dict(os.environ, QISHUI_BDMS_PATH=str(stub),
                       QISHUI_SIGNER_PORT="18198")
            proc = subprocess.Popen(
                ["node", str(SERVER / "tools" / "qishui-signer"
                             / "signer-service.mjs")],
                env=env, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True)
            try:
                import urllib.error
                import urllib.request
                for _ in range(50):
                    try:
                        urllib.request.urlopen(
                            "http://127.0.0.1:18198/healthz?x=1",
                            timeout=1)
                        break
                    except Exception:
                        time.sleep(0.1)
                body = json.dumps({
                    "url": "https://example.com/?device_id=1",
                    "headers": {"X_Api": "v"}}).encode()
                req = urllib.request.Request(
                    "http://127.0.0.1:18198/sign", data=body,
                    headers={"Content-Type": "application/json"},
                    method="POST")
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req, timeout=3)
                self.assertEqual(ctx.exception.code, 500)
            finally:
                proc.terminate()
                proc.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
