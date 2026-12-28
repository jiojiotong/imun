"""Song file cache: local disk first, NAS archive behind it.

A resolved song is downloaded whole in the background to the local
cache dir and then copied to the NAS dir (the NAS link is a slow
relay, so it never sits on the playback path). A later resolve of the
same song returns a signed stream URL served from local disk; a file
that only exists on the NAS is streamed from there while a copy is
pulled back to local disk. Local capacity is LRU-pruned; the NAS copy
is never pruned. Every failure here degrades to the plain resolve
race: caching must never break playback.
"""
import errno
import hashlib
import heapq
import hmac
import itertools
import json
import logging
import os
import re
import shutil
import stat as _stat
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse

from . import audio_sources
from .config import secret_value, settings

router = APIRouter()

QUALITY_RANK = {"flac": 0, "flac24bit": 1, "320k": 2, "128k": 3}
# Token rank (128k < 320k < flac < flac24bit): the explicit-tier
# ceiling. QUALITY_RANK is the AUTO preference (flac before
# flac24bit, smaller lossless first); using it for the explicit
# ceiling served a flac24bit file to an explicit flac request,
# while the race tokens and resolved-address cache both refuse
# above-tier -- three calibers for one rule.
TOKEN_RANK = {"128k": 0, "320k": 1, "flac": 2, "flac24bit": 3}
DOWNLOAD_DEADLINE_SECONDS = 180.0   # whole-song download cap: a
                              # drip-feeding CDN used to pin a
                              # download worker (read timeout only
                              # bounds silence between chunks).
                              # 42MB at the slow single-connection
                              # median (1.18MB/s, below) is ~36s;
                              # 180s is 5x that, and bounds how
                              # long one dead-slow host can hold
                              # one of only four workers.
DOWNLOAD_MIN_RATE_BYTES = 64 * 1024  # average floor after grace
DOWNLOAD_MIN_RATE_GRACE_SECONDS = 15.0
# Per-request timeouts for the download fetch. Production
# 2026-12-20: sf6-cdn-tos.douyinstatic.com ConnectTimeout /
# ReadTimeout across many songs, "song download failed
# ms=30008 queue_ms=17508" -- the 30s read timeout WAS the
# failure time, and with four workers a stalled CDN held every
# worker while the next track's prefetch download queued
# 8-17s and never landed before the switch. Read timeout is
# silence between chunks, not transfer time: at the measured
# 1.18MB/s per connection a 256KiB chunk lands every ~0.2s, so
# 10s of silence is a dead/drip host, not a slow one. Pool was
# implicit: httpx.Timeout(120, connect=5, read=30) left pool
# (and write) at 120s, so waiting for a connection from the
# shared probe pool could pin a worker two minutes; it is
# explicit and short now. Connect stays 5s (TCP to a CDN that
# needs longer is distress; the probe that confirmed the
# address used the same bound).
DOWNLOAD_CONNECT_TIMEOUT_SECONDS = 5.0
DOWNLOAD_READ_TIMEOUT_SECONDS = 10.0
DOWNLOAD_POOL_TIMEOUT_SECONDS = 5.0
# Per-host timeout circuit breaker. Failure backoff was per
# (digest, url) only, so a CDN host timing out song after song
# (sf6-cdn-tos, above) re-paid the full read timeout on every
# new song and could pin all four workers at once; the queue
# behind it was the actual next track. Two timeout-class
# failures to one host inside the window open the breaker for
# a spell: downloads to that host refuse fast (no queue slot,
# no worker), other hosts proceed, and the address itself
# still plays from the phone -- only cache warming degrades.
# The window outlasts the spell so the first retry after
# expiry re-opens the breaker at once if the host is still
# dead, instead of four queued same-host downloads all
# re-paying the timeout together. A landed download clears
# the host's record.
_HOST_TIMEOUT_WINDOW_SECONDS = 180.0
_HOST_TIMEOUT_THRESHOLD = 2
_HOST_BREAKER_SECONDS = 60.0
_host_timeout_failures = {}  # host -> [monotonic, ...]
_host_breaker_until = {}     # host -> monotonic
# Parallel Range segments. Production 2026-12-20 (36 landed
# downloads, sf6-cdn-tos): segments=1 median 1.18MB/s
# (n=17, 2.0-7.7MB files, 2.4-7.4s -- every 128k/320k song
# sat under the old 8MB threshold), segments=4 median
# 3.37MB/s (n=15). The pipe is not the limit; those CDNs
# throttle per connection, so Range connections to the same
# signed address multiply the throttled rate. A CDN that
# refuses concurrency (403/429/short segment) falls back to
# the old single-stream download once, so the worst case is
# the previous behaviour plus the failed try.
# The head range is read single-connection BEFORE segments
# spawn, so its size is a serial floor on every download:
# at the old 2MB head and ~1.2MB/s per connection that floor
# alone was ~1.7s. The head only has to reveal the total
# size and the audio magic (the probe already validates
# addresses with a 42-byte Range), so 128KiB is plenty and
# cuts the floor to ~0.1s; it also caps what a refused
# segmented try wastes before the single-stream fallback.
# Isolated bench (local CDN throttled to 1.2MB/s per
# connection, 40ms request setup): 6MB 5.26s -> 1.41s,
# 3MB 2.59s -> 0.76s, 25MB 6.81s -> 5.41s; fast-CDN
# (50MB/s) overhead is one parallel setup (~50ms on a
# 1.5MB file, faster from 3MB up).
# Production 2026-12-21 (91 landed, median 9.0MB / 4.4s /
# 2.96MB/s, sf6-cdn-tos n=77 median 2.82MB/s at 4 segments
# = ~0.7MB/s per connection): the per-connection throttle
# still binds, so two more segments buy ~1.5x on the median
# file. Bench at 0.8MB/s/connection, 9MB: 4 segments 2.95s,
# 6 segments ~2.0s. A CDN refusing 6-way concurrency falls
# back to single-stream exactly as a 4-way refusal did.
DOWNLOAD_SEGMENTS = 6
DOWNLOAD_SEGMENT_MIN_BYTES = 1 * 1024 * 1024
DOWNLOAD_FIRST_RANGE_BYTES = 128 * 1024
# Segment count scales with the remainder after the head so
# a ~1MB file does not burst 6 connections for ~150KiB
# pieces: ~512KiB per segment, 2..DOWNLOAD_SEGMENTS. That
# keeps the global slot cap (below) the binding constraint
# when several downloads run at once -- 4 workers x 6
# segments queue on the 16 slots instead of opening 24 CDN
# connections and crowding the resolve race's probe traffic
# sharing the same HTTP pool (64-connection cap).
DOWNLOAD_SEGMENT_TARGET_BYTES = 512 * 1024
# Global cap across downloads: 4 workers x 6 segments would
# otherwise open 24 CDN connections at once and crowd out the
# probe/lx.request traffic sharing the same HTTP client pool.
_download_segment_slots = threading.Semaphore(16)
# Whole-song downloads yield to the foreground stream.
# Production 2026-12-22: flac24bit files of 36-46MB landed at
# 0.5-3.4MB/s over 10-38s each, and with four workers running
# whole-song downloads at up to 6 segments apiece the aggregate
# transfer crowded the pipe the playing song streams over
# (play-two-seconds-then-stutter) and starved the next prefetch
# resolves sharing it. Queue priority alone cannot fix that: it
# reorders queued work, never running work. Every scheduled
# download is background relative to playback -- the address in
# hand already plays, the file only serves a switch/replay --
# including a foreground tap's own download, which otherwise
# saturates the pipe against its own stream in its first
# seconds (and rapid skipping stacks several). So scheduled
# downloads share ONE aggregate rate allowance (token bucket in
# _read_into, every path: head, segments, single-stream
# fallback, reset retry) and a smaller segment cap; resolve
# marks them all background=True. 2.0MB/s aggregate still lands
# one 46MB flac24bit in ~23s alone -- well inside the playing
# song -- and the next-three window inside a song even sharing
# four ways (0.5MB/s each, far above the 64KiB/s min-rate
# floor and the 180s deadline at 46MB/0.5MB/s ~= 92s), while
# the foreground stream keeps the rest of the pipe for its
# sustained ~0.2-0.5MB/s plus buffer-fill bursts (~20Mbps
# combined). The tier is NOT capped: skipping the flac24bit
# download would defeat the prefetch landing the switch wants;
# rate, not quality, is what yields. 3 segments at the measured
# ~0.7MB/s per connection still let one download fill the
# whole allowance, with half the connections crowding the
# shared pool.
BACKGROUND_DOWNLOAD_RATE_BYTES = 2048 * 1024
# Inside that aggregate, next-track (normal-priority tap/prefetch)
# downloads hold a guaranteed share and tier-upgrade downloads
# share the remainder (dig round 4): one aggregate bucket let a
# 40MB upgrade file take half the allowance from the song that
# plays next. Either class alone still borrows the full rate.
BACKGROUND_NEXT_TRACK_RATE_BYTES = int(1.2 * 1024 * 1024)
BACKGROUND_HEAD_RATE_BYTES = int(0.5 * 1024 * 1024)
BACKGROUND_DOWNLOAD_SEGMENTS = 3
COPY_DEADLINE_SECONDS = 300.0  # NAS copy cap, checked per chunk:
                              # shutil.copyfile over a hung relay
                              # pinned a sync worker indefinitely
AUDIO_EXTS = {"flac", "mp3", "m4a", "aac", "wav", "aiff", "ape", "wma"}
# Containers AVPlayer can actually play. An ape/wma winner used to
# land as a "flac"-tier file, win every auto pick over a playable
# 320k mp3, block the upgrade race (desired tier already on disk)
# and then fail on the phone -- a cache hit worse than a miss.
# AIFF belongs here too: the probe accepts it as lossless
# (audio_sources.probe_actual_quality) and AVPlayer plays it,
# but the cache refused the container, so an AIFF winner
# streamed from the upstream on every play and its download
# failed unknown-audio-type on every backoff spell.
PLAYABLE_EXTS = {"flac", "mp3", "m4a", "aac", "wav", "aiff"}
# LRU touch granularity, well under the 600s prune grace: at the
# old 3600s threshold a file 700s old started streaming untouched,
# so a prune triggered by downloads landing during playback could
# unlink the song being streamed (range requests reopen by path).
_LRU_TOUCH_SECONDS = 300
EXT_MEDIA = {
    "flac": "audio/flac", "mp3": "audio/mpeg", "m4a": "audio/mp4",
    "aac": "audio/aac", "wav": "audio/wav", "aiff": "audio/aiff",
    "ape": "audio/ape",
    "wma": "audio/x-ms-wma",
}
CTYPE_EXT = {v: k for k, v in EXT_MEDIA.items()}
CTYPE_EXT.update({"audio/x-flac": "flac", "audio/mp4a-latm": "m4a",
                  "audio/x-m4a": "m4a", "audio/wave": "wav",
                  "audio/x-aiff": "aiff"})
MAX_SONG_BYTES = 256 * 1024 * 1024
# Signed stream URLs are bearer credentials (AVPlayer cannot
# send the auth header): 6 hours was far longer than a play
# session needs. An hour covers prefetch-to-play and a
# paused track; an expired URL re-resolves on the next tap.
SIGN_SECONDS = 60 * 60
_FILENAME = re.compile(
    r"^(wy|qs|tx|kg|kw|mg)_([A-Za-z0-9_-]{1,80})_"
    r"(flac24bit|flac|320k|128k)_([0-9a-f]{16})\.([a-z0-9]{2,5})$")

class _PriorityFuture(Future):
    """Future cancellable until a worker actually pops it.

    The old claim-at-submit marking (set_running when an idle
    worker existed) broke under priority reordering: a burst of
    low-priority submits claimed every idle worker, a following
    high-priority submit jumped the heap and ran first, and the
    claimed low item sat truly queued while marked running --
    cancel_queued_downloads/eviction could not touch it and
    shutdown(cancel_futures=True) ran it anyway. Cancellation
    now succeeds while the item is still in the heap (claimed
    or not: it has not run, cancelling is safe and is exactly
    what stale-window cancellation wants) and refuses only once
    a worker has popped it, which the executor records under
    its condition so cancel/pop cannot race."""

    def __init__(self, cond):
        super().__init__()
        self._cond = cond
        self._started = False

    def cancel(self):
        with self._cond:
            if self._started and not self.cancelled():
                return False
            return super().cancel()


class _PriorityExecutor:
    """Thread pool whose QUEUED work runs by priority, then FIFO.

    ThreadPoolExecutor is pure FIFO: a background tier-upgrade
    download (the song already plays from its low-tier file)
    queued seconds ahead of the next track's prefetch download
    held a worker for its whole 13-21s flac transfer
    (production 2026-12-20: 42MB in 21s, 23MB in 13s) while the
    song actually about to play waited behind it. Running work
    is never preempted; only the queue reorders. Lower priority
    number runs first. submit() returns a _PriorityFuture:
    cancellable while queued, never once a worker popped it.
    """

    def __init__(self, max_workers, thread_name_prefix):
        self._cond = threading.Condition()
        self._heap = []
        self._seq = itertools.count()
        self._shutdown = False
        self._idle = 0
        self._threads = []
        for index in range(max_workers):
            thread = threading.Thread(
                target=self._worker,
                name=f"{thread_name_prefix}_{index}", daemon=True)
            thread.start()
            self._threads.append(thread)

    def submit(self, fn, priority=0):
        future = _PriorityFuture(self._cond)
        with self._cond:
            if self._shutdown:
                raise RuntimeError("executor shut down")
            heapq.heappush(self._heap, (priority, next(self._seq),
                                        future, fn))
            self._cond.notify()
        return future

    def reprioritize(self, future, priority):
        """Move a still-queued future to a better priority.

        A download queued as a tier upgrade and later
        re-ensured as the next track kept its upgrade slot
        behind every normal download (dig round 8). The
        original sequence number stays, so FIFO order inside
        the new class is by first queueing. False when the
        future already left the heap (running/done)."""
        with self._cond:
            for index, (old, seq, item, fn) in enumerate(
                    self._heap):
                if item is future:
                    if priority >= old:
                        return False
                    self._heap[index] = (priority, seq, item, fn)
                    heapq.heapify(self._heap)
                    self._cond.notify()
                    return True
            return False

    def _worker(self):
        while True:
            with self._cond:
                while not self._heap:
                    self._idle += 1
                    try:
                        self._cond.wait()
                    finally:
                        self._idle -= 1
                _priority, _seq, future, fn = \
                    heapq.heappop(self._heap)
                if future is not None:
                    future._started = True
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
                # Every heap item is still queued (popped items
                # are running and not in the heap), so all of
                # them cancel; workers skip them via
                # set_running_or_notify_cancel.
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


# Download priorities, three classes (dig round 5): the
# next-track window (the switch is imminent) outranks playlist
# head / catalog preheat (nobody pressed play yet), which
# outranks a tier-upgrade file (a playable low-tier copy
# already exists; only a future play benefits). Head and
# next used to share NORMAL, so a head batch's downloads
# queued FIFO ahead of the actual next track's. Within the
# next window the queue position rides as a fractional part
# (next + position*0.1, capped below head) so the immediate
# next song lands before the one after it however their
# resolves finished.
DOWNLOAD_PRIORITY_NEXT = 0
DOWNLOAD_PRIORITY_HEAD = 5
DOWNLOAD_PRIORITY_UPGRADE = 10
DOWNLOAD_PRIORITY_NORMAL = DOWNLOAD_PRIORITY_NEXT

# Downloads and NAS sync get separate pools: a download used to
# hold one of only two workers through its whole NAS copy (a
# 51MB flac over the relay is seconds), so the third prefetched
# song's download queued behind syncs and landed up to a minute
# after its prefetch reported done (production 2026-12-19:
# ミスティノ done 12:05:03, file 12:06:03). Four download
# workers cover the next-three window plus the playing song;
# sync/pull-back/alias copies stay on their own two.
_download_executor = _PriorityExecutor(
    max_workers=4, thread_name_prefix="song-download")
_sync_executor = ThreadPoolExecutor(
    max_workers=2, thread_name_prefix="song-sync")
# Set by shutdown() from the lifespan handler. Pool threads are
# non-daemon and joined at interpreter exit: a NAS copy/download
# still running at SIGTERM used to hold the process until docker
# escalated to SIGKILL. Workers check this between chunks/files
# and queued work is cancelled outright.
_shutdown = threading.Event()


def shutdown():
    _shutdown.set()
    for executor in (_download_executor, _sync_executor):
        executor.shutdown(wait=False, cancel_futures=True)
_inflight = set()
_lock = threading.Lock()
# (digest, url) -> monotonic retry-after. A download that failed
# (CDN refuses the server, placeholder, bad magic) is not retried
# on every tap/prefetch re-ensure; a fresh race winning a
# different address retries at once.
_DOWNLOAD_BACKOFF_SECONDS = 600.0
# Connection-reset class failures (production 2026-12-22
# 《绝情晃一杯》): a reset is a fast, often transient drop --
# or a CDN refusing the parallel segment connections -- not a
# dead address. It used to fail straight into the 600s
# per-url backoff with no retry, so the file never landed and
# every rewarm inside 10 minutes re-ensured into the backoff.
# One retry after a short pause (download worker only;
# schedule_download never blocks a prefetch slot), then a
# short backoff so a later rewarm can try again soon.
# Timeouts are NOT retried: a stalled host re-paying its read
# timeout is exactly what the host breaker exists to stop.
# The retry stays SEGMENTED, capped at 3 segments: it used to
# retry single-stream, and production 2026-12-22 《客官不可以》
# showed what that costs on a per-connection-throttled CDN --
# one connection at 0.7MB/s held a worker (and its share of
# the pipe) for 38.5s over a flac24bit file. Three segments
# at ~0.7MB/s land the same file in ~19s, and halving the
# segment count still backs off the concurrency a reset may
# have been refusing; a second reset earns the short backoff
# and a later rewarm tries segmented again. (An HTTP refusal
# of segments -- 403/429/short -- still falls back to
# single-stream inside _fetch_song_file: that is the CDN
# saying no to Range, not a dropped connection.)
_DOWNLOAD_RESET_RETRY_DELAY_SECONDS = 0.5
_DOWNLOAD_RESET_BACKOFF_SECONDS = 60.0
_DOWNLOAD_RESET_RETRY_MAX_ELAPSED_SECONDS = 30.0
_DOWNLOAD_RESET_RETRY_SEGMENTS = 3
_download_failed = {}


def _is_connection_reset_failure(exc):
    httpx = audio_sources.httpx
    if isinstance(exc, (ConnectionResetError, BrokenPipeError)):
        return True
    return isinstance(
        exc, (httpx.NetworkError, httpx.RemoteProtocolError)) \
        and not isinstance(exc, httpx.TimeoutException)
# (digest, url) -> (actual quality, retry-after monotonic). A
# claimed-flac address whose bytes land as 128k used to be
# re-downloaded whole on every play: finish() re-ensures the
# download at the claimed tier, the existing-file check wants
# claimed-or-better, the 128k file never satisfies it, so the
# same URL was fetched and re-landed forever. Remembering what
# the URL actually serves lets the re-ensure stop once a file
# at that actual tier is on disk (a different URL still tries).
_DOWNLOAD_ACTUAL_SECONDS = 6 * 3600.0
_download_actual = {}
# NAS sync / pull-back bookkeeping. A failed copy used to vanish
# into `except OSError: pass`: nothing logged it, nothing retried
# it, and the archive silently diverged from local disk until the
# next restart's sync_missing_to_nas (or forever, for a pull-back).
# Failures now back off per filename and are logged; a verified
# sync is remembered for a spell so lookup() can re-ensure sync on
# every local hit (healing a NAS that was down at download time)
# without a NAS stat per play. The executor queues are bounded
# too: ThreadPoolExecutor's queue is unbounded, so rapid skipping
# used to pile stale downloads/syncs up behind the workers with
# no drop and no trace.
_SYNC_BACKOFF_SECONDS = 300.0
_SYNC_OK_SECONDS = 3600.0
_sync_failed = {}            # (kind, filename) -> retry-after monotonic
_sync_ok = {}                # filename -> last verified-sync monotonic
_MAX_PENDING_DOWNLOADS = 12
_download_futures = {}  # key -> (Future, queued_at, priority, record)
# A download still QUEUED this long after scheduling is warming a
# window the queue has moved past (rapid skipping): running it
# whole-song occupies a worker ahead of the actual next track for
# a song nobody is about to hear. Dropped at start, no failure
# backoff -- a tap / prefetch rewarm re-ensures it if still wanted.
# The base bound is 60s, but it must widen with the queue ahead
# of it: downloads share ONE 2MiB/s aggregate allowance, so four
# running flac24bit files (~38MB median) hold their workers ~76s
# and the fifth, legitimately queued, download was stale-dropped
# at 60s -- then rewarm re-queued it behind the same four and it
# dropped again, forever. _schedule therefore adds the estimated
# drain time of the downloads ahead at submit (per-tier size
# estimates over the aggregate rate), capped so a truly abandoned
# queue still drops. Rapid skipping is already handled precisely
# by cancel_queued_downloads/eviction; this bound only catches
# what those missed. Tier upgrades keep the long base bound:
# they queue behind every normal download by design and a dropped
# upgrade is not re-ensured until the next play (the spell is
# already burned).
_DOWNLOAD_QUEUE_STALE_SECONDS = 60.0
_DOWNLOAD_QUEUE_STALE_UPGRADE_SECONDS = 240.0
_DOWNLOAD_QUEUE_STALE_MAX_SECONDS = 600.0
# Median landed sizes per tier, only for the drain estimate above.
_DOWNLOAD_ESTIMATED_BYTES = {
    "128k": 4 * 1024 * 1024, "320k": 10 * 1024 * 1024,
    "flac": 25 * 1024 * 1024, "flac24bit": 38 * 1024 * 1024}
# Tier-upgrade download size cap: a flac24bit upgrade (median
# 37.9MB) for a song that already plays from a 320k/flac file
# costs ~19s of the whole aggregate allowance plus a second NAS
# copy, for a tier auto playback does not even prefer over flac.
# Above the cap the upgrade download is skipped (the resolved
# address stays cached/playable; a later explicit tap re-races
# and re-checks). Foreground/first-play downloads (normal
# priority) are never capped: no playable file, no skip.
_UPGRADE_DOWNLOAD_MAX_BYTES = 32 * 1024 * 1024
_MAX_PENDING_SYNCS = 64
# Syncs refused only because the sync queue was full used to be
# dropped for good (healed only by a later play of that song or a
# restart): a backlog over 64 while the NAS relay was slow left
# the archive silently behind local disk. They now wait in a
# bounded deferred set that a feeder thread drains as slots free
# (same shape as the startup-sync worker).
_MAX_DEFERRED_SYNCS = 4096
_sync_deferred = set()       # filenames waiting for a sync slot
_cache_bytes_value = None    # healthz observability cache
_cache_bytes_at = 0.0
_sync_deferred_running = False
_SYNC_DEFERRED_POLL_SECONDS = 2.0
# Directory index: digest -> [info]. lookup() used to listdir both
# the local dir and the NAS relay mount on every resolve; with a
# growing archive that scan sits on the playback path. Production
# measurement (2026-12-19): listdir on the NAS CIFS relay mount
# takes ~2.0s for ~144 entries, every time. The old index rebuilt
# synchronously on TTL expiry with no single-flight, so the three
# sequential digest lookups of one resolve each started their own
# NAS listdir and each burned the full 0.8s lookup cap: a resolved-
# cache hit that should serve in ~1ms waited 2401ms behind file
# lookups (天地龙鳞), and every cold resolve paid up to 2.4s before
# the source race even started. Now an expired index is served
# stale while ONE background thread refreshes it, mutations add
# their file to the index incrementally instead of invalidating
# it, and the index is warmed at startup, so lookup never waits on
# a NAS listdir after boot. A listed file is still stat-verified
# before it is served, so a stale entry degrades to a miss, never
# to a wrong hit.
_INDEX_TTL = 30.0
_index = {}                  # dir str -> (expires_monotonic, {digest: [info]})
_index_locks = {}            # dir str -> threading.Lock (build single-flight)
_index_refreshing = {}       # dir str -> refresh start monotonic
_index_pending = {}          # dir str -> {filename: (added_monotonic, info)}
_index_generation = {}       # dir str -> int, bumped on invalidate


def _local_dir():
    return Path(settings.song_cache_dir)


_nas_alias_checked = {}      # (local, nas) -> (checked_at, same)
_NAS_ALIAS_TTL_SECONDS = 60.0
_nas_alias_warned = set()


def _nas_dir():
    """NAS archive dir, or None when unconfigured -- or when it
    IS the local dir. A config pointing both at one directory
    (or a symlink alias of it) made prune treat the local file
    as its own archive copy (_same_file_verified: same inode)
    and delete the only copy once over cap, while sync/pull-
    back copied files onto themselves. Checked here, on every
    path that asks (startup warm/sync included), so the
    misconfiguration degrades to local-only with one warning
    instead of data loss."""
    if not settings.song_cache_nas_dir \
            or not settings.song_cache_nas_dir.strip():
        return None
    nas = Path(settings.song_cache_nas_dir)
    if _nas_is_local_alias():
        return None
    return nas


def _nas_is_local_alias():
    if not settings.song_cache_nas_dir \
            or not settings.song_cache_nas_dir.strip():
        return False
    nas = Path(settings.song_cache_nas_dir)
    local = _local_dir()
    key = (str(local), str(nas))
    # Rechecked on a TTL, not cached forever: retargeting the
    # symlink that made the dirs alias (the operator fixing the
    # misconfiguration the warning asks for) used to change
    # nothing until a restart, and dirs that BECAME aliases
    # later were never noticed at all.
    cached = _nas_alias_checked.get(key)
    if cached is not None and time.monotonic() - cached[0] \
            < _NAS_ALIAS_TTL_SECONDS:
        return cached[1]
    try:
        same = os.path.realpath(local) == os.path.realpath(nas)
    except OSError:
        same = os.path.abspath(local) == os.path.abspath(nas)
    if len(_nas_alias_checked) >= 16:
        _nas_alias_checked.clear()
    _nas_alias_checked[key] = (time.monotonic(), same)
    if same and key not in _nas_alias_warned:
        _nas_alias_warned.add(key)
        log.warning("song cache NAS dir %s is the local dir; "
                    "treating NAS archive as unconfigured and "
                    "sparing prune until fixed", nas)
    elif not same:
        _nas_alias_warned.discard(key)
    return same


log = logging.getLogger("imun.song_cache")
# dir str -> {why, since, last_warn, suppressed} for the
# not-usable warning throttle below.
_ready_warned = {}
# A down NAS used to re-warn every 300s for the whole spell
# (275 lines in production, burying everything else). Warn on
# the state change, then one hourly summary with the suppressed
# count; recovery logs once via _note_ready.
_READY_WARN_SECONDS = 3600.0
_ready_cache = {}            # dir str -> (expiry monotonic, usable)
_ready_refreshing = {}       # cache key -> refresh start monotonic
_ready_locks = {}            # cache key -> cold-check single-flight lock
# NAS latency circuit breaker for lookup(): one slow NAS touch
# (stat on the CIFS relay) used to be paid by EVERY lookup --
# each digest of each resolve burned its 0.8s cap, the abandoned
# threads kept their lookup slots, and once 8 were stuck every
# later lookup was a slot-exhaustion false miss (production
# 2026-12-20 00:28: lookup-timeout + lookup-slots around a
# 7390ms resolve). After a slow NAS touch, lookups skip the
# archive briefly: local hits still serve, NAS-only songs miss
# fast into the address cache / source race instead of queueing
# behind the relay. Sync/pull-back scheduling is unaffected.
_NAS_SLOW_SECONDS = 0.35
_NAS_SLOW_SKIP_SECONDS = 20.0
_nas_slow_until = 0.0
_nas_lookup_probes = {}  # token -> monotonic start of NAS touch
_NAS_LOOKUP_CONCURRENCY = 4  # concurrent NAS touches from lookup()
_prune_last = None  # monotonic of last scan; None = never


def _warn_not_ready(directory, label, why, write=True):
    # lookup() asks on every resolve. Warn when the state first
    # goes bad (or the reason changes), then at most one hourly
    # summary per directory: a down NAS stays visible without
    # flooding the log for the whole spell.
    now = time.monotonic()
    # Read and write verdicts warn separately: a read-only
    # mount is readable (recovery) and not writable (warning)
    # at once, and one shared slot flapped between the two.
    key = f"{directory}|{'w' if write else 'r'}"
    suppressed = 0
    with _lock:
        state = _ready_warned.get(key)
        if state is not None and state["why"] == why:
            if now - state["last_warn"] < _READY_WARN_SECONDS:
                state["suppressed"] += 1
                return
            suppressed = state["suppressed"]
            state["last_warn"] = now
            state["suppressed"] = 0
        else:
            _ready_warned[key] = {
                "why": why, "since": now, "last_warn": now,
                "suppressed": 0}
    if suppressed:
        log.warning("song cache %s dir %s still not usable: %s "
                    "(%d repeats suppressed in the last hour)",
                    label, directory, why, suppressed)
    else:
        log.warning("song cache %s dir %s not usable: %s",
                    label, directory, why)


def _note_ready(directory, label, write=True):
    """Recovery half of _warn_not_ready: one line when a dir
    that warned comes back, so the spell has a visible end."""
    with _lock:
        state = _ready_warned.pop(
            f"{directory}|{'w' if write else 'r'}", None)
    if state is not None:
        log.info("song cache %s dir %s usable again after %ds "
                 "(%d repeats suppressed)", label, directory,
                 int(time.monotonic() - state["since"]),
                 state["suppressed"])


_REFRESH_STUCK_SECONDS = 60.0


def _claim_refresh(registry, key):
    """Claim a background-refresh slot, or None if one is in
    flight. A refresh thread hung in a CIFS listdir/stat (the
    exact NAS-relay failure these refreshes exist to hide)
    used to hold its flag forever: the stale index/verdict was
    served for the life of the process and recovery was never
    noticed. A claim older than the stuck bound may be taken
    over; the token (start time) stops the hung thread, if it
    ever returns, from clearing its replacement's claim."""
    now = time.monotonic()
    with _lock:
        started = registry.get(key)
        if started is not None \
                and now - started < _REFRESH_STUCK_SECONDS:
            return None
        registry[key] = now
        return now


def _release_refresh(registry, key, token):
    with _lock:
        if registry.get(key) == token:
            registry.pop(key, None)


_throttled_warned = {}       # key -> last log monotonic
_throttled_lock = threading.Lock()  # own lock: callers may hold _lock
_THROTTLE_LOG_SECONDS = 300.0


def _log_throttled(key, message, *args, level=None):
    """Info log at most once per spell per key. Queue-full and
    host-breaker refusals are re-ensured per lookup / per stream
    range chunk, so an unthrottled line flooded the log for the
    whole spell (20 calls, 20 lines) and buried real warnings."""
    now = time.monotonic()
    with _throttled_lock:
        last = _throttled_warned.get(key)
        if last is not None and now - last < _THROTTLE_LOG_SECONDS:
            return
        if len(_throttled_warned) >= 512:
            _throttled_warned.clear()
        _throttled_warned[key] = now
    log.log(level or logging.INFO, message, *args)


def _ready(directory, create=True, label="local", write=True):
    """Usable cache dir? Only the local dir may be created: the NAS
    dir is a mount, and mkdir-ing it while the mount is down
    fabricates a look-alike directory on the server disk -- songs
    "synced" there vanish behind the real mount when it returns,
    splitting the archive. A missing/unwritable NAS dir is a
    logged degradation, never a silent fake.

    write=False asks only for readability: a NAS mount that came
    back read-only (or with write permission lost) used to fail
    the writable check for EVERY path, so the whole archive went
    invisible -- NAS-only songs re-raced sources while the file
    sat readable on the mount. Reads (lookup, pull-back, stream)
    need only read; sync/alias writes keep the writable check."""
    # The NAS dir (create=False) is CIFS: is_dir+access on every
    # lookup -- up to three digests per resolve, hit or miss -- was
    # the same class of stall as the original listdir bug, just
    # smaller. Cache the verdict briefly; a mount dying inside the
    # positive window still degrades via stat-verified picks, and
    # recovery is noticed within the negative window. The local
    # dir stays uncached (mkdir must heal a deleted dir at once).
    # Read and write verdicts cache separately: one shared slot
    # let a read-only mount's readable verdict admit sync writes
    # (and vice versa) for the cache spell.
    cache_key = f"{directory}|{'w' if write else 'r'}"
    if create:
        return _ready_uncached(directory, create, label, write)
    with _lock:
        cached = _ready_cache.get(cache_key)
    if cached is not None:
        if cached[0] <= time.monotonic():
            # Expired verdict: serve it stale and refresh off the
            # playback path, like the directory index. The old
            # check-then-act let every concurrent lookup pay the
            # CIFS is_dir+access itself the moment the 30s verdict
            # expired -- a burst of lookups all holding slots on
            # the same NAS check. A mount that died inside the
            # stale window still degrades via stat-verified picks
            # and sync backoff; one that recovered is noticed by
            # the refresh, at most one lookup late.
            _refresh_ready(directory, label, write, cache_key)
        return cached[1]
    # Cold (boot, before warm_index lands): single-flight, so
    # concurrent first lookups share one NAS check instead of
    # each starting their own.
    with _lock:
        cold_lock = _ready_locks.setdefault(cache_key, threading.Lock())
    with cold_lock:
        with _lock:
            cached = _ready_cache.get(cache_key)
        if cached is not None:
            return cached[1]
        usable = _ready_uncached(directory, create, label, write)
        with _lock:
            _ready_cache[cache_key] = (
                time.monotonic() + (30.0 if usable else 5.0), usable)
        return usable


def _refresh_ready(directory, label, write, cache_key):
    token = _claim_refresh(_ready_refreshing, cache_key)
    if token is None:
        return

    def run():
        try:
            usable = _ready_uncached(directory, False, label, write)
            with _lock:
                _ready_cache[cache_key] = (
                    time.monotonic() + (30.0 if usable else 5.0),
                    usable)
        finally:
            _release_refresh(_ready_refreshing, cache_key, token)

    try:
        threading.Thread(target=run, name="song-cache-ready",
                         daemon=True).start()
    except RuntimeError:
        _release_refresh(_ready_refreshing, cache_key, token)
        log.warning("song cache ready refresh spawn failed dir=%s",
                    directory)


def _ready_uncached(directory, create, label, write=True):
    try:
        if create:
            directory.mkdir(parents=True, exist_ok=True)
        if not directory.is_dir():
            _warn_not_ready(directory, label, "missing (mount down?)"
                            if not create else "not a directory",
                            write=write)
            return False
        if write and not os.access(directory, os.W_OK):
            _warn_not_ready(directory, label, "not writable",
                            write=write)
            return False
        if not write and not os.access(directory, os.R_OK | os.X_OK):
            _warn_not_ready(directory, label, "not readable",
                            write=write)
            return False
        _note_ready(directory, label, write=write)
        return True
    except OSError as exc:
        _warn_not_ready(directory, label,
                        f"{type(exc).__name__}: {exc}", write=write)
        return False


def _nas_ready(write=True):
    nas = _nas_dir()
    return nas is not None and _ready(
        nas, create=False, label="NAS", write=write)


def _nas_readable():
    return _nas_ready(write=False)


def _local_readable():
    """Local cache readable, writable or not. A local dir that
    came back read-only (remount, permission loss) used to fail
    lookup's writable check for every path, so the whole local
    cache went invisible and NAS-only logic took over -- the
    same failure the NAS readable check already fixed for the
    archive. A missing dir is created via the writable check,
    as before."""
    local = _local_dir()
    try:
        if local.is_dir():
            return os.access(local, os.R_OK | os.X_OK)
    except OSError:
        return False
    return _ready(local)


def request_digest(cache_key):
    """Stable per-song digest from resolve's request identity key
    (title/artist/carried IDs, quality stripped by the caller)."""
    return hashlib.sha256(cache_key.encode("utf-8")).hexdigest()[:16]


def _parse(filename):
    match = _FILENAME.match(filename)
    if not match or match.group(5) not in AUDIO_EXTS:
        return None
    return {"platform": match.group(1), "song_id": match.group(2),
            "quality": match.group(3), "digest": match.group(4),
            "ext": match.group(5), "filename": filename}


def _regular_file_stat(path):
    """lstat of a real regular file, else None.

    A directory (or symlink to somewhere else) wearing a cache
    filename has st_size > 0, so size-only checks treated it as
    a cached song: lookup minted a signed URL for it, the stream
    endpoint then 500ed opening a directory, and the download
    existing-check refused to ever replace it. Hardlink aliases
    are regular files and pass; symlinks do not (the archive
    never creates one, and following one would serve bytes from
    outside the cache dir under a signed URL)."""
    try:
        result = path.lstat()
    except OSError:
        return None
    return result if _stat.S_ISREG(result.st_mode) else None


# Same-tier tie-break: container preference first (a flac-tier
# .wav is the same lossless audio at several times the bytes of
# the .flac; an mp3/m4a pair at one lossy tier is a coin flip
# the index order used to decide), then the larger file (closer
# to the tier's nominal bitrate), then filename so the pick is
# deterministic across index rebuilds.
_EXT_PREFERENCE = {"flac": 0, "mp3": 1, "m4a": 2, "aac": 3,
                   "wav": 4, "aiff": 4, "ape": 5, "wma": 6}


def _pick_tiebreak(candidate):
    return (_EXT_PREFERENCE.get(candidate.get("ext", "mp3"), 9),
            -candidate.get("size", 0),
            candidate.get("filename", ""))


def _scan(directory, digest):
    found = []
    try:
        names = os.listdir(directory)
    except OSError:
        return found
    for name in names:
        info = _parse(name)
        if info and info["digest"] == digest:
            path = directory / name
            result = _regular_file_stat(path)
            if result is not None and result.st_size > 0:
                found.append({**info, "path": path,
                              "size": result.st_size})
    return found


def _pick(candidates, quality, exact_or_better=False):
    """Best candidate for a request.

    Serving (default): auto takes the best tier on disk by auto
    preference (flac > flac24bit > 320k > 128k); an explicit
    tier takes its own tier or below, never above -- the same
    rule the resolved-address cache and the race tokens follow
    (an explicit flac request served a flac24bit file was the
    odd one out), closest to the requested tier first.
    exact_or_better is the download-existing check: a file at
    or above the tier about to be downloaded (token rank) makes
    the download redundant, a lower tier does not."""
    # Unplayable containers never serve and never satisfy the
    # download-existing check. Candidates without an ext (unit
    # fixtures) are treated as playable.
    candidates = [c for c in candidates
                  if c.get("ext", "mp3") in PLAYABLE_EXTS]
    if not candidates:
        return None
    if quality == "auto" and not exact_or_better:
        candidates.sort(key=lambda c: (
            QUALITY_RANK.get(c["quality"], 9), _pick_tiebreak(c)))
        return candidates[0]
    want = TOKEN_RANK.get(quality, 0)
    if exact_or_better:
        acceptable = [c for c in candidates
                      if TOKEN_RANK.get(c["quality"], -1) >= want]
        if not acceptable:
            return None
        acceptable.sort(key=lambda c: (
            QUALITY_RANK.get(c["quality"], 9), _pick_tiebreak(c)))
        return acceptable[0]
    acceptable = [c for c in candidates
                  if TOKEN_RANK.get(c["quality"], 9) <= want]
    if not acceptable:
        return None
    acceptable.sort(key=lambda c: (
        -TOKEN_RANK.get(c["quality"], -1), _pick_tiebreak(c)))
    return acceptable[0]


def _index_lock_for(key):
    with _lock:
        return _index_locks.setdefault(key, threading.Lock())


def _build_index(directory, key, started_at):
    """listdir one directory into a digest index. Files added
    incrementally while the (slow NAS) listdir was in flight are
    merged back in, so a refresh cannot drop a just-synced song
    whose name the snapshot happened to miss."""
    by_digest = {}
    with _lock:
        generation = _index_generation.get(key, 0)
    try:
        names = os.listdir(directory)
    except OSError as exc:
        # A transient listdir failure (NAS relay hiccup) used to
        # replace the index with an EMPTY one for a full TTL: every
        # NAS hit missed for 30s and the pending adds were dropped,
        # with no log line. Keep serving the stale index (entries
        # are stat-verified before use) and retry soon; a cold
        # failure indexes empty only until the short retry.
        log.warning("song cache index listdir failed dir=%s: %s",
                    directory, exc)
        with _lock:
            cached = _index.get(key)
            kept = cached[1] if cached is not None else {}
            if _index_generation.get(key, 0) == generation:
                _index[key] = (time.monotonic() + 5.0, kept)
        return kept
    for name in names:
        info = _parse(name)
        if info:
            by_digest.setdefault(info["digest"], []).append(
                {**info, "path": directory / name})
    with _lock:
        if _index_generation.get(key, 0) != generation:
            # Invalidated while the listdir was in flight: the
            # snapshot predates the invalidation, so storing it
            # would resurrect exactly what was dropped.
            return by_digest
        pending = _index_pending.get(key) or {}
        for filename, (added_at, info) in list(pending.items()):
            if any(entry["filename"] == filename
                   for entry in by_digest.get(info["digest"], [])):
                pending.pop(filename, None)  # snapshot saw it
            elif time.monotonic() - added_at > 3600:
                # An hour of snapshots never saw it: the file is
                # gone (or the mount is lying permanently); stop
                # resurrecting it into every rebuilt index.
                pending.pop(filename, None)
            else:
                # Keep merging until a snapshot actually sees the
                # name. The old added_at < started_at cutoff
                # assumed listdir is authoritative for anything
                # written before the refresh started, but a CIFS
                # relay listdir can serve a stale directory cache
                # that misses a just-synced file: the pending add
                # was dropped and the song missed lookups for a
                # full TTL despite sitting on disk. Entries are
                # stat-verified before serving, and a pick that
                # finds the file gone drops the pending record.
                by_digest.setdefault(info["digest"], []).append(info)
        _index[key] = (time.monotonic() + _INDEX_TTL, by_digest)
    return by_digest


def _refresh_index(directory, key, token):
    """Background TTL refresh; the per-directory lock makes it
    single-flight and the double-check drops redundant refreshes."""
    try:
        with _index_lock_for(key):
            with _lock:
                cached = _index.get(key)
                if cached and cached[0] > time.monotonic():
                    return
            _build_index(directory, key, time.monotonic())
    finally:
        _release_refresh(_index_refreshing, key, token)


def _index_for(directory):
    key = str(directory)
    with _lock:
        cached = _index.get(key)
    if cached is not None:
        if cached[0] <= time.monotonic():
            # Expired: serve stale, refresh off the playback path.
            # One refresh thread per directory per expiry spell;
            # lookup itself never listdirs.
            token = _claim_refresh(_index_refreshing, key)
            if token is not None:
                try:
                    threading.Thread(
                        target=_refresh_index,
                        args=(directory, key, token),
                        name="song-cache-index", daemon=True).start()
                except RuntimeError:
                    # A failed spawn must not leave the directory
                    # marked refreshing forever (index never
                    # refreshes again, silently).
                    _release_refresh(_index_refreshing, key, token)
                    log.warning("song cache index refresh spawn "
                                "failed dir=%s", directory)
        return cached[1]
    # Cold (boot, before warm_index lands): build synchronously but
    # single-flight, so concurrent lookups share one listdir
    # instead of each starting their own.
    with _index_lock_for(key):
        with _lock:
            cached = _index.get(key)
        if cached is not None:
            return cached[1]
        return _build_index(directory, key, time.monotonic())


def _index_add(directory, filename):
    """Record one just-written file in the index (download, NAS
    sync, pull-back, alias) instead of invalidating the whole
    index and forcing the next resolve to re-listdir the NAS."""
    info = _parse(filename)
    if not info:
        return
    key = str(directory)
    entry = {**info, "path": directory / filename}
    with _lock:
        pending = _index_pending.setdefault(key, {})
        # Re-adding a parked name refreshes its slot; it must not
        # trigger the cap eviction below, which dropped the
        # oldest half of the backlog for a name already in it.
        pending.pop(filename, None)
        if len(pending) >= 512:
            # Drop the oldest half, not everything: a refresh
            # whose listdir snapshot missed just-added files
            # merges pending back in, and clearing the whole set
            # dropped every one of those songs from the index
            # until the next TTL rebuild.
            for stale in list(pending)[:256]:
                pending.pop(stale, None)
        pending[filename] = (time.monotonic(), entry)
        cached = _index.get(key)
        if cached is not None:
            entries = cached[1].setdefault(info["digest"], [])
            if not any(item["filename"] == filename for item in entries):
                entries.append(entry)


def _index_drop(directory, filename, digest):
    """Forget one stale entry (stat failed) without invalidating
    the whole index into a NAS re-listdir."""
    key = str(directory)
    with _lock:
        (_index_pending.get(key) or {}).pop(filename, None)
        cached = _index.get(key)
        if cached is not None:
            entries = cached[1].get(digest) or []
            entries[:] = [item for item in entries
                          if item["filename"] != filename]


def warm_index():
    """Build both directory indexes off the playback path at
    startup, so the first tap after a deploy does not pay the
    cold NAS listdir either."""
    def run():
        # Warm the NAS ready verdicts too: the cold check is a
        # CIFS is_dir+access and otherwise lands on the first
        # tap's lookup slot after every deploy.
        try:
            _nas_readable()
            _nas_ready()
        except Exception:
            log.warning("song cache NAS ready warm failed",
                        exc_info=True)
        for directory in (_local_dir(), _nas_dir()):
            if directory is not None:
                try:
                    _index_for(directory)
                except Exception:
                    log.warning("song cache index warm failed dir=%s",
                                directory, exc_info=True)
    try:
        threading.Thread(target=run, name="song-cache-warm",
                         daemon=True).start()
    except RuntimeError:
        # Warming is an optimisation; a spawn failure must not
        # take the caller's startup path down with it.
        log.warning("song cache index warm spawn failed")


def observability():
    """healthz fields (dig round 5): local cache bytes from
    the already-built index (never a directory walk on the
    health path; None until the index exists), and NAS sync
    backlog (deferred + queued + backing-off failures) --
    a silently growing archive gap was invisible while
    healthz stayed green."""
    # Index entries carry no size; stat the indexed local
    # paths (~2k files, local disk) at most once a minute.
    global _cache_bytes_value, _cache_bytes_at
    cache_bytes = _cache_bytes_value
    with _lock:
        entry = _index.get(str(_local_dir()))
        deferred = len(_sync_deferred)
        # Only failures still inside their backoff are
        # pending; an expired record nobody re-ensured sat
        # in nas_pending forever, reading as a growing
        # archive gap that no longer existed (dig round 8).
        failed = sum(
            1 for record in _sync_failed.values()
            if record and record[0] > time.monotonic())
    if entry is not None and \
            time.monotonic() - _cache_bytes_at > 60:
        total = 0
        seen_inodes = set()
        for infos in entry[1].values():
            for info in infos:
                path = info.get("path")
                if path is None:
                    continue
                try:
                    stat = os.stat(path)
                except OSError:
                    continue
                # Digest aliases are hardlinks to one inode;
                # count the bytes once.
                inode = (stat.st_dev, stat.st_ino)
                if inode in seen_inodes:
                    continue
                seen_inodes.add(inode)
                total += stat.st_size
        _cache_bytes_value = cache_bytes = total
        _cache_bytes_at = time.monotonic()
    return {"cache_bytes": cache_bytes,
            "nas_pending": deferred
            + _pending_count("_sync_to_nas") + failed}


def _invalidate_index(directory=None):
    # Full drop: restart/test semantics and local-dir mutations
    # whose rebuild is a ~2ms local listdir. NAS mutations use
    # _index_add instead; dropping the NAS index here would put a
    # ~2s listdir back on the next resolve.
    global _nas_slow_until
    with _lock:
        if directory is None:
            for key in list(_index) + list(_index_pending):
                _index_generation[key] = \
                    _index_generation.get(key, 0) + 1
            _index.clear()
            _index_pending.clear()
            _ready_cache.clear()
            _nas_slow_until = 0.0
            _nas_lookup_probes.clear()
        else:
            key = str(directory)
            _index_generation[key] = \
                _index_generation.get(key, 0) + 1
            _index.pop(key, None)
            _index_pending.pop(key, None)
            for ready_key in [k for k in _ready_cache
                              if k.startswith(key + "|")]:
                _ready_cache.pop(ready_key, None)


_STAT_RETRY_SECONDS = 5.0


def _candidate_stat(info):
    """Stat-verify an index entry, or None.

    A failed stat used to drop the entry from the index (and
    its pending record) outright: one transient NAS relay
    hiccup made the song invisible until the next TTL rebuild
    (30s of misses/re-races) even though the file never left.
    Keep the entry -- a genuinely deleted file leaves via the
    next listdir rebuild -- and negative-cache the failure on
    the entry for a few seconds so repeated lookups do not
    each re-pay a slow NAS stat."""
    retry_at = info.get("_stat_retry_at", 0.0)
    if retry_at > time.monotonic():
        return None
    stat = _regular_file_stat(info["path"])
    if stat is None or stat.st_size <= 0:
        info["_stat_retry_at"] = time.monotonic() + _STAT_RETRY_SECONDS
        return None
    info.pop("_stat_retry_at", None)
    return stat


def _indexed_pick(directory, digest, quality, exact_or_better=False):
    candidates = []
    for info in list(_index_for(directory).get(digest, [])):
        stat = _candidate_stat(info)
        if stat is None:
            continue
        candidates.append({**info, "size": stat.st_size,
                           "mtime": stat.st_mtime})
    return _pick(candidates, quality, exact_or_better=exact_or_better)


def _nas_better_pick(digest, quality, local_hit):
    """NAS candidate strictly better than the local hit, or None.

    Local-first used to return a local 128k without ever asking
    the archive, so an auto request re-raced an upgrade (or
    streamed 128k) while a flac copy sat on the NAS. Only the
    already-built NAS index is consulted (a cold index build is
    a ~2s listdir and must not land on a local hit), and the
    candidate is stat-verified before it is served."""
    nas = _nas_dir()
    if nas is None or not _nas_readable():
        return None
    with _lock:
        cached = _index.get(str(nas))
    if cached is None:
        return None
    # "Better" follows the request's own ordering: auto prefers
    # flac over flac24bit (QUALITY_RANK), an explicit tier wants
    # the highest tier at or below itself (TOKEN_RANK). Using the
    # auto rank for explicit requests both hid a NAS flac24bit
    # behind a local flac on a flac24bit request and served a NAS
    # flac over a local flac24bit on that same request.
    if quality == "auto":
        local_rank = QUALITY_RANK.get(local_hit["quality"], 9)
        # QUALITY_RANK prefers flac over flac24bit only as a
        # download-size preference: a local flac24bit file is
        # already on disk, so displacing it with a NAS flac copy
        # traded instant local playback for a relay stream (and a
        # pull-back copy) for no quality gain.
        better = [info for info in list(cached[1].get(digest, []))
                  if QUALITY_RANK.get(info["quality"], 9)
                  < local_rank
                  and not (local_hit["quality"] == "flac24bit"
                           and info["quality"] == "flac")]
    else:
        want = TOKEN_RANK.get(quality, 0)
        local_token = TOKEN_RANK.get(local_hit["quality"], -1)
        better = [info for info in list(cached[1].get(digest, []))
                  if local_token
                  < TOKEN_RANK.get(info["quality"], 9) <= want]
    if not better:
        return None
    candidates = []
    for info in better:
        stat = _candidate_stat(info)
        if stat is None:
            continue
        candidates.append({**info, "size": stat.st_size,
                           "mtime": stat.st_mtime})
    return _pick(candidates, quality)


def _nas_above_ceiling_pick(digest, quality):
    """Above-ceiling NAS file for an explicit tier, or None.

    Cached-index only like _nas_better_pick (never a cold
    listdir on a local hit), stat-verified. A low local/NAS
    hit beside an above-ceiling NAS file used to return the
    low copy forever -- the tier alias that unpins the same
    combination locally was only scheduled when NOTHING
    at/below the ceiling existed, so explicit-tier plays
    stayed at 320k and re-ran the upgrade race every tap
    while flac24bit bytes sat on the archive."""
    nas = _nas_dir()
    if nas is None or not _nas_readable():
        return None
    with _lock:
        cached = _index.get(str(nas))
    if cached is None:
        return None
    want = TOKEN_RANK.get(quality, 0)
    above = [info for info in list(cached[1].get(digest, []))
             if TOKEN_RANK.get(info["quality"], 0) > want]
    if not above:
        return None
    candidates = []
    for info in above:
        stat = _candidate_stat(info)
        if stat is None:
            continue
        candidates.append({**info, "size": stat.st_size,
                           "mtime": stat.st_mtime})
    return _pick(candidates, quality, exact_or_better=True)


def _write_sidecar(path, data):
    """Atomic sidecar write (unique part + fsync + replace): a
    torn .json from a crash mid-write parsed as {} -- duration
    unknown, sha one-sided, sync recopied the whole song."""
    part = path.parent / f"{path.name}.{uuid.uuid4().hex[:8]}.part"
    try:
        with open(part, "w", encoding="utf-8") as sink:
            sink.write(json.dumps(data, ensure_ascii=False))
            sink.flush()
            os.fsync(sink.fileno())
        os.replace(part, path)
    finally:
        try:
            part.unlink(missing_ok=True)
        except OSError:
            pass


def _patch_sidecar_quality(path, quality):
    """Alias sidecars copy the source's, whose quality field names
    the actual tier; the alias filename claims the requested
    tier, so keep the sidecar from contradicting its own name."""
    try:
        sidecar = path.with_suffix(".json")
        data = json.loads(sidecar.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("quality") != quality:
            data["quality"] = quality
            _write_sidecar(sidecar, data)
    except Exception:
        pass


def _tier_alias_filename(info, quality):
    return (f"{info['platform']}_{info['song_id']}_{quality}_"
            f"{info['digest']}.{info['ext']}")


def _ensure_tier_alias_local(info, quality):
    """Hardlink an above-ceiling local file under the requested
    explicit tier's name and return the alias info, or None.

    Claimed-vs-actual mismatch pins a song: a source claiming
    320k/flac whose bytes are really flac/flac24bit lands under
    the actual tier, the explicit ceiling then refuses the only
    file on disk, and every tap re-races sources while
    schedule_download's exact-or-better check refuses to
    re-download -- a dead file that is never served and never
    replaced (same pin after prune deletes the real low-tier
    copy and leaves only the high one). The race that won those
    bytes streamed them labelled as the claimed tier anyway, and
    serving the disk copy costs no network data, so the alias
    name is the truthful-enough label. Hardlink only: a copy on
    the playback path would stall the tap; link failure falls
    back to the async tier alias and this tap races."""
    local = _local_dir()
    filename = _tier_alias_filename(info, quality)
    if filename == info["filename"]:
        return info
    target = local / filename
    target_stat = _regular_file_stat(target)
    if target_stat is not None and target_stat.st_size > 0:
        if _same_file_verified(info["path"], target):
            _index_add(local, filename)
            return {**info, "quality": quality,
                    "filename": filename, "path": target}
        # A different file already wears the claimed name
        # (torn/stale): never serve it unverified; the async
        # alias replaces it off the playback path.
        schedule_tier_alias(info, quality)
        return None
    if target_stat is None and os.path.lexists(target):
        # Symlink/directory wearing the name: link() would fail
        # EEXIST and lookup rejects it anyway; let the async
        # alias replace it off the playback path.
        schedule_tier_alias(info, quality)
        return None
    try:
        os.link(info["path"], target)
    except OSError:
        schedule_tier_alias(info, quality)
        return None
    _ensure_sidecar(info["path"], target)
    _patch_sidecar_quality(target, quality)
    _index_add(local, filename)
    schedule_sync(filename)
    log.info("song cache tier alias file=%s from=%s",
             filename, info["filename"])
    return {**info, "quality": quality,
            "filename": filename, "path": target}


def _nas_lookup_skipped():
    with _lock:
        return time.monotonic() < _nas_slow_until


def _claim_nas_lookup_probe():
    """Bounded-concurrency NAS touches from lookup(): the slow
    breaker only opens after a touch RETURNS, so a hung CIFS
    stat (NAS relay down, 2026-12-21 Host is down / lax
    relay) let every lookup pile into the mount, exhausting
    resolve's 8 lookup slots -- even local hits waited on a
    maybe-better NAS tier. The first fix was single-flight,
    which overshot: with a healthy NAS, a prefetch batch's
    parallel lookups (and a tap beside them) mostly skipped
    the archive entirely -- NAS-only songs missed into a
    source race while the file sat on the mount, because
    one lookup's 50ms stat held the only claim. Up to
    _NAS_LOOKUP_CONCURRENCY touches may run at once (the
    lookup slots already cap the total at 8); beyond that,
    and while the slow breaker is open, lookups serve local
    / miss fast. Claims are tokens: a superseded hung probe
    releasing late used to clear its replacement's claim
    and admit another pile-up. A probe older than the skip
    spell is forgotten (its thread is hung in the mount),
    bounding pile-up to the concurrency cap per spell."""
    now = time.monotonic()
    with _lock:
        if now < _nas_slow_until:
            return None
        for token in [t for t, started
                      in _nas_lookup_probes.items()
                      if now - started >= _NAS_SLOW_SKIP_SECONDS]:
            _nas_lookup_probes.pop(token, None)
        if len(_nas_lookup_probes) >= _NAS_LOOKUP_CONCURRENCY:
            return None
        token = object()
        _nas_lookup_probes[token] = now
        return token


def _release_nas_lookup_probe(token=None):
    with _lock:
        if token is not None:
            _nas_lookup_probes.pop(token, None)


def _note_nas_lookup_latency(started, what):
    """Open the NAS-slow breaker after one slow archive touch in
    lookup(); see _NAS_SLOW_SECONDS. Only the opening is logged,
    with the measured latency, so production can tell a relay
    stall from an empty archive."""
    global _nas_slow_until
    elapsed = time.monotonic() - started
    if elapsed < _NAS_SLOW_SECONDS:
        return
    with _lock:
        already = time.monotonic() < _nas_slow_until
        _nas_slow_until = time.monotonic() + _NAS_SLOW_SKIP_SECONDS
    if not already:
        log.warning("song cache NAS lookup slow what=%s ms=%d; "
                    "skipping NAS archive in lookups for %ds",
                    what, int(elapsed * 1000),
                    int(_NAS_SLOW_SKIP_SECONDS))


def lookup(digest, quality, skip_nas_better=False):
    """(info, where) for a cached song, local before NAS, else None.

    A NAS-only hit schedules the pull-back to local disk; this play
    streams from the NAS path meanwhile. skip_nas_better (the
    caller's upgrade spell proved the higher tier absent) and a
    local hit already at the desired tier both skip the NAS
    better-pick: its readability stat cost ~0.5s on the relay
    behind hits it could not improve (dig round 7)."""
    local = _local_dir()
    if _local_readable():
        hit = _indexed_pick(local, digest, quality)
        if quality != "auto" and (
                hit is None
                or TOKEN_RANK.get(hit["quality"], 0)
                < TOKEN_RANK.get(quality, 0)):
            # No at-tier file, but an above-ceiling one may be
            # the pinned dead file described in
            # _ensure_tier_alias_local: alias it to the requested
            # tier instead of serving the low copy (and triggering
            # a wasteful upgrade race) or missing outright.
            above = _indexed_pick(local, digest, quality,
                                  exact_or_better=True)
            if above is not None and TOKEN_RANK.get(
                    above["quality"], 0) > TOKEN_RANK.get(quality, 0):
                alias = _ensure_tier_alias_local(above, quality)
                if alias is not None:
                    hit = alias
        if hit:
            # A local hit must not wait on the archive for a
            # maybe-better tier while the relay is in a slow
            # spell: serve local now, the upgrade race / next
            # play finds the better copy once the breaker closes.
            nas_better = None
            # A local lossless file is desired for auto
            # (dig round 8): _nas_better_pick already refuses
            # to displace a local flac24bit with a NAS flac,
            # so the pick behind it could only pay the NAS
            # readability stat (~0.5s) and return None --
            # every tap and every rewarm batch. The flac
            # size preference still governs NAS-only picks
            # and low-tier local hits.
            desired = (hit["quality"] in ("flac", "flac24bit")
                       if quality == "auto"
                       else hit["quality"] == quality)
            probe_token = None if (skip_nas_better or desired) \
                else _claim_nas_lookup_probe()
            if probe_token is not None:
                nas_started = time.monotonic()
                try:
                    nas_better = _nas_better_pick(digest, quality, hit)
                    if nas_better is None and quality != "auto" \
                            and TOKEN_RANK.get(hit["quality"], 0) \
                            < TOKEN_RANK.get(quality, 0):
                        # No at/below-ceiling NAS copy beats the
                        # local hit, but an above-ceiling NAS
                        # file can be tier-aliased to the
                        # requested tier (see
                        # _nas_above_ceiling_pick); serve the
                        # local copy now, the alias lands for
                        # the next play.
                        above = _nas_above_ceiling_pick(
                            digest, quality)
                        if above is not None:
                            schedule_tier_alias(above, quality)
                finally:
                    _note_nas_lookup_latency(nas_started, "better-pick")
                    _release_nas_lookup_probe(probe_token)
            if nas_better is not None:
                schedule_pull_back(nas_better["filename"])
                return nas_better, "nas"
            # LRU touch, hour granularity: a metadata write on
            # every lookup bought nothing.
            if time.time() - hit.get("mtime", 0) > _LRU_TOUCH_SECONDS:
                try:
                    os.utime(hit["path"])
                except OSError:
                    pass
            # Heal a sync that failed/was skipped when the file
            # landed (NAS down then, up now): without this the
            # archive only caught up at the next restart. The
            # ok-throttle in schedule_sync keeps this off the NAS
            # on the common path.
            schedule_sync(hit["filename"])
            return hit, "local"
    nas = _nas_dir()
    probe_token = _claim_nas_lookup_probe() \
        if nas is not None else None
    claimed = probe_token is not None
    if claimed and _nas_readable():
        nas_started = time.monotonic()
        try:
            hit = _indexed_pick(nas, digest, quality)
            if hit:
                if quality != "auto" and TOKEN_RANK.get(
                        hit["quality"], 0) < TOKEN_RANK.get(
                        quality, 0):
                    # Low NAS hit beside an above-ceiling NAS
                    # file: alias the high file to the
                    # requested tier in the background (the
                    # local combination already does this
                    # synchronously); without it this song
                    # stayed at the low tier and re-ran the
                    # upgrade race on every explicit play.
                    above = _indexed_pick(nas, digest, quality,
                                          exact_or_better=True)
                    if above is not None and TOKEN_RANK.get(
                            above["quality"], 0) > TOKEN_RANK.get(
                            quality, 0):
                        schedule_tier_alias(above, quality)
                schedule_pull_back(hit["filename"])
                return hit, "nas"
            if quality != "auto":
                # NAS-only pinned file (above the explicit ceiling,
                # nothing at/below): alias it on the archive in the
                # background; this tap races, the next one hits.
                above = _indexed_pick(nas, digest, quality,
                                      exact_or_better=True)
                if above is not None and TOKEN_RANK.get(
                        above["quality"], 0) > TOKEN_RANK.get(quality, 0):
                    schedule_tier_alias(above, quality)
        finally:
            _note_nas_lookup_latency(nas_started, "archive-pick")
            _release_nas_lookup_probe(probe_token)
    elif claimed:
        _release_nas_lookup_probe(probe_token)
    return None


def _sign(filename, expires):
    secret = secret_value(settings.jwt_secret).encode()
    mac = hmac.new(secret, f"{filename}:{expires}".encode(),
                   hashlib.sha256).hexdigest()
    return mac


def stream_url(filename):
    expires = int(time.time()) + SIGN_SECONDS
    base = settings.public_base_url.rstrip("/")
    return (f"{base}/v1/me/cache/{filename}"
            f"?exp={expires}&sig={_sign(filename, expires)}")


@router.get("/v1/me/cache/{filename}")
@router.head("/v1/me/cache/{filename}")
def stream_cached(request: Request, filename: str,
                  exp: int = Query(0), sig: str = Query("")):
    # AVPlayer cannot send the bearer token, so the URL itself is
    # HMAC-signed and short-lived. Filename shape is strict: no
    # traversal, no arbitrary file read.
    # compare_digest on str raises TypeError for non-ASCII input:
    # an anonymous sig=éé used to 500 this endpoint instead of
    # 404ing like every other bad signature. Compare bytes.
    if (not _parse(filename) or exp < time.time()
            or not hmac.compare_digest(
                sig.encode('utf-8', 'surrogatepass'),
                _sign(filename, exp).encode())):
        raise HTTPException(404, "缓存不存在")
    for directory in (_local_dir(), _nas_dir()):
        if directory is None:
            continue
        path = directory / filename
        try:
            # One lstat per directory per Range request. Regular
            # files only: a directory wearing the cache name used
            # to pass the size check and 500 in FileResponse, and
            # a symlink would serve bytes from outside the cache.
            stat = _regular_file_stat(path)
            if stat is not None and stat.st_size > 0:
                if directory == _local_dir():
                    if time.time() - stat.st_mtime > _LRU_TOUCH_SECONDS:
                        try:
                            os.utime(path)
                        except OSError:
                            pass
                    # A prefetched signed URL can stream a stale
                    # local take for a whole play without any
                    # lookup re-ensuring convergence with a newer
                    # archive copy. Heal on the first-range
                    # request only (schedule_sync throttles the
                    # rest); per-chunk range requests skip it.
                    range_header = request.headers.get("range", "")
                    if not range_header or range_header.startswith(
                            ("bytes=0-", "bytes=0 ")):
                        schedule_sync(filename)
                else:
                    # Range requests hit this per chunk: only
                    # schedule the pull-back while local really
                    # lacks the file, not on every chunk after it
                    # landed (sync-pool churn + NAS stats).
                    local_path = _local_dir() / filename
                    local_stat = _regular_file_stat(local_path)
                    have_local = (local_stat is not None
                                  and local_stat.st_size > 0)
                    if not have_local:
                        schedule_pull_back(filename)
                return FileResponse(
                    path, media_type=EXT_MEDIA.get(
                        _parse(filename)["ext"], "application/octet-stream"),
                    headers={"Accept-Ranges": "bytes"})
        except OSError:
            continue
    raise HTTPException(404, "缓存不存在")


# --- background download / sync ---------------------------------------------

def _schedule(fn, *args, executor=None, max_pending=None):
    if _shutdown.is_set():
        return False
    first = args[0] if args else ""
    if isinstance(first, dict):
        # Downloads dedupe per digest+quality: a 128k download
        # in flight used to swallow the flac upgrade download
        # for the same song (reported scheduled, never ran).
        first = first.get("digest", "")
        if fn.__name__ in ("_download", "_alias", "_tier_alias") \
                and args[0].get("quality"):
            # Alias dedupe per quality too: a queued 128k alias
            # used to swallow the flac alias for the same digest
            # (reported scheduled, never ran), shadowing the
            # high-tier fallback behind the low one.
            first = f"{first}|{args[0]['quality']}"
            if fn.__name__ in ("_alias", "_tier_alias"):
                # ...and per source file: two aliases to one
                # digest from different platform files (wy flac
                # vs qs mp3) deduped to the first, and when its
                # source turned out missing in both dirs the
                # second -- whose source existed -- never ran.
                first = f"{first}|{args[0].get('filename', '')}"
    key = (fn.__name__, str(first))
    priority = DOWNLOAD_PRIORITY_NORMAL
    if fn.__name__ == "_download" and args \
            and isinstance(args[0], dict):
        try:
            priority = float(args[0].get(
                "_priority", DOWNLOAD_PRIORITY_NORMAL))
        except (TypeError, ValueError):
            priority = DOWNLOAD_PRIORITY_NORMAL
    queued_at = time.monotonic()
    # Mutable queue record shared with _download_futures: the
    # drain estimate is filled in under the lock at submit, and a
    # rewarm that re-ensures this still-queued download refreshes
    # queued_at (it is still wanted -- dropping it at pickup only
    # made the next rewarm re-queue it behind the same workers).
    queue_record = {
        "queued_at": queued_at, "drain_seconds": 0.0,
        "priority": priority,
        "meta": args[0] if fn.__name__ == "_download" and args
        and isinstance(args[0], dict) else None,
        "executor": None,
        "estimated_bytes": _DOWNLOAD_ESTIMATED_BYTES.get(
            args[0].get("quality"), 10 * 1024 * 1024)
        if fn.__name__ == "_download" and args
        and isinstance(args[0], dict) else 0}

    def run():
        # One finally frees the key exactly once, stale drop
        # included (the stale branch used to free it by hand
        # before the try; keeping every exit on the same
        # finally makes a missed free impossible to re-add).
        try:
            # The record's priority, not the submit-time
            # closure: a re-ensure may have promoted this
            # queued download, and its stale bound must
            # follow the class it now queues in.
            stale_seconds = min(
                _DOWNLOAD_QUEUE_STALE_MAX_SECONDS,
                (_DOWNLOAD_QUEUE_STALE_UPGRADE_SECONDS
                 if queue_record.get("priority", priority)
                 >= DOWNLOAD_PRIORITY_UPGRADE
                 else _DOWNLOAD_QUEUE_STALE_SECONDS)
                + queue_record["drain_seconds"])
            waited = time.monotonic() - queue_record["queued_at"]
            if fn.__name__ == "_download" and waited > stale_seconds:
                # Still queued minutes after scheduling, past
                # even the widened bound for the queue that was
                # ahead of it: the prefetch window slid past
                # this song while workers were busy. Downloading
                # it whole now only delays the actual next
                # track; no failure backoff, so a tap/rewarm
                # that still wants it re-ensures at once.
                log.info("song download stale-queued drop key=%s "
                         "queued_s=%d stale_s=%d", key[1],
                         int(waited), int(stale_seconds))
                return
            fn(*args)
        except Exception:
            # Cache work never surfaces to playback, but it is no
            # longer silent: a download that died here used to be
            # indistinguishable from one that landed.
            log.warning("song cache %s failed", fn.__name__,
                        exc_info=True)
        finally:
            with _lock:
                _inflight.discard(key)

    with _lock:
        if key in _inflight:
            if fn.__name__ == "_download":
                # Re-ensure of a still-queued download: it is
                # still wanted, so refresh its stale clock (and
                # its eviction age) instead of letting pickup
                # drop it and the next rewarm re-queue it behind
                # the same busy workers. A running download has
                # already passed the stale check; leave it.
                entry = _download_futures.get(key)
                if entry is not None and len(entry) > 3 \
                        and not entry[0].done() \
                        and not entry[0].running():
                    now = time.monotonic()
                    entry[3]["queued_at"] = now
                    new_priority = entry[2]
                    if priority < entry[2]:
                        # Re-ensure at a better class (upgrade
                        # queued, now the next track): promote
                        # the queued future, its record, the
                        # futures tuple eviction/cancel read,
                        # and the meta the download's rate
                        # share reads -- all four, or the
                        # promotion is cosmetic (dig round 8).
                        new_priority = priority
                        entry[3]["priority"] = priority
                        pool = entry[3].get("executor") \
                            or _download_executor
                        reprioritize = getattr(
                            pool, "reprioritize", None)
                        if reprioritize is not None:
                            reprioritize(entry[0], priority)
                        meta = entry[3].get("meta")
                        incoming = args[0] if args and isinstance(
                            args[0], dict) else {}
                        if isinstance(meta, dict):
                            for field in (
                                    "url", "platform", "song_id",
                                    "title", "artist",
                                    "duration_ms", "source_name",
                                    "_background"):
                                if incoming.get(field) not in (
                                        None, ""):
                                    meta[field] = incoming[field]
                            meta["_priority"] = priority
                            meta["_queued_at"] = now
                    _download_futures[key] = (
                        entry[0], now, new_priority, entry[3])
            return False
        if fn.__name__ == "_download":
            # Lazily drop finished futures (a done-callback would
            # run in the cancelling thread and re-take _lock).
            for done_key in [k for k, entry
                             in _download_futures.items()
                             if entry[0].done()]:
                _download_futures.pop(done_key, None)
        if max_pending is not None and sum(
                1 for name, _ in _inflight
                if name == fn.__name__) >= max_pending:
            # Checked under the lock: the callers' pre-checks
            # raced each other and the bound was advisory.
            # Downloads evict a QUEUED entry instead of dropping
            # the newest: rapid skipping filled the queue with
            # stale songs and the actual next track was the one
            # dropped, while stale downloads landed minutes
            # later. The victim is the lowest-priority, then
            # oldest, queued entry -- and never a higher-priority
            # one than the newcomer (a tier-upgrade download must
            # not evict the next track's). Running downloads
            # never cancel.
            evicted = False
            if fn.__name__ == "_download":
                victims = sorted(
                    _download_futures.items(),
                    key=lambda item: (-item[1][2], item[1][1]))
                for old_key, entry in victims:
                    future, old_priority = entry[0], entry[2]
                    if old_priority < priority:
                        continue
                    if future.cancel():
                        _download_futures.pop(old_key, None)
                        _inflight.discard(old_key)
                        log.info("song download queue full, "
                                 "evicted stale queued key=%s "
                                 "priority=%g", old_key[1],
                                 old_priority)
                        evicted = True
                        break
            if not evicted:
                return False
        if fn.__name__ == "_download":
            # Estimated seconds for the downloads ahead to drain
            # through the one aggregate allowance; widens this
            # download's stale bound (see the constants). Running
            # downloads count at full estimate -- headroom, not
            # precision, is the point.
            ahead_bytes = sum(
                entry[3].get("estimated_bytes", 10 * 1024 * 1024)
                if len(entry) > 3 else 10 * 1024 * 1024
                for entry in _download_futures.values()
                if not entry[0].done())
            if BACKGROUND_DOWNLOAD_RATE_BYTES > 0:
                queue_record["drain_seconds"] = (
                    ahead_bytes / BACKGROUND_DOWNLOAD_RATE_BYTES)
        _inflight.add(key)
        # Submit and record the future under the same lock:
        # between inflight-add and futures-store there used to
        # be a window where cancel_queued_downloads/eviction
        # saw the pending count but no future to cancel, so a
        # download from a just-slid prefetch window ran anyway.
        # Neither pool runs work inline on submit, so holding
        # the lock across it cannot deadlock; a worker that
        # starts at once blocks briefly on _lock in run().
        try:
            pool = executor or _sync_executor
            if fn.__name__ == "_download" \
                    and isinstance(pool, _PriorityExecutor):
                future = pool.submit(run, priority=priority)
            else:
                future = pool.submit(run)
        except RuntimeError:
            # Executor shut down (process exiting): the inflight
            # key must not stay claimed, or this digest/filename
            # could never be scheduled again in this process.
            _inflight.discard(key)
            log.warning("song cache %s submit failed key=%s",
                        fn.__name__, key[1])
            return False
        if fn.__name__ == "_download":
            queue_record["executor"] = pool
            _download_futures[key] = (
                future, queued_at, priority, queue_record)
    return True


def _pending_count(fn_name):
    with _lock:
        return sum(1 for name, _ in _inflight if name == fn_name)


def cancel_queued_downloads(keep_digests=()):
    """Cancel QUEUED downloads whose digest is not in keep_digests;
    returns how many were cancelled. Running downloads are never
    touched (cancelling one mid-body would only waste the bytes
    already fetched, and its part file cleanup is the download's
    own finally). For the caller whose prefetch window just slid:
    resolve stale-drops queued prefetch RESOLVES on a new batch,
    but downloads those resolves already scheduled kept warming
    skipped songs whole-song ahead of the new window -- this is
    the download-side half of that drop. Cancelled digests carry
    no failure backoff, so re-ensuring one is immediate."""
    keep = set(keep_digests or ())
    cancelled = 0
    with _lock:
        for key, entry in list(_download_futures.items()):
            future, prio = entry[0], entry[2]
            digest = key[1].split("|", 1)[0]
            if digest in keep:
                continue
            if prio >= DOWNLOAD_PRIORITY_UPGRADE:
                # Tier-upgrade downloads already queue behind
                # every normal download; they are not warming a
                # skipped window, they are the flac copy a low
                # file is waiting on. Cancelling them here (the
                # song is by definition not in the next-track
                # batch, and the foreground-digest keep expires)
                # left the song at 320k with the upgrade spell
                # already burned -- production 2026-12-20
                # upgrade races landing 320k.
                continue
            if future.cancel():
                _download_futures.pop(key, None)
                _inflight.discard(key)
                cancelled += 1
    if cancelled:
        log.info("song download cancelled %d queued stale "
                 "downloads", cancelled)
    return cancelled


def _sync_backed_off(kind, filename):
    with _lock:
        record = _sync_failed.get((kind, filename))
        return record is not None \
            and record[0] > time.monotonic()


def _sync_backoff_reason(kind, filename):
    with _lock:
        record = _sync_failed.get((kind, filename))
        if record is None or record[0] <= time.monotonic():
            return ""
        return record[1]


def _mark_sync_failed(kind, filename, reason):
    with _lock:
        # Reason is kept: schedule_sync may clear a
        # local-file-gone backoff when the file re-lands, but
        # must not clear a copy-failure backoff (see there).
        # Pop first so a refreshed failure moves to the newest
        # slot instead of being cap-evicted first.
        _sync_failed.pop((kind, filename), None)
        if len(_sync_failed) >= 500:
            _sync_failed.pop(next(iter(_sync_failed)), None)
        _sync_failed[(kind, filename)] = (
            time.monotonic() + _SYNC_BACKOFF_SECONDS, reason)
    log.warning("song cache %s failed file=%s reason=%s",
                kind, filename, reason)


def _start_deferred_sync_worker():
    global _sync_deferred_running
    try:
        threading.Thread(target=_deferred_sync_worker,
                         name="song-cache-sync-deferred",
                         daemon=True).start()
        return True
    except RuntimeError:
        with _lock:
            _sync_deferred_running = False
        log.warning("song cache deferred sync spawn failed")
        return False


def _defer_sync(filename):
    """Park a sync the full queue refused; the feeder retries it
    as slots free. Returns False only past the deferred bound
    (or when the feeder could not be spawned -- the name stays
    parked and the next defer retries the spawn, instead of the
    old early-return reporting success with no feeder running
    and the backlog parked forever)."""
    global _sync_deferred_running
    if _shutdown.is_set():
        return False
    with _lock:
        if filename not in _sync_deferred:
            if len(_sync_deferred) >= _MAX_DEFERRED_SYNCS:
                _log_throttled(
                    ("deferred-full", filename),
                    "song cache deferred sync full, "
                    "dropped file=%s", filename,
                    level=logging.WARNING)
                return False
            _sync_deferred.add(filename)
        spawn = not _sync_deferred_running
        if spawn:
            _sync_deferred_running = True
    if spawn and not _start_deferred_sync_worker():
        return False
    return True


def _deferred_sync_worker():
    """Drain deferred syncs under the pending cap (the startup
    worker's shape): a name schedule_sync refuses for a real
    reason (verified, in flight, NAS unwritable) is done, not
    retried -- lookup/restart healing covers those. A name in
    copy-failure backoff stays parked until the backoff
    expires: popping it into a refusal dropped it from the
    backlog entirely, and the archive stayed behind until a
    play of that song or a restart."""
    global _sync_deferred_running
    try:
        while not _shutdown.is_set():
            with _lock:
                if not _sync_deferred:
                    return
                names = list(_sync_deferred)
            filename = next(
                (name for name in names
                 if not _sync_backed_off("sync", name)
                 or _sync_backoff_reason("sync", name)
                 == "local-file-gone"), None)
            if filename is None:
                time.sleep(_SYNC_DEFERRED_POLL_SECONDS)
                continue
            if _nas_dir() is None:
                with _lock:
                    _sync_deferred.clear()
                return
            if not _nas_ready():
                # NAS down/read-only spell: keep the whole
                # backlog parked instead of popping names into
                # schedule_sync refusals and losing them.
                time.sleep(_SYNC_DEFERRED_POLL_SECONDS)
                continue
            if _pending_count("_sync_to_nas") >= _MAX_PENDING_SYNCS:
                time.sleep(_SYNC_DEFERRED_POLL_SECONDS)
                continue
            # Pop before scheduling so schedule_sync's own
            # queue-full path re-defers instead of seeing the
            # name already parked and reporting success.
            with _lock:
                _sync_deferred.discard(filename)
            if schedule_sync(filename):
                continue
            with _lock:
                parked = filename in _sync_deferred
            if parked:
                # Lost the race for the last slot and re-deferred;
                # wait for the queue to drain a little.
                time.sleep(_SYNC_DEFERRED_POLL_SECONDS)
            elif not _nas_ready():
                # The mount dropped between the ready check above
                # and schedule_sync's own check: that refusal is
                # the NAS-down spell this feeder parks through,
                # not a real refusal -- re-park instead of
                # dropping the name from the backlog.
                with _lock:
                    _sync_deferred.add(filename)
                time.sleep(_SYNC_DEFERRED_POLL_SECONDS)
            # else: refused for a real reason, done with it.
    finally:
        with _lock:
            _sync_deferred_running = False
            # A defer that raced the empty-check above must not
            # sit parked with no feeder: restart if work remains.
            restart = bool(_sync_deferred) \
                and not _shutdown.is_set()
            if restart:
                _sync_deferred_running = True
        if restart:
            # On spawn failure the names stay parked with the
            # running flag cleared; the next _defer_sync (even
            # for an already-parked name) retries the spawn.
            _start_deferred_sync_worker()


def schedule_sync(filename):
    """Queue a NAS sync unless one is in flight, recently
    verified, recently failed, or the NAS is not writable. A
    full sync queue defers instead of dropping (see
    _defer_sync); the return value is True when the sync is
    queued OR parked, False when it will not run."""
    if _shutdown.is_set():
        return False
    if _nas_dir() is None or not _nas_ready():
        # Read-only/down NAS: do not queue work that can only
        # fail-and-backoff; lookup re-ensures on every play, so
        # recovery is noticed within the ready-cache spell.
        return False
    with _lock:
        ok_at = _sync_ok.get(filename)
        if ok_at is not None \
                and time.monotonic() - ok_at < _SYNC_OK_SECONDS:
            return False
    if _sync_backed_off("sync", filename):
        # A backoff recorded while the local file was gone
        # (pruned between scheduling and running) must not
        # delay the heal-sync once the file re-lands; a backoff
        # with the file still missing keeps refusing, so a
        # signed URL for a pruned song cannot spam syncs. ONLY
        # that reason clears: the old code cleared any backoff
        # whenever the local file existed, so a copy failure
        # (quota/permission/deadline) was re-queued by every
        # lookup/stream heal and the whole song re-copied over
        # the relay per play, backoff never applying.
        stat = _regular_file_stat(_local_dir() / filename)
        if _sync_backoff_reason("sync", filename) \
                != "local-file-gone" \
                or stat is None or stat.st_size <= 0:
            return False
        with _lock:
            _sync_failed.pop(("sync", filename), None)
    if _pending_count("_sync_to_nas") >= _MAX_PENDING_SYNCS:
        return _defer_sync(filename)
    if _schedule(_sync_to_nas, filename,
                 executor=_sync_executor,
                 max_pending=_MAX_PENDING_SYNCS):
        return True
    # Lost the cap race between the count and the schedule:
    # defer rather than drop, unless it is simply in flight.
    with _lock:
        inflight = ("_sync_to_nas", filename) in _inflight
    return False if inflight else _defer_sync(filename)


def schedule_pull_back(filename):
    nas = _nas_dir()
    if nas is None or not _nas_readable():
        return False
    if _sync_backed_off("pull", filename):
        # Symmetric to schedule_sync: a nas-file-gone backoff
        # clears once the archive file (re)appears; a copy
        # failure keeps backing off.
        stat = _regular_file_stat(nas / filename)
        if _sync_backoff_reason("pull", filename) \
                != "nas-file-gone" \
                or stat is None or stat.st_size <= 0:
            return False
        with _lock:
            _sync_failed.pop(("pull", filename), None)
    if _pending_count("_pull_back") >= _MAX_PENDING_SYNCS:
        _log_throttled("pull-queue-full",
                       "song cache pull queue full, "
                       "dropped file=%s", filename)
        return False
    return _schedule(_pull_back, filename,
                     executor=_sync_executor,
                     max_pending=_MAX_PENDING_SYNCS)


def _download_key(digest, url):
    """Backoff/actual-record key: digest + scheme/host/path.

    Signed CDN URLs rotate their query (sig/exp) on every
    resolve, so keying failure backoff and the measured-tier
    record on the full URL meant neither ever hit again: a
    dead address was re-downloaded whole on every tap and a
    claimed-flac/actual-128k address re-fetched forever, the
    exact loops both records exist to stop. The path still
    identifies the file (digest distinguishes the song); a
    query-only quality switch on one path shares the record
    for the backoff spell, which is the cheaper error."""
    parts = urlsplit(url or "")
    host = (parts.hostname or "").lower()
    if parts.port:
        host = f"{host}:{parts.port}"
    return (digest, f"{parts.scheme.lower()}://{host}{parts.path}")


def _download_actual_quality(digest, url):
    """Tier this URL was last measured serving, or None."""
    with _lock:
        record = _download_actual.get(_download_key(digest, url))
        if record is None:
            return None
        quality, retry_after = record
        if retry_after <= time.monotonic():
            _download_actual.pop(_download_key(digest, url), None)
            return None
        return quality


def _actual_already_on_disk(digest, url):
    """The URL's measured tier is already cached: re-downloading
    it can only land the same bytes again."""
    actual = _download_actual_quality(digest, url)
    if actual is None:
        return False
    local = _local_dir()
    if not _local_readable():
        return False
    try:
        return _indexed_pick(local, digest, actual,
                             exact_or_better=True) is not None
    except Exception:
        return False


def _download_host(url):
    return (urlsplit(url or "").hostname or "").lower()


def _host_breaker_open(host):
    if not host:
        return False
    with _lock:
        return _host_breaker_until.get(host, 0.0) > time.monotonic()


def _record_host_timeout(host):
    """Count one timeout-class failure; open the breaker at the
    threshold. Returns True when this failure opened/extended
    it (for the log line at the call site)."""
    if not host:
        return False
    now = time.monotonic()
    with _lock:
        if len(_host_timeout_failures) >= 256 \
                and host not in _host_timeout_failures:
            # Evict the oldest host only: clearing both tables
            # re-armed every dead host's breaker at once when
            # the 257th distinct host timed out.
            oldest = next(iter(_host_timeout_failures))
            _host_timeout_failures.pop(oldest, None)
            _host_breaker_until.pop(oldest, None)
        recent = [at for at in _host_timeout_failures.get(host, [])
                  if now - at < _HOST_TIMEOUT_WINDOW_SECONDS]
        recent.append(now)
        _host_timeout_failures.pop(host, None)
        _host_timeout_failures[host] = recent
        if len(recent) >= _HOST_TIMEOUT_THRESHOLD:
            _host_breaker_until[host] = max(
                _host_breaker_until.get(host, 0.0),
                now + _HOST_BREAKER_SECONDS)
            return True
    return False


def _clear_host_timeouts(host):
    if not host:
        return
    with _lock:
        _host_timeout_failures.pop(host, None)
        _host_breaker_until.pop(host, None)


def _is_host_timeout_failure(exc):
    """Timeout-class transport failure attributable to the CDN
    host. PoolTimeout is our own shared-pool contention, not
    the host's fault, and must not trip its breaker."""
    httpx = audio_sources.httpx
    return isinstance(exc, httpx.TimeoutException) \
        and not isinstance(exc, httpx.PoolTimeout)


def schedule_download(url, digest, platform, song_id, quality,
                      title, artist, duration_ms, source_name,
                      priority=DOWNLOAD_PRIORITY_NORMAL,
                      background=True):
    """Queue a whole-song download into the local cache + NAS sync.

    priority orders the QUEUE only (see _PriorityExecutor): the
    address in hand already plays, so this never blocks playback
    -- it decides whose file lands first when workers are busy.
    Tier-upgrade downloads pass DOWNLOAD_PRIORITY_UPGRADE.
    background=True (the default, and what resolve passes for
    tap, prefetch, head and upgrade alike: the file serves a
    future switch/replay, never the stream already playing)
    rate-limits the transfer in aggregate and caps its segments
    so running downloads yield the pipe to the foreground
    stream (see BACKGROUND_DOWNLOAD_RATE_BYTES).
    background=False is the explicit opt-out for a caller that
    truly needs the file at full speed."""
    if not url or not url.startswith(("http://", "https://")):
        return False
    # The filename is the index key: a platform/quality/digest
    # outside the filename grammar lands a file _parse rejects --
    # never indexed, never served, never pruned (cap accounting
    # skips it too), yet synced to the NAS. Refuse up front.
    if platform not in ("wy", "qs", "tx", "kg", "kw", "mg") \
            or quality not in TOKEN_RANK \
            or not re.fullmatch(r"[0-9a-f]{16}", digest or ""):
        log.warning("song download refused bad identity "
                    "platform=%s quality=%s digest=%s",
                    platform, quality, digest)
        return False
    # Our own signed stream URL needs no re-download. Matched by
    # shape (cache path + parseable filename + sig/exp), not by
    # substring: an upstream CDN path merely containing
    # /v1/me/cache/ used to be refused forever.
    parts = urlsplit(url)
    if "/v1/me/cache/" in parts.path \
            and _parse(parts.path.rsplit("/", 1)[-1]) \
            and "sig=" in parts.query and "exp=" in parts.query:
        return False
    with _lock:
        retry_after = _download_failed.get(
            _download_key(digest, url), 0.0)
        if retry_after > time.monotonic():
            return False
    if _actual_already_on_disk(digest, url):
        return False
    if _host_breaker_open(_download_host(url)):
        # Host is timing out song after song (see the breaker
        # constants): queueing this only parks it ahead of
        # downloads other hosts could land. No backoff is
        # recorded against the song -- the next tap/prefetch
        # after the spell re-ensures it.
        _log_throttled(
            ("host-breaker", _download_host(url)),
            "song download host-breaker skip host=%s title=%s",
            _download_host(url), str(title or "")[:64])
        return False
    # No queue-full pre-check: _schedule evicts a queued download
    # to admit this newer one, dropping only when every pending
    # download is already running (or higher priority).
    return _schedule(_download, {
        "url": url, "digest": digest, "platform": platform,
        "song_id": song_id, "quality": quality, "title": title,
        "artist": artist, "duration_ms": duration_ms,
        "source_name": source_name, "_priority": priority,
        "_background": bool(background),
        "_queued_at": time.monotonic()},
        executor=_download_executor,
        max_pending=_MAX_PENDING_DOWNLOADS)


def _ext_for(url, content_type):
    suffix = urlsplit(url).path.rsplit(".", 1)[-1].lower() \
        if "." in urlsplit(url).path.rsplit("/", 1)[-1] else ""
    if suffix in AUDIO_EXTS:
        return suffix
    mime = (content_type or "").split(";")[0].strip().lower()
    return CTYPE_EXT.get(mime, "")


def _magic_ext(head):
    """Extension the file's own head bytes claim, or "". The URL
    suffix/content-type used to name the file unchecked: a .flac
    URL serving MP3 bytes landed as .flac and was then streamed
    as audio/flac, which the phone may refuse -- a cache hit
    worse than a miss. Content wins over the label."""
    head = bytes(head[:16])
    if head.startswith(b"fLaC"):
        return "flac"
    if head.startswith(b"ID3"):
        return "mp3"
    if len(head) >= 4 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0:
        # Frame sync: layer bits 00 is ADTS AAC, else MP3. The
        # bitrate/sample-rate fields must be sane too (the same
        # check probe_media's _audio_magic runs): a bare sync
        # labelled random binary / an error page "mp3", and the
        # landing then trusted that over the URL label.
        layer = (head[1] >> 1) & 0x03
        if layer == 0:
            # ADTS sync is 12 bits; an 11-bit sync with layer 00
            # is a reserved MP3 header, not AAC.
            return "aac" if head[1] & 0xF0 == 0xF0 else ""
        version = (head[1] >> 3) & 0x03
        bitrate = (head[2] >> 4) & 0x0F
        sample_rate = (head[2] >> 2) & 0x03
        # Bitrate index 0 is free-format MP3, still playable;
        # 15 and reserved version/sample-rate are not.
        if version == 1 or bitrate == 15 or sample_rate == 3:
            return ""
        return "mp3"
    if len(head) >= 8 and head[4:8] in (
            b"ftyp", b"free", b"skip", b"wide", b"mdat", b"moov",
            b"styp"):
        return "m4a"
    if head[:4] in (b"RIFF", b"RF64", b"BW64") \
            and head[8:12] == b"WAVE":
        return "wav"
    if head[:4] == b"FORM" and head[8:12] in (b"AIFF", b"AIFC"):
        return "aiff"
    if head.startswith((b"MAC ", b"APETAGEX")):
        return "ape"
    if head.startswith(b"ADIF"):
        return "aac"
    if head.startswith(bytes.fromhex(
            "3026b2758e66cf11a6d900aa0062ce6c")):
        return "wma"
    return ""


def _file_magic(part):
    """(ext, effective head) from the landed bytes themselves.

    _magic_ext on the first bytes alone mislabels two real
    shapes: an ID3v2-tagged FLAC read as "mp3" (landed at the
    320k tier, streamed as audio/mpeg), and an exotic container
    the probe's magic accepts (WavPack/DSD/AMR/MIDI/...)
    read as "" and then trusted the URL label -- a .flac URL
    serving WavPack landed as a flac-tier file the phone cannot
    play, winning every auto pick. Skip the ID3v2 tag (synchsafe
    size, optional footer) and judge the audio head behind it;
    "" means the bytes are no container the cache can serve,
    whatever the label claimed."""
    try:
        with open(part, "rb") as source:
            head = source.read(64)
            if head.startswith(b"ID3") and len(head) >= 10 \
                    and not any(byte & 0x80 for byte in head[6:10]):
                size = 0
                for byte in head[6:10]:
                    size = (size << 7) | (byte & 0x7F)
                offset = 10 + size + (10 if head[5] & 0x10 else 0)
                source.seek(offset)
                inner = source.read(64)
                if len(inner) >= 16:
                    return _magic_ext(inner), inner
                # The tag claims the whole file (declared size at
                # or past EOF, or a stub of audio behind it):
                # falling back to the ID3 head labelled a tag-only
                # file "mp3" and it landed, won picks and synced
                # to the NAS as a song with no audio in it.
                return "", head
            return _magic_ext(head), head
    except OSError:
        return "", b""


def _actual_duration_ms(part, ext, total):
    """Measured duration of the landed bytes, or 0 unknown.

    The sidecar used to copy the REQUEST duration, so a wrong
    take (production 光年之外: 217.5s 热爱版 filed under the
    235.5s studio digest, sidecar claiming 235505) passed every
    later duration check against its own lie. Parse the
    container header (FLAC STREAMINFO / MP4 mvhd / WAV fmt+data
    / AIFF COMM / MP3 frame walk / ADTS frame walk); unknown
    stays 0 and the caller falls back to the request value
    rather than inventing one."""
    try:
        with open(part, "rb") as source:
            head = source.read(64)
            offset = 0
            if head.startswith(b"ID3") and len(head) >= 10 \
                    and not any(b & 0x80 for b in head[6:10]):
                size = 0
                for byte in head[6:10]:
                    size = (size << 7) | (byte & 0x7F)
                offset = 10 + size + (10 if head[5] & 0x10 else 0)
            if ext == "flac":
                source.seek(offset)
                block = source.read(42)
                if block[:4] != b"fLaC" or len(block) < 42:
                    return 0
                info = block[8:42]
                rate = int.from_bytes(info[10:13], "big") >> 4
                samples = int.from_bytes(info[13:18], "big") \
                    & ((1 << 36) - 1)
                if rate and samples:
                    return int(samples * 1000 / rate)
                return 0
            if ext == "wav":
                source.seek(0)
                riff = source.read(12)
                if riff[:4] != b"RIFF" or riff[8:12] != b"WAVE":
                    return 0
                byte_rate = data_bytes = 0
                for _ in range(64):
                    header = source.read(8)
                    if len(header) < 8:
                        break
                    size = int.from_bytes(header[4:8], "little")
                    if header[:4] == b"fmt ":
                        fmt = source.read(min(size, 16))
                        if len(fmt) >= 12:
                            byte_rate = int.from_bytes(
                                fmt[8:12], "little")
                        source.seek(size - len(fmt)
                                    + (size & 1), 1)
                    elif header[:4] == b"data":
                        data_bytes = size
                        break
                    else:
                        source.seek(size + (size & 1), 1)
                if byte_rate and data_bytes:
                    return int(data_bytes * 1000 / byte_rate)
                return 0
            if ext == "aiff":
                source.seek(0)
                form = source.read(12)
                if form[:4] != b"FORM" \
                        or form[8:12] not in (b"AIFF", b"AIFC"):
                    return 0
                for _ in range(64):
                    header = source.read(8)
                    if len(header) < 8:
                        break
                    size = int.from_bytes(header[4:8], "big")
                    if header[:4] == b"COMM" and size >= 18:
                        comm = source.read(18)
                        frames = int.from_bytes(comm[2:6], "big")
                        # 80-bit IEEE extended sample rate.
                        exp = int.from_bytes(comm[6:8], "big") \
                            & 0x7FFF
                        mantissa = int.from_bytes(
                            comm[8:16], "big")
                        rate = mantissa * 2.0 ** (exp - 16383 - 63) \
                            if exp else 0
                        if rate and frames:
                            return int(frames * 1000 / rate)
                        return 0
                    source.seek(size + (size & 1), 1)
                return 0
            if ext == "m4a":
                def walk(start, end, depth):
                    pos = start
                    while pos + 8 <= end and depth < 6:
                        source.seek(pos)
                        header = source.read(8)
                        if len(header) < 8:
                            return 0
                        size = int.from_bytes(header[0:4], "big")
                        kind = header[4:8]
                        header_len = 8
                        if size == 1:
                            size = int.from_bytes(
                                source.read(8), "big")
                            header_len = 16
                        elif size == 0:
                            size = end - pos
                        if size < header_len:
                            return 0
                        if kind == b"mvhd":
                            body = source.read(
                                min(size - header_len, 32))
                            if len(body) < 20:
                                return 0
                            if body[0] == 1:
                                if len(body) < 32:
                                    return 0
                                scale = int.from_bytes(
                                    body[20:24], "big")
                                duration = int.from_bytes(
                                    body[24:32], "big")
                            else:
                                scale = int.from_bytes(
                                    body[12:16], "big")
                                duration = int.from_bytes(
                                    body[16:20], "big")
                            if scale and duration:
                                return int(duration * 1000 / scale)
                            return 0
                        if kind in (b"moov", b"trak", b"mdia"):
                            found = walk(pos + header_len,
                                         pos + size, depth + 1)
                            if found:
                                return found
                        pos += size
                    return 0
                return walk(0, total, 0)
            if ext == "mp3":
                return _mp3_duration_ms(source, offset, total)
            if ext == "aac":
                return _adts_duration_ms(source, offset, total)
    except (OSError, ValueError, OverflowError):
        return 0
    return 0


_MP3_BITRATES = {
    # Layer III only (the walk rejects other layers):
    # MPEG1, then MPEG2/2.5.
    (3, 1): (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160,
             192, 224, 256, 320),
    (2, 1): (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112,
             128, 144, 160),
    (0, 1): (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112,
             128, 144, 160),
}
_MP3_RATES = {3: (44100, 48000, 32000),
              2: (22050, 24000, 16000),
              0: (11025, 12000, 8000)}


def _mp3_duration_ms(source, offset, total):
    """Frame-walk duration: sum samples per frame. Bounded;
    a walk that loses sync returns 0 (unknown), never a guess
    from the first frame's bitrate (VBR lies)."""
    pos = offset
    samples = 0
    rate = 0
    frames = 0
    while pos + 4 <= total and frames < 200000:
        source.seek(pos)
        header = source.read(4)
        if len(header) < 4:
            break
        word = int.from_bytes(header, "big")
        if word >> 21 != 0x7FF:
            if frames:
                break
            # Hunt the first sync inside a small window (junk
            # prefix); past that the bytes are not plain MP3.
            if pos - offset > 65536:
                return 0
            pos += 1
            continue
        version = (word >> 19) & 3
        layer = (word >> 17) & 3
        bitrate_index = (word >> 12) & 15
        rate_index = (word >> 10) & 3
        padding = (word >> 9) & 1
        if version == 1 or layer != 1 or bitrate_index in (0, 15) \
                or rate_index == 3:
            if frames:
                break
            pos += 1
            continue
        # layer bits 01 = Layer III (checked above).
        table = _MP3_BITRATES.get((version, 1))
        if table is None:
            return 0
        bitrate = table[bitrate_index] * 1000
        frame_rate = _MP3_RATES[version][rate_index]
        if not rate:
            rate = frame_rate
        elif frame_rate != rate:
            break
        frame_samples = 1152 if version == 3 else 576
        frame_len = (144 if version == 3 else 72) * bitrate \
            // frame_rate + padding
        if frame_len < 4:
            break
        samples += frame_samples
        frames += 1
        pos += frame_len
    if rate and frames >= 10 and pos >= total - 4096:
        return int(samples * 1000 / rate)
    return 0


_ADTS_RATES = (96000, 88200, 64000, 48000, 44100, 32000,
               24000, 22050, 16000, 12000, 11025, 8000, 7350)


def _adts_duration_ms(source, offset, total):
    pos = offset
    samples = 0
    rate = 0
    frames = 0
    while pos + 7 <= total and frames < 400000:
        source.seek(pos)
        header = source.read(7)
        if len(header) < 7 or header[0] != 0xFF \
                or header[1] & 0xF0 != 0xF0:
            break
        rate_index = (header[2] >> 2) & 15
        if rate_index >= len(_ADTS_RATES):
            break
        frame_rate = _ADTS_RATES[rate_index]
        if not rate:
            rate = frame_rate
        elif frame_rate != rate:
            break
        frame_len = ((header[3] & 3) << 11) \
            | (header[4] << 3) | (header[5] >> 5)
        if frame_len < 7:
            break
        blocks = (header[6] & 3) + 1
        samples += 1024 * blocks
        frames += 1
        pos += frame_len
    if rate and frames >= 10 and pos >= total - 4096:
        return int(samples * 1000 / rate)
    return 0


def _flac_bits_per_sample(head):
    # One STREAMINFO parser for probe and landing alike
    # (audio_sources.flac_bits_per_sample).
    return audio_sources.flac_bits_per_sample(head)


def _actual_quality(claimed, ext, head, total, duration_ms):
    """Tier the landed bytes actually are, not the tier the
    source claimed. A "flac" address serving 128k MP3 bytes
    used to land as a flac file: auto then served it as the
    best tier forever and no upgrade ever re-raced. Container
    decides lossless vs lossy; measured bitrate (size/duration)
    decides the lossy tier; FLAC STREAMINFO decides 24-bit.
    Unknown duration keeps the claimed lossy tier but still
    caps a lossy container below lossless."""
    if ext in ("flac", "wav", "aiff", "ape"):
        # 24-bit WAV demoted to plain flac here while the probe
        # classified the same bytes flac24bit: an explicit
        # flac24bit request then re-raced the upgrade spell for
        # a tier already on disk, forever.
        if ext == "flac" and _flac_bits_per_sample(head) > 16:
            return "flac24bit"
        if ext in ("wav", "aiff") \
                and audio_sources._pcm_bits_per_sample(head) > 16:
            return "flac24bit"
        return "flac"
    # Lossy container (mp3/aac/m4a/wma) -- except m4a, which
    # also carries ALAC: a measured bitrate far above AAC's
    # ceiling is lossless bytes landing as 320k (and then
    # re-raced for a flac that was already on disk).
    if duration_ms and duration_ms > 0:
        bitrate = total * 8 / (duration_ms / 1000)
        if ext == "m4a" and bitrate >= 500_000:
            return "flac"
        # Thresholds sit between tiers with room for VBR and
        # duration-metadata jitter: a true 320k file measures
        # ~310-330k, a 192k file must not pass as 320k.
        return "320k" if bitrate >= 240_000 else "128k"
    if claimed in ("flac", "flac24bit"):
        return "320k"
    return claimed if claimed in TOKEN_RANK else "128k"


def _sidecar_data(path):
    try:
        data = json.loads(path.with_suffix(".json").read_text(
            encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _duration_compatible(path, duration_ms):
    """Sidecar duration vs a request's: unknown on either side is
    compatible; a far-off duration is a different take that
    happens to share an ID/title, not metadata jitter."""
    if not duration_ms:
        return True
    raw = _sidecar_data(path).get("duration_ms")
    if isinstance(raw, bool):
        return True
    try:
        known = float(raw or 0)
    except (TypeError, ValueError):
        return True
    if known != known or known in (float("inf"), float("-inf")):
        return True
    return not known or abs(known - duration_ms) <= 15000


def _same_id_entries(local, platform, safe_id):
    """Local index entries for one platform track ID, any digest.
    The same recording carries two identity digests when it is
    queued once as the official catalog track and once as a
    source-only track whose metadata splits the identity key
    (artist missing on one side, title variant): each digest
    then downloaded and archived its own copy. Platform+ID is a
    stronger identity than the title/artist key -- the winning
    source was asked for exactly that track -- so same-ID files
    alias across digests instead of duplicating."""
    found = []
    for entries in list(_index_for(local).values()):
        for info in list(entries):
            if info["platform"] != platform \
                    or info["song_id"] != safe_id \
                    or info["ext"] not in PLAYABLE_EXTS:
                continue
            result = _candidate_stat(info)
            if result is None:
                continue
            found.append({**info, "size": result.st_size})
    return found


def _link_alias_local(info, target_filename):
    """Hardlink info's local file under target_filename; True when
    the alias name now holds the bytes. Never overwrites an
    existing different file (a real low-tier copy under the
    claimed name must not be replaced by high-tier bytes wearing
    its name/ext)."""
    local = _local_dir()
    target = local / target_filename
    if target_filename == info["filename"]:
        return True
    target_stat = _regular_file_stat(target)
    if target_stat is not None and target_stat.st_size > 0:
        if _same_file_verified(info["path"], target):
            _index_add(local, target_filename)
            schedule_sync(target_filename)
            return True
        return False
    if target_stat is None and os.path.lexists(target):
        return False
    try:
        os.link(info["path"], target)
    except OSError:
        return False
    _ensure_sidecar(info["path"], target)
    _index_add(local, target_filename)
    schedule_sync(target_filename)
    return True


class _DownloadFail(Exception):
    """A download failure with its log reason (see _download.fail)."""

    def __init__(self, reason, backoff=True):
        super().__init__(reason)
        self.reason = reason
        self.backoff = backoff


class _SegmentFallback(Exception):
    """Segmented download cannot proceed; retry single-stream."""


def _parse_content_range(value):
    match = re.fullmatch(r"bytes (\d{1,19})-(\d{1,19})/(\d{1,19}|\*)",
                         (value or "").strip())
    if not match:
        return None
    total = None if match.group(3) == "*" else int(match.group(3))
    return int(match.group(1)), int(match.group(2)), total


def _download_segment_count(remainder, cap=None):
    """Parallel segments for the bytes left after the head:
    ~DOWNLOAD_SEGMENT_TARGET_BYTES each, 2..DOWNLOAD_SEGMENTS
    (see the constants for the bench numbers). cap lowers the
    ceiling (background downloads, reset retry) without ever
    dropping below the 2-segment floor."""
    count = -(-remainder // DOWNLOAD_SEGMENT_TARGET_BYTES)
    ceiling = DOWNLOAD_SEGMENTS if cap is None else max(
        2, min(DOWNLOAD_SEGMENTS, cap))
    return max(2, min(ceiling, count))


class _RateLimiter:
    """Aggregate token bucket shared by every background
    download (see BACKGROUND_DOWNLOAD_RATE_BYTES), with a
    weighted split between download classes.

    Classes: "next" (tap/next-track window) is guaranteed
    BACKGROUND_NEXT_TRACK_RATE_BYTES of the aggregate while
    classes are backlogged, "head" (playlist/catalog preheat)
    BACKGROUND_HEAD_RATE_BYTES, "upgrade" (tier-upgrade, a
    playable copy already exists) the remainder. Any class
    alone borrows the whole allowance. Fairness is
    deficit-style on bytes served per class weight, reset when
    the limiter drains, so a long upgrade cannot bank priority
    over a next-track download that arrives later.

    Tokens may go negative (debt bounded by chunks in flight):
    a chunk is granted once the bucket is back to >= 0 and the
    class is not ahead of its weighted share. A one-second
    burst allowance keeps a small file's landing off the
    limiter entirely; the sustained rate is what yields.
    Waiters poll in <=0.25s slices so abort/shutdown interrupt
    a wait instead of waiting out a long reservation."""

    def __init__(self, now=time.monotonic, sleep=time.sleep,
                 burst_seconds=1.0):
        self._lock = threading.Lock()
        self._now = now
        self._sleep = sleep
        self._burst_seconds = burst_seconds
        self._tokens = None      # None until first acquire
        self._last_refill = 0.0
        self._served = {}        # class -> bytes granted
        self._waiters = {}       # class -> waiting threads

    def acquire(self, nbytes, abort=None, rate=None,
                download_class="next"):
        if rate is None:
            rate = BACKGROUND_DOWNLOAD_RATE_BYTES
        if rate <= 0 or nbytes <= 0:
            return
        cls = download_class if download_class in (
            "next", "head", "upgrade") else "next"
        # Weights are the guaranteed shares at the production
        # aggregate (next 1.2 / head 0.5 / upgrade remainder of
        # 2.0 MiB/s); scale with an overridden rate (tests).
        share_next = rate * BACKGROUND_NEXT_TRACK_RATE_BYTES \
            / BACKGROUND_DOWNLOAD_RATE_BYTES
        share_head = rate * BACKGROUND_HEAD_RATE_BYTES \
            / BACKGROUND_DOWNLOAD_RATE_BYTES
        weights = {"next": share_next, "head": share_head,
                   "upgrade": max(1.0, rate - share_next
                                  - share_head)}
        burst = rate * self._burst_seconds
        with self._lock:
            if not any(self._waiters.values()):
                self._served = {}
            elif cls not in self._served and any(
                    self._served.get(c, 0) > 0
                    for c in weights if c != cls):
                # A class arriving mid-stream starts even with
                # the incumbents, not behind their whole
                # history: otherwise an upgrade that ran alone
                # for a minute would monopolize the bucket
                # catching a next-track download up to its
                # served total.
                self._served[cls] = max(
                    self._served.get(c, 0) / weights[c]
                    for c in weights if c != cls) * weights[cls]
            self._waiters[cls] = self._waiters.get(cls, 0) + 1
            if self._tokens is None:
                self._tokens = burst
                self._last_refill = self._now()
        try:
            while True:
                with self._lock:
                    now = self._now()
                    if now > self._last_refill:
                        self._tokens = min(
                            burst, self._tokens
                            + (now - self._last_refill) * rate)
                        self._last_refill = now
                    ahead = any(
                        self._waiters.get(c, 0) > 0
                        and self._served.get(cls, 0) / weights[cls]
                        > self._served.get(c, 0) / weights[c]
                        + nbytes / weights[cls]
                        for c in weights if c != cls)
                    if self._tokens >= 0 and not ahead:
                        self._tokens -= nbytes
                        self._served[cls] = \
                            self._served.get(cls, 0) + nbytes
                        if len(self._served) >= 2 and min(
                                self._served.values()) \
                                > 64 * 1024 * 1024:
                            # Keep the fairness counters bounded
                            # on a never-draining limiter.
                            base = min(
                                self._served[c] / weights[c]
                                for c in self._served)
                            for c in self._served:
                                self._served[c] -= base * weights[c]
                        return
                    wait = (-self._tokens / rate
                            if self._tokens < 0 else 0.02)
                if abort is not None and abort.is_set():
                    raise _SegmentFallback("aborted")
                if _shutdown.is_set():
                    raise _DownloadFail("shutdown")
                self._sleep(min(max(wait, 0.001), 0.25))
        finally:
            with self._lock:
                self._waiters[cls] -= 1


def _meta_priority(meta):
    try:
        return float(meta.get("_priority",
                              DOWNLOAD_PRIORITY_NORMAL))
    except (TypeError, ValueError):
        return DOWNLOAD_PRIORITY_NORMAL


def _download_class(meta):
    priority = _meta_priority(meta)
    if priority >= DOWNLOAD_PRIORITY_UPGRADE:
        return "upgrade"
    if priority >= DOWNLOAD_PRIORITY_HEAD:
        return "head"
    return "next"


_background_download_limiter = _RateLimiter()


def _playable_copy_on_disk(digest):
    """A 320k-or-better copy already serves this song (local, or
    NAS via the already-built index -- never a cold NAS listdir
    from a download worker)."""
    try:
        if _local_readable() and _indexed_pick(
                _local_dir(), digest, "320k",
                exact_or_better=True) is not None:
            return True
    except Exception:
        pass
    nas = _nas_dir()
    if nas is None:
        return False
    with _lock:
        indexed = str(nas) in _index
    if not indexed:
        return False
    try:
        return _indexed_pick(nas, digest, "320k",
                             exact_or_better=True) is not None
    except Exception:
        return False


def _fetch_song_file(meta, part, started, title,
                     segment_cap=None):
    """Fetch the whole song into part; returns fetch facts.

    First request asks for a Range head: a 206 reveals the total
    size, so a file at/above DOWNLOAD_SEGMENT_MIN_BYTES
    continues as parallel Range segments (per-connection CDN
    throttling is the slow-download root cause; see
    DOWNLOAD_SEGMENTS), a smaller file finishes from the head
    plus one sequential range, and a 200 (Range
    ignored) streams whole exactly as before. Any segment
    refusal/shortfall falls back to one single-stream retry --
    never to a failure the old code would not have had.
    segment_cap lowers the segment ceiling (the reset retry
    stays segmented at fewer connections; see
    _DOWNLOAD_RESET_RETRY_SEGMENTS). A background meta (every
    scheduled download: tap/prefetch/head/upgrade) is
    additionally rate-limited in aggregate and segment-capped
    so it yields to the foreground stream
    (BACKGROUND_DOWNLOAD_RATE_BYTES).
    Raises _DownloadFail for definitive failures; transport
    errors propagate to _download's generic handler."""
    background = bool(meta.get("_background"))
    caps = [cap for cap in (segment_cap,
                            BACKGROUND_DOWNLOAD_SEGMENTS
                            if background else None)
            if cap is not None]
    effective_segment_cap = min(caps) if caps else None
    # Reset retry (segment_cap set): the min-rate clock
    # restarts with the retry -- received counts from zero
    # again, so measuring it against the first try's start
    # would trip download-too-slow on a healthy retry. The
    # deadline clock (`started`) does not restart.
    state = {"received": 0,
             "rate_origin": (time.monotonic()
                             if segment_cap is not None
                             else started),
             "host": urlsplit(meta["url"]).hostname or "-"}
    # Per-thread host: segment threads share `state`, and
    # open_response writing state["host"] raced across them --
    # a timeout on one segment's redirect target could be
    # charged to another segment's host, opening the breaker
    # for an innocent CDN. The landing host reported is the
    # main thread's.
    host_local = threading.local()
    host_local.host = state["host"]
    received_lock = threading.Lock()
    head = bytearray()
    digest = hashlib.sha256()
    upgrade_size_checked = []

    def check_upgrade_size(total):
        """Skip an oversized tier-upgrade download when a
        playable copy already exists (see
        _UPGRADE_DOWNLOAD_MAX_BYTES). Judged once, the first
        time the size is known (declared total, or bytes
        received crossing the cap on an undeclared stream);
        normal-priority first-play downloads never skip."""
        if upgrade_size_checked or not total \
                or total <= _UPGRADE_DOWNLOAD_MAX_BYTES:
            return
        upgrade_size_checked.append(True)
        priority = _meta_priority(meta)
        if priority < DOWNLOAD_PRIORITY_UPGRADE:
            return
        if _playable_copy_on_disk(meta.get("digest", "")):
            raise _DownloadFail("upgrade-too-large",
                                backoff=False)

    def check_limits():
        if _shutdown.is_set():
            raise _DownloadFail("shutdown")
        elapsed = time.monotonic() - started
        if elapsed > DOWNLOAD_DEADLINE_SECONDS:
            raise _DownloadFail("download-deadline")
        if state["received"] > MAX_SONG_BYTES:
            raise _DownloadFail("too-large")
        check_upgrade_size(state["received"])
        rate_elapsed = time.monotonic() - state["rate_origin"]
        if rate_elapsed > DOWNLOAD_MIN_RATE_GRACE_SECONDS \
                and state["received"] / rate_elapsed \
                < DOWNLOAD_MIN_RATE_BYTES:
            # Drip-feed: at this rate the song lands long after
            # anyone wants it, pinning a download worker meanwhile.
            raise _DownloadFail("download-too-slow")

    def close_ctx(ctx):
        # Closing a partially-read response can itself raise
        # (httpx decoding an unread gzip body on close): that
        # must never mask the _SegmentFallback/_DownloadFail
        # already in flight, or an encoded-range refusal became
        # a hard DecodingError failure with backoff instead of
        # the single-stream fallback.
        try:
            ctx.__exit__(None, None, None)
        except Exception:
            pass

    def open_response(url, range_value):
        current = url
        for _ in range(4):
            if time.monotonic() - started \
                    > DOWNLOAD_DEADLINE_SECONDS:
                # Deadline checked only per body chunk used to let
                # a redirect chain pin a worker well past it.
                raise _DownloadFail("download-deadline")
            # Record the hop's host BEFORE the request: a timeout
            # on the redirect target used to be charged to the
            # redirector host in meta["url"], opening the breaker
            # for an innocent shared api host while the dead CDN
            # kept re-paying timeouts via other redirectors.
            host_local.host = urlsplit(current).hostname or "-"
            client = audio_sources._probe_http_client()
            ctx = client.stream(
                "GET", current,
                headers=audio_sources._probe_headers(
                    {"User-Agent": "Mozilla/5.0"},
                    {"Range": range_value} if range_value else None),
                timeout=audio_sources.httpx.Timeout(
                    connect=DOWNLOAD_CONNECT_TIMEOUT_SECONDS,
                    read=DOWNLOAD_READ_TIMEOUT_SECONDS,
                    write=DOWNLOAD_READ_TIMEOUT_SECONDS,
                    pool=DOWNLOAD_POOL_TIMEOUT_SECONDS))
            try:
                response = ctx.__enter__()
            except Exception as exc:
                exc._song_host = host_local.host
                raise
            if 300 <= response.status_code < 400:
                location = response.headers.get("location")
                close_ctx(ctx)
                if not location:
                    raise _DownloadFail("redirect-without-location")
                current = audio_sources.validate_public_url(
                    urljoin(current, location))
                continue
            if response.status_code not in (200, 206):
                status = response.status_code
                close_ctx(ctx)
                raise _DownloadFail(f"http-{status}")
            host_local.host = urlsplit(current).hostname or "-"
            if threading.current_thread() is threading.main_thread() \
                    or not hasattr(host_local, "segment"):
                state["host"] = host_local.host
            return ctx, response, current
        raise _DownloadFail("too-many-redirects")

    def read_into(response, sink, expected, capture_head,
                  abort=None, hash_body=True):
        count = 0
        try:
            return _read_into(response, sink, expected,
                              capture_head, abort, hash_body)
        except Exception as exc:
            if not hasattr(exc, "_song_host"):
                exc._song_host = getattr(
                    host_local, "host", state["host"])
            raise

    def _read_into(response, sink, expected, capture_head,
                   abort=None, hash_body=True):
        count = 0
        for chunk in response.iter_bytes(256 * 1024):
            if abort is not None and abort.is_set():
                raise _SegmentFallback("aborted")
            if capture_head and len(head) < 64:
                head.extend(chunk[:64 - len(head)])
                if len(head) >= 16 and not \
                        audio_sources._audio_magic(bytes(head[:16])):
                    # A .flac URL serving an HTML/JSON error page
                    # must not enter the archive as a song.
                    raise _DownloadFail("not-audio-magic")
            count += len(chunk)
            if expected is not None and count > expected:
                raise _SegmentFallback("segment-overlong")
            with received_lock:
                state["received"] += len(chunk)
            if background:
                # Yield the pipe to the foreground stream:
                # every background byte (head, segment,
                # single-stream fallback, reset retry) books
                # against the one aggregate allowance before
                # the next chunk is pulled.
                _background_download_limiter.acquire(
                    len(chunk), abort=abort,
                    download_class=_download_class(meta))
            check_limits()
            if hash_body:
                digest.update(chunk)
            sink.write(chunk)
        if expected is not None and count != expected:
            raise _SegmentFallback(
                f"segment-short {count}/{expected}")
        return count

    def single_from(ctx, response, current):
        """Whole-file stream from an already-open 200 response."""
        declared = response.headers.get("content-length") or ""
        if declared.isdigit() and int(declared) > MAX_SONG_BYTES:
            close_ctx(ctx)
            raise _DownloadFail("too-large")
        if declared.isdigit():
            try:
                check_upgrade_size(int(declared))
            except _DownloadFail:
                close_ctx(ctx)
                raise
        try:
            with open(part, "wb") as sink:
                total = read_into(response, sink, None, True)
        finally:
            close_ctx(ctx)
        return {
            "total": total,
            "ext": _ext_for(current,
                            response.headers.get("content-type")),
            "declared": declared,
            "content_encoding": (
                response.headers.get("content-encoding") or ""
            ).strip().lower(),
            "head": bytes(head), "sha256": digest.hexdigest(),
            "segments": 1, "host": state["host"],
        }

    def segmented(ctx, response, current, first_range):
        start, end, total = first_range
        if start != 0 or total is None or end >= total:
            raise _SegmentFallback("bad-first-range")
        encoding = (response.headers.get("content-encoding")
                    or "").strip().lower()
        if encoding not in ("", "identity"):
            # Ranges address compressed bytes; iter_bytes yields
            # decompressed ones. Offsets would not line up.
            raise _SegmentFallback("encoded-range")
        if total > MAX_SONG_BYTES:
            raise _DownloadFail("too-large")
        try:
            check_upgrade_size(total)
        except _DownloadFail:
            close_ctx(ctx)
            raise
        ext = _ext_for(current, response.headers.get("content-type"))
        first_len = end + 1
        if end == total - 1:
            # Whole file inside the head range.
            try:
                with open(part, "wb") as sink:
                    read_into(response, sink, total, True)
            finally:
                close_ctx(ctx)
            return {"total": total, "ext": ext,
                    "declared": str(total),
                    "content_encoding": encoding,
                    "head": bytes(head),
                    "sha256": digest.hexdigest(),
                    "segments": 1, "host": state["host"]}
        if total < DOWNLOAD_SEGMENT_MIN_BYTES:
            # Small file: head + one sequential range for the rest.
            try:
                with open(part, "wb") as sink:
                    read_into(response, sink, first_len, True)
            finally:
                close_ctx(ctx)
            try:
                ctx2, response2, _ = open_response(
                    current, f"bytes={first_len}-")
            except _DownloadFail as exc:
                # Same fallback as a refused segment: a CDN
                # that served the head Range but refuses the
                # rest (403/429/...) must not fail a download
                # the plain GET would have landed. This path
                # used to raise http-* straight out -- every
                # sub-threshold file on such a CDN hard-failed
                # instead of falling back single-stream.
                if exc.reason.startswith("http-") or exc.reason in (
                        "redirect-without-location",
                        "too-many-redirects"):
                    raise _SegmentFallback(exc.reason)
                raise
            try:
                if response2.status_code != 206 or \
                        _parse_content_range(response2.headers.get(
                            "content-range")) != (
                                first_len, total - 1, total):
                    raise _SegmentFallback("rest-range-mismatch")
                rest_encoding = (
                    response2.headers.get("content-encoding")
                    or "").strip().lower()
                if rest_encoding not in ("", "identity"):
                    # Same rule as the head/parallel segments,
                    # which this branch missed: ranges address
                    # compressed bytes, iter_bytes yields
                    # decompressed ones, and an exact-length
                    # coincidence would splice wrong bytes in.
                    raise _SegmentFallback("encoded-range")
                with open(part, "ab") as sink:
                    read_into(response2, sink, total - first_len,
                              False)
            finally:
                close_ctx(ctx2)
            return {"total": total, "ext": ext,
                    "declared": str(total),
                    "content_encoding": encoding,
                    "head": bytes(head),
                    "sha256": digest.hexdigest(),
                    "segments": 1, "host": state["host"]}
        # Parallel segments for the remainder. The head bytes
        # are already in hand; split what is left into
        # _download_segment_count parts, this thread takes one,
        # spawned threads take the rest -- that many
        # connections total.
        with open(part, "wb") as sink:
            sink.truncate(total)
        try:
            with open(part, "r+b") as sink:
                read_into(response, sink, first_len, True,
                          hash_body=False)
        finally:
            close_ctx(ctx)
        segment_count = _download_segment_count(
            total - first_len, cap=effective_segment_cap)
        bounds = [first_len + (total - first_len) * i
                  // segment_count
                  for i in range(segment_count + 1)]
        parts = [(bounds[i], bounds[i + 1] - 1)
                 for i in range(segment_count)
                 if bounds[i + 1] > bounds[i]]
        abort = threading.Event()
        errors = []

        def segment(seg_start, seg_end, spawned=False):
            if spawned:
                host_local.segment = True
            host_local.host = state["host"]
            while not _download_segment_slots.acquire(timeout=0.5):
                if abort.is_set():
                    return
                if _shutdown.is_set():
                    errors.append(_DownloadFail("shutdown"))
                    abort.set()
                    return
                if time.monotonic() - started \
                        > DOWNLOAD_DEADLINE_SECONDS:
                    errors.append(
                        _DownloadFail("download-deadline"))
                    abort.set()
                    return
            try:
                seg_ctx, seg_response, _ = open_response(
                    current, f"bytes={seg_start}-{seg_end}")
                try:
                    if seg_response.status_code != 206:
                        raise _SegmentFallback(
                            f"segment-http-{seg_response.status_code}")
                    if _parse_content_range(
                            seg_response.headers.get(
                                "content-range")) != (
                                    seg_start, seg_end, total):
                        raise _SegmentFallback(
                            "segment-range-mismatch")
                    seg_encoding = (
                        seg_response.headers.get("content-encoding")
                        or "").strip().lower()
                    if seg_encoding not in ("", "identity"):
                        raise _SegmentFallback("encoded-range")
                    with open(part, "r+b") as sink:
                        sink.seek(seg_start)
                        read_into(seg_response, sink,
                                  seg_end - seg_start + 1, False,
                                  abort=abort, hash_body=False)
                finally:
                    close_ctx(seg_ctx)
            except BaseException as exc:  # judged by the caller
                # A segment refused over HTTP (403/429 concurrency
                # limits, redirect games) is exactly the fallback
                # case; deadline/shutdown stay fatal.
                if isinstance(exc, _DownloadFail) and (
                        exc.reason.startswith("http-")
                        or exc.reason in (
                            "redirect-without-location",
                            "too-many-redirects")):
                    exc = _SegmentFallback(exc.reason)
                errors.append(exc)
                abort.set()
            finally:
                _download_segment_slots.release()

        threads = [threading.Thread(
            target=segment, args=(*part_range, True), daemon=True,
            name="song-download-segment")
            for part_range in parts[1:]]
        for thread in threads:
            thread.start()
        segment(*parts[0])
        # Monitor while segments run: a drip segment must hit the
        # same deadline/min-rate/shutdown rules as single-stream,
        # not pin the worker until its read timeout.
        fatal = None
        while any(thread.is_alive() for thread in threads):
            try:
                check_limits()
            except _DownloadFail as exc:
                fatal = exc
                abort.set()
                break
            for thread in threads:
                thread.join(timeout=0.2)
        for thread in threads:
            thread.join()
        if fatal is not None:
            raise fatal
        for error in errors:
            if isinstance(error, _DownloadFail):
                raise error
        for error in errors:
            if isinstance(
                    error, audio_sources.httpx.TransportError):
                # A segment that timed out / could not connect
                # proved the HOST is stalling, not that it
                # refuses concurrency. The old code wrapped
                # every segment error in _SegmentFallback, so a
                # 30s read-timeout stall was followed by a full
                # single-stream retry against the same dead
                # host -- another 30s with the worker pinned
                # (production ms=30008 failures queueing the
                # next track behind them). Refusals/shortfalls
                # below still fall back; transport failures
                # fail fast into the per-url backoff and the
                # per-host breaker, and a later race can win a
                # different source/host.
                raise error
        for error in errors:
            if isinstance(error, (OSError,
                                  audio_sources.ScriptError)):
                # Local IO failure (ENOSPC writing a segment) or
                # a redirect target validation refused: neither
                # is a CDN concurrency refusal, and the old
                # wrap-everything fallback re-downloaded the
                # whole song single-stream into the same full
                # disk / same refused redirect before failing.
                raise error
        if errors:
            raise _SegmentFallback(
                f"{type(errors[0]).__name__}:{errors[0]}"[:96])
        if state["received"] != total:
            raise _SegmentFallback(
                f"received {state['received']}/{total}")
        file_digest = hashlib.sha256()
        with open(part, "rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                file_digest.update(chunk)
        return {"total": total, "ext": ext, "declared": str(total),
                "content_encoding": encoding, "head": bytes(head),
                "sha256": file_digest.hexdigest(),
                "segments": len(parts), "host": state["host"]}

    current = audio_sources.validate_public_url(meta["url"])
    try:
        try:
            ctx, response, current = open_response(
                current, f"bytes=0-{DOWNLOAD_FIRST_RANGE_BYTES - 1}")
        except _DownloadFail as exc:
            # Some CDNs refuse Range outright (403/405/416): the
            # plain GET the old code sent may still work.
            if exc.reason not in ("http-403", "http-405", "http-416"):
                raise
            raise _SegmentFallback(exc.reason)
        if response.status_code == 200:
            return single_from(ctx, response, current)
        first_range = _parse_content_range(
            response.headers.get("content-range"))
        if first_range is None:
            close_ctx(ctx)
            raise _SegmentFallback("no-content-range")
        try:
            return segmented(ctx, response, current, first_range)
        except BaseException:
            # segmented() closes the head response on its normal
            # paths but not on early raises (bad range, encoded,
            # too-large); close_ctx suppresses double-close noise.
            close_ctx(ctx)
            raise
    except _SegmentFallback as exc:
        log.info("song download segment fallback title=%s "
                 "reason=%s host=%s", title, exc, state["host"])
        head.clear()
        digest = hashlib.sha256()
        with received_lock:
            state["received"] = 0
        state["rate_origin"] = time.monotonic()
        ctx, response, current = open_response(
            audio_sources.validate_public_url(meta["url"]), None)
        if response.status_code == 206:
            # Some CDNs answer a plain GET with a whole-file
            # 206 (bytes 0-N/N): that IS the whole song, and
            # refusing it failed the download with backoff
            # after the Range try already proved the address.
            whole = _parse_content_range(
                response.headers.get("content-range"))
            if whole is None or whole[0] != 0 \
                    or whole[2] is None or whole[1] != whole[2] - 1:
                close_ctx(ctx)
                raise _DownloadFail("http-206-partial")
        elif response.status_code != 200:
            close_ctx(ctx)
            raise _DownloadFail(
                f"http-{response.status_code}")
        return single_from(ctx, response, current)


def _safe_song_id(raw):
    """Filename-safe song id, collision-free under sanitizing.

    Plain sanitizing mapped distinct ids onto one filename stem
    ("a/b" and "a_b", or two long ids sharing an 80-char prefix):
    the second song then aliased/served the first song's file
    under its own digest. An id that survives sanitizing whole
    keeps its readable form (the common catalog ids); a changed
    one carries a hash of the original so distinct ids stay
    distinct files. Same-id alias matching computes the same
    form on both sides, so aliasing still works."""
    text = str(raw or "song")
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "_", text)
    if cleaned == text and len(cleaned) <= 80:
        return cleaned
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]
    return f"{cleaned[:71]}_{digest}"


def _download(meta):
    """Download one song into the local cache. Every exit is
    logged: landed (title/bytes/ms) or failed (title/reason), so
    prefetch-done -> file-landed is traceable in production logs.
    Failures back off per (digest, url) in schedule_download."""
    started = time.monotonic()
    wall_started = time.time()
    title = str(meta.get("title") or "")[:64]

    def fail(reason, backoff=True, backoff_seconds=None):
        if backoff:
            with _lock:
                key = _download_key(meta["digest"], meta["url"])
                _download_failed.pop(key, None)
                if len(_download_failed) >= 500:
                    _download_failed.pop(
                        next(iter(_download_failed)), None)
                _download_failed[key] = (
                    time.monotonic() + (
                        _DOWNLOAD_BACKOFF_SECONDS
                        if backoff_seconds is None
                        else backoff_seconds))
        # ms is worker time only; queue_ms is the wait before a
        # worker picked it up. The old log had only ms, so a file
        # landing late could not be split into queue vs transfer
        # (production 2026-12-20 slow-flac question).
        queued_at = meta.get("_queued_at") or started
        log.warning("song download failed title=%s reason=%s ms=%d "
                    "queue_ms=%d", title, reason,
                    int((time.monotonic() - started) * 1000),
                    max(0, int((started - queued_at) * 1000)))
        return False

    local = _local_dir()
    # Existing-file checks need only readability: a read-only
    # local dir holding the song used to fail every re-ensure
    # download instead of healing the NAS sync from the copy
    # already on disk.
    # Index pick, not a listdir scan per download.
    existing = _indexed_pick(local, meta["digest"], meta["quality"],
                             exact_or_better=True) \
        if _local_readable() else None
    if existing:
        # Already cached at this quality or better. Still ensure
        # the NAS copy: the sync that should have followed the
        # original download may have failed silently, and this
        # re-ensure was the one path that could heal it.
        schedule_sync(existing["filename"])
        return True
    actual = _download_actual_quality(meta["digest"], meta["url"])
    if actual is not None and _local_readable():
        landed = _indexed_pick(local, meta["digest"], actual,
                               exact_or_better=True)
        if landed:
            # This URL already landed at its measured tier;
            # fetching it again lands the same bytes.
            schedule_sync(landed["filename"])
            return True
    if not _ready(local):
        # The address is fine; the disk is not. Backing the URL
        # off for 600s meant a transient mount/permission spell
        # kept the song uncached long after the dir recovered
        # (same reasoning as the disk-full path below).
        return fail("local-dir-not-ready", backoff=False)
    safe_id = _safe_song_id(meta["song_id"])
    # A missing ID falls back to the literal "song" (resolve
    # passes that when the winner carried no ID): same-ID
    # aliasing on it would file one song's bytes under another
    # song's digest whenever durations happened to be close.
    has_id = str(meta.get("song_id") or "").strip() \
        not in ("", "song")
    # Same platform track ID already on disk under another
    # identity digest (official vs source-only queueing): alias
    # it to this digest instead of downloading a second copy.
    same_id = [entry for entry in _same_id_entries(
        local, meta["platform"], safe_id)
        if has_id and entry["digest"] != meta["digest"]
        and TOKEN_RANK.get(entry["quality"], -1)
        >= TOKEN_RANK.get(meta["quality"], 0)
        and _duration_compatible(entry["path"], meta["duration_ms"])]
    if same_id:
        same_id.sort(key=lambda e: QUALITY_RANK.get(e["quality"], 9))
        candidate = same_id[0]
        alias_name = (f"{meta['platform']}_{safe_id}_"
                      f"{candidate['quality']}_{meta['digest']}."
                      f"{candidate['ext']}")
        if _link_alias_local(candidate, alias_name):
            log.info("song download same-id alias title=%s "
                     "from=%s to=%s", title,
                     candidate["filename"], alias_name)
            schedule_sync(candidate["filename"])
            return True
    if _host_breaker_open(_download_host(meta["url"])):
        # Queued before the breaker opened (schedule_download
        # refuses new ones): fail fast at pickup instead of
        # re-paying the host's timeout with a worker the next
        # track's download is queued behind. No per-url
        # backoff -- the song is not at fault.
        return fail("host-breaker", backoff=False)
    # Prune BEFORE writing when free space is tight: prune only
    # ran after a landing, so a disk filled by the cache itself
    # made every download fail ENOSPC, nothing ever landed, and
    # prune never ran again -- a chicken-and-egg full disk.
    try:
        free = shutil.disk_usage(local).free
    except OSError:
        free = None
    if free is not None and free < MAX_SONG_BYTES:
        _prune_local(force=True)
    stem = f"{meta['platform']}_{safe_id}_{meta['quality']}_{meta['digest']}"
    # Unique part name: a fixed one let a concurrent copy of the
    # same filename (alias vs pull-back, startup sync vs scheduled
    # sync) write into the same part file and replace a torn mix.
    part = local / f"{stem}.{uuid.uuid4().hex[:8]}.part"
    total = 0
    ext = ""
    declared = ""
    content_encoding = ""
    head = bytearray()
    sha256 = ""
    segments = 1
    host = urlsplit(meta["url"]).hostname or "-"
    try:
        try:
            try:
                fetched = _fetch_song_file(
                    meta, part, started, title)
            except Exception as exc:
                if not _is_connection_reset_failure(exc) \
                        or _shutdown.is_set() \
                        or time.monotonic() - started \
                        > _DOWNLOAD_RESET_RETRY_MAX_ELAPSED_SECONDS:
                    raise
                # Retry SEGMENTED at fewer connections, never
                # single-stream: on a per-connection-throttled
                # CDN one connection is 0.7MB/s and a 40MB
                # flac24bit pins the worker ~38s (see
                # _DOWNLOAD_RESET_RETRY_SEGMENTS).
                log.info("song download reset retry title=%s "
                         "segments=%d reason=%s", title,
                         _DOWNLOAD_RESET_RETRY_SEGMENTS,
                         f"{type(exc).__name__}:{exc}"[:96])
                time.sleep(_DOWNLOAD_RESET_RETRY_DELAY_SECONDS)
                fetched = _fetch_song_file(
                    meta, part, started, title,
                    segment_cap=_DOWNLOAD_RESET_RETRY_SEGMENTS)
        except _DownloadFail as exc:
            if exc.reason == "upgrade-too-large":
                # Oversized upgrade skipped by policy: the
                # playable copy keeps serving, the resolved
                # address stays cached for streaming, and no
                # backoff is recorded -- a later tap re-races
                # and re-checks the size then.
                log.info("song download upgrade skipped "
                         "title=%s reason=over-cap-with-"
                         "playable-copy cap_bytes=%d", title,
                         _UPGRADE_DOWNLOAD_MAX_BYTES)
                return True
            # download-too-slow / download-deadline deliberately
            # do NOT count toward the host breaker: they are
            # already bounded per download by the min-rate /
            # deadline caps, and counting them let two drip
            # failures block a recovered host's upgrade
            # downloads for the whole breaker spell. The
            # breaker is for transport timeouts, the failure
            # that re-pays full price on every new song.
            return fail(exc.reason, backoff=exc.backoff)
        total = fetched["total"]
        ext = fetched["ext"]
        declared = fetched["declared"]
        content_encoding = fetched["content_encoding"]
        head = bytearray(fetched["head"])
        sha256 = fetched["sha256"]
        segments = fetched["segments"]
        host = fetched["host"]
        # Integrity: whole file, not a placeholder/试听 clip (same
        # floors as probe_media), size matches Content-Length when
        # the upstream declared one (iter_bytes raises on truncation
        # for length-framed bodies; this is the belt to that brace).
        # A content-encoded body (gzip/br) declares the COMPRESSED
        # length while iter_bytes yields decompressed bytes, so
        # the comparison could never match and every such
        # download failed size-mismatch deterministically; the
        # decoder's own truncation error plus the floors below
        # are the integrity check there.
        if content_encoding in ("", "identity") \
                and declared.isdigit() and total != int(declared):
            return fail("size-mismatch")
        magic_ext, effective_head = _file_magic(part)
        if magic_ext and magic_ext != ext:
            log.info("song download ext corrected title=%s "
                     "labelled=%s actual=%s", title, ext or "-",
                     magic_ext)
            ext = magic_ext
        if not ext or not magic_ext:
            # Bytes are no servable container (see _file_magic):
            # trusting the label here poisoned the tier with an
            # unplayable file. Fail with backoff so a later race
            # can win a playable address.
            return fail("unknown-audio-type")
        if ext not in PLAYABLE_EXTS:
            # ape/wma bytes poison the tier (see PLAYABLE_EXTS);
            # fail with backoff so a later race can win a
            # playable address instead.
            return fail("unplayable-container")
        if total < audio_sources.PROBE_PLACEHOLDER_FLOOR:
            return fail("placeholder-floor")
        # Measured duration vs the request's: a far-off file is
        # a different take landing under this song's digest
        # (production 光年之外 热爱版 217.5s under the 235.5s
        # studio digest, sidecar copying the request duration
        # so every later check believed it). Reject the landing
        # (the address still streams this once; the download
        # backoff stops re-landing the same wrong bytes), and
        # write the MEASURED duration into the sidecar below.
        actual_duration_ms = _actual_duration_ms(part, ext, total)
        if actual_duration_ms and meta["duration_ms"] \
                and abs(actual_duration_ms
                        - meta["duration_ms"]) > 15000:
            log.warning(
                "song download duration mismatch title=%s "
                "actual_ms=%d request_ms=%d",
                title, actual_duration_ms, meta["duration_ms"])
            return fail("duration-mismatch")
        _floor_duration = actual_duration_ms or meta["duration_ms"]
        if _floor_duration and _floor_duration > 0 \
                and total * 8 / (_floor_duration / 1000) \
                < audio_sources.PROBE_MIN_BITRATE:
            return fail("bitrate-floor")
        # Land under the tier the bytes actually are (see
        # _actual_quality): filename, sidecar and log all carry
        # the corrected tier, so auto/upgrade logic sees truth.
        quality = _actual_quality(
            meta["quality"], ext, effective_head, total,
            actual_duration_ms or meta["duration_ms"])
        if quality != meta["quality"]:
            log.info("song download quality corrected title=%s "
                     "claimed=%s actual=%s ext=%s bytes=%d",
                     title, meta["quality"], quality, ext, total)
            stem = (f"{meta['platform']}_{safe_id}_{quality}_"
                    f"{meta['digest']}")
        with _lock:
            actual_key = _download_key(meta["digest"], meta["url"])
            if TOKEN_RANK.get(quality, 0) \
                    < TOKEN_RANK.get(meta["quality"], 0):
                _download_actual.pop(actual_key, None)
                if len(_download_actual) >= 500:
                    _download_actual.pop(
                        next(iter(_download_actual)), None)
                _download_actual[actual_key] = (
                    quality,
                    time.monotonic() + _DOWNLOAD_ACTUAL_SECONDS)
            else:
                _download_actual.pop(actual_key, None)
        filename = f"{stem}.{ext}"
        target = local / filename
        if target.is_dir() and not target.is_symlink():
            # A directory wearing the cache name (operator
            # mistake, torn extraction) made every landing fail
            # IsADirectory with backoff, forever. An empty one
            # is safe to remove; a non-empty one is not ours to
            # delete, and the address is not at fault either way.
            try:
                target.rmdir()
            except OSError:
                return fail("target-is-directory", backoff=False)
        existing_stat = _regular_file_stat(target)
        if existing_stat is not None and existing_stat.st_size > 0:
            # The target landed while this download was in flight
            # (a claimed-tier download whose bytes measured to
            # this same actual tier, deduped under a different
            # quality key): replacing it swapped a verified
            # landing for this one and overwrote its sidecar,
            # with the NAS sync of either racing the other. Keep
            # the first landing; an old sidecar stamp means the
            # file is an archive pull-back / alias of an older
            # take, which this fresh download should replace.
            try:
                cached_at = int(_sidecar_data(target).get(
                    "cached_at") or 0)
            except (TypeError, ValueError):
                cached_at = 0
            if not cached_at or cached_at >= wall_started - 60:
                _clear_host_timeouts(_download_host(meta["url"]))
                _clear_host_timeouts(host)
                _index_add(local, filename)
                schedule_sync(filename)
                log.info("song download kept first landing "
                         "title=%s file=%s", title, filename)
                return True
        try:
            # fsync before the rename: without it a crash can
            # leave a size-exact file of zeros that lookup
            # serves and sync then verifies by sidecar sha
            # (both sidecars carry the intended hash) -- torn
            # bytes archived as good. Local disk only; the NAS
            # copy path keeps its own rules.
            with open(part, "rb") as landed:
                os.fsync(landed.fileno())
        except OSError as exc:
            if exc.errno == errno.ENOSPC:
                _prune_local(force=True)
                return fail("disk-full", backoff=False)
            log.warning("song download fsync failed title=%s: %s",
                        title, exc)
        os.replace(part, target)
        sidecar = {**{k: meta[k] for k in
                      ("title", "artist", "platform", "song_id",
                       "source_name")},
                   # Measured, not the request's claim (see
                   # duration-mismatch above); unknown keeps
                   # the request value as the only estimate.
                   "duration_ms": (actual_duration_ms
                                   or meta["duration_ms"]),
                   "quality": quality,
                   "filename": filename, "size": total,
                   "sha256": sha256,
                   "cached_at": int(time.time())}
        try:
            _write_sidecar(local / f"{stem}.json", sidecar)
        except OSError as exc:
            # No sidecar: fallback-digest duration checks degrade
            # to "unknown, accept". Visible, not silent.
            log.warning("song download sidecar failed title=%s: %s",
                        title, exc)
        _index_add(local, filename)
        if TOKEN_RANK.get(quality, 0) \
                > TOKEN_RANK.get(meta["quality"], 0):
            # Bytes are a higher tier than claimed: also file
            # them under the claimed tier's name, or the explicit
            # ceiling pins the song (see _ensure_tier_alias_local)
            # until a lookup happens to alias it. An existing
            # claimed-tier file is never overwritten.
            claimed_name = (f"{meta['platform']}_{safe_id}_"
                            f"{meta['quality']}_{meta['digest']}.{ext}")
            if _link_alias_local(
                    {"filename": filename, "path": local / filename},
                    claimed_name):
                _patch_sidecar_quality(local / claimed_name,
                                       meta["quality"])
        # Unify the other identity digests this platform ID is
        # filed under (official vs source-only): alias the fresh
        # file to each, so the next queueing under either
        # identity hits instead of downloading its own copy.
        landed_info = {"platform": meta["platform"],
                       "song_id": safe_id, "quality": quality,
                       "digest": meta["digest"], "ext": ext,
                       "filename": filename}
        for entry in (_same_id_entries(local, meta["platform"],
                                       safe_id) if has_id else []):
            if entry["digest"] == meta["digest"] \
                    or TOKEN_RANK.get(entry["quality"], -1) \
                    > TOKEN_RANK.get(quality, 0) \
                    or not _duration_compatible(
                        entry["path"], meta["duration_ms"]):
                continue
            schedule_alias(landed_info, entry["digest"])
        _prune_local(keep=filename, force=False)
        elapsed_ms = max(1, int((time.monotonic() - started) * 1000))
        queued_at = meta.get("_queued_at") or started
        # mb_s is MB/s (bytes/ms/1000), not Mbps: the old
        # mbps= label understated throughput 8x and made a
        # healthy 2.5MB/s landing read as a stutter-grade
        # 2.5Mbps in production log reviews.
        log.info("song download landed title=%s quality=%s bytes=%d "
                 "ms=%d queue_ms=%d mb_s=%.2f host=%s segments=%d "
                 "priority=%g background=%d",
                 title, quality, total, elapsed_ms,
                 max(0, int((started - queued_at) * 1000)),
                 total / elapsed_ms / 1000, host, segments,
                 _meta_priority(meta),
                 1 if meta.get("_background") else 0)
        # The host just served a whole song: its timeout record
        # (and any open breaker from sibling failures) clears.
        _clear_host_timeouts(_download_host(meta["url"]))
        _clear_host_timeouts(host)
        # NAS sync on its own pool: the download worker is free
        # for the next prefetched song as soon as the file lands.
        schedule_sync(filename)
        return True
    except OSError as exc:
        if exc.errno == errno.ENOSPC:
            # Our own cache filled the disk: prune now and do
            # not back off -- the address is fine, and the next
            # tap/prefetch should retry into the freed space
            # instead of waiting out a failure spell meant for
            # dead CDNs.
            _prune_local(force=True)
            return fail("disk-full", backoff=False)
        return fail(
            f"{type(exc).__name__}:{exc}"[:96],
            backoff_seconds=(
                _DOWNLOAD_RESET_BACKOFF_SECONDS
                if _is_connection_reset_failure(exc) else None))
    except Exception as exc:
        # Charge the host that actually timed out (redirect
        # target), not the redirector in meta["url"].
        fail_host = getattr(exc, "_song_host", None) \
            or _download_host(meta["url"])
        if _is_host_timeout_failure(exc) \
                and _record_host_timeout(fail_host):
            log.warning(
                "song download host breaker open host=%s "
                "reason=%s", fail_host,
                type(exc).__name__)
        # Name alone ("ScriptError") hid why every download of a
        # dead-host address failed instantly (2026-12-19).
        # A reset that survived the segmented retry is
        # still transient-class: short backoff, not 600s.
        return fail(
            f"{type(exc).__name__}:{exc}"[:96],
            backoff_seconds=(
                _DOWNLOAD_RESET_BACKOFF_SECONDS
                if _is_connection_reset_failure(exc) else None))
    finally:
        try:
            part.unlink(missing_ok=True)
        except OSError:
            pass


def _copy_verified(source, target, deadline_seconds=None,
                   fsync=False):
    """Copy via a unique part file, in chunks with a total
    deadline; replace only a size-exact copy. Raises OSError
    on any failure (callers log + back off); the part file
    never survives a failure. Chunked because shutil.copyfile
    over a hung NAS relay pinned a sync worker with no way to
    give up."""
    size = source.stat().st_size
    part = target.parent / f"{target.name}.{uuid.uuid4().hex[:8]}.part"
    deadline = time.monotonic() + (
        COPY_DEADLINE_SECONDS if deadline_seconds is None
        else deadline_seconds)
    try:
        copied = 0
        with open(source, "rb") as reader, open(part, "wb") as writer:
            while True:
                chunk = reader.read(1024 * 1024)
                if not chunk:
                    break
                writer.write(chunk)
                copied += len(chunk)
                if _shutdown.is_set():
                    raise OSError("copy aborted at shutdown")
                if time.monotonic() > deadline:
                    raise OSError(
                        f"copy deadline exceeded {copied}/{size} bytes")
        if fsync:
            # Local target (pull-back / local alias): same torn-
            # after-crash reasoning as the download landing.
            # NAS targets skip it -- fsync over the CIFS relay
            # is slow and the archive copy is re-verified by
            # sidecar sha on the next sync anyway.
            with open(part, "rb") as landed:
                os.fsync(landed.fileno())
        if copied != size or part.stat().st_size != size:
            raise OSError(
                f"copy size mismatch {part.stat().st_size} != {size}")
        if target.is_dir() and not target.is_symlink():
            # An empty directory wearing the cache name (torn
            # extraction, operator mistake) made every sync /
            # pull-back / alias copy fail IsADirectory forever,
            # backing off and retrying into the same wall. An
            # empty one is safe to remove; a non-empty one is
            # not ours to delete and the replace fails as before.
            try:
                target.rmdir()
            except OSError:
                pass
        os.replace(part, target)
    finally:
        try:
            part.unlink(missing_ok=True)
        except OSError:
            pass
    return size


def _sidecar_sha(path):
    """sha256 recorded in the file's .json sidecar, or ""."""
    return str(_sidecar_data(path).get("sha256") or "")


def _target_is_newer(source, target, source_data=None,
                     target_data=None):
    """Target sidecar proves a newer landing than source's, with
    different bytes. Same filename, different takes: a stale
    local copy's heal-sync used to clobber a newer archive copy
    (another instance sharing the NAS archive, a re-download
    while this server was down), and a pull-back likewise
    overwrote a newer local landing with the archive's older
    bytes -- whichever direction ran last won, not the newest.
    cached_at is the landing clock both sidecars carry; missing
    or equal stamps keep the old source-wins behaviour.
    Callers that already read both sidecars pass them in: a NAS
    sidecar read over the relay costs ~0.8s, and the sync path
    used to read the target sidecar three times per file (here
    twice, then again in _same_file_verified)."""
    if source_data is None:
        source_data = _sidecar_data(source)
    if target_data is None:
        target_data = _sidecar_data(target)
    try:
        source_at = int(source_data.get("cached_at") or 0)
        target_at = int(target_data.get("cached_at") or 0)
    except (TypeError, ValueError):
        return False
    if not source_at or target_at <= source_at:
        return False
    source_sha = str(source_data.get("sha256") or "")
    target_sha = str(target_data.get("sha256") or "")
    return bool(source_sha and target_sha
                and source_sha.lower() != target_sha.lower())


def _same_file_verified(source, target, source_data=None,
                        target_data=None):
    """Target already holds source's bytes? Same size alone is
    not proof: a torn/replaced same-size file (different take
    landed under the same name) used to be treated as synced
    forever. When both sidecars carry a sha256 they must
    agree; a one-sided sidecar recopies (see below); only when
    neither side has a sidecar does size alone decide (legacy
    files with nothing to check against)."""
    # Regular files only, both sides: a symlink target pointing
    # at same-size bytes verified as "synced" while lookup
    # rejected the symlink -- the archive looked complete and
    # served nothing once the local copy was pruned.
    source_stat = _regular_file_stat(source)
    target_stat = _regular_file_stat(target)
    if source_stat is None or target_stat is None \
            or target_stat.st_size != source_stat.st_size:
        return False
    if (source_stat.st_dev, source_stat.st_ino) \
            == (target_stat.st_dev, target_stat.st_ino):
        return True  # hardlink alias: same inode, same bytes
    # Sidecars read at most once per sync/pull/alias: callers
    # pass what _target_is_newer already read (see there).
    source_sha = str((source_data if source_data is not None
                      else _sidecar_data(source)).get("sha256")
                     or "")
    target_sha = str((target_data if target_data is not None
                      else _sidecar_data(target)).get("sha256")
                     or "")
    if source_sha and target_sha:
        if source_sha.lower() != target_sha.lower():
            log.warning("song cache same-size sha mismatch file=%s "
                        "recopying", target.name)
            return False
        return True
    if source_sha or target_sha:
        # One-sided sha proves nothing about the other file, and
        # the caller then copies the sidecar over -- stamping
        # the source sha onto different same-size bytes, after
        # which both sidecars agree and the wrong copy verifies
        # forever. Recopy instead.
        log.warning("song cache one-sided sha file=%s recopying",
                    target.name)
        return False
    return True  # neither sidecar: legacy size-only fallback


def _ensure_sidecar(source, target, force=False):
    """Copy the .json sidecar next to a synced/pulled/aliased
    audio file when the target lacks one (or force, after a
    sha-mismatch recopy replaced the audio). Pull-back never
    copied it at all, and the same-size sync shortcut skipped
    it, so fallback-digest duration checks degraded to
    "unknown, accept" for exactly the files that came back
    from the archive. Best effort: audio is the archive."""
    try:
        sidecar = source.with_suffix(".json")
        target_sidecar = target.with_suffix(".json")
        if force and _regular_file_stat(sidecar) is None:
            # Source has no sidecar but the target keeps a stale
            # one: its sha then one-sided-mismatches forever and
            # every heal-sync recopies the whole song over the
            # relay. Drop the stale stamp with the recopy.
            target_sidecar.unlink(missing_ok=True)
            return
        if _regular_file_stat(sidecar) is not None and (force
                                  or not target_sidecar.is_file()):
            # _copy_verified, not copyfile: a hung NAS relay
            # pinned a sync worker in copyfile with no deadline,
            # for a few hundred bytes of JSON.
            _copy_verified(sidecar, target_sidecar)
    except OSError as exc:
        log.warning("song cache sidecar copy failed file=%s: %s",
                    target.name, exc)


# sha256 (lower) -> one NAS filename verified to hold those
# bytes this process. Alias names (same-id / tier / identity
# hardlinks locally) each synced their own full copy to the NAS:
# production held 992 names for 542 unique shas, ~47% of the
# copied bytes duplicated and ~8.4GiB of archive spent on second
# copies. A sync that finds the same sha already archived under
# another name hardlinks that NAS file to the new name instead
# of copying; existing duplicate files are left alone (deleting
# archive copies is the operator's call, not sync's).
_nas_sha_names = {}


def _remember_nas_sha(sha, filename):
    sha = str(sha or "").lower()
    if not sha:
        return
    with _lock:
        _nas_sha_names.pop(sha, None)
        if len(_nas_sha_names) >= 4096:
            _nas_sha_names.pop(next(iter(_nas_sha_names)), None)
        _nas_sha_names[sha] = filename


def _local_hardlink_siblings(source, source_stat):
    """Other local cache names sharing source's inode (aliases).
    Their NAS counterparts, when archived, hold source's exact
    bytes -- the candidate set for a link instead of a copy,
    without scanning NAS sidecars to find same-sha names."""
    siblings = []
    try:
        names = os.listdir(source.parent)
    except OSError:
        return siblings
    for name in names:
        if name == source.name or not _parse(name):
            continue
        stat = _regular_file_stat(source.parent / name)
        if stat is not None and (stat.st_dev, stat.st_ino) == \
                (source_stat.st_dev, source_stat.st_ino):
            siblings.append(name)
    return siblings


def _link_nas_same_sha(nas, filename, source_stat, sha):
    """Hardlink an already-archived same-sha NAS file to
    filename; True when filename now holds the bytes.

    Candidates: the sha registry first, then NAS counterparts of
    the source's local hardlink siblings. A candidate must match
    on size AND sidecar sha (one sidecar read -- still far
    cheaper than copying the song over the relay). CIFS mounts
    commonly refuse hardlinks: that falls back to the caller's
    copy, with one throttled warning naming the reason, rather
    than failing the sync."""
    sha = str(sha or "").lower()
    if not sha:
        return False
    candidates = []
    with _lock:
        registered = _nas_sha_names.get(sha)
    if registered and registered != filename:
        candidates.append(registered)
    source = _local_dir() / filename
    for sibling in _local_hardlink_siblings(source, source_stat):
        if sibling not in candidates:
            candidates.append(sibling)
    target = nas / filename
    for candidate in candidates:
        candidate_path = nas / candidate
        stat = _regular_file_stat(candidate_path)
        if stat is None or stat.st_size != source_stat.st_size:
            if candidate == registered:
                with _lock:
                    if _nas_sha_names.get(sha) == candidate:
                        _nas_sha_names.pop(sha, None)
            continue
        if _sidecar_sha(candidate_path).lower() != sha:
            continue
        # Link via a unique temp name + replace, so an existing
        # different-bytes target is swapped atomically the same
        # way _copy_verified swaps it.
        temp = nas / f"{filename}.{uuid.uuid4().hex[:8]}.part"
        try:
            os.link(candidate_path, temp)
        except OSError as exc:
            _log_throttled(
                "nas-hardlink-unsupported",
                "song cache NAS hardlink failed (%s: %s); "
                "alias sync falls back to a full copy, so "
                "duplicate bytes stay duplicated on this mount",
                type(exc).__name__, exc,
                level=logging.WARNING)
            return False
        try:
            if target.is_dir() and not target.is_symlink():
                try:
                    target.rmdir()
                except OSError:
                    pass
            os.replace(temp, target)
        except OSError:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        log.info("song cache sync linked same-sha NAS file "
                 "file=%s from=%s bytes=%d", filename, candidate,
                 source_stat.st_size)
        return True
    return False


_copy_locks = {}             # filename -> [lock, refcount]
_sha_copy_locks = {}         # sha256 -> [lock, refcount]: syncs
                             # of alias names holding identical
                             # bytes serialize on the sha, so the
                             # second finds the first's NAS copy
                             # registered and hardlinks it instead
                             # of both copying the full song
                             # concurrently (the per-filename
                             # lock never made alias names meet)


@contextmanager
def _filename_copy_lock(filename):
    """Serialize sync/pull-back/alias copies of ONE filename.

    Dedupe is per function, so a sync and a pull-back of the
    same file ran concurrently on the two sync workers: with
    same-size different bytes on each side (different takes,
    equal cached_at) each direction source-wins copied over
    the other -- local and NAS swapped bytes, both stamped
    sync-ok, and the sidecars ended up describing the opposite
    file's bytes, so the heal-sync throttle then hid the
    divergence for an hour. One lock per filename (refcounted,
    dropped when idle) makes the second direction re-check
    against the first's result instead."""
    with _lock:
        entry = _copy_locks.setdefault(
            filename, [threading.Lock(), 0])
        entry[1] += 1
        lock = entry[0]
    lock.acquire()
    try:
        yield
    finally:
        lock.release()
        with _lock:
            entry[1] -= 1
            if entry[1] <= 0:
                _copy_locks.pop(filename, None)


@contextmanager
def _sha_copy_lock(sha, fallback=""):
    """Serialize NAS copies of identical bytes (see above).

    No sha (legacy sidecar-less file) falls back to the
    filename key, which at least keeps same-name behaviour."""
    key = str(sha or "").lower() or f"name:{fallback}"
    with _lock:
        entry = _sha_copy_locks.setdefault(
            key, [threading.Lock(), 0])
        entry[1] += 1
        lock = entry[0]
    lock.acquire()
    try:
        yield
    finally:
        lock.release()
        with _lock:
            entry[1] -= 1
            if entry[1] <= 0:
                _sha_copy_locks.pop(key, None)


def _stamp_sync_ok(filename):
    """Record a verified local==NAS file, bounded: the pull
    paths stamped without the cap the sync path had, so an
    archive-only library grew _sync_ok without limit; and a
    refreshed stamp kept its old insertion slot, so the cap
    evicted the freshest-verified names first."""
    with _lock:
        _sync_ok.pop(filename, None)
        # 8192, not 1000: the archive passed 1014 names and
        # the cap evicted still-valid stamps, so schedule_sync
        # re-verified (NAS sidecar read ~0.8s) files it had
        # just stamped. A stamp is a filename + float; the
        # table is cheaper than one re-verify.
        if len(_sync_ok) >= 8192:
            _sync_ok.pop(next(iter(_sync_ok)), None)
        _sync_ok[filename] = time.monotonic()


def _sync_to_nas(filename):
    with _filename_copy_lock(filename):
        # Read the local sidecar sha first (local, cheap) so
        # alias names serialize on identical bytes; the
        # locked body re-reads sidecars once inside, where
        # the first sync's registration is now visible to
        # _link_nas_same_sha.
        source_data = _sidecar_data(_local_dir() / filename)
        with _sha_copy_lock(source_data.get("sha256"),
                            filename):
            _sync_to_nas_locked(filename, source_data)


def _sync_to_nas_locked(filename, source_data=None):
    nas = _nas_dir()
    if nas is None:
        return
    if not _nas_ready():
        _mark_sync_failed("sync", filename, "nas-not-ready")
        return
    source = _local_dir() / filename
    target = nas / filename
    source_stat = _regular_file_stat(source)
    if source_stat is None or source_stat.st_size <= 0:
        # Pruned/replaced between scheduling and running:
        # nothing to sync. Back off (a signed URL for the pruned
        # song re-ensuring per play must not spam), but
        # schedule_sync clears this backoff the moment the file
        # exists again, so a re-landing heals at once.
        _mark_sync_failed("sync", filename, "local-file-gone")
        return
    # Each sidecar read once for the whole sync (a NAS sidecar
    # read over the relay is ~0.8s; this path used to read the
    # target's three times). A missing target has no sidecar
    # worth a relay round trip. The caller already read the
    # local sidecar for the sha lock; reuse it.
    if source_data is None:
        source_data = _sidecar_data(source)
    target_data = _sidecar_data(target) \
        if _regular_file_stat(target) is not None else {}
    try:
        if _target_is_newer(source, target,
                            source_data, target_data):
            # Archive holds the newer take: converge local to it
            # instead of clobbering it with the stale copy. No
            # sync-ok stamp: local and archive do NOT agree yet,
            # and stamping it made schedule_sync refuse the heal
            # path for an hour when the pull-back was dropped
            # (queue full) or failed -- the stale local copy
            # served on with nothing re-ensuring convergence.
            # The pull-back stamps sync-ok when it lands.
            log.info("song cache sync kept newer NAS copy "
                     "file=%s", filename)
            _index_add(nas, filename)
            schedule_pull_back(filename)
            with _lock:
                _sync_failed.pop(("sync", filename), None)
            return
        elif _same_file_verified(source, target,
                                 source_data, target_data):
            _index_add(nas, filename)
            _ensure_sidecar(source, target)
        else:
            # Same bytes already archived under an alias name:
            # link, don't copy a second full file (see
            # _nas_sha_names). Falls back to the copy when no
            # candidate verifies or the mount refuses links.
            if not _link_nas_same_sha(
                    nas, filename, source_stat,
                    source_data.get("sha256")):
                _copy_verified(source, target)
            _index_add(nas, filename)
            _ensure_sidecar(source, target, force=True)
        _remember_nas_sha(source_data.get("sha256"), filename)
    except OSError as exc:
        _mark_sync_failed("sync", filename,
                          f"{type(exc).__name__}: {exc}")
        return
    _stamp_sync_ok(filename)
    with _lock:
        _sync_failed.pop(("sync", filename), None)


def _pull_back(filename):
    with _filename_copy_lock(filename):
        _pull_back_locked(filename)


def _pull_back_locked(filename):
    local, nas = _local_dir(), _nas_dir()
    if nas is None:
        return
    if not _ready(local) or not _nas_readable():
        _mark_sync_failed("pull", filename, "dir-not-ready")
        return
    source, target = nas / filename, local / filename
    source_stat = _regular_file_stat(source)
    if source_stat is None or source_stat.st_size <= 0:
        _mark_sync_failed("pull", filename, "nas-file-gone")
        return
    source_data = _sidecar_data(source)
    target_data = _sidecar_data(target) \
        if _regular_file_stat(target) is not None else {}
    try:
        if _target_is_newer(source, target,
                            source_data, target_data):
            # Local holds the newer take: push it to the archive
            # instead of overwriting it with the older copy.
            log.info("song cache pull kept newer local copy "
                     "file=%s", filename)
            _index_add(local, filename)
            schedule_sync(filename)
            with _lock:
                _sync_failed.pop(("pull", filename), None)
            return
        if _same_file_verified(source, target,
                               source_data, target_data):
            _remember_nas_sha(source_data.get("sha256"), filename)
            _index_add(local, filename)
            _ensure_sidecar(source, target)
            with _lock:
                _sync_failed.pop(("pull", filename), None)
            # Verified local==archive: stamp it, or the next
            # local hit's heal-sync re-stats the NAS at once.
            _stamp_sync_ok(filename)
            return
        try:
            _copy_verified(source, target, fsync=True)
        except OSError as exc:
            if exc.errno != errno.ENOSPC:
                raise
            # The local cache filled its own disk: prune and
            # retry once instead of backing off for 300s into
            # the same full disk (the download path already
            # prunes on ENOSPC; pull-back never did, so a NAS
            # hit on a full disk re-streamed from the archive
            # on every play).
            _prune_local(force=True)
            _copy_verified(source, target, fsync=True)
        _remember_nas_sha(source_data.get("sha256"), filename)
        _index_add(local, filename)
        _ensure_sidecar(source, target, force=True)
        _prune_local(keep=filename, force=False)
    except OSError as exc:
        _mark_sync_failed("pull", filename,
                          f"{type(exc).__name__}: {exc}")
        return
    with _lock:
        _sync_failed.pop(("pull", filename), None)
    _stamp_sync_ok(filename)


def _prune_local(keep="", force=True):
    """LRU: oldest-touched first until under the local cap. NAS copy
    is the archive and is never pruned here. Files touched in the
    last spell are spared: a just-landed download whose NAS sync
    has not run yet must not be pruned into oblivion (local was
    its only copy), and a file being streamed was just touched.
    Stale .part files from a crashed process are swept: they were
    invisible to the cap accounting and leaked forever."""
    # Internal callers (every download/pull-back landing) throttle:
    # the scan stats every local song, and landing three prefetched
    # songs paid it three times to learn the same total. Direct
    # calls (tests, maintenance) force.
    global _prune_last
    if not force:
        with _lock:
            # None, not 0.0: monotonic() is small right after
            # boot, and 0.0 as "never" throttled the first
            # landing prune of a fresh process.
            if _prune_last is not None \
                    and time.monotonic() - _prune_last < 30:
                return
            _prune_last = time.monotonic()
    if _nas_is_local_alias():
        # Every local file is its own "archive copy" under this
        # misconfiguration; pruning to cap would delete the
        # only copy of songs the operator believes archived.
        # Spare everything until the dirs are separated.
        return
    local = _local_dir()
    cap = settings.song_cache_max_bytes
    now = time.time()
    if cap <= 0:
        # 0 means "no local cap" (admin card shows no percentage
        # for it), not "prune everything": as a cap it deleted
        # every synced local file on the next download landing.
        # The stale-.part sweep in the scan still runs.
        cap = float("inf")
    try:
        entries = []
        total = 0
        for name in os.listdir(local):
            path = local / name
            if name.endswith(".part"):
                try:
                    # 600s, not an hour: downloads and copies both
                    # deadline at 300s and an active part's mtime
                    # advances per chunk, so a part untouched for
                    # 600s is a crashed process's leftover, never
                    # live work. At 3600 those bytes sat invisible
                    # to cap accounting for an hour after a crash.
                    # lstat: a part symlink's own age, not its
                    # target's (unlink removes only the link).
                    if now - path.lstat().st_mtime > 600:
                        path.unlink()
                        log.info("song cache swept stale part "
                                 "file=%s", name)
                except OSError:
                    pass
                continue
            info = _parse(name)
            if not info:
                continue
            # Regular files only in the accounting: stat()
            # followed symlinks, so a cache-named link to a big
            # file outside counted its target's bytes and
            # "freeing" it credited the cap with space that was
            # never on this disk. An old empty directory wearing
            # a cache name is swept (it blocks landings); a
            # symlink is left for the operator.
            stat = _regular_file_stat(path)
            if stat is None:
                try:
                    if path.is_dir() and not path.is_symlink() \
                            and now - path.lstat().st_mtime > 600:
                        path.rmdir()
                        log.info("song cache swept empty dir "
                                 "file=%s", name)
                except OSError:
                    pass
                continue
            entries.append((stat.st_mtime, stat.st_size, name,
                            info["digest"], stat.st_dev, stat.st_ino))
        # Alias hardlinks share one inode: production counted
        # 41 names / 1346MB for 27 inodes / 820MB of real disk,
        # so the cap pruned songs long before the disk was
        # actually at the cap. Count each inode once, and only
        # credit freed bytes when its last local name goes.
        links = {}
        for _mtime, size, _name, _digest, dev, ino in entries:
            links.setdefault((dev, ino), [0, size])
            links[(dev, ino)][0] += 1
        total = sum(size for _count, size in links.values())
        entries.sort()
        pruned = set()
        nas = _nas_dir()
        for mtime, size, name, digest, dev, ino in entries:
            if total <= cap:
                break
            if name == keep or now - mtime < 600:
                continue
            if links[(dev, ino)][0] == 1 and nas is not None:
                # Last local copy: never prune a song the NAS
                # archive does not verifiably hold. The 600s
                # grace only covered a sync that had not run
                # yet; a sync failing for longer (NAS down,
                # backoff) left local as the only copy and
                # prune deleted it anyway. Re-ensure the sync
                # and spare the file this round.
                with _lock:
                    ok_at = _sync_ok.get(name)
                    # Freshness matters: ok stamps never expire,
                    # so a days-old stamp let prune delete the
                    # last local copy on the strength of a NAS
                    # file since removed from the archive.
                    synced = ok_at is not None and \
                        time.monotonic() - ok_at \
                        < _SYNC_OK_SECONDS
                verified = False
                if synced and _nas_readable():
                    # A fresh ok stamp is still only a memory: the
                    # archive file may have been removed since
                    # (operator cleanup, another instance), or
                    # replaced by same-size different bytes. Verify
                    # properly (size + sidecar sha, the same check
                    # the no-stamp branch below runs) on a readable
                    # NAS before deleting the last local copy; an
                    # unreadable NAS keeps trusting the fresh stamp,
                    # since offline is not evidence of deletion and
                    # sparing everything would fill the local disk.
                    synced = _same_file_verified(local / name,
                                                 nas / name)
                    verified = True
                    if not synced:
                        # The stamp lied: clear it, or schedule_sync
                        # below refuses the heal sync as "recently
                        # verified" and the archive stays missing.
                        with _lock:
                            _sync_ok.pop(name, None)
                if not synced and not verified:
                    # Same size is not proof the archive holds
                    # these bytes (sidecar sha must agree too),
                    # or prune could delete the only good copy.
                    # (The fresh-stamp branch above already ran
                    # this exact verify; running it twice per
                    # candidate doubled NAS stats on prune.)
                    synced = _same_file_verified(local / name,
                                                 nas / name)
                if not synced:
                    schedule_sync(name)
                    log.info("song cache prune spared unsynced "
                             "file=%s", name)
                    continue
            # The scan/verify above can take a NAS round trip: a
            # pull-back or download landing may have replaced this
            # name with fresh bytes meanwhile, and unlinking by
            # name deleted the new file the scan never judged.
            current = _regular_file_stat(local / name)
            if current is None or (current.st_dev, current.st_ino,
                                    current.st_size,
                                    current.st_mtime) != (
                    dev, ino, size, mtime):
                continue
            try:
                (local / name).unlink()
                # Same-stem files in another container share one
                # sidecar name; only drop it with the last stem.
                stem = name.rsplit(".", 1)[0]
                if not any(other != name and other not in pruned
                           and other.rsplit(".", 1)[0] == stem
                           for _m, _s, other, _d, _v, _i in entries):
                    (local / f"{stem}.json").unlink(missing_ok=True)
                pruned.add(name)
                links[(dev, ino)][0] -= 1
                if links[(dev, ino)][0] == 0:
                    total -= size
                # Drop just this entry: invalidating the whole
                # local index after every download forced a
                # re-listdir on the next lookup for nothing.
                _index_drop(local, name, digest)
                with _lock:
                    _sync_ok.pop(name, None)
            except OSError as exc:
                log.warning("song cache prune failed file=%s: %s",
                            name, exc)
                continue
    except OSError as exc:
        log.warning("song cache prune scan failed: %s", exc)


def schedule_alias(info, new_digest):
    """Migrate a cached file to a new identity digest (hardlink
    where possible, copy otherwise) in both local and NAS dirs, so
    identity-key changes do not orphan the archive."""
    if not info or info.get("digest") == new_digest:
        return False
    if _pending_count("_alias") >= _MAX_PENDING_SYNCS:
        _log_throttled("alias-queue-full",
                       "song cache alias queue full, "
                       "dropped digest=%s", new_digest)
        return False
    return _schedule(_alias, {**info, "digest": new_digest,
                              "from_digest": info["digest"]},
                     max_pending=_MAX_PENDING_SYNCS)


def schedule_tier_alias(info, quality):
    """Alias an above-ceiling file under an explicit tier's name
    in both dirs (the async half of _ensure_tier_alias_local, for
    NAS-only files and hardlink failures)."""
    if not info or info.get("quality") == quality:
        return False
    if _pending_count("_tier_alias") >= _MAX_PENDING_SYNCS:
        _log_throttled("tier-alias-queue-full",
                       "song cache tier alias queue full, "
                       "dropped digest=%s", info.get("digest"))
        return False
    return _schedule(
        _tier_alias,
        {**info, "quality": quality,
         "from_digest": info["digest"],
         "target_filename": _tier_alias_filename(info, quality)},
        max_pending=_MAX_PENDING_SYNCS)


def _tier_alias(meta):
    _alias(meta)
    # Both directories (dig round 8): _alias copies the
    # source sidecar into local AND NAS, and patching only
    # the local one left the archive sidecar naming the
    # actual tier under the alias filename forever.
    _patch_sidecar_quality(_local_dir() / meta["target_filename"],
                           meta["quality"])
    nas = _nas_dir()
    if nas is not None:
        _patch_sidecar_quality(nas / meta["target_filename"],
                               meta["quality"])


def _alias(meta):
    filename = meta.get("target_filename") or (
        f"{meta['platform']}_{meta['song_id']}_{meta['quality']}_"
        f"{meta['digest']}.{meta['ext']}")
    with _filename_copy_lock(filename):
        _alias_locked(meta, filename)


def _alias_locked(meta, filename):
    # Serialize with syncs of identical bytes (see
    # _sha_copy_lock): the alias NAS copy and the original
    # name's sync used to run concurrently, each missing the
    # other's registration and both copying the full song.
    local_data = _sidecar_data(
        _local_dir() / meta["filename"])
    sha = local_data.get("sha256")
    if not sha and _nas_dir() is not None:
        sha = _sidecar_data(
            _nas_dir() / meta["filename"]).get("sha256")
    with _sha_copy_lock(sha, filename):
        _alias_locked_inner(meta, filename, local_data)


def _alias_locked_inner(meta, filename, local_data=None):
    for directory, create in ((_local_dir(), True), (_nas_dir(), False)):
        # NAS aliasing needs only readability to check an existing
        # target; the link/copy itself fails (logged) on a
        # read-only mount, and the local copy below still lands.
        if directory is None or not _ready(
                directory, create=create,
                label="local" if create else "NAS",
                write=create):
            continue
        source, target = directory / meta["filename"], directory / filename
        try:
            source_stat = _regular_file_stat(source)
            if source_stat is None or source_stat.st_size == 0:
                continue
            # Sidecars once per directory (NAS read ~0.8s);
            # the local one was already read for the sha lock.
            source_data = local_data if (
                create and local_data is not None) \
                else _sidecar_data(source)
            target_data = _sidecar_data(target) \
                if _regular_file_stat(target) is not None else {}
            if _same_file_verified(source, target,
                                   source_data, target_data):
                _index_add(directory, filename)
                _ensure_sidecar(source, target)
                if not create:
                    _remember_nas_sha(
                        source_data.get("sha256"), filename)
                continue
            if _target_is_newer(source, target,
                                source_data, target_data):
                # The alias name already holds a newer take:
                # replacing it with this older source (the
                # link-fails-then-copy path below) clobbered the
                # newer bytes, the exact divergence sync/pull-back
                # already guard against.
                _index_add(directory, filename)
                continue
            # Target missing, wrong size, or same size with a
            # different sidecar sha: replace it. A stale alias
            # file used to shadow the real one forever.
            try:
                os.link(source, target)
            except OSError as exc:
                if not create and _regular_file_stat(target) \
                        is None:
                    # No target to collide with: the mount
                    # itself refused the link (CIFS commonly
                    # does), so the alias costs a second full
                    # copy in the archive. Say so once a spell
                    # instead of silently duplicating bytes.
                    _log_throttled(
                        "nas-hardlink-unsupported",
                        "song cache NAS hardlink failed "
                        "(%s: %s); alias sync falls back to a "
                        "full copy, so duplicate bytes stay "
                        "duplicated on this mount",
                        type(exc).__name__, exc,
                        level=logging.WARNING)
                _copy_verified(source, target, fsync=create)
            _ensure_sidecar(source, target, force=True)
            _index_add(directory, filename)
            if not create:
                _remember_nas_sha(source_data.get("sha256"),
                                  filename)
        except OSError as exc:
            log.warning("song cache alias failed file=%s dir=%s: %s",
                        filename, directory, exc)
            continue
    # Through the deduped scheduler, not a direct call: a direct
    # sync here could copy the same filename concurrently with a
    # scheduled sync on the other sync worker. A NAS-only alias
    # (source file only in the archive) needs the opposite
    # direction: syncing it tried to stat a local file that
    # does not exist, marked the sync failed, and the alias
    # never landed locally.
    local_file = _local_dir() / filename
    nas = _nas_dir()
    if nas is not None and _regular_file_stat(local_file) is None \
            and _regular_file_stat(nas / filename) is not None:
        schedule_pull_back(filename)
    elif nas is not None and _regular_file_stat(local_file) is None \
            and _regular_file_stat(nas / meta["filename"]) \
            is not None and _ready(_local_dir()):
        # Source only in the archive and the alias name could not
        # land there (read-only NAS): copy the archive source
        # straight to the local alias name instead of scheduling
        # a sync of a local file that does not exist.
        try:
            _copy_verified(nas / meta["filename"], local_file,
                           fsync=True)
            _ensure_sidecar(nas / meta["filename"], local_file,
                            force=True)
            _index_add(_local_dir(), filename)
        except OSError as exc:
            log.warning("song cache alias pull failed file=%s: %s",
                        filename, exc)
        schedule_sync(filename)
    else:
        schedule_sync(filename)


_startup_sync_running = False
_STARTUP_SYNC_POLL_SECONDS = 2.0


def _sync_missing_worker(names):
    """Feed startup syncs in batches under the pending cap.

    schedule_sync drops past _MAX_PENDING_SYNCS, so a backlog
    over 64 files used to lose the tail at startup with no
    retry until the next restart (or a lucky lookup). This
    worker holds the tail and queues the next batch as slots
    free; a name schedule_sync refuses for a real reason
    (already verified, backed off, in flight) is done, not
    retried."""
    global _startup_sync_running
    remaining = list(names)
    queued = 0
    try:
        while remaining and not _shutdown.is_set():
            if _nas_dir() is None:
                break
            if not _nas_ready():
                # Mount dropped mid-backlog: park the tail in
                # the deferred set (its feeder waits for the NAS
                # and drains as slots free) instead of dropping
                # it until the next restart or a lucky play of
                # each song.
                log.warning("song cache startup sync deferring "
                            "%d files: NAS not ready",
                            len(remaining))
                for name in remaining:
                    _defer_sync(name)
                remaining = []
                break
            if _pending_count("_sync_to_nas") >= _MAX_PENDING_SYNCS:
                time.sleep(_STARTUP_SYNC_POLL_SECONDS)
                continue
            name = remaining[0]
            if schedule_sync(name):
                queued += 1
                remaining.pop(0)
            elif not _nas_ready():
                log.warning("song cache startup sync deferring "
                            "%d files: NAS not ready",
                            len(remaining))
                for name in remaining:
                    _defer_sync(name)
                remaining = []
                break
            elif _pending_count("_sync_to_nas") \
                    >= _MAX_PENDING_SYNCS - 8:
                # Possibly lost the race for the last slot
                # (queue drained a little since the refusal);
                # keep the name and wait for the next batch.
                # A refusal for a real reason pops once the
                # queue is comfortably below the cap.
                time.sleep(_STARTUP_SYNC_POLL_SECONDS)
            else:
                remaining.pop(0)
    finally:
        with _lock:
            _startup_sync_running = False
        log.info("song cache startup sync queued=%d of %d local "
                 "files, %d left", queued, len(names),
                 len(remaining))


def sync_missing_to_nas():
    """Startup catch-up: push local files the NAS does not have yet
    (e.g. downloaded while the NAS mount was down). Scheduled on
    the sync pool (deduped, bounded, logged) instead of copying
    serially on the caller's thread, where a big backlog blocked
    a default-executor thread for the whole relay copy and raced
    scheduled syncs into the same part files."""
    global _startup_sync_running
    if _shutdown.is_set():
        return
    # Local stale .part sweep at startup: prune only ran on a
    # download landing, so a restart that killed in-flight
    # downloads left ~79MB of parts lying until the next song
    # landed (idle server: forever). _prune_local sweeps
    # parts untouched >600s and enforces the cap.
    try:
        _prune_local(force=True)
    except Exception:
        log.warning("song cache startup prune failed",
                    exc_info=True)
    local, nas = _local_dir(), _nas_dir()
    if nas is None or not _ready(local):
        return
    if not _nas_ready():
        # NAS mount down at boot (the relay often mounts after
        # the container starts): park every local song in the
        # deferred set so the archive catches up when the mount
        # lands, instead of silently staying behind until the
        # next restart or a play of each song.
        try:
            names = [name for name in os.listdir(local)
                     if _parse(name)]
        except OSError as exc:
            log.warning("song cache startup sync scan failed: %s",
                        exc)
            return
        log.warning("song cache startup sync deferring %d files: "
                    "NAS not ready", len(names))
        for name in names:
            _defer_sync(name)
        return
    # Sweep crashed syncs' part files from the archive: prune
    # only scans the local dir, so NAS parts leaked forever,
    # invisible to the index and to cap accounting. Startup is
    # the one place a NAS listdir is already acceptable.
    try:
        now = time.time()
        for name in os.listdir(nas):
            if not name.endswith(".part"):
                continue
            try:
                if now - (nas / name).stat().st_mtime > 600:
                    (nas / name).unlink()
                    log.info("song cache swept stale NAS part "
                             "file=%s", name)
            except OSError:
                pass
    except OSError as exc:
        log.warning("song cache NAS part sweep failed: %s", exc)
    try:
        names = [name for name in os.listdir(local) if _parse(name)]
    except OSError as exc:
        log.warning("song cache startup sync scan failed: %s", exc)
        return
    # Pre-filter against one NAS listing: queueing every local
    # name made each sync re-verify size+sidecar sha over the
    # relay (~0.8s a file, 992 files = 11 minutes of startup
    # churn for an archive that was already complete). Only
    # missing or size-mismatched names queue; same name+size
    # is taken as archived at startup (the heal path on
    # lookup/prune still sha-verifies before trusting it).
    # Any listing failure queues everything: never miss a
    # sync to save a scan.
    try:
        nas_sizes = {}
        with os.scandir(nas) as entries:
            for entry in entries:
                if not _parse(entry.name):
                    continue
                try:
                    if entry.is_file(follow_symlinks=False):
                        nas_sizes[entry.name] = \
                            entry.stat(
                                follow_symlinks=False).st_size
                except OSError:
                    continue
        candidates = []
        for name in names:
            local_stat = _regular_file_stat(local / name)
            if local_stat is None:
                continue
            if nas_sizes.get(name) != local_stat.st_size:
                candidates.append(name)
        log.info("song cache startup sync scan local=%d "
                 "nas=%d candidates=%d", len(names),
                 len(nas_sizes), len(candidates))
        names = candidates
    except OSError as exc:
        log.warning("song cache startup sync NAS scan failed, "
                    "queueing all: %s", exc)
    with _lock:
        if _startup_sync_running:
            log.info("song cache startup sync already running, "
                     "skipping %d files", len(names))
            return
        _startup_sync_running = True
    try:
        threading.Thread(
            target=_sync_missing_worker, args=(names,),
            name="song-cache-startup-sync", daemon=True).start()
    except RuntimeError:
        with _lock:
            _startup_sync_running = False
        log.warning("song cache startup sync spawn failed")
