"""Server-side LX runtime: one Node worker process per audio source.

Each enabled source script runs in its own `lx_worker.mjs` child process
(vm-isolated, empty env, cwd /tmp, heap-capped, Node permission model
where supported). The script's lx.request calls come back here and are
forwarded through audio_sources.probe_request, so every fetch passes
the same SSRF guard as the admin probe; the worker itself never opens
a socket through the LX API.

Workers are warm: spawned on first use, kept across resolves, restarted
when the stored script changes, reaped after an idle spell, and
restarted when a cancelled call leaves the process unresponsive (a
script stuck in a synchronous loop cannot answer ping).
"""
import asyncio
import base64
import hashlib
import json
import logging
import os
import sys
try:
    import resource
except ImportError:  # non-Unix dev hosts; workers run uncapped there
    resource = None
import heapq
import itertools
import shutil
import subprocess
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

from . import audio_sources

WORKER_PATH = Path(__file__).resolve().with_name("lx_worker.mjs")
INIT_TIMEOUT = 12.0          # client LXScriptRuntime.initTimeout parity
CALL_TIMEOUT = 15.0          # client callTimeout parity
IDLE_SECONDS = 1800.0
PING_GRACE = 1.5             # pong deadline after a cancelled call
MAX_WORKERS = 32
MAX_PENDING_CALLS = 32
FOREGROUND_RESERVE_CALLS = 8   # pending slots background calls may
                              # never take: prefetch fan-out used to
                              # fill all 32 and the tap got 音源繁忙
MAX_PENDING_REQUESTS_PER_WORKER = 64  # lx.request forwards per worker
MAX_PENDING_FORWARDS = 128     # forwards across all workers; the
                              # forward executor queue is bounded by
                              # this, not by script behaviour
FOREGROUND_FORWARD_RESERVE = 32  # forward slots background-owned
                              # requests may never take
LOAD_FAILURE_TTL = 60.0      # broken script is not respawned every resolve
CRASH_LOOP_DEATHS = 3        # unexpected deaths inside the window...
CRASH_LOOP_WINDOW = 60.0
CRASH_LOOP_COOLDOWN = 60.0   # ...pause respawns (busy, no health hit)
IDLE_PING_SECONDS = 120.0    # ping idle workers: a timer-callback
                             # sync loop wedges a worker with no call
                             # in flight, else found by the next tap
BACKGROUND_YIELD_AT = 4      # prefetch calls wait past this many fg calls
# probe_request/probe_media are blocking httpx; dedicated pools keep
# abandoned (cancelled-race) fetches from starving the default executor.
# EXECUTOR serves resolve's probe/lookup/load/log work; lx.request
# forwards (script-chosen timeouts up to 30s, abandoned on race loss)
# get their own pool so a pile of dead forwards cannot queue the
# file lookup or the winning candidate's probe behind them.
EXECUTOR = ThreadPoolExecutor(max_workers=48, thread_name_prefix="lx-net")


class _PriorityExecutor:
    """Thread pool whose QUEUED work runs by priority, then FIFO.

    The forward reserve (FOREGROUND_FORWARD_RESERVE) only bounds
    how many background forwards may be pending; with a FIFO
    executor a foreground lx.request admitted under that reserve
    still queued behind every background forward already waiting
    for a thread (up to 64 of them, each holding its thread for
    a script-chosen timeout), so the tap's request timed out in
    the executor queue while the reserve sat unused. Running
    work is never preempted; only the queue reorders. Lower
    priority number runs first."""

    def __init__(self, max_workers, thread_name_prefix):
        self._cond = threading.Condition()
        self._heap = []
        self._seq = itertools.count()
        self._shutdown = False
        self._threads = []
        for index in range(max_workers):
            thread = threading.Thread(
                target=self._worker,
                name=f"{thread_name_prefix}_{index}", daemon=True)
            thread.start()
            self._threads.append(thread)

    def submit(self, fn, *args, priority=0, **kwargs):
        future = Future()
        with self._cond:
            if self._shutdown:
                raise RuntimeError("executor shut down")
            heapq.heappush(self._heap, (priority, next(self._seq),
                                        future,
                                        lambda: fn(*args, **kwargs)))
            self._cond.notify()
        return future

    def _worker(self):
        while True:
            with self._cond:
                while not self._heap:
                    self._cond.wait()
                _priority, _seq, future, fn = \
                    heapq.heappop(self._heap)
            if fn is None:  # shutdown sentinel
                return
            if not future.set_running_or_notify_cancel():
                continue
            try:
                future.set_result(fn())
            except BaseException as exc:  # surfaced via the Future
                future.set_exception(exc)

    def shutdown(self, wait=False, cancel_futures=False):
        with self._cond:
            if self._shutdown:
                return
            self._shutdown = True
            if cancel_futures:
                for item in self._heap:
                    if item[2] is not None:
                        item[2].cancel()
            for _ in self._threads:
                heapq.heappush(self._heap, (10 ** 9,
                                            next(self._seq), None,
                                            None))
            self._cond.notify_all()
        if wait:
            for thread in self._threads:
                thread.join()


FORWARD_EXECUTOR = _PriorityExecutor(
    max_workers=32, thread_name_prefix="lx-forward")
FORWARD_PRIORITY_FOREGROUND = 0
FORWARD_PRIORITY_BACKGROUND = 10
# Worker wire messages larger than this are JSON-parsed off the event
# loop: a script may legally answer search with a fat payload, and
# json.loads of a multi-MB line is milliseconds of loop stall.
_LARGE_MESSAGE_BYTES = 256 * 1024
# Hard cap on one worker->parent wire line (search replies are
# capped at 2MB in the worker, request bodies at 256KB): a
# longer line is discarded, never a reason to kill the worker.
_MAX_WIRE_LINE_BYTES = 16 * 1024 * 1024
_MAX_REQUEST_BODY_BYTES = 256 * 1024
_forward_pending = 0           # counted forwards in flight (all workers)
log = logging.getLogger("imun.lx_runtime")


def _debug(message):
    if os.environ.get("IMUN_LX_DEBUG"):
        print(f"[lx] {message}", file=sys.stderr, flush=True)


class LXError(Exception):
    """Script/worker failure with a client-safe, URL-free message."""


class LXTimeout(LXError):
    pass


class LXUnavailable(LXError):
    """Node or the worker file is missing on this host."""


def _node_binary():
    return os.environ.get("IMUN_NODE") or shutil.which("node") or "/usr/bin/node"


_permission_flags = None
_permission_flags_node = None
_permission_flags_until = 0.0
_PROBE_CACHE_SECONDS = 300.0
_permission_lock = threading.Lock()


def _node_permission_flags(node):
    """Permission-model flags this Node accepts, probed once.

    Node >= 23 takes --permission, 20-22 --experimental-permission,
    18 (Debian bookworm's apt nodejs) neither. The model denies fs and
    child-process access to the worker; it does not restrict network,
    which is why lx.request is still parent-forwarded.
    """
    global _permission_flags, _permission_flags_node
    global _permission_flags_until
    with _permission_lock:
        # Keyed by the binary probed: IMUN_NODE can point at a
        # different Node after an upgrade/config change, and the
        # old binary's flags (or lack of them) must not be
        # applied to the new one for the rest of the TTL.
        if (_permission_flags is not None
                and _permission_flags_node == node
                and time.monotonic() < _permission_flags_until):
            return _permission_flags
        flags = _probe_permission_flags(node)
        # Cache with a TTL, not forever: one probe that timed
        # out under load (or ran before Node was installed)
        # used to leave every worker unsandboxed until the
        # server restarted, with only the first warning logged.
        _permission_flags = flags
        _permission_flags_node = node
        _permission_flags_until = time.monotonic() + _PROBE_CACHE_SECONDS
        return flags


def _probe_permission_flags(node):
    for flag in ("--permission", "--experimental-permission"):
        try:
            probe = subprocess.run(
                [node, flag, f"--allow-fs-read={WORKER_PATH}", "-e", ""],
                env={}, cwd="/tmp", timeout=5,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError) as exc:
            log.warning("lx permission-model probe failed node=%s: "
                        "%s; workers run without it",
                        node, type(exc).__name__)
            break
        if probe.returncode == 0:
            return [flag, f"--allow-fs-read={WORKER_PATH}"]
    # Falling back silently meant an old Node (no permission
    # model) ran every source script with fs/child-process
    # access available to any vm escape, and nothing in the
    # logs said the sandbox was weaker than designed.
    log.warning("lx permission model unavailable node=%s; "
                "workers run without fs/child-process "
                "restrictions (upgrade Node >= 20)", node)
    return []


# --max-old-space-size caps only the V8 heap: ArrayBuffer /
# TypedArray / WASM memory is external and uncapped, so a script
# allocating 32MB ArrayBuffers in a loop held 1.3GB RSS in a warm
# worker (measured) despite the 128MB heap cap -- 32 warm workers
# of that is a container OOM. RLIMIT_AS bounds total address
# space, but V8 reserves >1GB of it at startup, so the limit must
# be probed per Node build: the smallest candidate that still
# starts Node wins (1536MiB on Node 24 leaves ~96MiB of external
# allocation headroom); if none starts, workers run without the
# cap and the log says so instead of every source dying.
_MEMORY_LIMIT_CANDIDATES = (1536, 2048, 3072)  # MiB of address space
_memory_limit = None
_memory_limit_node = None
_memory_limit_until = 0.0


def _apply_worker_limits(limit_bytes):
    def apply():
        if resource is None:
            return
        for what, value in (
                (resource.RLIMIT_AS, limit_bytes),
                (resource.RLIMIT_NOFILE, 256),
                (resource.RLIMIT_FSIZE, 16 * 1024 * 1024)):
            try:
                resource.setrlimit(what, (value, value))
            except (ValueError, OSError):
                pass
    return apply


def _node_memory_limit(node):
    """Address-space cap (bytes) this Node starts under, or None."""
    global _memory_limit, _memory_limit_node, _memory_limit_until
    with _permission_lock:
        if (_memory_limit_node == node
                and time.monotonic() < _memory_limit_until):
            return _memory_limit
        _memory_limit_until = time.monotonic() + _PROBE_CACHE_SECONDS
        _memory_limit_node = node
        _memory_limit = None
        if resource is None:
            return None
        for mib in _MEMORY_LIMIT_CANDIDATES:
            limit = mib * 1024 * 1024
            try:
                probe = subprocess.run(
                    [node, "--max-old-space-size=128", "-e", ""],
                    env={}, cwd="/tmp", timeout=5,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    preexec_fn=_apply_worker_limits(limit))
            except (OSError, subprocess.SubprocessError, ValueError):
                break
            if probe.returncode == 0:
                _memory_limit = limit
                return limit
        log.warning("lx worker memory cap unavailable node=%s; "
                    "script external memory is uncapped", node)
        return None


def node_available():
    """Cheap observability for healthz: worker file + Node present.
    (Healthz itself lives in main.py; a missing Node used to boot
    green while every resolve failed 音源运行环境不可用.)"""
    node = _node_binary()
    return WORKER_PATH.is_file() and bool(
        shutil.which(node) or Path(node).is_file())


def script_info(name, version, script):
    """currentScriptInfo, shaped like the client's CustomSource.info."""
    header = audio_sources.parse_header(script)
    return {
        "name": name,
        "description": header.get("description", ""),
        "version": version or header.get("version", ""),
        "author": header.get("author", ""),
        "homepage": header.get("homepage", ""),
        # Scripts parse their own header config out of rawScript.
        "rawScript": script,
    }


def _utf8_len_capped(text, cap):
    """UTF-8 byte length, stopping once past cap. Counting
    characters under-measured CJK bodies 3x: a 256K-character
    Chinese string body is 768KB on the wire and sailed past
    the 256KB request-body cap it was meant to share."""
    total = 0
    for ch in text:
        code = ord(ch)
        total += 1 if code < 0x80 else 2 if code < 0x800 \
            else 3 if code < 0x10000 else 4
        if total > cap:
            return total
    return total


def _json_size_estimate(value, cap=256 * 1024):
    """Upper-bound JSON size without serializing: walks the value
    counting UTF-8 bytes (plus escape headroom for quotes,
    backslashes and control characters), stopping as soon as
    the cap is passed. json.dumps of a script-supplied body ran
    on the event loop purely to measure it; counting characters
    instead of bytes let CJK-heavy bodies triple the cap."""
    total = 0
    stack = [(value, 0)]
    while stack:
        item, depth = stack.pop()
        if depth > 200:
            # json.dumps of a 20000-deep body raised
            # RecursionError on the forward path; depth past
            # any real API payload counts as over-cap.
            return cap + 1
        if isinstance(item, str):
            total += _utf8_len_capped(item, cap) + 2
            total += sum(1 for ch in item if ch in ('"', chr(92)) or ord(ch) < 0x20) * 5
        elif isinstance(item, dict):
            total += 2
            for key, sub in item.items():
                total += _utf8_len_capped(str(key), cap) + 3
                stack.append((sub, depth + 1))
        elif isinstance(item, (list, tuple)):
            total += 2
            stack.extend((sub, depth + 1) for sub in item)
        elif isinstance(item, bool) or item is None:
            total += 5
        elif isinstance(item, int):
            # repr() of a >4300-digit int raises ValueError on
            # the forward path; estimate digits from bit length.
            total += int(item.bit_length() * 0.30103) + 2
        elif isinstance(item, float):
            # Infinity/-Infinity spell 8/9 chars in JSON, not
            # repr's 3-char inf: a list of them measured 2.6x
            # under the cap it was meant to share.
            total += 9 if item in (float('inf'), float('-inf')) \
                else len(repr(item))
        else:
            total += 8
        if total > cap:
            return total
    return total


class _Worker:
    def __init__(self, source, script_hash=None):
        self.source_id = source["id"]
        self.name = source["name"]
        self.version = source.get("version") or ""
        self.script = source["script"]
        self.script_hash = script_hash or hashlib.sha256(
            self.script.encode("utf-8")).hexdigest()
        self.proc = None
        self.capabilities = None     # inited sources, once loaded
        self.load_error = None
        self.ready = asyncio.Event()
        self.dead = False
        self.calls = {}              # call id -> Future
        self.call_background = {}    # call id -> background flag
        self._recent_calls = {}      # call id -> (background, expiry)
        self.requests = {}           # reqId -> Task (lx.request forwards)
        self.request_calls = {}      # reqId -> owning call id
        self.pongs = {}              # ping id -> Future
        self.last_used = time.monotonic()
        self._fg_calls = 0
        self._checking_alive = False
        self._last_ping = 0.0
        self._forward_error_sends = 0
        self._wire_error_logged = False
        self._death_noted = False
        self._pool = None
        self._reader = None
        self._stderr_drain = None
        self._write_lock = asyncio.Lock()

    # -- lifecycle ---------------------------------------------------------
    async def start(self):
        node = _node_binary()
        if not WORKER_PATH.is_file() or not (shutil.which(node) or Path(node).is_file()):
            raise LXUnavailable("音源运行环境不可用（缺少 Node）")
        def spawn_options():
            return (_node_permission_flags(node),
                    _node_memory_limit(node))
        flags, memory_limit = await asyncio.get_running_loop(
        ).run_in_executor(EXECUTOR, spawn_options)
        spawn_kwargs = {}
        if memory_limit:
            spawn_kwargs["preexec_fn"] = _apply_worker_limits(
                memory_limit)
        try:
            self.proc = await asyncio.create_subprocess_exec(
                node, "--max-old-space-size=128", *flags, str(WORKER_PATH),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env={}, cwd="/tmp", limit=16 * 1024 * 1024,
                **spawn_kwargs)
        except asyncio.CancelledError:
            # Shutdown/hash-change cancelled the spawn: if the
            # child did start, do not orphan it.
            if self.proc is not None and self.proc.returncode is None:
                self.proc.kill()
            raise
        except (OSError, ValueError) as exc:
            raise LXUnavailable("音源运行环境不可用（Node 启动失败）") from exc
        if self.dead:
            # Killed (shutdown/hash change) while spawning: do not leak.
            self.proc.kill()
            await self.proc.wait()
            self.proc = None
            raise LXError("音源脚本进程已退出")
        _debug(f"spawn source={self.source_id} pid={self.proc.pid}")
        self._reader = asyncio.create_task(self._read_loop())
        self._stderr_drain = asyncio.create_task(self._drain_stderr())
        try:
            await self._send({"type": "load", "script": self.script,
                              "info": script_info(self.name, self.version,
                                                  self.script)})
        except BaseException:
            # A failed load send used to leak the spawned process:
            # _start forgets the worker, so no reaper ever saw it.
            await asyncio.shield(self.kill())
            raise
        try:
            await asyncio.wait_for(self.ready.wait(), INIT_TIMEOUT)
        except asyncio.CancelledError:
            await asyncio.shield(self.kill())
            raise
        except asyncio.TimeoutError:
            await self.kill()
            raise LXTimeout("脚本未在限定时间内完成初始化")
        if self.load_error:
            error = self.load_error
            await self.kill()
            raise LXError(error)
        if self.dead:
            raise LXError("音源脚本进程已退出")
        return self

    async def kill(self):
        _debug(f"kill source={self.source_id} "
               f"pid={self.proc.pid if self.proc else None} dead={self.dead}")
        if self.dead:
            return
        self.dead = True
        for future in list(self.calls.values()) + list(self.pongs.values()):
            if not future.done():
                future.set_exception(LXError("音源脚本进程已退出"))
        self.calls.clear()
        self.call_background.clear()
        self.pongs.clear()
        for task in list(self.requests.values()):
            task.cancel()
        self.requests.clear()
        self.request_calls.clear()
        if not self.ready.is_set():
            self.load_error = self.load_error or "音源脚本进程已退出"
            self.ready.set()
        proc, self.proc = self.proc, None
        if proc is not None and proc.returncode is None:
            try:
                proc.stdin.close()
            except (OSError, RuntimeError):
                pass
            try:
                # A healthy worker exits on stdin close at once; a stuck
                # one gets SIGKILL after a short grace. Shielded so a
                # cancelled kill (loop shutdown) still reaps the process.
                await asyncio.wait_for(asyncio.shield(proc.wait()), 0.5)
            except asyncio.TimeoutError:
                proc.kill()
                try:
                    await asyncio.wait_for(asyncio.shield(proc.wait()), 2.0)
                except asyncio.TimeoutError:
                    pass
            except asyncio.CancelledError:
                proc.kill()
                for task in (self._reader, self._stderr_drain):
                    if task is not None \
                            and task is not asyncio.current_task():
                        task.cancel()
                raise
        for task in (self._reader, self._stderr_drain):
            if task is not None and task is not asyncio.current_task():
                task.cancel()

    # -- wire --------------------------------------------------------------
    async def _send(self, message):
        if self.dead or self.proc is None or self.proc.stdin is None:
            raise LXError("音源脚本进程已退出")
        try:
            line = (json.dumps(message, ensure_ascii=False)
                    + "\n").encode("utf-8")
        except UnicodeEncodeError:
            # A lone surrogate in the stored script/info (via a
            # JSON \ud800 escape at import) made encode() raise
            # a bare UnicodeEncodeError out of start()/call()
            # instead of an LXError. ASCII-escaped JSON carries
            # the surrogate to the worker's JSON.parse intact.
            line = (json.dumps(message, ensure_ascii=True)
                    + "\n").encode("ascii")
        async with self._write_lock:
            try:
                self.proc.stdin.write(line)
                # A worker stuck in a synchronous loop stops reading
                # stdin; without a cap, drain() (and every send queued
                # on the write lock behind it, ping and cancel
                # included) waits forever and the call timeout, which
                # only arms after _send, never fires.
                await asyncio.wait_for(self.proc.stdin.drain(), 5.0)
            except asyncio.TimeoutError:
                asyncio.create_task(self.kill())
                raise LXError("音源脚本进程已退出") from None
            except (OSError, RuntimeError) as exc:
                raise LXError("音源脚本进程已退出") from exc

    async def _drain_stderr(self):
        # Discard: script stderr must never reach logs or clients.
        # Capture the process: kill() nulls self.proc, possibly
        # before this task first runs, and the resulting
        # AttributeError escaped as an unretrieved task error.
        proc = self.proc
        if proc is None or proc.stderr is None:
            return
        try:
            while await proc.stderr.read(65536):
                pass
        except (asyncio.CancelledError, OSError, ValueError):
            pass

    async def _read_loop(self):
        # Chunked reads with an explicit line cap: readline()
        # raised ValueError past the 16MB stream limit, which
        # landed in the except below and KILLED the worker --
        # one oversized lx.request body (or search reply) from
        # a script took its whole source down and every later
        # resolve paid a respawn. An oversized line is now
        # discarded up to its newline and the worker lives;
        # the call that sent it times out / errors on its own.
        proc = self.proc
        if proc is None or proc.stdout is None:
            if not self.dead:
                self._note_unexpected_death()
                asyncio.create_task(self.kill())
            return
        buffer = bytearray()
        discarding = False
        scan_from = 0   # newline search resume point: rescanning
        # a multi-MB partial line per 64KB chunk is quadratic
        try:
            while True:
                chunk = await proc.stdout.read(65536)
                if not chunk:
                    break
                buffer.extend(chunk)
                while True:
                    newline = buffer.find(b"\n", scan_from)
                    if newline < 0:
                        scan_from = len(buffer)
                        if len(buffer) > _MAX_WIRE_LINE_BYTES:
                            buffer.clear()
                            scan_from = 0
                            discarding = True
                            log.warning(
                                "lx worker oversized line discarded "
                                "source=%s", self.source_id)
                        break
                    line = bytes(buffer[:newline + 1])
                    del buffer[:newline + 1]
                    scan_from = 0
                    if discarding:
                        discarding = False
                        continue
                    if len(line) > _MAX_WIRE_LINE_BYTES:
                        log.warning(
                            "lx worker oversized line discarded "
                            "source=%s bytes=%d",
                            self.source_id, len(line))
                        continue
                    try:
                        await self._handle_wire_line(line)
                    except Exception:
                        # A malformed envelope variant used to
                        # propagate out of the reader and kill
                        # the whole worker (every later resolve
                        # paid a respawn); drop the line instead.
                        if not self._wire_error_logged:
                            self._wire_error_logged = True
                            log.warning(
                                "lx worker malformed wire line "
                                "dropped source=%s", self.source_id)
        except (asyncio.CancelledError, OSError, ValueError):
            pass
        finally:
            if not self.dead:
                self._note_unexpected_death()
                asyncio.create_task(self.kill())

    async def _handle_wire_line(self, line):
        try:
            if len(line) > _LARGE_MESSAGE_BYTES:
                message = await asyncio.get_running_loop(
                ).run_in_executor(EXECUTOR, json.loads, line)
            else:
                message = json.loads(line)
        except ValueError:
            return
        if not isinstance(message, dict):
            return
        kind = message.get("type")
        if kind == "inited":
            # First inited wins: a later one (timer callback
            # re-sending, worker bug) silently rewrote the
            # capabilities the pool routes by, diverging from
            # the stored row the admin probed.
            if not self.ready.is_set():
                self.capabilities = \
                    audio_sources.sanitize_capabilities(
                        message.get("sources")) or {}
                self.ready.set()
        elif kind == "error":
            if not self.ready.is_set():
                self.load_error = str(
                    message.get("error") or "脚本错误")[:300]
                self.ready.set()
        elif kind == "reply":
            if not isinstance(message.get("id"), str):
                return
            future = self.calls.pop(message.get("id"), None)
            if future is not None and not future.done():
                # ok must be exactly True (the string "false" is
                # truthy) and the payload must carry a usable
                # shape; the worker validates too, this is the
                # parent-side belt for envelope variants.
                url = message.get("url")
                results = message.get("results")
                shape_ok = (
                    (isinstance(url, str) and len(url) <= 4096)
                    or isinstance(results, list))
                if message.get("ok") is True and shape_ok:
                    future.set_result(message)
                elif message.get("ok") is True:
                    future.set_exception(
                        LXError("音源没有返回有效地址"))
                else:
                    future.set_exception(
                        LXError(str(message.get("error")
                                    or "音源没有返回有效地址")[:300]))
        elif kind == "request":
            self._handle_request_message(message)
        elif kind == "cancelRequest":
            if not isinstance(message.get("reqId"), str) \
                    or len(message["reqId"]) > 128:
                return
            task = self.requests.pop(message["reqId"], None)
            self.request_calls.pop(message["reqId"], None)
            if task is not None:
                task.cancel()
        elif kind == "pong":
            if not isinstance(message.get("id"), str):
                return
            future = self.pongs.pop(message.get("id"), None)
            if future is not None and not future.done():
                future.set_result(True)
        # updateAlert / scriptError: noted nowhere, by design.

    def _handle_request_message(self, message):
        """Accept one lx.request forward, bounded per worker and
        globally, with forward slots reserved for foreground-owned
        requests. Excess requests get an error response at once
        (the script callback fires) instead of queueing without
        bound behind the forward executor."""
        global _forward_pending
        # The worker mints short numeric ids; anything else is a
        # malformed envelope. str()-ing a dict/list reqId stored
        # a multi-MB repr as a dict key for the request's life.
        req_id = message.get("reqId")
        if not isinstance(req_id, str) or not req_id \
                or len(req_id) > 128 or req_id in self.requests:
            return False
        owner = message.get("callId")
        if isinstance(owner, str) and len(owner) > 128:
            # Call ids are uuid hex minted here; a megabyte
            # owner string was stored verbatim in request_calls
            # for the forward's whole life.
            self._send_forward_error(req_id, "请求无效")
            return False
        if owner is not None and not isinstance(owner, str):
            # Malformed envelope: an unhashable callId (list/dict)
            # raised TypeError in the membership test below, which
            # killed the reader loop and the whole worker.
            self._send_forward_error(req_id, "请求无效")
            return False
        # A chained request issued from a timer after its call
        # already replied still belongs to that call: without the
        # recent-call record it was attributed foreground, so a
        # background prefetch's orphan chain could take the
        # foreground forward reserve.
        if owner in self.call_background:
            background = bool(self.call_background[owner])
        else:
            recent = self._recent_calls.get(owner)
            background = bool(recent and recent[1] > time.monotonic()
                              and recent[0])
        limit = MAX_PENDING_FORWARDS - (
            FOREGROUND_FORWARD_RESERVE if background else 0)
        if len(self.requests) >= MAX_PENDING_REQUESTS_PER_WORKER \
                or _forward_pending >= limit:
            # Error replies are bounded too: a flooding script
            # must not pile unbounded send tasks on the write
            # lock. Dropped excess requests hang until the
            # call timeout/cancel, which is the script's doing.
            self._send_forward_error(req_id, "上游请求过多")
            return False
        _forward_pending += 1
        # Exactly-once slot release, shared by the forward task,
        # its fetch thread and the task done-callback: a task
        # cancelled before its first run never enters the
        # coroutine's try/finally, so the old finally-only
        # accounting leaked the global slot and the requests
        # entry permanently (kill()/_cancel_call cancel exactly
        # such just-created tasks; enough leaks wedged every
        # forward into 上游请求过多 on healthy workers).
        slot = {"released": False}

        def release_slot():
            global _forward_pending
            if not slot["released"]:
                slot["released"] = True
                _forward_pending = max(0, _forward_pending - 1)
        release_slot.slot = slot

        self.request_calls[req_id] = owner
        task = asyncio.create_task(
            self._forward_request(message, release_slot,
                                  background=background))
        self.requests[req_id] = task

        def _forward_done(done_task, req_id=req_id):
            if self.requests.get(req_id) is done_task:
                self.requests.pop(req_id, None)
                self.request_calls.pop(req_id, None)
            # If the fetch thread is still running it owns the
            # release via its own done-callback (slot flag set
            # by _forward_request); release here only when the
            # task ended without handing the slot to a thread.
            if not slot.get("thread_owned"):
                release_slot()

        task.add_done_callback(_forward_done)
        return True

    def _send_forward_error(self, req_id, error):
        # Error replies are bounded too: a flooding script must
        # not pile unbounded send tasks on the write lock.
        # Dropped excess requests hang until the call
        # timeout/cancel, which is the script's doing.
        if self._forward_error_sends >= 8:
            return
        self._forward_error_sends += 1
        task = asyncio.create_task(self._send_quiet({
            "type": "response", "reqId": req_id, "error": error}))
        task.add_done_callback(
            lambda _t: setattr(
                self, "_forward_error_sends",
                max(0, self._forward_error_sends - 1)))

    async def _forward_request(self, message, release_slot=None,
                               background=False):
        req_id = str(message.get("reqId") or "")
        try:
            body = message.get("body")
            # Every body shape shares the 256KB cap, answered as
            # a script error -- never a worker kill. String and
            # form/formData bodies used to skip this check (only
            # dict/list were measured), so a multi-MB string body
            # rode the wire and killed the worker at the stream
            # limit instead of erroring the one request.
            if isinstance(body, str) and _utf8_len_capped(
                    body, _MAX_REQUEST_BODY_BYTES) \
                    > _MAX_REQUEST_BODY_BYTES:
                raise audio_sources.ScriptError("请求体过大")
            if isinstance(body, (dict, list)) and _json_size_estimate(
                    body, cap=_MAX_REQUEST_BODY_BYTES) \
                    > _MAX_REQUEST_BODY_BYTES:
                raise audio_sources.ScriptError("请求体过大")
            for field in ("form", "formData"):
                value = message.get(field)
                if isinstance(value, str) and _utf8_len_capped(
                        value, _MAX_REQUEST_BODY_BYTES) \
                        > _MAX_REQUEST_BODY_BYTES:
                    raise audio_sources.ScriptError("请求体过大")
                if isinstance(value, (dict, list)) \
                        and _json_size_estimate(
                            value, cap=_MAX_REQUEST_BODY_BYTES) \
                        > _MAX_REQUEST_BODY_BYTES:
                    raise audio_sources.ScriptError("请求体过大")
            if message.get("bodyBase64"):
                encoded = str(message["bodyBase64"])
                # Reject by encoded length before decoding: decoding
                # first let a script make the loop base64-decode up
                # to the 16MB wire cap only to refuse it afterwards.
                if len(encoded) > 256 * 1024 * 4 // 3 + 4:
                    raise audio_sources.ScriptError("请求体过大")
                try:
                    body = base64.b64decode(encoded, validate=True)
                except ValueError:
                    raise audio_sources.ScriptError("请求体无效")
                if len(body) > 256 * 1024:
                    raise audio_sources.ScriptError("请求体过大")
            # The counted slot is released when the fetch THREAD
            # finishes, not when this task is cancelled: cancelling
            # a race loser freed the slot while its thread ran on
            # for up to the script timeout, so new forwards were
            # admitted past the bound and queued unboundedly in
            # the executor behind dead fetches.
            def fetch():
                return audio_sources.probe_request(
                    message.get("url"), message.get("method"),
                    message.get("headers"), body, message.get("form"),
                    message.get("formData"), bool(message.get("binary")),
                    message.get("timeout") or 0,
                    source_id=self.source_id)
            try:
                concurrent = FORWARD_EXECUTOR.submit(
                    fetch,
                    priority=FORWARD_PRIORITY_BACKGROUND
                    if background
                    else FORWARD_PRIORITY_FOREGROUND)
            except RuntimeError:
                if release_slot is not None:
                    release_slot()
                    release_slot = None
                raise
            if release_slot is not None:
                # The thread owns the release now; mark the slot
                # so the task done-callback does not release it
                # early on cancellation.
                release_slot.slot["thread_owned"] = True
                concurrent.add_done_callback(
                    lambda _f, release=release_slot: release())
                release_slot = None
            result = await asyncio.wrap_future(concurrent)
            response = {
                "statusCode": result["status"],
                "statusMessage": result.get("statusMessage") or "",
                "headers": result.get("headers") or {},
                "url": result.get("url") or "",
            }
            if result.get("timeout_capped"):
                # The script asked for more than the 30s cap: say
                # so in its response instead of silently cutting.
                response["timeoutCapped"] = True
                response["timeoutCapMs"] = result["timeout_cap_ms"]
            if result.get("body_base64") is not None:
                response["bodyBase64"] = result["body_base64"]
            else:
                text = result.get("body") or ""
                # Client host parity: a JSON body reaches the script parsed.
                # Fat bodies parse off the loop (probe_request caps at
                # 2MB; parsing that inline stalls every other resolve).
                try:
                    if len(text) > _LARGE_MESSAGE_BYTES:
                        parsed = await asyncio.get_running_loop(
                        ).run_in_executor(EXECUTOR, json.loads, text)
                    else:
                        parsed = json.loads(text)
                except ValueError:
                    parsed = None
                response["body"] = parsed if isinstance(parsed, (dict, list)) else text
            await self._send({"type": "response", "reqId": req_id, "response": response})
        except asyncio.CancelledError:
            # Race loser: the fetch thread runs on, its result is dropped.
            raise
        except audio_sources.ScriptError as exc:
            await self._send_quiet({"type": "response", "reqId": req_id,
                                    "error": str(exc)[:300]})
        except Exception:
            await self._send_quiet({"type": "response", "reqId": req_id,
                                    "error": "上游请求失败"})
        finally:
            if release_slot is not None:
                release_slot()
            # Only pop OUR registration: after a cancelRequest
            # the worker may reuse the reqId for a new forward,
            # and the old task's finally used to unregister the
            # new one (its cancel/response routing then broke).
            if self.requests.get(req_id) is asyncio.current_task():
                self.requests.pop(req_id, None)
                self.request_calls.pop(req_id, None)

    async def _send_quiet(self, message):
        try:
            await self._send(message)
        except LXError:
            pass

    # -- calls ---------------------------------------------------------------
    async def call(self, platform, action, info, timeout=CALL_TIMEOUT,
                   background=False, yield_wait=True):
        if self.dead:
            raise LXError("音源脚本进程已退出")
        # One deadline for the whole call: the background yield
        # wait and the stdin send used to sit outside the timeout,
        # so a call could run yield (up to 4s) + send drain (up
        # to 5s) + the full reply timeout past its budget.
        # yield_wait=False is the identity search's separate
        # priority: one call per platform, globally capped for
        # background searches in resolve, and the yield wait used
        # to eat its whole keyword budget before the search was
        # ever asked (production 2026-12-19, answered=False on
        # every cold song). It still may not take the foreground
        # pending reserve below.
        deadline = time.monotonic() + timeout
        if background and yield_wait \
                and self._fg_calls >= BACKGROUND_YIELD_AT:
            # Prefetch yields to playback — but by WAITING, not by
            # dying. Fail-fast here was the prefetch killer: one
            # foreground resolve fans out 4 quality tiers per source,
            # so every head source sits at _fg_calls == 4 for the
            # whole race, and the prefetch identity search (which
            # starts 0.7s in, exactly at that peak, on exactly those
            # head sources) was refused instantly, both keywords
            # burned, pick=None, no alternate race, and the tap then
            # re-ran the whole resolve (2026-12-19 production:
            # 天地龙鳞/纵此生 qs-only fails, no kw/tx/kg attempts).
            # A foreground race normally crowns a winner in 1-2s and
            # _fg_calls collapses; wait for that, bounded by most of
            # the call's own timeout, and only then give up.
            wait_deadline = min(
                deadline, time.monotonic() + min(timeout * 0.7, 4.0))
            while self._fg_calls >= BACKGROUND_YIELD_AT:
                if self.dead:
                    raise LXError("音源脚本进程已退出")
                remaining = wait_deadline - time.monotonic()
                if remaining <= 0:
                    raise LXError("音源繁忙")
                await asyncio.sleep(min(0.1, remaining))
        # Background calls may not take the foreground reserve:
        # a prefetch fan-out filling every pending slot made the
        # tap itself fail busy on a healthy source.
        pending_limit = MAX_PENDING_CALLS - (
            FOREGROUND_RESERVE_CALLS if background else 0)
        if len(self.calls) >= pending_limit:
            raise LXError("音源繁忙")
        self.last_used = time.monotonic()
        if not background:
            self._fg_calls += 1
        call_id = uuid.uuid4().hex
        future = asyncio.get_running_loop().create_future()
        self.calls[call_id] = future
        self.call_background[call_id] = background
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise LXError("音源繁忙")
            await asyncio.wait_for(
                self._send({"type": "call", "id": call_id,
                            "source": platform, "action": action,
                            "info": info}), remaining)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise asyncio.TimeoutError()
            return await asyncio.wait_for(asyncio.shield(future),
                                          remaining)
        except asyncio.TimeoutError:
            await self._cancel_call(call_id)
            raise LXTimeout("音源请求超时")
        except asyncio.CancelledError:
            await self._cancel_call(call_id)
            raise
        finally:
            self.calls.pop(call_id, None)
            self.call_background.pop(call_id, None)
            # Remember the attribution briefly for chained
            # requests issued after the reply (timer callbacks).
            now = time.monotonic()
            self._recent_calls[call_id] = (background, now + 600)
            for old_id in [k for k, (_bg, until)
                           in self._recent_calls.items()
                           if until <= now]:
                del self._recent_calls[old_id]
            while len(self._recent_calls) > 4096:
                self._recent_calls.pop(next(iter(self._recent_calls)))
            if not background:
                self._fg_calls -= 1
            self.last_used = time.monotonic()

    async def _cancel_call(self, call_id):
        """Abandon a call: drop its lx.request forwards, tell the worker,
        and restart the worker if it cannot answer ping afterwards."""
        for req_id, owner in list(self.request_calls.items()):
            if owner == call_id:
                task = self.requests.pop(req_id, None)
                self.request_calls.pop(req_id, None)
                if task is not None:
                    task.cancel()
        if self.dead:
            return
        # Bounded: a stuck worker's stdin drain (5s cap in _send)
        # must not hold the cancelled call's slots that long; the
        # ping check below restarts a worker that cannot answer.
        try:
            await asyncio.wait_for(
                self._send_quiet({"type": "cancel", "id": call_id}), 1.0)
        except asyncio.TimeoutError:
            pass
        asyncio.create_task(self._check_alive())

    def _note_unexpected_death(self):
        # Once per worker: reader EOF and a failed ping can
        # both report the same death, and double-counting
        # tripped the 3-death crash-loop pause after only two
        # real deaths.
        if self._death_noted:
            return
        self._death_noted = True
        if self._pool is not None:
            self._pool._note_death(self)

    async def _check_alive(self):
        if self.dead or self._checking_alive:
            return
        self._checking_alive = True
        self._last_ping = time.monotonic()
        ping_id = uuid.uuid4().hex
        future = asyncio.get_running_loop().create_future()
        self.pongs[ping_id] = future
        try:
            await self._send({"type": "ping", "id": ping_id})
            await asyncio.wait_for(future, PING_GRACE)
        except Exception:
            # Stuck (synchronous loop) or gone: restart on next use.
            self._note_unexpected_death()
            await self.kill()
            (self._pool or pool)._forget(self)
        finally:
            self.pongs.pop(ping_id, None)
            self._checking_alive = False


class LXPool:
    """Warm worker per source id; script-hash change restarts it."""

    def __init__(self):
        self._workers = {}
        self._starting = {}
        self._load_failures = {}   # id -> (script_hash, until, message)
        self._deaths = {}          # id -> (script_hash, [times], until)
        self._lock = asyncio.Lock()
        self._reaper = None

    def _forget(self, worker):
        if self._workers.get(worker.source_id) is worker:
            del self._workers[worker.source_id]

    def _note_death(self, worker):
        """Crash-loop backoff: a script that OOMs/wedges on every
        call was respawned on every resolve (Node spawn + script
        init + the same burn), with health demotion the only
        brake. Three unexpected deaths in a minute pauses
        respawns for a minute as 音源繁忙 (never asked, so no
        further health failure); a script edit (hash change)
        retries immediately, like load failures."""
        now = time.monotonic()
        entry = self._deaths.get(worker.source_id)
        if entry is None or entry[0] != worker.script_hash:
            if len(self._deaths) >= 512:
                self._deaths.pop(next(iter(self._deaths)), None)
            entry = (worker.script_hash, [], 0.0)
        times = [t for t in entry[1]
                 if now - t < CRASH_LOOP_WINDOW]
        times.append(now)
        until = entry[2]
        if len(times) >= CRASH_LOOP_DEATHS:
            until = now + CRASH_LOOP_COOLDOWN
            log.warning(
                "lx worker crash loop source=%s deaths=%d; "
                "respawn paused %.0fs",
                worker.source_id, len(times), CRASH_LOOP_COOLDOWN)
        self._deaths[worker.source_id] = (
            worker.script_hash, times, until)

    async def worker_for(self, source, wait=True):
        """Ready worker for a source dict, or None when wait=False and
        it is still starting (the start continues in the background)."""
        source_id = source["id"]
        # Every candidate of every race lands here; hashing the whole
        # script (up to 5MB) on the event loop each time cost ~0.6ms
        # per 500KB per call, dozens of calls per cold resolve. A
        # warm worker holding byte-identical script text (memcmp is
        # ~40x cheaper) lends its hash; only a changed/new script
        # pays for sha256.
        existing = self._workers.get(source_id)
        if existing is not None and not existing.dead \
                and existing.script == source["script"]:
            script_hash = existing.script_hash
        elif source.get("script_hash"):
            # Precomputed by the loader in an executor thread.
            script_hash = source["script_hash"]
        else:
            script_hash = hashlib.sha256(
                source["script"].encode("utf-8")).hexdigest()
        async with self._lock:
            failed = self._load_failures.get(source_id)
            if failed and failed[0] == script_hash \
                    and failed[1] > time.monotonic() \
                    and source_id not in self._workers:
                # Same broken script failed to load moments ago:
                # fail this candidate at once instead of paying a
                # Node spawn + init timeout on every resolve. A
                # script edit (hash change) retries immediately.
                raise LXError(failed[2])
            worker = self._workers.get(source_id)
            if worker is not None and (worker.dead
                                       or worker.script_hash != script_hash
                                       or worker.name != source["name"]
                                       or worker.version
                                       != (source.get("version") or "")):
                # Name/version ride in the frozen
                # currentScriptInfo sent at load: reusing the
                # worker after a rename-only edit left scripts
                # reading the old name/version indefinitely.
                self._forget(worker)
                asyncio.create_task(worker.kill())
                worker = None
            if worker is None:
                deaths = self._deaths.get(source_id)
                if deaths and deaths[0] == script_hash \
                        and deaths[2] > time.monotonic():
                    raise LXError("音源繁忙")
                # Dead workers stay registered until their own
                # source is asked again; 32 of them filled the
                # pool and every NEW source failed 音源繁忙
                # forever (eviction below only considered live
                # idle workers).
                for dead_id in [sid for sid, w in self._workers.items()
                                if w.dead
                                and sid not in self._starting]:
                    del self._workers[dead_id]
                if len(self._workers) >= MAX_WORKERS:
                    # Evict the idlest worker with no calls in
                    # flight instead of refusing the new source
                    # outright: the idle reaper only runs every
                    # 30 minutes, so enabling a 33rd source (or
                    # rotating sources) used to fail every resolve
                    # for it until then, and the failure counted
                    # as a health failure for a source never asked.
                    idle = [w for w in self._workers.values()
                            if not w.dead and not w.calls
                            and w.source_id not in self._starting]
                    if not idle:
                        raise LXError("音源繁忙")
                    victim = min(idle, key=lambda w: w.last_used)
                    self._forget(victim)
                    asyncio.create_task(victim.kill())
                worker = _Worker(source, script_hash)
                worker._pool = self
                self._workers[source_id] = worker
                starting = asyncio.create_task(self._start(worker))
                # A background start nobody waits on must not surface as
                # an unretrieved exception; awaiters still see the error.
                starting.add_done_callback(
                    lambda t: None if t.cancelled() else t.exception())
                self._starting[source_id] = starting
            starting = self._starting.get(source_id)
        self._ensure_reaper()
        if starting is not None and not starting.done():
            if not wait:
                return None
            await asyncio.shield(starting)  # raises LXError on load failure
        if worker.dead:
            raise LXError(worker.load_error or "音源脚本进程已退出")
        worker.last_used = time.monotonic()
        return worker

    async def _start(self, worker):
        try:
            await worker.start()
            # Only clear a load failure recorded for THIS script:
            # a newer worker's failure must not be wiped by an
            # older start finishing late.
            failed = self._load_failures.get(worker.source_id)
            if failed is not None and failed[0] == worker.script_hash:
                self._load_failures.pop(worker.source_id, None)
        except LXError as exc:
            # Keyed by source id; deleted sources never clear their
            # entry, so cap the table like every other cache here.
            while len(self._load_failures) >= 512:
                self._load_failures.pop(
                    next(iter(self._load_failures)), None)
            self._load_failures[worker.source_id] = (
                worker.script_hash,
                time.monotonic() + LOAD_FAILURE_TTL, str(exc))
            self._forget(worker)
            raise
        except BaseException:
            self._forget(worker)
            raise
        finally:
            # Only pop OUR starting entry: after a script-hash
            # change a newer worker may already be registered
            # under the same source id, and popping its entry
            # made worker_for treat it as ready while it was
            # still starting (or spawn a duplicate).
            if self._starting.get(worker.source_id) is \
                    asyncio.current_task():
                self._starting.pop(worker.source_id, None)

    def peek(self, source_id):
        worker = self._workers.get(source_id)
        if worker is None or worker.dead or worker.capabilities is None:
            return None
        return worker

    async def call(self, source, platform, action, info, timeout=CALL_TIMEOUT,
                   background=False, yield_wait=True):
        # The timeout covers worker start too: it used to arm
        # only inside worker.call, so a cold worker added up to
        # INIT_TIMEOUT (12s) in front of the caller's budget.
        # Start continues in the background (shielded); the
        # caller gets busy -- never asked, no health failure.
        deadline = time.monotonic() + timeout
        try:
            worker = await asyncio.wait_for(
                asyncio.shield(self.worker_for(source)), timeout)
        except asyncio.TimeoutError:
            raise LXError("音源繁忙") from None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise LXError("音源繁忙")
        return await worker.call(platform, action, info,
                                 timeout=remaining,
                                 background=background,
                                 yield_wait=yield_wait)

    def _ensure_reaper(self):
        if self._reaper is None or self._reaper.done():
            self._reaper = asyncio.create_task(self._reap_loop())

    async def _reap_loop(self):
        while True:
            await asyncio.sleep(30)
            now = time.monotonic()
            for worker in list(self._workers.values()):
                if worker.dead:
                    if worker.source_id not in self._starting:
                        self._forget(worker)
                    continue
                if worker.calls:
                    continue
                if now - worker.last_used > IDLE_SECONDS:
                    self._forget(worker)
                    asyncio.create_task(worker.kill())
                elif now - worker.last_used > IDLE_PING_SECONDS \
                        and now - worker._last_ping > IDLE_PING_SECONDS \
                        and worker.capabilities is not None:
                    # A sync loop in a timer callback wedges the
                    # worker with no call in flight; without an
                    # idle ping the next tap paid the full call
                    # timeout + a health failure to discover it.
                    # Throttled to one ping per idle interval:
                    # the reaper runs every 30s and last_used
                    # never moves on a pong, so an idle worker
                    # was pinged every 30s for its whole 30min
                    # idle life.
                    asyncio.create_task(worker._check_alive())

    async def shutdown(self):
        if self._reaper is not None:
            self._reaper.cancel()
            self._reaper = None
        starting = list(self._starting.values())
        for task in starting:
            task.cancel()
        workers = list(self._workers.values())
        self._workers.clear()
        self._starting.clear()
        await asyncio.gather(*(w.kill() for w in workers),
                             return_exceptions=True)
        # A worker still spawning when shutdown began could
        # finish spawning after kill() saw proc=None and leak a
        # Node process past interpreter exit; wait (bounded) for
        # the cancelled starts to actually unwind. In-flight
        # calls were failed by kill() above; forward fetch
        # threads run on in their executor (bounded by the
        # script timeout) and their slots release on completion.
        if starting:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*starting,
                                   return_exceptions=True), 5.0)
            except asyncio.TimeoutError:
                log.warning("lx worker start still unwinding "
                            "at shutdown")


pool = LXPool()
