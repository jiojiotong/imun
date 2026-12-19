"""Round 6 deep audit passes 6-10 regressions (audio_sources owned).

6 NXDOMAIN variants: CNAME-dead (EAI_NONAME), NODATA/empty answer,
  SERVFAIL/REFUSED (EAI_AGAIN) stays network, IPv6-only, failure
  cache expiry lets a recovered name resolve again.
7 SSRF rebinding pin: connect dials only validated addresses
  (backend-level pin, hostname kept for Host/SNI/cert), embedded
  IPv4 spellings, decimal/octal/hex IP, userinfo, redirect to
  private/userinfo/decimal-loopback.
8 Fallback-stealing variants: refused/cert/redirect-loop are
  definitive "dead", never the unconfirmed fallback kind.
9 probe_media malformed combos: lying Content-Length vs whole
  body, contradicted 206 total, garbage/offset Content-Range,
  audio mime with HTML body, slow drip, oversized-header class.
10 Health/demotion recheck (variant probes against resolve):
  probation boundaries, search decay half-life, fallback winner
  health accounting. Cross-file findings are reported, not
  encoded here.
"""
import asyncio
import os
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("JWT_SECRET", "x" * 40)

import httpx

from app import audio_sources as A


def gai_error(errno):
    def fake(host, *args):
        raise socket.gaierror(errno, "mock")
    return fake


def gai_addresses(*addresses):
    def fake(host, *args):
        return [(socket.AF_INET6 if ":" in a else socket.AF_INET,
                 socket.SOCK_STREAM, 6, "", (a, 0)) for a in addresses]
    return fake


class DnsVariantTest(unittest.TestCase):
    def setUp(self):
        A._dns_cache.clear()
        A._dns_failures.clear()

    def tearDown(self):
        A._dns_cache.clear()
        A._dns_failures.clear()

    def test_definitive_vs_transient(self):
        # NXDOMAIN (incl. CNAME chain to a dead name) and NODATA
        # are dead; SERVFAIL/REFUSED surface as EAI_AGAIN and
        # must stay transient (phone resolver may succeed).
        for errno in (socket.EAI_NONAME, socket.EAI_NODATA):
            A._dns_failures.clear()
            with patch.object(socket, "getaddrinfo", gai_error(errno)):
                with self.assertRaises(A._DnsDead):
                    A._resolve_host("dead.example")
                with self.assertRaises(A.ScriptError) as ctx:
                    A.validate_public_url("https://dead.example/x.mp3")
                self.assertEqual(ctx.exception.kind, "dead")
        for errno in (socket.EAI_AGAIN, socket.EAI_FAIL):
            A._dns_failures.clear()
            with patch.object(socket, "getaddrinfo", gai_error(errno)):
                with self.assertRaises(OSError) as ctx:
                    A._resolve_host("busy.example")
                self.assertNotIsInstance(ctx.exception, A._DnsDead)
                with self.assertRaises(A.ScriptError) as ctx:
                    A.validate_public_url("https://busy.example/x.mp3")
                self.assertNotEqual(ctx.exception.kind, "dead")

    def test_empty_answer_is_nodata_not_cached_success(self):
        with patch.object(socket, "getaddrinfo", lambda h, *a: []):
            with self.assertRaises(A._DnsDead):
                A._resolve_host("empty.example")
        self.assertNotIn("empty.example", A._dns_cache)
        self.assertTrue(A._dns_failures["empty.example"][1])

    def test_recovered_name_after_failure_cache_expiry(self):
        with patch.object(socket, "getaddrinfo",
                          gai_error(socket.EAI_NONAME)):
            with self.assertRaises(A._DnsDead):
                A._resolve_host("back.example")
        # Still inside the 30s definitive cache: no new lookup.
        with patch.object(socket, "getaddrinfo",
                          gai_addresses("93.184.216.34")):
            with self.assertRaises(A._DnsDead):
                A._resolve_host("back.example")
            # Expire the entry: the recovered name resolves.
            A._dns_failures["back.example"] = (time.monotonic() - 1, True)
            self.assertEqual(A._resolve_host("back.example"),
                             ["93.184.216.34"])

    def test_ipv6_only_and_mixed_poison(self):
        with patch.object(socket, "getaddrinfo",
                          gai_addresses("2606:4700:4700::1111")):
            self.assertEqual(
                A.validate_public_url("https://v6.example/x.mp3"),
                "https://v6.example/x.mp3")
        A._dns_cache.clear()
        with patch.object(socket, "getaddrinfo",
                          gai_addresses("93.184.216.34", "10.0.0.5")):
            with self.assertRaises(A.ScriptError):
                A.validate_public_url("https://mix.example/x.mp3")

    def test_cache_key_spellings_unify(self):
        calls = []

        def fake(host, *args):
            calls.append(host)
            return gai_addresses("93.184.216.34")(host)
        with patch.object(socket, "getaddrinfo", fake):
            A._resolve_host("CDN.Example.")
            A._resolve_host("cdn.example")
        self.assertEqual(calls, ["cdn.example"])


class SsrfVariantTest(unittest.TestCase):
    def setUp(self):
        A._dns_cache.clear()
        A._dns_failures.clear()

    def test_embedded_and_obfuscated_addresses_refused(self):
        for url in (
                "http://[::127.0.0.1]/x",            # v4-compatible
                "http://[::a9fe:a9fe]/latest/meta-data/",
                "http://[::ffff:0:127.0.0.1]/x",     # v4-translated
                "http://[::ffff:127.0.0.1]/x",       # v4-mapped
                "http://[64:ff9b::7f00:1]/x",        # NAT64
                "http://0.0.0.0/x", "http://[::]/x",
                "http://169.254.169.254/x",
                "http://[fd00:ec2::254]/x",          # cloud metadata v6
                "https://user:pass@93.184.216.34/x",
                "https://93.184.216.34@127.0.0.1/x"):
            with self.assertRaises(A.ScriptError, msg=url):
                A.validate_public_url(url)
        # Decimal/octal/hex/short inet_aton spellings resolve to
        # loopback through the system resolver and are refused.
        for url in ("http://2130706433/x", "http://0x7f000001/x",
                    "http://0177.0.0.1/x", "http://127.1/x"):
            with patch.object(socket, "getaddrinfo",
                              gai_addresses("127.0.0.1")):
                with self.assertRaises(A.ScriptError, msg=url):
                    A.validate_public_url(url)
        # Public mapped address stays allowed.
        self.assertEqual(A.validate_public_url("http://[::ffff:8.8.8.8]/x"),
                         "http://[::ffff:8.8.8.8]/x")

    def test_redirect_targets_revalidated(self):
        class Resp:
            status_code = 302

            def __init__(self, location):
                self.headers = {"location": location}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def iter_bytes(self, n):
                yield b""

        for location in ("http://127.0.0.1/admin",
                         "https://user@93.184.216.34/x",
                         "http://[::127.0.0.1]/admin"):
            client = type("C", (), {
                "stream": lambda self, *a, **k: Resp(location)})()
            with patch.object(A, "_probe_http_client",
                              lambda timeout=None: client), \
                    patch.object(A, "_resolve_host",
                                 lambda h: ["93.184.216.34"]):
                with self.assertRaises(A.ScriptError, msg=location):
                    A.fetch_public("https://cdn.example/x.mp3")


class _Handler(BaseHTTPRequestHandler):
    seen = {}

    def do_GET(self):
        _Handler.seen["host"] = self.headers.get("Host")
        body = b"hello"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class PinnedBackendTest(unittest.TestCase):
    """Local-server proof: dials the validated IP, keeps hostname."""

    def setUp(self):
        self.server = HTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever,
                         daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def test_connect_dials_ip_keeps_host_no_second_resolution(self):
        gai_calls = []
        real_gai = socket.getaddrinfo

        def recording_gai(host, *args, **kwargs):
            gai_calls.append(host)
            return real_gai(host, *args, **kwargs)
        with patch.object(A, "_resolve_host", lambda h: ["127.0.0.1"]), \
                patch.object(A, "_is_public_ip", lambda ip: True), \
                patch.object(socket, "getaddrinfo", recording_gai):
            with httpx.Client(transport=A._pinned_transport(),
                              trust_env=False) as client:
                resp = client.get(
                    f"http://rebind.example:{self.port}/x")
        self.assertEqual(resp.text, "hello")
        self.assertEqual(_Handler.seen["host"],
                         f"rebind.example:{self.port}")
        # The hostname itself is never handed to the resolver at
        # connect time (that was the rebinding window).
        self.assertNotIn("rebind.example", gai_calls)

    def test_mixed_answer_poisons_before_dialing(self):
        with patch.object(A, "_resolve_host",
                          lambda h: ["93.184.216.34", "127.0.0.1"]):
            with httpx.Client(transport=A._pinned_transport(),
                              trust_env=False, timeout=2) as client:
                with self.assertRaises(httpx.ConnectError):
                    client.get("http://rebind.example/x")

    @unittest.skipUnless(shutil.which("openssl"), "openssl needed")
    def test_https_sni_and_cert_hostname_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            key, cert = f"{tmp}/k.pem", f"{tmp}/c.pem"
            subprocess.run(
                ["openssl", "req", "-x509", "-newkey", "rsa:2048",
                 "-keyout", key, "-out", cert, "-days", "1", "-nodes",
                 "-subj", "/CN=rebind.example", "-addext",
                 "subjectAltName=DNS:rebind.example"],
                check=True, capture_output=True)
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(cert, key)
            sni = {}
            ctx.sni_callback = lambda sock, name, context: \
                sni.update(name=name)
            server = HTTPServer(("127.0.0.1", 0), _Handler)
            port = server.server_address[1]
            server.socket = ctx.wrap_socket(server.socket,
                                            server_side=True)
            threading.Thread(target=server.serve_forever,
                             daemon=True).start()
            try:
                with patch.object(A, "_resolve_host",
                                  lambda h: ["127.0.0.1"]), \
                        patch.object(A, "_is_public_ip",
                                     lambda ip: True):
                    with httpx.Client(
                            transport=A._pinned_transport(
                                verify=ssl.create_default_context(
                                    cafile=cert)),
                            trust_env=False) as client:
                        resp = client.get(
                            f"https://rebind.example:{port}/y")
                        self.assertEqual(resp.text, "hello")
                        self.assertEqual(sni.get("name"), "rebind.example")
                        # Cert is checked against the hostname, not
                        # the dialed IP: another name must fail.
                        with self.assertRaises(httpx.ConnectError):
                            client.get(f"https://other.example:{port}/y")
            finally:
                server.shutdown()
                server.server_close()


class DefinitiveFailureTest(unittest.TestCase):
    """Pass 8: instant definitive failures must not be fallback."""

    def _fetch_raising(self, exc):
        class Client:
            def stream(self, *a, **k):
                raise exc
        with patch.object(A, "_probe_http_client",
                          lambda timeout=None: Client()), \
                patch.object(A, "validate_public_url", lambda u: u):
            with self.assertRaises(A.ScriptError) as ctx:
                A.fetch_public("https://cdn.example/x.mp3")
            return ctx.exception

    def _chained(self, outer, cause):
        outer.__cause__ = cause
        return outer

    def test_refused_cert_nxdomain_are_dead(self):
        req = httpx.Request("GET", "https://cdn.example/x.mp3")
        cases = [
            self._chained(httpx.ConnectError("refused", request=req),
                          ConnectionRefusedError(111, "refused")),
            self._chained(
                httpx.ConnectError("cert", request=req),
                ssl.SSLCertVerificationError("self signed")),
            self._chained(httpx.ConnectError("dns", request=req),
                          A._DnsDead("nxdomain")),
        ]
        for exc in cases:
            err = self._fetch_raising(exc)
            self.assertEqual(err.kind, "dead", exc)
            with patch.object(A, "fetch_public", side_effect=err):
                verdict = A.probe_media("https://cdn.example/x.mp3",
                                        240000)
            self.assertEqual(verdict["kind"], "dead", verdict)

    def test_transient_stays_network_or_timeout(self):
        req = httpx.Request("GET", "https://cdn.example/x.mp3")
        err = self._fetch_raising(self._chained(
            httpx.ConnectError("servfail", request=req),
            socket.gaierror(socket.EAI_AGAIN, "servfail")))
        self.assertEqual(err.kind, "network")
        err = self._fetch_raising(
            httpx.RemoteProtocolError("header too large", request=req))
        self.assertEqual(err.kind, "network")
        # CL promised more than the peer sent before closing:
        # a lying placeholder, definitive.
        err = self._fetch_raising(httpx.RemoteProtocolError(
            "peer closed connection without sending complete "
            "message body (received 350000 bytes, expected "
            "99999999)", request=req))
        self.assertEqual(err.kind, "dead")
        err = self._fetch_raising(
            httpx.ConnectTimeout("slow", request=req))
        self.assertEqual(err.kind, "timeout")

    def test_redirect_loop_is_dead(self):
        class Resp:
            status_code = 302
            headers = {"location": "https://cdn.example/loop"}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def iter_bytes(self, n):
                yield b""
        client = type("C", (), {
            "stream": lambda self, *a, **k: Resp()})()
        with patch.object(A, "_probe_http_client",
                          lambda timeout=None: client), \
                patch.object(A, "validate_public_url", lambda u: u):
            verdict = A.probe_media("https://cdn.example/x.mp3", 240000)
        self.assertEqual(verdict["kind"], "dead", verdict)


HEAD = b"ID3" + b"\x00" * 100


def verdict(status, headers, body, truncated=False, head_headers=None):
    def fake(url, method="GET", **kw):
        if method == "HEAD":
            return {"status": 200, "url": url, "truncated": False,
                    "headers": head_headers or {}, "body": b""}
        return {"status": status, "url": url, "truncated": truncated,
                "headers": headers, "body": body}
    with patch.object(A, "fetch_public", fake):
        return A.probe_media("https://cdn.example/x.mp3", 240000)


class ProbeMediaMalformedTest(unittest.TestCase):
    def test_lying_content_length_whole_body(self):
        # Declares 99 MB, serves a 350 KB placeholder whole.
        body = HEAD + b"\x00" * (350000 - len(HEAD))
        result = verdict(200, {"content-type": "audio/mpeg",
                               "content-length": "99999999"}, body)
        self.assertEqual(result["kind"], "placeholder", result)
        # Declares 100 bytes, serves a real file whole (unknown
        # duration floor is 300 KB; use duration 0 via direct call).
        def fake(url, method="GET", **kw):
            return {"status": 200, "url": url, "truncated": False,
                    "headers": {"content-type": "audio/mpeg",
                                "content-length": "100"},
                    "body": body}
        with patch.object(A, "fetch_public", fake):
            result = A.probe_media("https://cdn.example/x.mp3", 0)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["total"], len(body))

    def test_contradicted_206_total_not_placeholder(self):
        body = HEAD + b"\x00" * (384 * 1024 - len(HEAD))
        result = verdict(
            206, {"content-type": "audio/mpeg",
                  "content-range": "bytes 0-41/42"}, body,
            truncated=True)
        self.assertEqual(result["kind"], "unverified", result)

    def test_garbage_and_offset_content_range(self):
        for content_range in ("bytes abc/5000000",
                              "bytes 1000-1041/5000000",
                              "bytes 0-41/10"):
            result = verdict(
                206, {"content-type": "audio/mpeg",
                      "content-range": content_range}, HEAD[:42])
            self.assertEqual(result["kind"], "unverified",
                             (content_range, result))
        result = verdict(
            206, {"content-type": "audio/mpeg",
                  "content-range": "bytes 0-41/5000000"}, HEAD[:42])
        self.assertTrue(result["ok"], result)

    def test_audio_mime_html_body_and_204(self):
        result = verdict(200, {"content-type": "audio/mpeg",
                               "content-length": "5000000"},
                         b"<html>error</html>" + b" " * 1000)
        self.assertEqual(result["kind"], "not_audio", result)
        result = verdict(204, {"content-type": "audio/mpeg"}, b"")
        self.assertEqual(result["kind"], "not_audio", result)

    def test_slow_drip_bounded_by_deadline(self):
        class Resp:
            status_code = 200
            headers = {"content-type": "audio/mpeg"}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def iter_bytes(self, n):
                for _ in range(20):
                    time.sleep(0.1)
                    yield b"x" * 10
        client = type("C", (), {
            "stream": lambda self, *a, **k: Resp()})()
        with patch.object(A, "_probe_http_client",
                          lambda timeout=None: client), \
                patch.object(A, "validate_public_url", lambda u: u):
            started = time.monotonic()
            with self.assertRaises(A.ScriptError) as ctx:
                A.fetch_public("https://cdn.example/x.mp3",
                               timeout=httpx.Timeout(0.35, connect=0.35))
            self.assertLess(time.monotonic() - started, 1.2)
            self.assertEqual(ctx.exception.kind, "timeout")


class HealthRecheckTest(unittest.TestCase):
    """Pass 10 variant recheck against resolve health accounting."""

    def setUp(self):
        from app import resolve as R
        self.R = R
        self.saved = dict(R._health)
        self.saved_loaded = R._health_loaded
        R._health.clear()
        R._health_loaded = True

    def tearDown(self):
        self.R._health.clear()
        self.R._health.update(self.saved)
        self.R._health_loaded = self.saved_loaded

    def _entry(self, streak, last_fail, **kw):
        entry = {"s": 0, "f": 0, "streak": streak,
                 "last_fail": last_fail, "last_ok": 0.0,
                 "ss": 0, "sf": 0, "last_search": 0.0, "hash": "h"}
        entry.update(kw)
        self.R._health[1] = entry
        return entry

    def test_probation_boundaries(self):
        R, now = self.R, time.time()
        probation = R.DEMOTE_PROBATION_SECONDS
        for age, demoted in ((-probation - 1, False),
                             (-probation + 1, True),
                             (0, True), (probation - 1, True),
                             (probation, False), (probation + 1, False)):
            self._entry(R.DEMOTE_STREAK, now - age)
            self.assertEqual(
                R._is_demoted(1, now=now, script_hash="h"), demoted,
                age)
        # Below the streak threshold never demoted.
        self._entry(R.DEMOTE_STREAK - 1, now)
        self.assertFalse(R._is_demoted(1, now=now, script_hash="h"))

    def test_search_decay_half_life(self):
        R, now = self.R, time.time()
        self._entry(0, 0, ss=20, last_search=now)
        self.assertAlmostEqual(R._search_health_score(1, "h"), 40.0)
        self._entry(0, 0, ss=20,
                    last_search=now - R.SEARCH_HEALTH_HALF_LIFE_SECONDS)
        self.assertAlmostEqual(R._search_health_score(1, "h"), 20.0,
                               delta=0.01)
        # Future stamp (clock skew) clamps, never amplifies.
        self._entry(0, 0, ss=20, last_search=now + 86400)
        self.assertAlmostEqual(R._search_health_score(1, "h"), 40.0)

    def test_fallback_winner_health_accounting(self):
        R = self.R

        def cand(sid):
            return R._Candidate(
                {"id": sid, "name": f"s{sid}", "script_hash": "h"},
                "kw", "320k", {}, 0)

        async def scenario(plan):
            R._health.clear()
            orig, grace = R._run_candidate, R.FALLBACK_GRACE
            R.FALLBACK_GRACE = 0.3

            async def fake(candidate, req, deadline_at,
                           background=False):
                candidate.called = True
                candidate.called_at = time.monotonic()
                delay, kind = plan[candidate.source["id"]]
                await asyncio.sleep(delay)
                return (kind,
                        "https://cdn.example/x.mp3"
                        if kind in ("live", "unreachable") else "",
                        "reason", int(delay * 1000))
            R._run_candidate = fake
            try:
                return await R._race_buckets(
                    {0: [cand(s) for s in plan]}, None,
                    time.monotonic() + 5, [])
            finally:
                R._run_candidate, R.FALLBACK_GRACE = orig, grace
        # Live inside the grace beats the fallback and is credited;
        # the fallback source records nothing either way.
        out = asyncio.run(scenario({1: (0.05, "unreachable"),
                                    2: (0.2, "live")}))
        self.assertEqual(out[0].source["id"], 2)
        self.assertTrue(out[2])
        self.assertEqual(R._health[2]["s"], 1)
        self.assertNotIn(1, R._health)
        # Fallback alone wins unconfirmed with no health record
        # (confirmation accounting happens in _confirm_unconfirmed).
        out = asyncio.run(scenario({1: (0.05, "unreachable"),
                                    2: (0.1, "dead")}))
        self.assertEqual(out[0].source["id"], 1)
        self.assertFalse(out[2])
        self.assertNotIn(1, R._health)
        self.assertEqual(R._health[2]["f"], 1)


if __name__ == "__main__":
    unittest.main()
