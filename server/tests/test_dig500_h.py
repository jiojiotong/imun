"""Dig 351-400: LX worker parity, admin/backend, build logic."""
import json
import os
import stat
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("JWT_SECRET", "test-secret-for-dig500-h-0123456789")

from app import admin_auth, audio_sources, lx_runtime  # noqa: E402
from app.config import Settings  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
SERVER = Path(__file__).resolve().parent.parent


def run_node(code):
    proc = subprocess.run(["node", "-e", code], capture_output=True,
                          text=True, timeout=30)
    if proc.returncode != 0:
        raise AssertionError(proc.stderr + proc.stdout)
    return proc.stdout.strip()


class LxWorkerTest(unittest.TestCase):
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
    if (msgs.some(m => m.type === 'reply' || m.type === 'request')) {{
      console.log(JSON.stringify(msgs)); p.kill(); process.exit(0);
    }}
  }} }});
p.stdin.write(JSON.stringify({{type:'load',
  script:{json.dumps(script)}, info:{{name:'t'}}}}) + '\\n');
setTimeout(() => p.stdin.write(JSON.stringify(
  {{type:'call',id:'c1',source:'kw',action:'musicUrl',info:{{}}}}) + '\\n'), 400);
setTimeout(() => {{ console.log(JSON.stringify(msgs)); p.kill(); }}, 8000);
"""
        return json.loads(run_node(code))

    def reply_url(self, body):
        msgs = self.probe(body)
        reply = [m for m in msgs if m["type"] == "reply"][0]
        self.assertTrue(reply["ok"], reply)
        return reply["url"]

    def test_url_whatwg(self):
        url = self.reply_url(
            "const a=new URL('http:example.com/path?q=1');"
            "const b=new URL('https://EXAMPLE.com:443/a/../b/./c');"
            "const c=new URL('../c','https://example.com/a/b/d');"
            "const d=new URL('https://e.com/a');d.hash='x y';"
            "const e=new URL('https://e.com/a');e.pathname='/b c';"
            "return 'https://x/?a='+encodeURIComponent(a.href)"
            "+'&b='+encodeURIComponent(b.href)"
            "+'&c='+encodeURIComponent(c.href)"
            "+'&d='+encodeURIComponent(d.href)"
            "+'&e='+encodeURIComponent(e.href)")
        self.assertIn("a=http%3A%2F%2Fexample.com%2Fpath%3Fq%3D1", url)
        self.assertIn("b=https%3A%2F%2Fexample.com%2Fb%2Fc", url)
        self.assertIn("c=https%3A%2F%2Fexample.com%2Fa%2Fc", url)
        self.assertIn("d=https%3A%2F%2Fe.com%2Fa%23x%2520y", url)
        self.assertIn("e=https%3A%2F%2Fe.com%2Fb%2520c", url)

    def test_url_search_params(self):
        url = self.reply_url(
            "const p=new URLSearchParams('a=1&b=2&a=3');p.set('a','9');"
            "const q=new URLSearchParams([['a b',\"!'()*~\"]]);"
            "const r=new URLSearchParams(new URLSearchParams('a=1'));"
            "const s=new URLSearchParams('a=1&a=2');s.delete('a','1');"
            "let bad='ok';try{new URLSearchParams([['a']])}"
            "catch(e){bad='throw'}"
            "return 'https://x/?p='+p+'&q='+encodeURIComponent(q)"
            "+'&r='+r+'&s='+s+'&size='+p.size+'&bad='+bad")
        self.assertIn("p=a=9&b=2", url)
        self.assertIn("q=a%2Bb%3D%2521%2527%2528%2529*%257E", url)
        self.assertIn("r=a=1&s=a=2&size=2&bad=throw", url)

    def test_text_codec_and_atob(self):
        url = self.reply_url(
            "const bom=new TextDecoder().decode("
            "new Uint8Array([0xef,0xbb,0xbf,97]));"
            "const gbk=new TextDecoder('gbk');"
            "const gbkText=gbk.decode(new Uint8Array([0xd6,0xd0]));"
            "let str='ok';try{new TextDecoder().decode('abc')}"
            "catch(e){str='throw'}"
            "const dest=new Uint8Array(4);"
            "const into=new TextEncoder().encodeInto('a\\u4e2db',dest);"
            "let pad='ok';try{atob('YQ=')}catch(e){pad='throw'}"
            "return 'https://x/?bom='+bom+'&enc='+gbk.encoding"
            "+'&gbk='+encodeURIComponent(gbkText)+'&str='+str"
            "+'&read='+into.read+'&written='+into.written"
            "+'&pad='+pad+'&unpadded='+atob('YQ')")
        self.assertIn("bom=a&enc=gbk", url)
        self.assertIn("gbk=%E4%B8%AD&str=throw", url)
        self.assertIn("read=2&written=4&pad=throw&unpadded=a", url)

    def test_buffer_aes_globals(self):
        url = self.reply_url(
            "const ascii=lx.utils.buffer.bufToString("
            "new Uint8Array([0xe9,0x61]),'ascii');"
            "const u16=lx.utils.buffer.bufToString("
            "new Uint8Array([0x61,0,0x62,0]),'utf16le');"
            "const from=Array.from("
            "lx.utils.buffer.from('ab','utf16le')).join('-');"
            "const aes=lx.utils.crypto.aesEncrypt(new Uint8Array(16),"
            "'aes-128-ecb',new Uint16Array(8)).length;"
            "const iv=lx.utils.crypto.aesEncrypt(new Uint8Array(16),"
            "'aes-128-cbc',new Uint8Array(16),new Uint16Array(8)).length;"
            "const g=[typeof self,typeof performance,typeof navigator,"
            "typeof Blob,typeof FormData,typeof Headers,"
            "typeof AbortController,typeof structuredClone,"
            "typeof crypto,typeof console.countReset].join('-');"
            "const uuid=crypto.randomUUID();"
            "return 'https://x/?ascii='+ascii+'&u16='+u16"
            "+'&from='+from+'&aes='+aes+'&iv='+iv+'&g='+g"
            "+'&uuid='+uuid.length+'&win='+typeof window")
        self.assertIn("ascii=ia&u16=ab&from=97-0-98-0", url)
        self.assertIn("aes=16&iv=32", url)
        self.assertIn("g=object-object-object-function-function-"
                      "function-function-function-object-function", url)
        self.assertIn("uuid=36&win=undefined", url)

    def test_request_headers_form_body_conversion(self):
        msgs = self.probe(
            "const h=new Headers();h.set('X-Test','yes');"
            "const fd=new FormData();fd.append('a','1');"
            "lx.request('https://example.com/',{method:'POST',"
            "headers:h,formData:fd,body:new URLSearchParams('b=2')},"
            "()=>{});return 'https://x/pending'")
        req = [m for m in msgs if m["type"] == "request"][0]
        self.assertEqual(req["headers"].get("x-test"), "yes")
        self.assertEqual(req["formData"], {"a": "1"})
        self.assertEqual(req["body"], "b=2")
        self.assertIn("application/x-www-form-urlencoded",
                      req["headers"].get("content-type", ""))


class ProbeWorkerTest(unittest.TestCase):
    def test_parity_fixes_present_and_runnable(self):
        harness = (SERVER / "tests" / "probe_harness.js")
        worker = (SERVER / "app" / "web" / "probe-worker.js").read_text()
        self.assertIn("BEGIN [A-Z ]*PUBLIC KEY", worker)
        self.assertIn("Input too long", worker)
        self.assertIn("utf16le", worker)
        self.assertTrue(harness.exists())


class AudioSourcesTest(unittest.TestCase):
    def test_parse_header(self):
        fields = audio_sources.parse_header(
            "/*\n * @name Foo!\n * @homepage https://e.com/a*\n"
            " * @version 1.0!\n */\n")
        self.assertEqual(fields["name"], "Foo!")
        self.assertEqual(fields["homepage"], "https://e.com/a*")
        self.assertEqual(fields["version"], "1.0!")
        self.assertEqual(
            audio_sources.parse_header("/* @Name: Foo */")["name"], "Foo")

    def test_probe_headers_valid_budget_and_tab(self):
        headers = {f"Bad Header{i}": "x" for i in range(32)}
        headers["User-Agent"] = "Mine"
        headers["X-Tab"] = "a\tb"
        cleaned = audio_sources._probe_headers(headers)
        self.assertEqual(cleaned.get("User-Agent"), "Mine")
        self.assertEqual(cleaned.get("X-Tab"), "a\tb")

    def capture(self, **kw):
        captured = {}

        def fake(url, method="GET", headers=None, body=None, **rest):
            captured.update(method=method, headers=headers,
                            body=body, rest=rest)
            return {"status": 200, "headers": {}, "body": b"ok",
                    "url": url, "truncated": False}
        with mock.patch.object(audio_sources, "fetch_public", fake):
            audio_sources.probe_request(
                "https://example.com/", "POST", {},
                kw.pop("body", None), kw.pop("form", None), **kw)
        return captured

    def test_form_rules(self):
        with self.assertRaises(audio_sources.ScriptError):
            self.capture(form={"a": {"x": 1}}, body="real")
        wide = self.capture(form={f"k{i}": i for i in range(65)})
        self.assertIn(b"k64=64", wide["body"])
        floats = self.capture(form={"a": 1e-7, "b": 1e21,
                                    "c": 10 ** 15})
        self.assertEqual(
            floats["body"],
            b"a=1e-7&b=1e%2B21&c=1000000000000000")
        bool_timeout = self.capture(timeout_ms=True)
        self.assertIsNone(bool_timeout["rest"].get("timeout"))

    def test_json_size_estimators(self):
        self.assertGreater(
            audio_sources._json_body_size([float("inf")] * 40000),
            audio_sources.PROBE_BODY_MAX_BYTES)
        self.assertGreater(
            lx_runtime._json_size_estimate(
                [float("inf")] * 40000, cap=256 * 1024), 256 * 1024)
        self.assertGreater(audio_sources._json_body_size(10 ** 5000), 4000)
        self.assertGreater(
            lx_runtime._json_size_estimate(10 ** 5000, cap=10 ** 9), 4000)

    def test_magic_and_quality(self):
        self.assertFalse(audio_sources._audio_magic(
            bytes([0xFF, 0xF1, 0xFC, 0x00]) + b"\x00" * 40))
        self.assertFalse(audio_sources._audio_magic(
            b"abcdftyp" + b"x" * 40))
        self.assertTrue(audio_sources._audio_magic(
            b"\x00\x00\x00\x18ftypM4A " + b"\x00" * 40))
        self.assertEqual(audio_sources.probe_actual_quality(
            b"wvpk" + b"\x00" * 40, 20000000, 240000), "flac")

    def test_pinned_transport_fails_loud(self):
        with mock.patch.object(audio_sources, "_httpcore", None):
            with self.assertRaises(RuntimeError):
                audio_sources._pinned_transport()

    def test_fetch_304_not_redirect_and_watchdog(self):
        class Resp:
            status_code = 304
            headers = {"location": "https://example.com/other"}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def iter_bytes(self, n):
                yield b""

        class Client:
            def stream(self, *args, **kw):
                return Resp()

        with mock.patch.object(audio_sources, "_probe_http_client",
                               lambda timeout=None: Client()), \
                mock.patch.object(audio_sources, "validate_public_url",
                                  lambda u: u):
            result = audio_sources.fetch_public("https://example.com/")
        self.assertEqual(result["status"], 304)

        # Real socket: a chunk inside the budget, then silence.
        # The deadline watchdog must cut the blocked read at the
        # budget, not after a second full read timeout.
        import httpx
        from http.server import BaseHTTPRequestHandler, HTTPServer

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", "20")
                self.end_headers()
                self.wfile.write(b"x" * 10)
                self.wfile.flush()
                time.sleep(3)
                try:
                    self.wfile.write(b"y" * 10)
                except Exception:
                    pass

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever,
                         daemon=True).start()
        try:
            with mock.patch.object(
                    audio_sources, "_probe_http_client",
                    lambda timeout=None: httpx.Client(trust_env=False)), \
                    mock.patch.object(audio_sources,
                                      "validate_public_url",
                                      lambda u: u):
                start = time.monotonic()
                with self.assertRaises(audio_sources.ScriptError) as ctx:
                    audio_sources.fetch_public(
                        f"http://127.0.0.1:{server.server_address[1]}/",
                        timeout=0.8)
                elapsed = time.monotonic() - start
            self.assertEqual(ctx.exception.kind, "timeout")
            self.assertLess(elapsed, 2.0)
        finally:
            server.shutdown()


class BackendTest(unittest.TestCase):
    class Req:
        def __init__(self, headers, scheme="https"):
            self.method = "POST"
            self.headers = headers
            self.url = type("U", (), {"scheme": scheme})()

    def test_admin_auth_ipv6(self):
        base = {"x-imun-console": "1",
                "content-type": "application/json",
                "origin": "https://[::1]"}
        for host in ("[::1]:abc", "[::1]junk"):
            with self.assertRaises(Exception) as ctx:
                admin_auth.write_request(
                    self.Req({**base, "host": host}))
            self.assertEqual(ctx.exception.status_code, 403)
        self.assertTrue(admin_auth.cookie_secure(
            self.Req({"host": "[::1]"}, "http")))
        self.assertTrue(admin_auth.cookie_secure(
            self.Req({"host": "[::1]:8000"}, "http")))
        self.assertFalse(admin_auth.cookie_secure(
            self.Req({"host": "192.168.1.2:8000"}, "http")))

    def test_sanitize_failures_truncation_merges(self):
        from app.ops import sanitize_failures
        cleaned = sanitize_failures(
            {"a" * 201: [1, 10], "a" * 200 + "b": [2, 20]})
        self.assertEqual(list(cleaned.values()), [[3, 20]])

    def test_config_dot_segment_base(self):
        settings = Settings(
            jwt_secret="x" * 40,
            public_base_url="https://example.com/a/../b")
        with self.assertRaises(RuntimeError):
            settings.validate_runtime()

    def test_route_path_strips_root(self):
        from app.main import _route_path
        self.assertEqual(_route_path(
            {"path": "/imun/admin/api/x", "root_path": "/imun"}),
            "/admin/api/x")
        self.assertEqual(_route_path(
            {"path": "/admin/api/x", "root_path": ""}),
            "/admin/api/x")
        self.assertEqual(_route_path(
            {"path": "/imun", "root_path": "/imun"}), "/")


class BuildLogicTest(unittest.TestCase):
    def test_scripts_executable_and_syntax(self):
        for name in ("build-app.sh", "altstore-source.sh",
                     "configure-ios.sh", "deploy-mac-dev.sh"):
            path = ROOT / "Scripts" / name
            self.assertTrue(path.stat().st_mode & stat.S_IXUSR, name)
        for path in sorted((ROOT / "Scripts").glob("*.sh")):
            proc = subprocess.run(["bash", "-n", str(path)],
                                  capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, path.name + proc.stderr)

    def test_ci_covers_scripts(self):
        ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
        self.assertIn('"Scripts/**"', ci)
        self.assertIn("Check shell scripts", ci)


if __name__ == "__main__":
    unittest.main()
