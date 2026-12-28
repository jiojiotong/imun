"""POST /v1/me/resolve: server-side playback resolution.

Quality tiers flac > flac24bit > 320k > 128k launch staggered by
150-250ms (not gated on each other), health-ordered sources race, and
the first probe-verified address wins after a grace for a higher
tier already in flight (300ms foreground, 1.2s prefetch, 4s in a
tier-upgrade race, which a fresh low-tier win now schedules at once
instead of waiting for a later play to notice the low file). The
cross-platform identity search
(tx/kg/kw) plus its alternate race run concurrently with the
carried-platform race (delayed briefly when the carried race can win
on its own, so its search calls do not contend with playback);
whichever confirms first cancels the other. A confirmed address is
cached 30 minutes, served without re-probing while freshly verified
(the prefetch-to-tap window) and re-probed after that; an
unconfirmed (probe-timeout) winner is cached for 180s at once and
re-probed in the background, evicted if that probe fails, so a
prefetch win is still a hit at the tap instead of a fresh race.
Cache identity carries a coarse duration bucket, but lookups also
try the no-duration-bucket alias (resolved entries are stored under
both keys, files are alias-migrated), so the same recording queued
with slightly different duration metadata does not miss a warm
cache. An explicit quality reuses a cached address at or below
that tier, never above it.
Concurrent resolves of the same song at the same tier -- prefetch, cache-fill
and the tap itself -- merge into one race (inflight dedupe); every
caller that is a play still writes its own playback log.
"""
import asyncio
import contextvars
import hashlib
import json
import logging
import math
import os
import re
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from functools import lru_cache, wraps
from pathlib import Path
from typing import Literal
from urllib.parse import urljoin, urlsplit

from fastapi import APIRouter, Body, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy import func, select

from . import audio_sources, playback_logs, song_cache
from .config import settings
from .db import AudioSource, SessionLocal
from .lx_runtime import EXECUTOR, LXError, LXTimeout, pool
from .ops import runtime
from .security import current_user

router = APIRouter()
log = logging.getLogger("imun.resolve")
logger = log  # _resolve_track has a `log` parameter shadowing this

AUTO_ORDER = ["flac", "flac24bit", "320k", "128k"]
TOKEN_ORDER = ["128k", "320k", "flac", "flac24bit"]
TIER_LAUNCH_DELAYS = [0.0, 0.15, 0.35, 0.6]  # stagger only; tiers never gate each other
HIGHER_TIER_GRACE = 0.3                    # max wait for a higher tier after a live hit
BACKGROUND_HIGHER_TIER_GRACE = 1.2         # prefetch: no listener waits, and
                                # this race decides the cached tier for
                                # the tap; 0.3s cut every flac candidate
                                # slower than ~1.05s total (320k launches
                                # at +0.35s, wins at ~0.75s, grace ends
                                # 1.05s) even though waiting costs the
                                # listener nothing
UPGRADE_HIGHER_TIER_GRACE = 4.0            # tier-upgrade race: a playable
                                # low-tier copy already exists, so a
                                # low live hit must not beat a flac
                                # candidate still in flight -- the old
                                # shared 0.3s grace made the upgrade
                                # race replay the original race and
                                # usually re-win the same low tier,
                                # then burn the full retry spell
BACKGROUND_MIN_HIGHER_EXPOSURE = 4.5
                                # prefetch: a higher-tier candidate
                                # gets at least this long from its
                                # own call before a low live hit may
                                # cut it. The 1.2s grace alone ends
                                # ~1.85s after race start (320k/flac
                                # wins ~0.65s), but a flac24bit
                                # candidate's pipeline is call +
                                # unwrap (<=1s) + probe (<=2s
                                # background) in series -- it was
                                # cut mid-probe on production even
                                # when the source had answered. The
                                # old 3.0s floor still cut it there
                                # (tier grace cut winner=flac
                                # best_cut=flac24bit grace=1.2s on
                                # production): a source answering
                                # at ~2.5s needs its probe window
                                # on top, and no listener waits on
                                # a prefetch -- only races whose
                                # higher tier is still pending at
                                # the old floor pay the difference.
BACKGROUND_PRESSURE_EXPOSURE = 1.2
                                # queue-pressure shrink of the
                                # floor above: while next-track
                                # items are QUEUED on the prefetch
                                # gate, a background race that
                                # already holds a playable winner
                                # must not keep its slot for the
                                # full 4.5s tier hunt -- the queued
                                # songs have no address at all yet,
                                # and a low winner cut here is
                                # below-desired, so finish()
                                # schedules the (slotless) upgrade
                                # race to recover the tier.
                                # Production 2026-12-22: prefetch
                                # done 5.9-10s with high queue_ms;
                                # replaying a 10-item next batch
                                # (identity ~1.4s + 4.5s exposure
                                # service) queues items 5-8 ~5.9s
                                # and 9-10 ~11.8s behind 4 slots.
                                # No queued item at the race's
                                # own priority or higher -> full
                                # floor, unchanged (a head batch
                                # queued behind its own wave DOES
                                # shrink it: see
                                # _prefetch_queue_pressure).
                                # Upgrade races never shrink
                                # (no slot held).
BACKGROUND_PRESSURE_PHASE_GRACE = 1.2  # same shrink for the
                                # cross-phase sibling wait
                                # (phase_grace in _resolve_track_inner)
UPGRADE_MIN_HIGHER_EXPOSURE = 6.0
                                # upgrade race: same floor, longer.
                                # Grace 4s from a ~0.7s flac win
                                # ends ~4.7s, still inside a slow
                                # flac24bit call (5s candidate
                                # timeout) + probe; production cut
                                # it there repeatedly and the
                                # inconclusive 900s spell just
                                # replayed the same cut. No
                                # listener waits on an upgrade.
TIER_LATENCY_MIN_SAMPLES = 3   # proven genuine deliveries at the
                                # claimed tier before a source's
                                # exposure floor may shrink (below)
TIER_LATENCY_SAMPLES = 16      # ring of recent genuine latencies
TIER_LATENCY_MARGIN = 2.0      # floor = slowest recent genuine
TIER_LATENCY_SLACK_SECONDS = 0.5  # delivery x margin + slack,
TIER_LATENCY_MIN_FLOOR = 2.0   # clamped to [this, full exposure]:
                                # the 4.5s background floor exists
                                # for a source answering at ~2.5s
                                # plus probe; a source that has
                                # proven three genuine flac24bit
                                # deliveries all inside 0.8s total
                                # (call+unwrap+probe) does not
                                # need 4.5s of prefetch slot held
                                # on the song where it hangs --
                                # 2x its slowest proven delivery
                                # + 0.5s (2.1s there) still covers
                                # a genuine delivery far slower
                                # than any it has made, and an
                                # unknown/slow source keeps the
                                # full floor untouched
FAKE_TIER_STRIKES = 2       # proven claimed>actual verdicts on
                                # DISTINCT songs before that claimed
                                # tier is benched (per tier, see
                                # _note_fake_tier): one song may simply have
                                # no lossless copy upstream (the
                                # script answers 320k instead of an
                                # error), but production showed the
                                # same source claiming flac24bit and
                                # delivering 320k song after song --
                                # with no penalty it kept the
                                # first-wave flac24bit slot, earned
                                # health success + winner boost for
                                # the fake, and its fast 320k bytes
                                # armed the grace clock against the
                                # genuine flac24bit candidate.
FAKE_TIER_BENCH_SECONDS = 24 * 3600
                                # the proven-fake claimed tier
                                # is not raced for this source+
                                # platform; every other tier still
                                # races (the flac it really serves
                                # is playable). A genuine delivery
                                # at that tier clears its strikes
                                # and bench at once; a genuine
                                # lower tier clears nothing above
                                # itself. 1800s expired during any
                                # idle half hour, so the fake tier
                                # re-entered the first wave on the
                                # next listening session and paid
                                # the same verdict again.
FAKE_TIER_STRIKE_MEMORY_SECONDS = 7 * 86400
                                # strikes outlive the bench: a
                                # repeat fake days later is the
                                # same pattern, not a fresh lone
                                # catalogue gap. Only a genuine
                                # delivery (or a script-hash
                                # change, part of the key) clears
                                # them sooner.
WAVE_DELAY = 1.0                  # second wave only if first wave has not won by then
BACKGROUND_WAVE_DELAY = 0.35      # prefetch/upgrade: a second-wave flac
                                # source (index>=4 or demoted) launching
                                # at +1.0s answered at 1.4-2.5s, after
                                # the background grace from a ~0.75s
                                # 320k win had already ended (~1.95s);
                                # no listener waits, so launch it
                                # sooner and let the grace judge it
UPGRADE_TIER_LAUNCH_DELAYS = [0.0, 0.15, 1.2, 1.6]
                                # upgrade race only, relative to the
                                # best tier present: low tiers launch
                                # late so their live hit cannot start
                                # the grace clock before flac has had
                                # a fair run (320k at +0.35s winning at
                                # ~0.75s was the clock flac kept losing
                                # to). No flac present -> best rank is
                                # low and the delays collapse as usual
FIRST_WAVE = 4
TOTAL_BUDGET = 9.0
BACKGROUND_TOTAL_BUDGET = 12.0  # prefetch: identity search (6s) plus the
                                # alternate race must both fit; sharing the
                                # 9s tap budget left the pick arriving with
                                # no budget left to race
UPGRADE_TOTAL_BUDGET = 20.0     # upgrade: file lookup (2s) + identity
                                # search (6s) + a 4s tier grace after a
                                # low win never fit the 12s prefetch
                                # budget when the search was slow, so
                                # budget_end -- not the grace -- cut
                                # the flac candidate and the upgrade
                                # landed the same 320k it was meant to
                                # replace (production 2026-12-20).
                                # No listener, no prefetch slot held
LOAD_DEADLINE = 1.5                        # only for sources with no declared capabilities
CANDIDATE_TIMEOUT = 5.0                    # server upstreams are slower than phone-local
PROBE_TIMEOUT = 1.0
QS_PROBE_TIMEOUT = 1.8          # qs foreground only: the Qishui CDN
                                # cold probe measured 2.48s (0.26s
                                # on keepalive reuse), so the 1.0s
                                # cap left 7/8 cold qs winners
                                # unconfirmed and every one then
                                # paid the 0.7s fallback grace for
                                # nothing. 1.8s confirms the warm-
                                # ish band inside the race; the
                                # truly cold tail still falls back
                                # unconfirmed. Other platforms keep
                                # 1.0s, background keeps 2.0s, and
                                # the race budget still caps it --
                                # the extra wait is only spent when
                                # qs is the candidate in hand.
BACKGROUND_PROBE_TIMEOUT = 2.0  # prefetch has no listener waiting: a slow
                                # CDN probe must not turn a playable
                                # address into an unconfirmed fallback
QS_HIGHER_TIER_GRACE = 0.5      # a confirmed qs win BELOW the best
                                # pending tier no longer ends the
                                # race outright: a 128k-only qs
                                # source (or a demoted fake
                                # flac24bit) confirming first used
                                # to cut a genuine flac already in
                                # flight. It gets this short grace
                                # to confirm; a qs win at the best
                                # pending tier still wins at once.
QS_BACKGROUND_HIGHER_TIER_GRACE = 1.2
                                # prefetch: the normal tier grace,
                                # but without the 4.5s exposure
                                # floor -- qs direct still settles
                                # fast, it just may not pre-empt a
                                # higher tier already racing.
FALLBACK_GRACE = 0.7   # unconfirmed address wins if nothing confirms within this
PHASE_FALLBACK_GRACE = 0.5  # sibling phase's extra grace after a fallback;
                            # stacked on FALLBACK_GRACE it used to hold an
                            # in-hand address for 2.4s of pure waiting
                            # (production unconfirmed wins at ~9s total)
IDENTITY_TIMEOUT = 5.0                     # no carried ID at all
IDENTITY_FALLBACK_TIMEOUT = 6.0            # carried platform may still win;
# production 2026-12-19: only kw declares search (2 searchers,
# 1.3-1.5s per call), so the old 3.0s cap + 1.2s keyword soft
# cap abandoned every search before it answered and no song
# played at all once the identity cache was cold. Total budget
# is 9s; the pick race after a 6s search still fits.
CACHE_TTL = 30 * 60
CACHE_LIMIT = 500
HEALTH_CAP = 20
DEMOTE_STREAK = 5            # consecutive failures before second-wave demotion
DEMOTE_PROBATION_SECONDS = 1800  # demoted source retries first wave after this
DEMOTE_PENALTY = 50
PREFETCH_LIMIT = 10
PREFETCH_CONCURRENCY = 4    # production 2026-12-21 (213 prefetch
                            # dones): queue_ms p75=5090, 46/213
                            # queued >=6s behind 3 slots while a
                            # cold race holds its slot through
                            # identity search + tier exposure.
                            # Replaying those arrivals/work times
                            # through the gate, 4 slots cut the
                            # simulated queue p75 4163 -> 1494ms
                            # (5 slots: 0, but worker pending /
                            # search contention was already visible
                            # at 3 -- busy is the guardrail, and
                            # foreground keeps its pending reserve
                            # either way)
PREFETCH_QUEUE_LIMIT = 20   # queued+running prefetch tasks, hard bound
# Prefetch priorities: the playing song's own resolve is foreground
# and never queues here at all; inside the queue the next-track
# window outranks playlist-head / catalog preheat. One FIFO
# semaphore for both meant a head/catalog batch (6 songs, two
# waves at 3 slots) held every slot while the actual next tracks
# waited queue_ms=4194/4493 behind songs nobody had pressed play
# on yet (production 2026-12-20 playlist cold start).
PREFETCH_PRIORITY_NEXT = 0
PREFETCH_PRIORITY_HEAD = 1
LOOKUP_TIMEOUT = 0.8        # file-cache lookup off the event loop, capped
FILE_LOOKUP_BUDGET_SECONDS = 1.2   # ALL digests of one tap together:
                            # sequential per-digest caps stacked to
                            # 0.8s x digests in front of the race
                            # when the NAS relay was slow (production
                            # 2026-12-20 lookup-timeout/slots around a
                            # 7390ms resolve). Local hits are ~ms and
                            # never approach this; only a slow archive
                            # spends it, then the race starts.
BACKGROUND_FILE_LOOKUP_BUDGET_SECONDS = 2.0  # prefetch: no listener
FILE_HIT_GRACE_DESIRED = 0.05  # foreground only: a CONFIRMED
                            # desired-tier address in hand waits
                            # only this long for the file lookup
                            # to beat it. The full grace below
                            # held warmed taps ~300ms behind a
                            # slow NAS-relay lookup for a local
                            # file of the same tier the verified
                            # address already serves (production
                            # cache-hit resolves at ~378ms); a
                            # local lookup answers inside 50ms,
                            # and finish() re-ensures the file
                            # download either way. Below-desired
                            # or unconfirmed addresses keep the
                            # full grace: the file may be better
                            # or confirmed where the address is
                            # not. Background keeps it too: no
                            # listener waits, and the file is
                            # what the tap should stream.
FILE_HIT_GRACE = 0.3        # resolved-address hit in hand: how long to
                            # still wait for a file hit to beat it.
                            # Production 2026-12-19: the file lookups
                            # (three digests, NAS relay) burned their
                            # full caps serially in front of an
                            # already-warm address -- 2401ms and
                            # 1707ms resolves for prefetched songs,
                            # indistinguishable from no prefetch.
UPGRADE_RETRY_SECONDS = 1800  # auto+128k file-cache upgrade re-race spell
UPGRADE_RETRY_SECONDS_320K = 6 * 3600  # auto+320k upgrade spell: 320k is
                              # already good, re-racing it every half
                              # hour for a flac that may not exist
                              # burns source calls for little gain
UPGRADE_INCONCLUSIVE_RETRY_SECONDS = 900
                              # upgrade landed low again but flac was
                              # never proven absent (grace-cut, busy,
                              # unconfirmed, or no flac candidate on
                              # the identity platform at all): the
                              # full spell above used to burn on that
                              # inconclusive race, so the song sat at
                              # 320k for 6h on one cut candidate.
                              # Re-race on a later play after this;
                              # only an all-dead flac field earns
                              # the long spell
RESOLVED_FRESH_SECONDS = 180  # verified this recently: serve, no re-probe
RESOLVED_PROBE_BUDGET = 1.5   # total stale-entry re-probe budget on a
                              # foreground tap, across every tier/alias
                              # key: serial per-entry probes used to
                              # stack several PROBE_TIMEOUTs in front
                              # of the race they were meant to skip
BACKGROUND_RESOLVED_PROBE_BUDGET = 4.0
UNCONFIRMED_CACHE_TTL = 180   # unconfirmed winner: short-lived until the
                              # background re-probe confirms or evicts it
CONFIRM_RETRY_DELAY = 30.0    # one delayed re-probe after a confirm
                              # timeout/network verdict (still inside
                              # the short TTL), then it is left to expire
HEALTH_HALF_LIFE_SECONDS = 30 * 86400  # musicUrl s/f score decay:
                              # search health decayed (below) but the
                              # music score did not, so a source that
                              # won 20 straight a year ago (s=cap,
                              # score 40) outranked every healthy
                              # source forever in a long-lived
                              # process -- the 30-day flush prune
                              # only ever applied on restart
WINNER_BONUS_TTL_SECONDS = 86400  # last-winner boost expiry: the
                              # persisted winner had no timestamp,
                              # so a win from before a long idle /
                              # disable spell resurrected whole on
                              # re-enable and jumped the first wave
SEARCH_HEALTH_HALF_LIFE_SECONDS = 7 * 86400  # search ss/sf decay: a
                              # source that searched badly a month ago
                              # must not stay buried behind unknowns
LEADER_GRACE_SECONDS = 3.0    # foreground follower gives a background
                              # leader this long (from ITS start) before
                              # racing its own resolve alongside
LEADER_WAIT_SLACK_SECONDS = 2.0  # follower wait past the leader's own
                              # budget (finish/cache bookkeeping) before
                              # giving up on a hung leader; the leader
                              # itself is never cancelled by a follower
IDENTITY_KEYWORD_SOFT_CAP = 2.5  # a keyword that has an answer never eats
                                # the whole budget; at 2.0s of a 3.0s budget
                                # the second keyword starved and the search
                                # missed. A keyword with ZERO answers is
                                # exempt (see _search_identity_inner):
                                # production 2026-12-19, three keywords
                                # sliced the budget 2.5+2.5+1 and every
                                # >2.5s search was cancelled unanswered,
                                # then re-searched from zero on the same
                                # two kw workers
BACKGROUND_IDENTITY_TIMEOUT = 6.0  # prefetch has no listener: search longer
BACKGROUND_IDENTITY_SLOW_ROUND_SECONDS = 1.8
                              # depleted searcher pool (<= the
                              # bench floor) + a first keyword
                              # round slower than this (healthy
                              # kw answers in 1.3-1.5s) that every
                              # platform answered with no exact
                              # hit: the remaining keyword
                              # variants are speculative re-asks
                              # of the same 1-2 searchers, and
                              # running them serially held the
                              # prefetch slot for a 4.3s miss
                              # (production 2026-12-22, searchers
                              # 1-2) while queue_ms behind it hit
                              # 9.6s. Background stops there and
                              # takes the retry cooldown; a tap
                              # still searches every keyword fresh
BACKGROUND_KEYWORD_SOFT_CAP = 2.5
BACKGROUND_IDENTITY_CONCURRENCY = 4  # prefetch identity searches running
                                # at once, globally, matching prefetch
                                # concurrency: at 2 the third song of
                                # every warm batch queued a full search
                                # (~1.4s) behind the slot before its own
                                # search started, and the queue wait ate
                                # its deadline (production 2026-12-20
                                # warm-batch tail at 7-12s, busy=0 and
                                # no upstream refusals -- the cap, not
                                # the upstream, was the serializer).
                                # Per platform the least-loaded
                                # searcher launches first (hedge rules
                                # below; _search_active spreads
                                # concurrent searches over the two kw
                                # searchers instead of piling all of
                                # them on the healthiest), so 4 songs
                                # put at most 2 first-wave calls on
                                # one searcher; foreground searches
                                # bypass this cap
IDENTITY_PHASE_DELAY = 0.3   # carried race gets a head start over searching.
                            # Owner decision 2026-12-27: qs direct
                            # (the catalog itself is Qishui, no
                            # cross-platform identity match needed)
                            # races FIRST, ahead of identity search
                            # and alternate platforms -- including a
                            # qs-only carried race and background
                            # prefetch. The known cost is accepted:
                            # the qs sources cap at 320k in practice
                            # (Molan claims flac24bit, delivers
                            # 320k), so a qs win can pre-empt a
                            # genuine flac from another platform;
                            # the upgrade race still hunts the
                            # higher tier afterwards. qs failing or
                            # timing out only costs this 0.3s before
                            # the identity phase starts.
SEARCHER_HEDGE_SECONDS = 1.8  # per platform only the healthiest searcher
                            # launches first; the second launches on its
                            # error/busy, on an answer with no exact hit,
                            # or after this hedging window with no answer
                            # (a healthy kw search answers in 1.3-1.5s,
                            # so hedging sooner would fire both anyway)
FOREGROUND_SEARCHER_HEDGE_SECONDS = 1.6
                            # foreground pace only (a tap, or a
                            # background leader a tap promoted): just
                            # past the 1.3-1.5s healthy band, so a
                            # healthy first searcher still answers
                            # alone and a slow-but-healthy one is
                            # never cut -- the hedge only races it.
                            # The 1.8s background window never actually
                            # fired: hedge 1.8 + min window 1.6 >
                            # soft cap 2.5, so hedge_due's prospective
                            # window check held every timed hedge to
                            # the 2.5s soft-cap expiry, and a hung
                            # first searcher held the first song's
                            # pick to 2.5 + 1.4 = ~3.9s of identity
                            # search alone (production 2026-12-22
                            # first-song resolve 5.5s, both kw
                            # searchers timing out at 3.5s). A
                            # zero-answer foreground hedge now
                            # launches at 1.6s and the soft cap
                            # extends to give it its minimum window
                            # (see hedge_window_ok / launch_hedges);
                            # background keeps the 1.8s window and
                            # the soft-cap hedge, so a prefetch batch
                            # does not pile hedges onto the same two
                            # workers earlier than it already did
IDENTITY_MISS_CACHE_SECONDS = 300  # catalog-absence miss: prefetch stops
                                   # re-searching it for this long (a tap
                                   # always searches fresh)
IDENTITY_RETRY_COOLDOWN_SECONDS = 45  # busy/error/abandoned miss (absence
                                   # NOT proven): prefetch still backs
                                   # off briefly instead of re-asking the
                                   # same saturated/dead searchers on
                                   # every batch; a tap searches fresh.
                                   # Consecutive unproven misses of the
                                   # same song double it (45/90/180,
                                   # capped below): a fixed 45s meant a
                                   # song whose searchers stayed dead/
                                   # benched was re-searched -- and
                                   # re-logged as a miss -- every 45s
                                   # for as long as it sat in the
                                   # prefetch queue, forever
IDENTITY_RETRY_COOLDOWN_MAX_SECONDS = 300  # cap on the doubling
                                   # above, aligned with the proven-
                                   # absence miss cache: an unproven
                                   # miss still retries sooner than a
                                   # proven one is re-checked, just
                                   # not on a fixed 45s drumbeat
SEARCH_LAUNCH_FLOOR_SECONDS = 0.25  # never launch a searcher (first,
                                   # hedge, or next keyword) with less
                                   # than this left: it cannot answer,
                                   # and its timeout used to count as a
                                   # search-health failure for a call
                                   # that was barely asked
SEARCH_UNSUPPORTED_COOLDOWN_SECONDS = 1800  # repeat offence: a
                                   # source declaring search but
                                   # answering "unsupported" again
                                   # after a probe/expiry, with no
                                   # answer in between, is not asked
                                   # again for this long, per script
                                   # hash; it also leaves the absence
                                   # proof, so its permanent error no
                                   # longer blocks negative-caching a
                                   # proven miss
SEARCH_UNSUPPORTED_FIRST_COOLDOWN_SECONDS = 300  # first offence
                                   # only: one "unsupported" may be a
                                   # keyword/song-specific upstream
                                   # refusal misread as capability
                                   # (production 2026-12-20: declared=5
                                   # searchers=1, unsupported_benched=3
                                   # -- three searchers dead 30min on
                                   # one error each, foreground too).
                                   # Graduated: 300s, then the 1800s
                                   # above if the probe repeats it; an
                                   # answer resets the streak, and a
                                   # depleted pool probes it back
                                   # early (SEARCH_BENCH_PROBE_AFTER)
SEARCH_UNSUPPORTED_PROVEN_STREAK = 3  # consecutive unsupported
                                   # verdicts at/above this are proven
                                   # incapable, not a misread refusal:
                                   # the searcher is no longer probed
                                   # back while the healthy pool meets
                                   # the floor (the uncovered-platform
                                   # clause restored it beyond the
                                   # floor, and as its platform's sole
                                   # searcher it launched first-wave
                                   # every probe round -- production
                                   # 2026-12-22 裤佬SVIP streak 14,
                                   # bench 1800s, still restored/
                                   # probed). Below the floor its
                                   # probe interval keeps doubling
                                   # past the 480s cap up to the full
                                   # bench (see _bench_probe_after),
                                   # so recovery is bench expiry or a
                                   # script-hash change, not a
                                   # half-open drumbeat
SEARCH_UNSUPPORTED_LONG_STREAK = 10
                                   # at/above this many consecutive
                                   # unsupported verdicts the bench
                                   # stops being 1800s: production
                                   # 裤佬 reached streak 55 by being
                                   # re-probed every 30 minutes for
                                   # a capability it provably does
                                   # not have. Recovery is the long
                                   # bench below or a script-hash
                                   # change (the hash is in the key).
SEARCH_UNSUPPORTED_LONG_COOLDOWN_SECONDS = 7 * 86400
HEDGE_MIN_WINDOW_SECONDS = 1.6     # a hedge launched with less than
                                   # this left before the keyword cap
                                   # cannot answer (kw search takes
                                   # 1.3-1.5s): launching it only bought
                                   # an abandoned count and worker
                                   # contention with the searcher that
                                   # was about to answer. At 1.0 the
                                   # common miss shape still hedged --
                                   # first searcher answers empty at
                                   # ~1.4s, 1.1s of the 2.5s soft cap
                                   # left, hedge abandoned at the cap
                                   # every keyword (production
                                   # 2026-12-20 abandoned=1 on nearly
                                   # every identity miss)
KEYWORD_LAUNCH_FLOOR_SECONDS = 1.6  # same floor for starting the NEXT
                                   # keyword: launched with less than a
                                   # search latency left it cannot
                                   # answer, counts abandoned, blocks
                                   # the negative cache, and holds the
                                   # identity slot + a searcher worker
                                   # to the deadline for nothing
SEARCH_SLOW_BENCH_SECONDS = 600    # repeat offence (first is the
                                   # shorter bench below): a searcher
                                   # abandoned after a fair window
                                   # (below) is benched for
                                   # BACKGROUND searches this long: the
                                   # slow platform searcher never answers
                                   # inside the soft cap, so every keyword
                                   # of every song re-asked it, its
                                   # platform never joined the absence
                                   # proof, and the miss could never
                                   # negative-cache -- prefetch re-paid
                                   # the full search after every 45s
                                   # retry-cooldown (production
                                   # 2026-12-20 不如当你死掉了就好
                                   # answered=2 abandoned=1
                                   # negative_cached=False, repeatedly).
                                   # Foreground taps still ask it: a tap
                                   # is one song, not a batch storm
SEARCH_SLOW_FIRST_BENCH_SECONDS = 180  # first slow bench only: one
                                   # abandonment may be worker
                                   # contention (3 prefetches + a tap
                                   # on the same searchers), not a
                                   # slow platform. A repeat with no
                                   # answer in between earns the 600s
                                   # above; an answer resets the streak
SEARCH_SLOW_FAIR_WINDOW_SECONDS = 2.0  # abandonment only benches when
                                   # the searcher ITSELF had at least
                                   # this long (past the 1.3-1.5s
                                   # healthy answer time): a hedge
                                   # launched into a short cap window
                                   # was set up to be abandoned by us,
                                   # not by its speed, and benching it
                                   # 600s for a sliver it never got to
                                   # run depleted the pool (production
                                   # 2026-12-20 searchers=1). The
                                   # PLATFORM clock still decides the
                                   # absence proof: a platform running
                                   # this long unanswered leaves the
                                   # proof this round even when its
                                   # late hedge earns no bench. A cut
                                   # because an acceptable exact hit
                                   # already landed (grace/confident)
                                   # never benches either: we stopped
                                   # waiting because we had the song
SEARCH_CALL_TIMEOUT_SECONDS = 3.5  # one pool.call never eats the whole
                                   # 6s identity deadline: a hung
                                   # searcher used to hold its worker
                                   # (and the absence proof) to the
                                   # deadline, leaving no window for
                                   # the hedge or the next keyword.
                                   # Healthy search answers in
                                   # 1.3-1.5s; 3.5s is generous
SEARCH_ERROR_BENCH_SECONDS = 180   # a searcher that times out, or
                                   # errors repeatedly (below), is
                                   # benched for BACKGROUND searches
                                   # this long: prefetch re-asked the
                                   # same dead searcher on every batch
                                   # and its platform blocked every
                                   # absence proof. Short, because an
                                   # error may be transient; a tap
                                   # still asks it. Repeat offences
                                   # double it (360/720, capped below):
                                   # the half-open probe interval also
                                   # doubles (120/240/480), and a bench
                                   # capped at 180s EXPIRED before the
                                   # 240/480s probe was due, so a
                                   # searcher timing out every time
                                   # (production 溯音/非常刀 kw 3500ms)
                                   # returned as fully healthy every
                                   # 180s and paid another full call
                                   # timeout -- the probe backoff was
                                   # bypassed by bench expiry
SEARCH_ERROR_BENCH_MAX_SECONDS = 720  # cap on the doubling above:
                                   # still inside the 480s probe cap
                                   # plus a recovery window, and a tap
                                   # asks it regardless
SEARCH_ERROR_REPEAT_THRESHOLD = 2  # consecutive generic errors before
                                   # the short bench above (a timeout
                                   # benches at once); one error may
                                   # be a blip, two in a row is a
                                   # pattern. An answer resets it
SEARCH_TIMEOUT_FIRST_BENCH_SECONDS = 60  # a FIRST timeout benches
                                   # only this long: one timeout under
                                   # prefetch contention is weak
                                   # evidence (production 2026-12-20
                                   # 非常刀 timeout-benched 180s while
                                   # the pool was already at 1). A
                                   # repeat timeout, or generic errors
                                   # reaching the threshold, earns the
                                   # full 180s above, doubling on
                                   # further repeats (see there)
SEARCH_MIN_SEARCHERS = 2           # bench floor: benches may thin
                                   # the pool, never below this many
                                   # searchers while a probe-aged
                                   # benched searcher exists to put
                                   # back as hedge. Restoring only
                                   # when EMPTY left production at
                                   # declared=5 searchers=1 (3
                                   # unsupported + 1 error): no hedge,
                                   # one platform, and that searcher's
                                   # next error/slow round killed
                                   # identity for prefetch outright
SEARCH_BENCH_PROBE_AFTER_SECONDS = 60  # half-open probe: a bench
                                   # this old may be probed back in
                                   # (as hedge, behind every healthy
                                   # searcher) when the pool is below
                                   # the floor, when no searcher
                                   # remains, or -- slow/error only --
                                   # when its platform has no healthy
                                   # searcher left. A probe that
                                   # answers clears the bench; one
                                   # that fails re-benches fresh.
                                   # Fresh benches are respected: the
                                   # searcher just proved itself
                                   # dead/slow. Two guards keep the
                                   # probe half-open rather than a
                                   # floodgate (production 2026-12-20
                                   # declared=5 searchers=1
                                   # unsupported_benched=3, and the
                                   # timeout searcher re-benched on a
                                   # 3500ms timeout round after
                                   # round): the probe is single-flight
                                   # (_search_probe_claims -- every
                                   # concurrent prefetch used to
                                   # restore and probe the same aged
                                   # bench at once, and the worker
                                   # contention timed every probe out),
                                   # and the probe interval doubles per
                                   # consecutive failure (below), so a
                                   # searcher that keeps failing its
                                   # probe is not re-probed every 60s
                                   # forever, bypassing its 180-1800s
                                   # bench a minute at a time
SEARCH_BENCH_PROBE_MAX_SECONDS = 480  # cap on the doubling probe
                                   # interval above (60/120/240/480):
                                   # a repeatedly failing searcher
                                   # still gets a recovery chance
                                   # inside its longest bench, just
                                   # not one costly timeout a minute
DEAD_ENDPOINT_BENCH_SECONDS = 1800  # first offence; repeats escalate
DEAD_ENDPOINT_BENCH_LADDER = (1800, 7200, 86400, 7 * 86400)
GRACE_CUT_BENCH_THRESHOLD = 8   # consecutive grace cuts (called,
                                # fair exposure, no delivery) before
                                # a source+platform benches: grace
                                # cuts recorded no health verdict,
                                # so 杰翔 was cut 54 races running
                                # and kept launching first-wave
                                # (dig round 6; the dead-endpoint
                                # ladder is the model)
GRACE_CUT_BENCH_LADDER = (600, 1800, 7200)
GRACE_CUT_FAIR_SECONDS = 0.8    # exposure a cut candidate must
                                # have had to count (a qs win at
                                # 0.7s + 0.3s grace is not evidence)
GRACE_CUT_STREAK_MEMORY_SECONDS = 7 * 86400
DEAD_STREAK_MEMORY_SECONDS = 7 * 86400  # a source+platform whose returned
                                   # address host is NXDOMAIN (域名不存在)
                                   # does not race at all for this long
                                   # (_build_buckets drops it, and a
                                   # candidate built before the bench
                                   # landed short-circuits in
                                   # _run_candidate before musicUrl);
                                   # its dead host also short-circuits
                                   # unwrap+probe whoever returns it.
                                   # Second-wave demotion alone was not
                                   # enough: the background wave delay
                                   # is 0.35s, so any healthy candidate
                                   # slower than that still launched
                                   # the dead source and paid a musicUrl
                                   # call on every song, and a tier
                                   # bucket holding only the dead
                                   # source launched it first-wave
                                   # (production 2026-12-20/22 幻音音源
                                   # music-dl.sayqz.com dead in batch
                                   # after batch). Recovery is bench
                                   # expiry or a script-hash change
                                   # (the hash is part of the key)
PREFETCH_SATISFIED_SECONDS = 600   # a song whose prefetch just resolved
                                   # 200 is not re-queued by the next
                                   # rewarm batch while its address is
                                   # still warm: file-cache-only cached
                                   # checks re-queued every below-tier
                                   # file / address-only song on every
                                   # switch (production 2026-12-20:
                                   # 53/99 prefetch dones were <200ms
                                   # address hits, cached=0 on all 24
                                   # batches), occupying prefetch slots
                                   # and file-lookup slots ahead of cold
                                   # songs. 600s matches the download
                                   # failure backoff, so skipping the
                                   # re-ensure loses no retry the
                                   # download layer would have accepted
IDENTITY_SHORT_PICK_SECONDS = 900  # an acceptable pick that is not
                                   # 24h-cacheable (far-off duration,
                                   # partial singer coverage) is still
                                   # filed briefly: prefetch found it,
                                   # then the tap re-searched from zero
                                   # minutes later (production
                                   # 2026-12-20 foreground miss after a
                                   # prefetch 200). Peek re-gates it
                                   # against the filing request's
                                   # duration, and it never persists

# Per-process (single uvicorn worker): resolved-address cache and
# identity cache. Source health + last winner also live in memory but
# are persisted to the song-cache dir (a mounted volume) so a restart
# does not re-learn that a source is dead from scratch: production
# logs showed sources with 84/74/28 failures and zero successes still
# racing in the first wave after every deploy.
_health = {}                 # id -> {s, f, streak, last_fail, last_ok}
_health_loaded = False
_health_loading = False
_identity_loading = False
_health_lock = threading.Lock()
# Serializes the actual file writes; _health_lock only guards the
# in-memory dicts and is taken on the event loop (scoring/record),
# so no file IO may happen under it.
_persist_lock = threading.Lock()
_health_timer = None
_health_dirty = False        # records landed since the last snapshot
_identity_dirty = False
_last_winner = None
_last_winner_at = 0.0          # wall time of that win (bonus TTL)
_last_winner_platform = None  # winner boost is same-platform only: a
                              # wy win says nothing about that source's
                              # tx upstream
_resolved_cache = {}
_resolved_probe_inflight = {}  # id(entry) -> (Task[verdict], leader timeout)
_retired_sources = {}   # (source_id, script_hash) -> monotonic expiry
_search_unsupported_until = {}  # (source_id, script_hash, platform,
                               # action) -> monotonic expiry: the
                               # bench is per SPELLING, so a source
                               # whose "search" is unsupported but
                               # whose "musicSearch" was never tried
                               # is not benched whole
_search_slow_until = {}    # (source_id, script_hash, platform)
                               # -> monotonic expiry (background
                               # searches only, see SEARCH_SLOW_BENCH)
_search_error_until = {}   # same key -> monotonic expiry (background
                               # only, see SEARCH_ERROR_BENCH_SECONDS)
_search_error_streak = {}  # same key -> consecutive generic errors
_search_unsupported_streak = {}  # (source_id, script_hash, platform,
                               # action) -> consecutive unsupported
                               # verdicts with no answer between
                               # (graduated cooldown, see constants)
_search_slow_streak = {}   # (source_id, script_hash, platform) ->
                               # consecutive slow benches, same idea
_search_bench_noted_at = {}  # (source_id, script_hash, platform,
                               # [action,] kind) -> monotonic time
                               # the bench was (re)noted: probe
                               # eligibility is bench AGE, not time
                               # to expiry, so a 600/1800s bench can
                               # half-open probe after 60s while a
                               # fresh bench is left alone. A bench
                               # with no noted time (never noted by
                               # this process) is treated as fresh
_search_probe_claims = {}  # (source_id, script_hash, platform,
                           # kind) -> [count, monotonic expiry]:
                           # in-flight half-open probes of that
                           # bench. Claimed on restore, released
                           # when the probe's verdict lands
                           # (bench cleared or re-noted); the
                           # expiry is only a backstop for a
                           # restored hedge that never launched
                           # (healthy searcher answered first),
                           # so a claim can never wedge probing
_search_active = {}        # (source_id, platform) -> identity
                           # search calls in flight right now.
                           # Every concurrent search launched the
                           # same healthiest kw searcher first
                           # (3 prefetches = 3 calls on one worker,
                           # the hedge idle), so pick latency
                           # carried that worker's queue; the
                           # keyword queue now orders by this
                           # count, health breaking ties.
_dead_endpoints = {}       # (source_id, script_hash, platform)
                               # -> (monotonic expiry, host): returned
                               # address host proven NXDOMAIN
_grace_cut_until = {}      # (source_id, script_hash, platform)
                           # -> monotonic bench expiry
_grace_cut_streak = {}     # same key -> (streak, last monotonic)
_maintenance_until = {}    # (source_id, script_hash) -> monotonic
                           # expiry: the source's backend said
                           # it is under maintenance (Hei panel
                           # message); bench the whole source
                           # for the window instead of health-
                           # failing every candidate it refuses
_dead_streak = {}          # (source_id, script_hash, platform)
                           # -> (streak, last monotonic): repeat
                           # NXDOMAIN verdicts escalate the bench
                           # (30m -> 2h -> 24h -> 7d) instead of
                           # re-paying a musicUrl+probe every 30m
                           # forever (huanyin dead host since
                           # 2026-12-19)
_dead_hosts = {}           # host -> monotonic expiry (NXDOMAIN is a
                               # property of the host, whoever returns it)
_fake_tier = {}            # (source_id, script_hash, platform) ->
                               # {claimed tier: {strikes, cap,
                               # until, songs, last_at}}: proven
                               # claimed>actual verdicts per tier
                               # (see FAKE_TIER_STRIKES)
_bench_loaded = False       # bench tables below persist across
_bench_file_mtime = None    # mtime of resolve-bench.json as last
                            # loaded/flushed by THIS process: a
                            # deploy overlap (old+new container
                            # sharing the cache volume) used to
                            # lose whichever side flushed last --
                            # each process loaded once and its
                            # snapshot overwrote the other's newer
                            # benches. A changed mtime now reloads
                            # (merge: longer expiry / higher streak
                            # wins) before the next flush.
_bench_mtime_checked_at = 0.0
_bench_timer = None         # restarts (resolve-bench.json): a
_bench_pending = None       # deploy used to re-ask every dead
                            # searcher, re-race every fake tier
                            # and re-probe every NXDOMAIN host
                            # from scratch (2026-12-21)
_bench_lock = threading.Lock()
_bench_note_lock = threading.RLock()  # bench note/clear/claim
                               # read-modify-write (streak +1,
                               # noted, claim refcount) raced
                               # across concurrent searches:
                               # two notes read the same streak
                               # and one increment vanished, a
                               # clear landed between a note's
                               # streak and until writes and
                               # resurrected half a bench.
                               # RLock: notes release probe
                               # claims inside the lock.
_tier_latency = {}         # (source_id, script_hash, platform,
                               # token) -> [seconds] recent genuine
                               # (claimed == proven) live deliveries,
                               # for the adaptive exposure floor.
                               # Persisted with the bench snapshot:
                               # deploys land minutes apart and a
                               # restart used to relearn from zero
                               # at the full 4.5s floor, holding
                               # prefetch slots the samples had
                               # already proven unnecessary
                               # (production 2026-12-21 grace cuts
                               # waited median 4.55s)
_prefetch_satisfied = {}   # no-duration digest|quality -> monotonic
                               # expiry of the last 200 prefetch
_prefetch_satisfied_file = {}  # same key -> monotonic expiry, for
_prefetch_satisfied_desired = {}  # same key -> expiry, desired-tier
                               # file hit: satisfied with no spell
                               # and no warm address (dig round 8:
                               # an auto flac24bit file hit noted
                               # nothing, so every rewarm batch
                               # re-paid the multi-digest lookup
                               # plus the NAS better-pick stat)
                               # 200s served from the file cache
                               # (no warm address to re-check): a
                               # 320k-only song's file hit never
                               # satisfied the address check, so
                               # every rewarm batch re-queued it
                               # (dig round 7)
_dead_lock = threading.Lock()  # _dead_endpoints/_dead_hosts are also
                               # written from unwrap fetch threads
_identity_cache = {}
_identity_hit_log = {"count": 0, "last": 0.0}  # throttled
                               # identity-cache-hit logging:
                               # hits were invisible, so identity
                               # hit rate could not be read from
                               # logs at all; one line a minute
                               # carries the count since the last
_identity_miss_cache = {}    # cache_key -> monotonic expiry (background only)
_identity_retry_streak = {}  # cache_key -> (streak, monotonic of
                             # last cooldown write): consecutive
                             # unproven misses doubling the retry
                             # cooldown; a pick or a proven-absence
                             # negative cache clears it, and a
                             # stale entry (song long gone from
                             # the queue) resets instead of
                             # punishing its return
_identity_retry_logged = {}  # cache_key -> cooldown expiry already
                             # logged: the retry-cooldown miss
                             # line fires once per cooldown
                             # window, not once per prefetch
                             # batch that finds the song cooling
_prefetch_inflight = set()
_prefetch_inflight_owners = {}  # key -> owner token of the queued
                                # _prefetch_one: a stale-drop frees
                                # the key for an immediate re-queue,
                                # and the dropped item's finally
                                # must not discard the NEW item's
                                # marker (it did: the re-queued song
                                # read as not-inflight and queued
                                # twice, bypassing the queue limit)
_prefetch_song_inflight = {}  # dedupe key -> {key, owner, priority,
                                # protect_user, protect_key}: the
                                # same song queued under two
                                # prefetch keys (catalog warm as
                                # user 0/head, the client's next
                                # window as the real user/next --
                                # the per-user key never matched)
                                # ran twice, each copy holding a
                                # gate slot and re-racing or
                                # joining the leader inside its
                                # slot (production 2026-12-22
                                # 19:31-19:34: four songs done at
                                # priority 0 AND 1, queue_ms to
                                # 9.6s). One song, one queued item:
                                # a later request merges into it
                                # and promotes it instead of
                                # queueing a second race
_prefetch_generation = {}   # user_id -> latest next-track batch number
_prefetch_latest_keys = {}  # user_id -> keys of the latest next batch
# Playlist-head preheat keeps its own generation table: opening a
# playlist must never stale-drop the queued next tracks of the
# song already playing, while a next-track batch (the listener
# pressed play) supersedes queued head items outside its window.
_prefetch_head_generation = {}
_prefetch_head_latest_keys = {}
# Both per-user tables were insert-only: every account that ever
# prefetched kept a generation + key set for the process lifetime.
# LRU-cap them together (an evicted user's queued items simply
# lose stale-drop and run; their next batch re-registers).
_PREFETCH_USER_LIMIT = 512


def _prefetch_register_into(generations, latest_keys, user_id, keys):
    generation = generations.pop(user_id, 0) + 1
    generations[user_id] = generation
    latest_keys.pop(user_id, None)
    latest_keys[user_id] = keys
    while len(generations) > _PREFETCH_USER_LIMIT:
        oldest = next(iter(generations))
        generations.pop(oldest, None)
        latest_keys.pop(oldest, None)
    return generation


def _prefetch_register_batch(user_id, keys,
                             priority=PREFETCH_PRIORITY_NEXT):
    if priority == PREFETCH_PRIORITY_HEAD:
        return _prefetch_register_into(
            _prefetch_head_generation, _prefetch_head_latest_keys,
            user_id, keys)
    generation = _prefetch_register_into(
        _prefetch_generation, _prefetch_latest_keys, user_id, keys)
    # The next-track window also supersedes queued head preheat
    # outside it; head items inside it survive (and get promoted
    # by prefetch_tracks) instead of stale-dropping themselves.
    _prefetch_register_into(
        _prefetch_head_generation, _prefetch_head_latest_keys,
        user_id, keys)
    return generation


class _PrefetchGate:
    """Priority slot gate for prefetch races.

    Replaces the plain FIFO semaphore: waiters are granted by
    (priority, arrival), so a next-track item queued behind head
    preheat takes the next freed slot instead of waiting out the
    whole preheat wave, and a waiter whose batch was superseded
    while it queued is dropped at grant time -- or immediately
    via drop_stale() when the superseding batch registers --
    without ever holding a slot. The gate object itself holds no
    loop-bound primitives (each waiter's Event is created inside
    acquire), so it survives event-loop restarts in tests.
    """

    def __init__(self, capacity, on_stale_drop=None):
        self.capacity = capacity
        self.running = 0
        self.running_head = 0
        self._running_priorities = {}  # key -> [priority at grant]:
                            # a head item promoted while queued is
                            # granted (and released) as next-track,
                            # whatever priority its caller queued at
        self.waiters = []   # dicts: priority, seq, event, granted,
                            # stale (callable), key
        self._seq = 0
        self._on_stale_drop = on_stale_drop

    def _drop(self, waiter):
        self.waiters.remove(waiter)
        if self._on_stale_drop is not None and waiter["key"]:
            self._on_stale_drop(waiter["key"])
        waiter["event"].set()

    def drop_stale(self):
        for waiter in list(self.waiters):
            if waiter["stale"]():
                self._drop(waiter)

    def promote(self, key):
        """A queued head item entered the next-track window: it
        keeps its place in line but at next-track priority. An
        already-running head item promoted the same way stops
        counting against the reserved-slot head cap (its release
        then also releases as next-track): it IS a next track
        now, and counting it as head held the reserved slot
        shut against the rest of the window."""
        for waiter in self.waiters:
            if waiter["key"] == key and waiter["priority"] > 0:
                waiter["priority"] = PREFETCH_PRIORITY_NEXT
        granted = self._running_priorities.get(key) or []
        for index, priority in enumerate(granted):
            if priority > PREFETCH_PRIORITY_NEXT:
                granted[index] = PREFETCH_PRIORITY_NEXT
                self.running_head = max(0, self.running_head - 1)
        self._pump()

    def _eligible(self, waiter):
        # One slot is reserved for the next-track window: priority
        # ordering alone only reorders QUEUED waiters, so a head /
        # catalog-warm wave that grabbed every slot first held all
        # of them for a whole cold race (identity search + race,
        # up to the 12s background budget) while the actual next
        # tracks queued behind it -- production 2026-12-20
        # queue_ms=14804/14827/14851, three next items released
        # together when the head wave finally finished. Head work
        # may therefore run at most capacity-1 wide; the reserved
        # slot idles only until a next item arrives (or a head
        # race ends and the next head item takes its place).
        # Capacity 1 keeps the old behaviour: reserving its only
        # slot would starve head work forever.
        if waiter["priority"] > PREFETCH_PRIORITY_NEXT \
                and self.capacity >= 2 \
                and self.running_head >= self.capacity - 1:
            return False
        return True

    def _pump(self):
        while self.running < self.capacity and self.waiters:
            ordered = sorted(self.waiters,
                             key=lambda w: (w["priority"], w["seq"]))
            waiter = None
            dropped = False
            for candidate in ordered:
                if candidate["stale"]():
                    self._drop(candidate)
                    dropped = True
                    break
                if self._eligible(candidate):
                    waiter = candidate
                    break
            if waiter is None:
                if dropped:
                    continue   # re-scan without the stale waiter
                # Every queued waiter is head work held out of
                # the reserved slot.
                break
            self.waiters.remove(waiter)
            self.running += 1
            if waiter["key"]:
                # A list: the same key granted twice (duplicate
                # queueing under one key) used to overwrite the
                # first grant's record, so its release popped
                # the second's and the second release then
                # double-counted / leaked a slot.
                self._running_priorities.setdefault(
                    waiter["key"], []).append(waiter["priority"])
            if waiter["priority"] > PREFETCH_PRIORITY_NEXT:
                self.running_head += 1
            waiter["granted"] = True
            waiter["event"].set()

    async def acquire(self, priority, stale, key):
        """True when a slot is held (release() owed), False when
        the item went stale while queued (no slot held)."""
        waiter = {"priority": priority, "seq": self._seq,
                  "event": asyncio.Event(), "granted": False,
                  "stale": stale, "key": key}
        self._seq += 1
        self.waiters.append(waiter)
        self._pump()
        try:
            await waiter["event"].wait()
        except asyncio.CancelledError:
            if waiter in self.waiters:
                self.waiters.remove(waiter)
            elif waiter["granted"]:
                # Release WITH the key: keyless release left the
                # _running_priorities entry behind forever, and a
                # later release of a re-queued same-key item then
                # popped the stale priority and miscounted the
                # reserved head slot.
                self.release(waiter["priority"], waiter["key"])
            raise
        return waiter["granted"]

    def release(self, priority=PREFETCH_PRIORITY_NEXT, key=None):
        if key:
            granted = self._running_priorities.get(key)
            if not granted:
                return  # already released; never double-count a slot
            priority = granted.pop(0)
            if not granted:
                self._running_priorities.pop(key, None)
        self.running = max(0, self.running - 1)
        if priority > PREFETCH_PRIORITY_NEXT:
            self.running_head = max(0, self.running_head - 1)
        self._pump()


_prefetch_gate = None
# Legacy hook: tests still save/restore (and zero) this name from
# the semaphore era; the gate above is the real slot bound now.
_prefetch_semaphore = None


def _prefetch_stale_drop(key):
    _prefetch_inflight.discard(key)
    _prefetch_inflight_owners.pop(key, None)
    for song_key, entry in list(_prefetch_song_inflight.items()):
        if entry["key"] == key:
            _prefetch_song_inflight.pop(song_key, None)


def _prefetch_song_entry(req):
    """Live song-level inflight entry for req, or None. An entry
    whose per-user marker is gone (stale-dropped, finished, or
    cleared by a test double that never ran _prefetch_one) is
    dead: drop it instead of merging into a ghost and never
    queueing the song again."""
    song_key = _dedupe_key(req)
    entry = _prefetch_song_inflight.get(song_key)
    if entry is None:
        return None
    if entry["key"] not in _prefetch_inflight or \
            _prefetch_inflight_owners.get(entry["key"]) \
            is not entry["owner"]:
        _prefetch_song_inflight.pop(song_key, None)
        return None
    return entry


def _prefetch_merge_inflight(req, user_id, priority):
    """True when this song already has a queued/running prefetch
    (any user, any priority): merge into it instead of queueing
    a second race. A next-track request promotes the existing
    item in the gate and protects it from stale-drop while it
    stays in the requester's latest next window (a catalog-warm
    item is governed by user 0's head generations, which a feed
    refill would otherwise use to drop the listener's actual
    next track)."""
    entry = _prefetch_song_entry(req)
    if entry is None:
        return False
    if priority < entry["priority"]:
        entry["priority"] = priority
    if priority == PREFETCH_PRIORITY_NEXT:
        entry["protect_user"] = user_id
        entry["protect_key"] = _prefetch_key(req, user_id)
        _get_prefetch_gate().promote(entry["key"])
    return True


_prefetch_owner_var = contextvars.ContextVar(
    "imun_prefetch_owner", default=None)
# Background-work priority riding the task context (same reason
# as the owner token: no signature churn through _resolve_track /
# _search_identity test doubles). Next-track prefetch 0, head /
# catalog preheat 1, tier-upgrade races 2. The background
# identity queue orders by it: prefetch (4 slots) + upgrades
# (2) run 6 background races against a 4-wide identity cap, and
# plain FIFO let an upgrade/head search that arrived first hold
# an identity slot while a next-track prefetch sat in ITS gate
# slot idle-waiting for identity -- queue_ms paid for a search
# nobody was about to hear.
PREFETCH_PRIORITY_UPGRADE = 2
_background_priority_var = contextvars.ContextVar(
    "imun_background_priority", default=PREFETCH_PRIORITY_HEAD)
# Position inside its prefetch batch (0 = immediate next):
# download priority within the next window follows queue
# order, not resolve-finish order (dig round 5).
_prefetch_position_var = contextvars.ContextVar(
    "imun_prefetch_position", default=0)


def _prefetch_queue_pressure():
    """Items at this race's priority or higher are queued on
    the gate right now: a running background race holding a
    playable winner should settle (see
    BACKGROUND_PRESSURE_EXPOSURE) instead of tier-hunting in
    the slot those songs need.

    The queued waiter must outrank or match the caller, not
    merely exist. Next-track races (priority 0) still shrink
    only for queued next-track items -- a speculative head
    batch must not cut the playing queue's tier hunt. But a
    head race (mode/radio feed warm, playlist-head preheat:
    a 6-song batch at capacity-1=3 running) shrinks for its
    own batch queued behind it: counting only next-track
    waiters left the whole batch paying identity (~1.4s) +
    the full 4.5s exposure per song in two serial waves
    (~11.8s to warm all six, replayed 2026-12-22), so a tap
    or skip inside that window still resolved cold even
    though three songs had been queued, address-less, the
    entire time. The low winner cut here is below-desired,
    so finish() schedules the slotless upgrade race to
    recover the tier, exactly as under next-track pressure."""
    gate = _prefetch_gate
    if gate is None:
        return False
    own = _background_priority_var.get()
    for waiter in gate.waiters:
        if waiter["priority"] <= own \
                and not waiter["stale"]():
            return True
    # Batch-mates still running count too: the last wave of a
    # batch has nobody queued behind it, so waiter-only
    # pressure let exactly those songs tier-hunt the full
    # 4.5s in-slot -- a playable address in hand at ~2s
    # (identity + low win) was not filed to the resolved
    # cache until ~5.9s, and a tap/skip landing on a
    # last-wave song joined its leader and waited out the
    # hunt. Two or more running at this priority or higher
    # (self included) means a batch is still warming; a lone
    # race keeps the full floor. A next-track race beside a
    # head wave does not count the head mates (priority 1 >
    # 0), so the playing queue's hunt is still only cut by
    # its own window.
    running = sum(
        1 for priorities in gate._running_priorities.values()
        for priority in priorities if priority <= own)
    return running >= 2


def _queue_prefetch(req, user_id, generation, priority,
                    position=0):
    """Register + spawn one prefetch item under an owner token.

    The token rides a ContextVar (copied into the spawned task)
    rather than a _prefetch_one parameter, so test doubles with
    the historical signature keep working."""
    key = _prefetch_key(req, user_id)
    owner = object()
    _prefetch_inflight.add(key)
    _prefetch_inflight_owners[key] = owner
    _prefetch_song_inflight[_dedupe_key(req)] = {
        "key": key, "owner": owner, "priority": priority,
        "protect_user": None, "protect_key": None}
    token = _prefetch_owner_var.set(owner)
    priority_token = _background_priority_var.set(priority)
    position_token = _prefetch_position_var.set(position)
    try:
        _spawn(_prefetch_one(req, user_id, generation,
                             priority=priority))
    finally:
        _prefetch_position_var.reset(position_token)
        _background_priority_var.reset(priority_token)
        _prefetch_owner_var.reset(token)


def _get_prefetch_gate():
    global _prefetch_gate
    if _prefetch_gate is None:
        _prefetch_gate = _PrefetchGate(
            PREFETCH_CONCURRENCY,
            on_stale_drop=_prefetch_stale_drop)
    return _prefetch_gate
# digest -> monotonic of the last foreground (tap) finish. The
# server has no now-playing concept; this is the closest proxy,
# used only to keep the playing song's queued whole-song
# download alive when a prefetch batch cancels stale queued
# downloads (the batch is the NEXT tracks, never the current).
_foreground_digests = {}
_FOREGROUND_DIGEST_TTL = 600.0
_upgrade_inflight = set()    # digests with a low-tier upgrade race running
_inflight = {}               # dedupe key -> Task[(status, body)]
_own_race_waiters = {}       # own-race Task -> follower count:
                             # the first follower to leave used to
                             # cancel a shared own race a later
                             # follower was still waiting on
_inflight_durations = {}     # dedupe key -> leader duration_ms:
                             # a far-off-duration follower is a
                             # different take, not a dedupe hit
_identity_inflight = {}      # identity cache key -> shared search entry
                             # {task, waiters, background, promoted}:
                             # prefetch and the tap (and a tap racing
                             # its own resolve beside a background
                             # leader) used to re-search the same song
                             # concurrently on the same two workers
_background_identity_active = 0  # counted against
                             # BACKGROUND_IDENTITY_CONCURRENCY; a plain
                             # counter, not a Semaphore, so no event
                             # loop is ever bound to it
_background_identity_queue = []  # {priority, seq, queued_at}
                             # of background searches waiting for a
                             # slot: polling alone let a late
                             # arrival steal the slot a queued
                             # search was about to take, starving
                             # it to its deadline under steady
                             # prefetch. Ordered by (priority,
                             # seq): next-track searches take freed
                             # slots ahead of head/upgrade searches
                             # queued earlier (they hold gate slots
                             # idle while they wait); a waiter older
                             # than the aging bound below is
                             # promoted one level so head/upgrade
                             # cannot starve under steady next
                             # batches.
_background_identity_seq = 0
BACKGROUND_IDENTITY_AGING_SECONDS = 3.0
_identity_loaded = False
_identity_timer = None
_load_retry_at = {}          # "health"/"identity" -> monotonic
_persist_warned = {}         # kind -> last warning monotonic
_spawned = set()             # strong refs for fire-and-forget tasks
_upgrade_attempts = {}       # digest -> last upgrade race monotonic


def _spawn(coro):
    """Fire-and-forget with a strong reference. A bare
    asyncio.create_task result nobody keeps may be garbage
    collected before it runs: a prefetch task collected that way
    never executes its finally, leaving its digest in
    _prefetch_inflight forever -- the song is then reported
    "inflight" and never prefetched again, silently."""
    task = asyncio.ensure_future(coro)
    _spawned.add(task)
    task.add_done_callback(_spawned.discard)
    return task


def _warn_throttled(key, message, *args):
    """One warning per key per 5 minutes. The failures routed here
    used to be log.debug under a comment claiming they kept the
    failure visible -- but the service logs at INFO, so they were
    never visible at all; unthrottled warnings would instead let
    one broken source/endpoint flood docker logs per resolve."""
    now = time.monotonic()
    if now - _persist_warned.get(key, -1e18) < 300:
        return
    if len(_persist_warned) >= 512:
        _persist_warned.clear()
    _persist_warned[key] = now
    log.warning(message, *args)


# health/identity state files: 500 picks / a few hundred sources
# serialize well under this; a bigger file is corruption or a
# runaway writer, and read_text() whole would load it all into
# memory on the resolve path.
_PERSIST_FILE_LIMIT = 8 * 1024 * 1024


def _read_capped(path):
    with open(path, "rb") as handle:
        raw = handle.read(_PERSIST_FILE_LIMIT + 1)
    if len(raw) > _PERSIST_FILE_LIMIT:
        raise ValueError(
            f"{path.name} exceeds {_PERSIST_FILE_LIMIT} bytes")
    return raw.decode("utf-8")


def _sanitize_pick(pick):
    """Typed identity pick from disk, or None.

    Only platform/id presence was checked at load: a string
    duration_ms crashed every resolve for that song at
    abs(pick_duration - req.duration_ms), a numeric name/singer
    crashed the [:64] log slice, and a non-dict extra rode into
    the race. Rebuild the pick with the exact field types
    _search_identity files, dropping anything unusable."""
    if not isinstance(pick, dict):
        return None
    platform = pick.get("platform")
    song_id = pick.get("id")
    if platform not in ("wy", "tx", "kg", "kw", "mg", "qs"):
        return None
    if isinstance(song_id, bool) \
            or not isinstance(song_id, (str, int)) \
            or not str(song_id).strip():
        return None
    duration = pick.get("duration_ms")
    if isinstance(duration, bool) \
            or not isinstance(duration, (int, float)) \
            or not math.isfinite(duration) or duration < 0:
        duration = 0
    extra = pick.get("extra")
    extra = extra if isinstance(extra, dict) else {}
    return {
        "platform": platform,
        "id": str(song_id)[:256],
        "name": str(pick.get("name") or "")[:512],
        "singer": str(pick.get("singer") or "")[:512],
        "duration_ms": min(int(duration), 4 * 3600 * 1000),
        "extra": {key: str(extra.get(key) or "")[:256]
                  for key in ("hash", "albumAudioId",
                              "strMediaMid", "songId")},
    }


def _warn_persist(kind, message):
    """Throttled warning for health/identity persistence failures:
    silent before, so a read-only cache dir quietly meant health
    and identity picks relearned from scratch after every deploy,
    with nothing in the logs to say why."""
    _warn_throttled(kind, "persist %s: %s", kind, message)


class ResolveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    title: str = Field(min_length=1, max_length=512)
    artists: list[str] = Field(default_factory=list, max_length=16)
    album: str = Field(default="", max_length=512)
    duration_ms: int = Field(default=0, ge=0, le=3_600_000)
    platform: Literal["wy", "qs", "tx", "kg", "kw", "mg"] | None = None
    # The client spells absent handles as explicit null.
    platform_id: str = Field(default="", max_length=256)
    qq_mid: str = Field(default="", max_length=256)
    qq_media_mid: str = Field(default="", max_length=256)
    kugou_hash: str = Field(default="", max_length=256)
    kugou_album_audio_id: str = Field(default="", max_length=256)

    @field_validator("album", "platform_id", "qq_mid", "qq_media_mid",
                     "kugou_hash", "kugou_album_audio_id", mode="before")
    @classmethod
    def _null_is_absent(cls, value):
        return "" if value is None else value

    @field_validator("title", "album", "platform_id", "qq_mid",
                     "qq_media_mid", "kugou_hash", "kugou_album_audio_id")
    @classmethod
    def _no_control_chars(cls, value, info):
        # Control characters in catalog metadata used to ride into
        # server logs (a newline in the title forged log lines),
        # the playback log, and LX musicInfo verbatim. Flatten
        # them like favorites/playlists already do; a title that
        # is only control characters is empty, not a song.
        cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", value).strip()
        if info.field_name == "title" and not cleaned:
            raise ValueError("歌曲名称不能为空")
        return cleaned

    @field_validator("artists")
    @classmethod
    def _clean_artists_control(cls, value):
        # Each artist was unbounded (16 x ~60KB inside the body
        # cap): truncate like the log schema does, drop empties.
        cleaned = []
        for artist in value:
            text = re.sub(r"[\x00-\x1f\x7f]+", " ",
                          str(artist)).strip()[:512]
            if text:
                cleaned.append(text)
        return cleaned

    # Sanitize, don't reject (same rule as favorites/playlist songs):
    # a track whose catalog title/album/handle runs past the field
    # cap -- long classical movement titles do -- used to 422 on
    # every resolve, i.e. the song could never play, and one such
    # item poisoned a whole prefetch batch. Truncation is applied
    # identically on the resolve and prefetch paths, so cache
    # identity stays consistent between warm-up and tap.
    @field_validator("title", "album", mode="before")
    @classmethod
    def _truncate_text(cls, value):
        return value[:512] if isinstance(value, str) else value

    @field_validator("platform_id", "qq_mid", "qq_media_mid",
                     "kugou_hash", "kugou_album_audio_id", mode="before")
    @classmethod
    def _truncate_handle(cls, value):
        return value[:256] if isinstance(value, str) else value

    @field_validator("artists", mode="before")
    @classmethod
    def _clean_artists(cls, value):
        if value is None:
            return []  # absent spelling, like the handles
        if not isinstance(value, list):
            return value
        # Blank billings carry no identity (and polluted the LX
        # singer join); an overlong billing is truncated like the
        # title. Non-string items pass through to be rejected.
        return [item[:512] if isinstance(item, str) else item
                for item in value
                if not isinstance(item, str) or item.strip()][:16]

    @field_validator("duration_ms", mode="before")
    @classmethod
    def _duration_is_a_number(cls, value):
        # Pydantic's lax int would read JSON true as 1ms and "123"
        # as 123; neither is a duration a client meant to send.
        # Null is the client's absent spelling (like the handles
        # above): unknown duration, not a 422 that makes the
        # song unplayable.
        if value is None:
            return 0
        if isinstance(value, (bool, str)):
            raise ValueError("时长格式不正确")
        return value
    quality: Literal["auto", "128k", "320k", "flac", "flac24bit"] = "auto"
    # "prefetch" = cache-fill download asking for an address, not a
    # play: same race (and dedupe slot) as playback, no playback log.
    purpose: Literal["playback", "prefetch"] = "playback"


# --- small pure helpers (client parity) ------------------------------------

# Frequent traditional->simplified characters in song/artist names, so
# the same track catalogued in traditional on one platform and
# simplified on another shares one cache identity. The base table
# is kept apart from the round-6 additions so the pre-round-6
# identity (and its file digest) stays computable for fallback
# lookup of files cached before the additions landed.
_T2S_BASE = {

    "愛": "爱", "夢": "梦", "風": "风", "雲": "云", "樂": "乐", "倫": "伦", "傑": "杰", "華": "华",
    "國": "国", "時": "时", "間": "间", "這": "这", "裡": "里", "麼": "么", "們": "们", "個": "个",
    "為": "为", "與": "与", "對": "对", "來": "来", "還": "还", "過": "过", "說": "说", "聽": "听",
    "見": "见", "長": "长", "門": "门", "開": "开", "關": "关", "無": "无", "萬": "万", "億": "亿",
    "點": "点", "線": "线", "紅": "红", "綠": "绿", "藍": "蓝", "黃": "黄", "銀": "银", "鐵": "铁",
    "飛": "飞", "鳥": "鸟", "魚": "鱼", "馬": "马", "龍": "龙", "鳳": "凤", "靈": "灵", "淚": "泪",
    "傷": "伤", "離": "离", "別": "别", "憶": "忆", "懷": "怀", "戀": "恋", "歡": "欢", "慶": "庆",
    "節": "节", "禮": "礼", "藝": "艺", "術": "术", "聲": "声", "響": "响", "錄": "录", "專": "专",
    "輯": "辑", "單": "单", "雙": "双", "齊": "齐", "劉": "刘", "張": "张", "陳": "陈", "楊": "杨",
    "吳": "吴", "鄭": "郑", "孫": "孙", "趙": "赵", "錢": "钱", "馮": "冯", "鄧": "邓", "韓": "韩",
    "蕭": "萧", "葉": "叶", "蘇": "苏", "蔣": "蒋", "賈": "贾", "閻": "阎", "餘": "余", "鍾": "钟",
    "譚": "谭", "鄒": "邹", "陸": "陆", "顧": "顾", "湯": "汤", "賀": "贺", "賴": "赖", "龔": "龚",
    "龐": "庞", "蘭": "兰", "顏": "颜", "嚴": "严", "溫": "温", "蘆": "芦", "魯": "鲁", "韋": "韦",
    "畢": "毕", "聶": "聂", "叢": "丛", "後": "后", "裏": "里", "髮": "发", "發": "发", "乾": "干",
    "幹": "干", "於": "于", "臺": "台", "灣": "湾", "廣": "广", "東": "东", "車": "车", "進": "进",
    "遠": "远", "運": "运", "邊": "边", "連": "连", "達": "达", "選": "选", "遺": "遗", "鄰": "邻",
    "釋": "释", "鐘": "钟", "鏡": "镜", "鑰": "钥", "閃": "闪", "閉": "闭", "問": "问", "闖": "闯",
    "閣": "阁", "閱": "阅", "隊": "队", "階": "阶", "際": "际", "隨": "随", "隱": "隐", "雖": "虽",
    "雜": "杂", "雞": "鸡", "難": "难", "電": "电", "霧": "雾", "靜": "静", "頁": "页", "頂": "顶",
    "順": "顺", "須": "须", "預": "预", "領": "领", "頭": "头", "飯": "饭", "飲": "饮", "館": "馆",
    "騎": "骑", "驚": "惊", "驗": "验", "體": "体", "鬥": "斗", "鬧": "闹", "鮮": "鲜", "鴻": "鸿",
    "鶴": "鹤", "鷹": "鹰", "麗": "丽", "麥": "麦", "齒": "齿", "齡": "龄", "龜": "龟",
}
# Round-6 additions, kept apart so the pre-round-6 identity (and
# its file digest) stays computable for fallback lookup.
_T2S_R6 = {
    "學": "学", "榮": "荣", "讓": "让", "語": "语", "話": "话", "讀": "读", "誰": "谁", "謝": "谢",
    "請": "请", "調": "调", "談": "谈", "論": "论", "講": "讲", "記": "记", "許": "许", "試": "试",
    "詩": "诗", "誠": "诚", "認": "认", "證": "证", "給": "给", "廳": "厅", "騰": "腾", "羅": "罗",
    "瑋": "玮", "憂": "忧",
}
_T2S = str.maketrans({**_T2S_BASE, **_T2S_R6})
_T2S_LEGACY = str.maketrans(_T2S_BASE)


@lru_cache(maxsize=4096)
def _normalized_cached(text):
    folded = unicodedata.normalize("NFKC", text).casefold()
    return re.sub(r"[\s\W_]+", "", folded.translate(_T2S),
                  flags=re.UNICODE)


def _normalized(text, table=None):
    # NFKC folds full/half width and compatibility forms; t2s folds
    # traditional cataloguing; punctuation/space never distinguishes.
    # The same title/artist strings are re-normalized on every
    # cache key, digest, peek and hit comparison of a resolve
    # (~0.6ms per identity key uncached); pure function, cached.
    # Overlong source-supplied strings bypass the cache so a
    # catalogue cannot pin megabytes in it.
    if table is None and len(text or "") <= 256:
        return _normalized_cached(text or "")
    folded = unicodedata.normalize("NFKC", text or "").casefold()
    return re.sub(r"[\s\W_]+", "",
                  folded.translate(_T2S if table is None else table),
                  flags=re.UNICODE)


# Part discriminators spelled out: "Song (Part One)" used to
# carry no part tag at all (only digits parsed), so Part One,
# Part Two and the studio cut shared one cache identity, while
# bare "Song Part One" kept the words in its core and split
# from both. Chinese numerals likewise (第一部分).
_PART_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "eleven": 11, "twelve": 12,
    "i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5, "vi": 6,
    "vii": 7, "viii": 8, "ix": 9, "x": 10,
    "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
}
_PART_VALUE = (r"(?:\d+|one|two|three|four|five|six|seven|eight|"
               r"nine|ten|eleven|twelve|i{1,3}|iv|v|vi{1,3}|ix|x)")


def _part_number(value):
    if value.isdigit():
        return int(value)
    if value in _PART_WORDS:
        return _PART_WORDS[value]
    # Chinese compounds: 十一 / 二十 / 二十一.
    if "十" in value:
        tens, _, ones = value.partition("十")
        return (_PART_WORDS.get(tens, 1) if tens else 1) * 10 \
            + (_PART_WORDS.get(ones, 0) if ones else 0)
    return 0

# Chinese version suffixes that ride bare after the title core
# ("晴天 现场版" / "晴天现场版" / "晴天-钢琴版") while another
# platform parenthesizes them ("晴天（现场版）", stripped with
# the parenthetical). Leaving the bare form in the core split
# one recording into two cache identities. A suffix ending in
# 版 is a version claim even glued to the core; a bare marker
# without 版 (钢琴/现场) only strips behind a separator, so a
# title genuinely ending in those words (我的钢琴) keeps them.
_CN_VERSION_BAN_SUFFIXES = (
    "演唱会版", "现场版", "混音版", "dj版", "不插电版", "试听版",
    "伴奏版", "纯音乐版", "翻唱版", "重录版", "童声版", "儿童版",
    "儿歌版", "女声版", "男声版", "清唱版", "合唱团版", "合唱版",
    "钢琴版", "吉他版", "小提琴版", "管弦乐版", "弦乐版",
    "粤语版", "国语版", "英文版", "英语版", "日语版", "日文版",
    "韩语版", "韩文版", "闽南语版", "台语版", "客家语版", "客语版",
    "法语版", "法文版", "德语版", "德文版", "俄语版", "俄文版",
    "西班牙语版", "西语版", "泰语版", "越南语版", "蒙古语版",
    "蒙语版", "藏语版", "维吾尔语版", "伴唱版", "倍速版",
    "铃声版", "片段版", "重制版", "剪辑版", "编辑版", "删减版",
    "未删减版", "加长版", "完整版", "混响版", "8d版", "摇滚版",
    "爵士版", "民谣版", "电音版", "说唱版", "戏腔版", "古风版",
    "交响版", "加速版", "降速版", "新版", "旧版", "女版", "男版",
)
_CN_VERSION_BARE_SUFFIXES = (
    "演唱会", "现场", "混音", "不插电", "伴奏", "纯音乐", "翻唱",
    "重录", "重制", "童声", "女声", "男声", "清唱", "合唱",
    "钢琴", "吉他", "小提琴", "弦乐", "粤语", "国语", "英文",
    "日语", "韩语", "闽南语", "台语", "客家语", "法语", "德语",
    "俄语", "加长", "未删减", "上", "下",
)


_CN_BAN_SUFFIX_RE = re.compile(
    r"[\s\-\u2013\u2014]*(?:(?:"
    + "|".join(re.escape(x) for x in _CN_VERSION_BAN_SUFFIXES)
    + r")|(?:19|20)\d{2}版|"
    + r"(?<![a-z0-9])(?:live|remix|acoustic|demo|"
      r"instrumental|cover|piano|guitar|violin|karaoke|"
      r"ktv|explicit|clean|intro|outro|interlude|extended|"
      r"unplugged|nightcore|reverb|remaster(?:ed)?|"
      r"radio edit|sped up|slowed)版)\s*$", re.I)
_CN_BARE_SUFFIX_RE = re.compile(
    r"[\s\-\u2013\u2014]+(?:"
    + "|".join(re.escape(x) for x in _CN_VERSION_BARE_SUFFIXES)
    + r")\s*$")


@lru_cache(maxsize=4096)
def _title_core_cached(raw, legacy):
    return _title_core_compute(raw, legacy)


def _title_core_raw(raw, legacy=False):
    if len(raw or "") <= 256:
        return _title_core_cached(raw or "", legacy)
    return _title_core_compute(raw, legacy)


def _title_core_compute(raw, legacy=False):
    text = raw or ""
    if not legacy:
        # Leading version prefix: "现场版 晴天" is the same live
        # take as "晴天（现场版）" (core 晴天, tag live); leaving
        # the prefix in the core split one recording in two.
        # 现场版/演唱会版 strip even glued; bare 现场/演唱会 need
        # a separator so a title genuinely starting 现场… keeps it.
        text = re.sub(r"^\s*(?:现场版|演唱会版)[\s\-\u2013\u2014:：]*",
                      "", text)
        text = re.sub(r"^\s*(?:现场|演唱会)[\s\-\u2013\u2014:：]+",
                      "", text)
        # English version word + 版 prefix ("Live版 晴天") is the
        # same claim as 现场版晴天; it kept both core and (the
        # marker sitting in the first suffix token, outside the
        # version context) tag, splitting one take in two.
        text = re.sub(
            r"^\s*(?:live|remix|acoustic|demo|instrumental|cover|"
            r"piano|guitar|violin|karaoke|ktv|unplugged|nightcore|"
            r"reverb|remaster(?:ed)?)版[\s\-\u2013\u2014:：]*",
            "", text, flags=re.I)
    text = re.sub(r"\s*[\(\[（【][^\)\]）】]*[\)\]）】]", "", text)
    # Leading boundary required: without it "Defeat"/"Gift"/"Soft"
    # lost their tails to the feat/ft inside the word (De/Gi/So),
    # mangling identity keys and identity-search keywords.
    text = re.sub(r"(?:^|[\s\(\[（【])(?:feat\.?|ft\.?|featuring)\b.*$",
                  "", text, flags=re.I)
    text = re.sub(r"\s+-\s*(remaster(ed)?|live|acoustic|demo|instrumental)\b.*$",
                  "", text, flags=re.I)
    # Bare-suffix discriminators carry their identity in
    # _version_tag; leaving them in the core made "Song Part 1"
    # miss the file cached as "Song (Part 1)" (and vice versa).
    # Spelled-out parts (Part One) and Chinese numerals
    # (第一部分) strip the same way.
    text = re.sub(
        r"[\s\-\u2013\u2014]+(?:part|pt)\.?\s*" + _PART_VALUE + r"\s*$",
        "", text, flags=re.I)
    text = re.sub(
        r"[\s\-\u2013\u2014]*第\s*(?:\d+|[一二两三四五六七八九十]+)"
        r"\s*(?:部分|段|部|集)\s*$", "", text)
    text = re.sub(
        r"[\s\-\u2013\u2014]+(?:explicit|clean|intro|outro|interlude|"
        r"live|remix|acoustic|unplugged|demo|instrumental|cover|"
        r"remaster(?:ed)?|radio edit|extended|sped up|slowed|"
        r"nightcore|reverb|ktv)\s*$",
        "", text, flags=re.I)
    text = re.sub(r"[\s\-\u2013\u2014]*(?:前奏|尾奏|间奏|上篇|下篇|上集|下集|上部|下部)\s*$",
                  "", text)
    # Chinese version suffixes (see the tables above) and year
    # versions: "晴天 现场版"/"晴天现场版"/"晴天 2024版" share
    # the core of "晴天（现场版）"; the tag keeps them apart
    # from the studio cut. Repeat: stacked suffixes occur
    # ("晴天 现场版 2024版").
    # English version word + 版 suffix ("晴天 Live版" /
    # "晴天Live版" / "晴天 - Remix版") is in _CN_BAN_SUFFIX_RE:
    # the parenthetical form strips with its brackets and the
    # bare English suffix strips above, but the 版 form stayed
    # in the core, so it never exact-matched the "(Live)" hit
    # in identity search and filed under a different cache
    # identity. The ASCII lookbehind keeps "Alive版" whole.
    # Both patterns are precompiled at module level: rebuilding
    # the alternation strings per call was most of this
    # function's cost on every cache key of every resolve.
    for _ in range(3):
        stripped = _CN_BAN_SUFFIX_RE.sub("", text)
        stripped = _CN_BARE_SUFFIX_RE.sub("", stripped)
        if stripped == text:
            break
        text = stripped
    return text.strip() or (raw or "")


def _artist_tokens(text):
    """Billing tokens: ASCII/digit runs and CJK runs are separate
    tokens, so "周杰伦Jay" -> [周杰伦, jay] and "Ann Lee" ->
    [ann, lee]. English names match on token boundaries only:
    substring matching confirmed "Ann Lee" against "Ann Leech"
    and "Al" against "Alan" once spaces were normalized away."""
    folded = unicodedata.normalize("NFKC", text or "").casefold()
    # Fold accents (Beyoncé == Beyonce, Rós == Ros): without it the
    # tokeniser split on the accented letter (beyonc / r+s) and the
    # same singer never matched across catalogues. Kana and hangul
    # are billing tokens too: dropping them left 宇多田ヒカル as
    # just 宇多田 (matched a shorter billing) and a hangul name
    # with NO tokens, which fell through to substring matching
    # (방탄소년단 confirmed against 방탄소년단소년).
    folded = "".join(
        ch for ch in unicodedata.normalize("NFKD", folded)
        if not unicodedata.combining(ch))
    return re.findall(
        r"[a-z0-9]+|[\u3400-\u9fff\uf900-\ufaff]+"
        r"|[\u3040-\u30ff\u31f0-\u31ff]+|[\uac00-\ud7a3]+",
        folded.translate(_T2S))


def _single_artist_matches(artist, hit):
    wanted = _normalized(artist)
    if not wanted:
        return False
    hit_whole = _normalized(hit)
    parts = [_normalized(p) for p in re.split(r"[/、,&]", hit or "")]
    if hit_whole == wanted or wanted in parts:
        return True
    want_tokens = _artist_tokens(artist)
    hit_tokens = _artist_tokens(hit)
    if want_tokens and all(token.isascii() for token in want_tokens):
        # English billing: exact tokens, contiguous or (multi-word
        # names billed in the other order) as a token subset.
        if len(want_tokens) == 1:
            return want_tokens[0] in hit_tokens
        contiguous = any(
            hit_tokens[i:i + len(want_tokens)] == want_tokens
            for i in range(len(hit_tokens) - len(want_tokens) + 1))
        return contiguous or set(want_tokens) <= set(hit_tokens)
    # Exact billing tokens confirm even a 2-character CJK name:
    # 王菲 billed as "王菲 Faye Wong" is the same singer, and the
    # token boundary is what separates her from 王菲娜/李荣浩 --
    # substring matching could not tell those apart, so it used
    # to refuse the short name outright and the identity pick
    # failed for every 王菲/那英/韩红 track on a platform that
    # bills the English name alongside.
    if want_tokens and set(want_tokens) <= set(hit_tokens):
        return True
    # Reverse mixed billing: the request carries "王菲 Faye
    # Wong", the hit only "王菲" (or only "Faye Wong"). One CJK
    # token plus ASCII extras is one singer's two names; extra
    # CJK tokens would be other billed singers (a duet), whose
    # solo take must not confirm.
    cjk_want = [t for t in want_tokens if not t.isascii()]
    if len(cjk_want) == 1 and hit_tokens \
            and set(hit_tokens) <= set(want_tokens) \
            and (cjk_want[0] in hit_tokens or len(hit_tokens) >= 2):
        return True
    # CJK/mixed: substring only for longer names -- a 1-2
    # character wanted name is a substring of countless other
    # singers (李荣 in 李荣浩) and must not confirm identity.
    # Ideographs only: hangul/kana names now tokenise, and the
    # substring fallback re-confirmed 방탄소년단 against
    # 방탄소년단소년 past the token check above.
    return len(wanted) >= 3 and wanted in hit_whole and all(
        "\u3400" <= ch <= "\u9fff" or "\uf900" <= ch <= "\ufaff"
        for ch in wanted)


def _artist_matches(want, hit):
    return any(_single_artist_matches(artist, hit)
               for artist in want or [])


def _artist_coverage(want, hit):
    """Every billed artist appears in the hit singer. A duet pick
    whose singer names only one of the two may be the solo take;
    it can serve this request but must not be cached as identity
    for the duet (see cacheable in _search_identity)."""
    artists = []
    for artist in want or []:
        artists.extend(
            part.strip() for part in re.split(
                r"[/、,&]|\bfeat\.?\b|\bft\.?\b|\bfeaturing\b",
                artist or "", flags=re.I) if part.strip())
    return bool(artists) and all(
        _single_artist_matches(artist, hit) for artist in artists)


def _clean_reason(text):
    """Attempt/log reason: short category, never a URL or script echo.

    Every scheme is stripped, not just http(s): a reason carrying
    ftp://, ws:// or file:// used to survive cleaning, fail the
    playback-log validator (any "://" is refused) and drop the
    whole log batch."""
    cleaned = re.sub(r"\b[a-zA-Z][a-zA-Z0-9+.-]*://\S+", "", str(text or ""))
    cleaned = re.sub(
        r"\b(?:https?|ftp|ftps|ws|wss|file|data|blob|javascript|magnet):\S+",
        "", cleaned, flags=re.I)
    cleaned = cleaned.replace("://", " ")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()[:200]
    return cleaned or "音源没有返回有效地址"


def _is_busy(exc):
    """Worker busy/yield refusal (lx_runtime): the source was never
    asked, so it must not count as a health failure -- prefetch
    yielding to playback used to demote healthy sources."""
    return str(exc).strip() == "音源繁忙"


_SEARCH_UNSUPPORTED_RE = re.compile(
    # Capability verdicts only. Song/quality/region refusals
    # ("该歌曲不支持播放", "不支持无损", "not supported in your
    # region") are about THIS song, not the search action:
    # benching the searcher for them misread one song's refusal
    # as a dead searcher for every song after it.
    r"不支持(?!(?:播放|下载|试听|无损|高品质|该歌曲|此歌曲|"
    r"该音质|此音质))"
    r"|unsupported(?!\s+in\s+your)"
    r"|not support(?!ed\s+in\s+your)"
    r"|invalid search results",
    re.I)


def _is_search_unsupported(exc):
    """The script declares search but cannot do it: it says so, or
    the worker rejected its non-array reply ("Invalid search
    results" -- the handler returned undefined for the action).
    The verdict is per action spelling and graduated (first
    offence short, repeat long, probe-aged pools may half-open
    it): a single verdict may still be a keyword-specific
    upstream refusal, so it must not kill the searcher outright."""
    return bool(_SEARCH_UNSUPPORTED_RE.search(str(exc)))


_QUALITY_REFUSAL_RE = re.compile(
    # A musicUrl refusal naming the QUALITY itself: the script
    # was asked for a tier above what it serves and errors
    # instead of returning the lower-tier address (which the
    # probe would demote and strike). Song/region/VIP refusals
    # ("不支持播放", "地区不支持", "需要会员") are not tier
    # verdicts and must not strike.
    r"不支持[^，。;；]{0,6}(?:音质|无损|高品质|flac|320k|128k)"
    r"|(?:音质|无损|高品质|flac)[^，。;；]{0,6}(?:不支持|不可用|不存在|无此|没有)"
    r"|(?:该|此)?音质(?:不可用|不存在|无|没有)"
    r"|无(?:此|该)?音质|没有(?:此|该)?音质"
    r"|(?:quality|lossless|flac)[^a-z]{0,4}"
    r"(?:not supported|unsupported|unavailable)"
    r"|(?:unsupported|not support(?:ed)?)[^a-z]{0,4}"
    r"(?:quality|lossless|flac)",
    re.I)


def _note_downgrade_refusal(candidate, req, exc):
    """Strike a claimed tier the script refuses by name.

    Returning lower-tier bytes for a claimed tier strikes via
    _demote_to_actual; erroring "不支持该音质" for the same
    claim struck nothing, so the source kept its first-wave
    slot at a tier it never serves and paid a dead call on
    every song. Same distinct-song accounting as a proven
    fake: one song may lack the tier upstream, a pattern
    benches it. The actual tier is unknown -- the cap records
    the tier below the claim, the most it could serve."""
    claimed = candidate.claimed_token
    if candidate.undeclared or claimed not in TOKEN_ORDER:
        return False
    index = TOKEN_ORDER.index(claimed)
    if index == 0 or not _QUALITY_REFUSAL_RE.search(str(exc)):
        return False
    _note_fake_tier(candidate.source, candidate.platform,
                    claimed, TOKEN_ORDER[index - 1],
                    _identity_key(req, include_duration=False))
    return True


def _search_effective_actions(actions):
    """Spellings to try for one declared searcher, best first.

    Declaring "search" also earns the "musicSearch" spelling:
    some scripts declare one and only answer the other, and the
    retry in _search_identity_inner has always tried it. Making
    it part of the effective set is what lets the unsupported
    bench be per-action -- "search" benched, "musicSearch" still
    askable next round instead of the whole source benched for
    a spelling that was never tried."""
    if "search" in actions:
        return ("search", "musicSearch")
    if "musicSearch" in actions:
        return ("musicSearch",)
    return ()


def _search_unsupported_until_effective(key):
    """Bench expiry for one unsupported key, long-bench aware.

    A streak already at SEARCH_UNSUPPORTED_LONG_STREAK when the
    long bench landed (production streak 55, benched 1800s at a
    time) is extended from its last note without paying one
    more probe to learn what 55 verdicts already proved."""
    until = _search_unsupported_until.get(key, 0)
    if _search_unsupported_streak.get(key, 0) >= \
            SEARCH_UNSUPPORTED_LONG_STREAK:
        noted = _search_bench_noted_at.get(key + ("unsupported",))
        if noted is not None:
            until = max(
                until,
                noted + SEARCH_UNSUPPORTED_LONG_COOLDOWN_SECONDS)
    return until


def _search_unsupported_benched(source, platform, action, now=None):
    _load_bench()
    if now is None:
        now = time.monotonic()
    return _search_unsupported_until_effective(
        (source["id"], source.get("script_hash"), platform,
         action)) > now


def _search_unsupported_streak_value(source, platform, actions):
    """Worst consecutive-unsupported streak over the spellings."""
    return max(
        (_search_unsupported_streak.get(
            (source["id"], source.get("script_hash"), platform,
             action), 0) for action in actions),
        default=0)


def _bench_probe_after(source, platform, kind, action=None):
    """Seconds a bench must age before a half-open probe.

    Doubles per consecutive failure (the streak the graduated
    bench durations already track), capped: the first failure
    probes after SEARCH_BENCH_PROBE_AFTER_SECONDS, a searcher
    that keeps failing its probe -- the 3500ms-timeout searcher
    re-benched round after round in production -- backs off
    120/240/480s instead of paying a full call timeout every
    minute and holding the floor slot while it does. An answer
    resets the streak, so a recovered searcher probes fast
    again after any later single failure."""
    key = (source["id"], source.get("script_hash"), platform)
    if kind == "unsupported":
        streak = _search_unsupported_streak.get(
            key + (action,), 0)
    elif kind == "error":
        streak = _search_error_streak.get(key, 0)
    else:
        streak = _search_slow_streak.get(key, 0)
    # Unsupported is proven incapability, not slowness: its
    # interval keeps doubling past the 480s cap up to the full
    # 1800s bench (streak 5 -> 960s, streak 6+ -> only bench
    # expiry recovers it). Capping it at 480s half-opened a
    # streak-14 searcher (production 裤佬SVIP) every 8 minutes
    # inside its 30-minute bench, forever. Slow/error are
    # capable searchers recovering and keep the 480s cap.
    # At the long-bench streak there is no half-open at all:
    # the probe interval IS the long bench, so a depleted pool
    # cannot resurrect a streak-55 searcher inside it.
    if kind == "unsupported" and streak >= \
            SEARCH_UNSUPPORTED_LONG_STREAK:
        return SEARCH_UNSUPPORTED_LONG_COOLDOWN_SECONDS
    cap = (SEARCH_UNSUPPORTED_COOLDOWN_SECONDS
           if kind == "unsupported"
           else SEARCH_BENCH_PROBE_MAX_SECONDS)
    return min(
        SEARCH_BENCH_PROBE_AFTER_SECONDS
        * 2 ** max(streak - 1, 0),
        cap)


def _bench_note_locked(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        with _bench_note_lock:
            return fn(*args, **kwargs)
    return wrapper


@_bench_note_locked
def _bench_probe_aged(source, platform, kind, action=None,
                      now=None):
    """Half-open eligibility: this bench was noted at least
    _bench_probe_after ago, so probing it back in (as hedge) is
    gradual recovery, not re-asking a searcher that just proved
    itself dead. No noted time = fresh."""
    if now is None:
        now = time.monotonic()
    key = (source["id"], source.get("script_hash"), platform)
    key = key + ((action, kind) if action is not None else (kind,))
    noted = _search_bench_noted_at.get(key)
    return noted is not None and \
        now - noted >= _bench_probe_after(
            source, platform, kind, action)


@_bench_note_locked
def _search_probe_claimed(source, platform, kind, now=None):
    """Another search already holds this bench's half-open
    probe: restoring it here too would run concurrent probes
    of one benched searcher on one worker, and the contention
    is itself what timed the probes out and re-benched it."""
    if now is None:
        now = time.monotonic()
    key = (source["id"], source.get("script_hash"), platform,
           kind)
    claim = _search_probe_claims.get(key)
    return bool(claim and claim[1] > now)


@_bench_note_locked
def _claim_search_probe(source, platform, kind, ttl, now=None):
    if now is None:
        now = time.monotonic()
    for key in [k for k, claim in _search_probe_claims.items()
                if claim[1] <= now]:
        del _search_probe_claims[key]
    # Refcounted: foreground searches always may probe, so
    # two taps can hold the same bench's probe at once. The
    # plain expiry overwrite + unconditional release let the
    # first verdict clear the second probe's claim, and a
    # background search then launched a third concurrent
    # probe of the benched searcher.
    key = (source["id"], source.get("script_hash"), platform,
           kind)
    claim = _search_probe_claims.get(key)
    if claim is None:
        _search_probe_claims[key] = [1, now + ttl]
    else:
        claim[0] += 1
        claim[1] = max(claim[1], now + ttl)


@_bench_note_locked
def _try_claim_search_probe(source, platform, kind, ttl,
                            now=None):
    """Atomic check-and-claim for single-flight probes.

    probe_available() + restore() were two steps: two
    concurrent background searches both saw the bench
    unclaimed and both restored it, launching duplicate
    probes of one benched searcher on one worker -- the
    contention that timed probes out and re-benched it.
    True when this caller now holds the (only) claim."""
    if now is None:
        now = time.monotonic()
    if _search_probe_claimed(source, platform, kind, now):
        return False
    _claim_search_probe(source, platform, kind, ttl, now)
    return True


@_bench_note_locked
def _release_search_probe(source, platform, kind):
    """The probe's verdict landed (bench cleared or re-noted):
    the claim has done its job. A restored hedge that never
    launched releases by claim expiry instead."""
    key = (source["id"], source.get("script_hash"), platform,
           kind)
    claim = _search_probe_claims.get(key)
    if claim is not None:
        claim[0] -= 1
        if claim[0] <= 0:
            _search_probe_claims.pop(key, None)


@_bench_note_locked
def _note_search_unsupported(source, platform, action):
    _load_bench()
    now = time.monotonic()
    for key in [k for k, until in _search_unsupported_until.items()
                if until <= now]:
        del _search_unsupported_until[key]
    key = (source["id"], source.get("script_hash"), platform,
           action)
    streak = _search_unsupported_streak.get(key, 0) + 1
    _search_unsupported_streak[key] = streak
    duration = (SEARCH_UNSUPPORTED_FIRST_COOLDOWN_SECONDS
                if streak == 1
                else SEARCH_UNSUPPORTED_LONG_COOLDOWN_SECONDS
                if streak >= SEARCH_UNSUPPORTED_LONG_STREAK
                else SEARCH_UNSUPPORTED_COOLDOWN_SECONDS)
    _search_unsupported_until[key] = now + duration
    _search_bench_noted_at[key + ("unsupported",)] = now
    # Verdict landed: release the half-open probe claim, as the
    # error/slow notes do. Holding it to its TTL after a failed
    # unsupported probe blocked the NEXT aged bench's probe
    # bookkeeping for no reason (the fresh bench itself already
    # prevents an immediate re-probe).
    _release_search_probe(source, platform, "unsupported")
    _schedule_bench_flush()
    log.info("identity searcher unsupported source=%s platform=%s "
             "action=%s streak=%d; benched %ds",
             source.get("name"), platform, action, streak, duration)


@_bench_note_locked
def _clear_search_unsupported(source, platform, action):
    _load_bench()
    """An answer via this spelling proves it can search: lift
    its bench and reset the graduated streak."""
    key = (source["id"], source.get("script_hash"), platform,
           action)
    changed = _search_unsupported_until.pop(key, None) is not None
    changed = _search_unsupported_streak.pop(
        key, None) is not None or changed
    changed = _search_bench_noted_at.pop(
        key + ("unsupported",), None) is not None or changed
    _release_search_probe(source, platform, "unsupported")
    # Every answered search clears all three benches: scheduling
    # a snapshot+flush for a clear that removed nothing put a
    # full bench-table serialisation on every identity answer.
    if changed:
        _schedule_bench_flush()


_SEARCH_EMPTY_RE = re.compile(
    # The searcher ANSWERED: this catalog has no such song.
    # Scripts raise instead of returning an empty list
    # (production 2026-12-21: 20 of 110 identity search errors
    # were 未找到相关歌曲 from the two kw searchers). Counting
    # it as an error error-benched both kw searchers after two
    # cold songs -- the pool sat at 1-2 searchers -- blocked
    # the absence proof so the miss could not negative-cache,
    # and launched hedges against a verdict already given.
    r"未找到|没找到|没有找到|找不到|没搜到|无搜索结果|暂无结果"
    r"|no results|no songs? found|song not found",
    re.I)


def _search_error_category(exc):
    """busy / unsupported / empty / timeout / error for one
    LXError. "empty" is an answered search with no hits."""
    if _is_busy(exc):
        return "busy"
    if _is_maintenance(exc):
        return "maintenance"
    if _is_search_unsupported(exc):
        return "unsupported"
    if _SEARCH_EMPTY_RE.search(str(exc)):
        return "empty"
    if isinstance(exc, LXTimeout) or re.search(
            r"timeout|timed out|超时", str(exc), re.I):
        return "timeout"
    return "error"


@_bench_note_locked
def _note_search_error(source, platform, category):
    _load_bench()
    """Count a generic search error; bench short when warranted.

    Returns True when this error benched the searcher (timeout
    at once, generic errors at SEARCH_ERROR_REPEAT_THRESHOLD
    consecutive). The bench filters BACKGROUND searches only;
    recording it from a foreground tap too is deliberate -- a
    searcher proven dead on a tap should not be re-asked by the
    next prefetch batch either."""
    now = time.monotonic()
    for key in [k for k, until in _search_error_until.items()
                if until <= now]:
        del _search_error_until[key]
    key = (source["id"], source.get("script_hash"), platform)
    streak = _search_error_streak.get(key, 0) + 1
    _search_error_streak[key] = streak
    if category != "timeout" \
            and streak < SEARCH_ERROR_REPEAT_THRESHOLD:
        _schedule_bench_flush()
        return False
    fresh = _search_error_until.get(key, 0) <= now
    # First timeout is weak evidence (contention): short bench.
    # A repeat timeout, or generic errors that already reached
    # the repeat threshold, earns the full bench, doubling per
    # further consecutive failure (180/360/720): the probe
    # interval doubles too (120/240/480), and a bench that
    # expires before its probe is due returns the searcher as
    # fully healthy to pay another 3.5s timeout, bypassing the
    # backoff entirely. Bench must outlast probe interval at
    # every streak (360>240, 720>480).
    duration = (SEARCH_TIMEOUT_FIRST_BENCH_SECONDS
                if category == "timeout" and streak == 1
                else min(SEARCH_ERROR_BENCH_SECONDS
                         * 2 ** max(streak - 2, 0),
                         SEARCH_ERROR_BENCH_MAX_SECONDS))
    _search_error_until[key] = now + duration
    _search_bench_noted_at[key + ("error",)] = now
    _release_search_probe(source, platform, "error")
    _schedule_bench_flush()
    if fresh:
        log.info("identity searcher error-benched source=%s "
                 "platform=%s category=%s streak=%d; benched %ds "
                 "for prefetch", source.get("name"), platform,
                 category, streak, duration)
    return True


@_bench_note_locked
def _clear_search_error(source, platform):
    _load_bench()
    """An answer proves the searcher works: reset the error
    streak and lift any background error bench (a foreground
    answer while prefetch-benched is exactly that proof)."""
    key = (source["id"], source.get("script_hash"), platform)
    changed = _search_error_streak.pop(key, None) is not None
    changed = _search_error_until.pop(key, None) is not None \
        or changed
    changed = _search_bench_noted_at.pop(
        key + ("error",), None) is not None or changed
    _release_search_probe(source, platform, "error")
    if changed:
        _schedule_bench_flush()


@_bench_note_locked
def _note_search_slow(source, platform):
    _load_bench()
    """Bench a searcher that was abandoned after a fair window, for
    background searches only (see SEARCH_SLOW_BENCH_SECONDS)."""
    now = time.monotonic()
    for key in [k for k, until in _search_slow_until.items()
                if until <= now]:
        del _search_slow_until[key]
    key = (source["id"], source.get("script_hash"), platform)
    fresh = _search_slow_until.get(key, 0) <= now
    streak = _search_slow_streak.get(key, 0) + 1
    _search_slow_streak[key] = streak
    duration = (SEARCH_SLOW_FIRST_BENCH_SECONDS if streak == 1
                else SEARCH_SLOW_BENCH_SECONDS)
    _search_slow_until[key] = now + duration
    _search_bench_noted_at[key + ("slow",)] = now
    _release_search_probe(source, platform, "slow")
    _schedule_bench_flush()
    if fresh:
        log.info("identity searcher slow source=%s platform=%s "
                 "streak=%d; benched %ds for prefetch",
                 source.get("name"), platform, streak, duration)


@_bench_note_locked
def _clear_search_slow(source, platform):
    _load_bench()
    """An answer inside the cap proves it is not slow (the
    restored/probed searcher answering is exactly that proof):
    lift the bench and reset the graduated streak."""
    key = (source["id"], source.get("script_hash"), platform)
    changed = _search_slow_until.pop(key, None) is not None
    changed = _search_slow_streak.pop(key, None) is not None \
        or changed
    changed = _search_bench_noted_at.pop(
        key + ("slow",), None) is not None or changed
    _release_search_probe(source, platform, "slow")
    if changed:
        _schedule_bench_flush()


def _note_dead_endpoint(source, platform, host):
    _load_bench()
    """Record a proven-NXDOMAIN address host for one source+platform.

    The candidate does not race while benched (_build_buckets
    drops it; _run_candidate re-checks before musicUrl for
    candidates built before the bench landed), and any candidate
    returning the dead host itself short-circuits before unwrap and
    probe. Without this the dead verdict was cancelled by the
    winner's grace before it could record health, so the source
    launched first-wave forever; second-wave demotion still
    launched it whenever the healthy wave took over 0.35s."""
    if not host or source.get("id") is None:
        return
    now = time.monotonic()
    key = (source["id"], source.get("script_hash"), platform)
    with _dead_lock:
        for stale in [k for k, (until, _h) in _dead_endpoints.items()
                      if until <= now]:
            del _dead_endpoints[stale]
        for dead_host in [h for h, until in _dead_hosts.items()
                          if until <= now]:
            del _dead_hosts[dead_host]
        fresh = key not in _dead_endpoints
        streak, last = _dead_streak.get(key, (0, 0.0))
        if fresh:
            # Only a fresh verdict (bench had expired) counts
            # as a repeat; concurrent candidates of the same
            # race noting the same host must not escalate.
            streak = streak + 1 \
                if now - last <= DEAD_STREAK_MEMORY_SECONDS else 1
            _dead_streak[key] = (streak, now)
        bench = DEAD_ENDPOINT_BENCH_LADDER[
            min(max(streak, 1), len(DEAD_ENDPOINT_BENCH_LADDER)) - 1]
        _dead_endpoints[key] = (now + bench, host)
        _dead_hosts[host] = max(
            _dead_hosts.get(host, 0.0), now + bench)
    _schedule_bench_flush()
    if fresh:
        log.info("dead endpoint benched source=%s platform=%s host=%s "
                 "streak=%d for %ds", source.get("name"), platform,
                 host, streak, bench)


def _dead_endpoint_benched(source, platform):
    _load_bench()
    with _dead_lock:
        entry = _dead_endpoints.get(
            (source["id"], source.get("script_hash"), platform))
    return bool(entry and entry[0] > time.monotonic())


_MAINTENANCE_RE = re.compile(
    r"维护|预计完成|预计恢复|maintenance|under maintenance",
    re.I)
MAINTENANCE_MIN_BENCH_SECONDS = 3600
MAINTENANCE_MAX_BENCH_SECONDS = 24 * 3600
# An explicit end already in the past (the panel is late, or
# the message is stale): probe again soon instead of benching
# a full hour past the announced recovery (dig round 7).
MAINTENANCE_PAST_PROBE_SECONDS = 600


def _maintenance_bench_seconds(text, now_wall=None):
    """Bench length from a maintenance message.

    "预计2小时后完成" / "预计30分钟" parse as durations,
    "预计 14:30 完成" as a local clock time (today, or
    tomorrow when already past). Floor 1h when the message
    gives no explicit end; when it does (a duration or a
    clock time still ahead), the floor never exceeds the
    announced remainder -- min(3600, remaining) -- or Hei
    stayed benched up to an hour past its own announced
    recovery (dig round 6). Cap 24h so a garbled date cannot
    bench a source for a week."""
    text = str(text or "")
    seconds = None
    match = re.search(
        r"(\d+(?:\.\d+)?)\s*(小时|钟头|hours?|hrs?|h\b)",
        text, re.I)
    if match:
        seconds = float(match.group(1)) * 3600
    else:
        match = re.search(
            r"(\d+(?:\.\d+)?)\s*(分钟|分|minutes?|mins?|m\b)",
            text, re.I)
        if match:
            seconds = float(match.group(1)) * 60
    if seconds is None:
        match = re.search(r"(\d{1,2})[:：](\d{2})", text)
        if match and int(match.group(1)) < 24 \
                and int(match.group(2)) < 60:
            # Panel messages are written in China time; the
            # container runs UTC, so interpreting "12:00" as
            # container-local benched Hei until 20:00 CST --
            # 8h past the announced end. Parse an explicit
            # date when present, else today/tomorrow, always
            # in Asia/Shanghai (fixed +08, no DST).
            now_wall = time.time() if now_wall is None \
                else now_wall
            tz = timezone(timedelta(hours=8))
            now_local = datetime.fromtimestamp(now_wall, tz)
            date_match = re.search(
                r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", text) \
                or re.search(r"(\d{1,2})月(\d{1,2})日", text)
            try:
                if date_match and len(date_match.groups()) == 3:
                    target = datetime(
                        int(date_match.group(1)),
                        int(date_match.group(2)),
                        int(date_match.group(3)),
                        int(match.group(1)),
                        int(match.group(2)), tzinfo=tz)
                elif date_match:
                    target = datetime(
                        now_local.year,
                        int(date_match.group(1)),
                        int(date_match.group(2)),
                        int(match.group(1)),
                        int(match.group(2)), tzinfo=tz)
                    if target <= now_local:
                        # Cross-year (dig round 4): "1月1日 12:00"
                        # announced on Dec 31 parsed into the
                        # past and benched only the 1h floor.
                        # Roll to next year when that lands
                        # within a few days; a date long past
                        # stays past (stale message, floor).
                        rolled = target.replace(
                            year=now_local.year + 1)
                        if rolled - now_local <= timedelta(days=7):
                            target = rolled
                else:
                    # Relative day words (dig round 4): "明天
                    # 14:30完成" used to parse as TODAY 14:30
                    # (or tomorrow only when already past), and
                    # "后天" the same -- the bench expired a day
                    # or two before the announced end.
                    rel = re.search(
                        r"大后天|后天|明天|明日|今天|今日", text)
                    rel_days = {"大后天": 3, "后天": 2, "明天": 1,
                                "明日": 1, "今天": 0,
                                "今日": 0}.get(
                                    rel.group(0)) if rel else None
                    target = now_local.replace(
                        hour=int(match.group(1)),
                        minute=int(match.group(2)),
                        second=0, microsecond=0)
                    if rel_days is not None:
                        target += timedelta(days=rel_days)
                        if target <= now_local:
                            target += timedelta(days=1)
                    elif target <= now_local:
                        target += timedelta(days=1)
                seconds = target.timestamp() - now_wall
                if seconds <= 0:
                    # Explicit date+clock already past: the
                    # announced end came and went, so this is
                    # a short re-probe, not a fresh 1h bench.
                    seconds = MAINTENANCE_PAST_PROBE_SECONDS
            except ValueError:
                seconds = None
    if seconds is None:
        # Date with no clock ("预计12月30日恢复"): bench to the
        # end of that date (capped 24h below) instead of the 1h
        # floor re-knocking hourly through the announced spell;
        # a date already past is the short re-probe.
        date_match = re.search(
            r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", text) \
            or re.search(r"(\d{1,2})月(\d{1,2})日", text)
        if date_match:
            now_wall = time.time() if now_wall is None \
                else now_wall
            tz = timezone(timedelta(hours=8))
            now_local = datetime.fromtimestamp(now_wall, tz)
            try:
                if len(date_match.groups()) == 3:
                    target = datetime(
                        int(date_match.group(1)),
                        int(date_match.group(2)),
                        int(date_match.group(3)), tzinfo=tz)
                else:
                    target = datetime(
                        now_local.year,
                        int(date_match.group(1)),
                        int(date_match.group(2)), tzinfo=tz)
                    if target.date() < now_local.date():
                        rolled = target.replace(
                            year=now_local.year + 1)
                        if rolled - now_local <= timedelta(days=7):
                            target = rolled
                if target.date() < now_local.date():
                    seconds = MAINTENANCE_PAST_PROBE_SECONDS
                else:
                    seconds = (target + timedelta(days=1)
                               ).timestamp() - now_wall
            except ValueError:
                seconds = None
    if seconds is None:
        # Relative day with no clock/duration ("预计明天恢复"):
        # bench to that day (capped at 24h below), not the 1h
        # floor that re-asked hourly through the announced spell.
        rel = re.search(r"大后天|后天|明天|明日", text)
        if rel:
            days = {"大后天": 3, "后天": 2}.get(rel.group(0), 1)
            seconds = days * 24 * 3600
    announced = seconds is not None and seconds > 0
    if seconds is None:
        seconds = MAINTENANCE_MIN_BENCH_SECONDS
    floor = (min(MAINTENANCE_MIN_BENCH_SECONDS, seconds)
             if announced else MAINTENANCE_MIN_BENCH_SECONDS)
    return int(max(floor,
                   min(MAINTENANCE_MAX_BENCH_SECONDS, seconds)))


def _is_maintenance(exc):
    return bool(_MAINTENANCE_RE.search(str(exc or "")))


def _note_maintenance(source, exc):
    """Bench the whole source for its maintenance window.

    The refusal is the backend announcing downtime, not the
    source failing a song: recording it as a health failure
    demoted Hei through every maintenance spell and it kept
    launching (and failing) in every race meanwhile. Bench
    instead, health untouched; it races again at expiry or
    on a script-hash change."""
    if not source or source.get("id") is None:
        return 0
    _load_bench()
    seconds = _maintenance_bench_seconds(exc)
    now = time.monotonic()
    key = (source["id"], source.get("script_hash"))
    with _dead_lock:
        fresh = _maintenance_until.get(key, 0) <= now
        _maintenance_until[key] = max(
            _maintenance_until.get(key, 0), now + seconds)
        for stale in [k for k, until
                      in _maintenance_until.items()
                      if until <= now and k != key]:
            del _maintenance_until[stale]
    _schedule_bench_flush()
    if fresh:
        log.info("maintenance bench source=%s for %ds reason=%s",
                 source.get("name"), seconds,
                 _clean_reason(exc)[:120])
    return seconds


def _maintenance_benched(source):
    _load_bench()
    if not source or source.get("id") is None:
        return False
    with _dead_lock:
        until = _maintenance_until.get(
            (source["id"], source.get("script_hash")), 0)
    return until > time.monotonic()


def _grace_cut_benched(source, platform, token=None):
    """Benched for this tier (token=None: any tier, for legacy
    callers/tests). Streaks are per claimed tier (dig round 7):
    a source whose flac candidate is cut race after race but
    whose 320k delivers fast used to clear the whole streak
    with every low delivery and never bench, while the bench
    it did earn also blocked its working low tier."""
    _load_bench()
    if not source or source.get("id") is None:
        return False
    now = time.monotonic()
    with _dead_lock:
        for key, until in _grace_cut_until.items():
            if until <= now or key[0] != source["id"] \
                    or key[1] != source.get("script_hash") \
                    or key[2] != platform:
                continue
            # key[3] is the tier; None is a pre-round-7 legacy
            # row whose tier is unknown, applying to all.
            if token is None or len(key) < 4 \
                    or key[3] is None or key[3] == token:
                return True
    return False


def _note_grace_cut(candidate):
    """One fair-exposure grace cut for this source+platform+tier.

    Counted once per race by the caller. At the threshold that
    tier benches on the ladder; a delivery (live or
    unconfirmed) at that tier or above clears the streak via
    _clear_grace_cut -- a low-tier delivery proves nothing
    about the flac candidate that keeps arriving late."""
    source = candidate.source
    if not source or source.get("id") is None \
            or candidate.undeclared or candidate.delivered:
        return
    if candidate.called_at is None or time.monotonic() \
            - candidate.called_at < GRACE_CUT_FAIR_SECONDS:
        return
    _load_bench()
    now = time.monotonic()
    key = (source["id"], source.get("script_hash"),
           candidate.platform, candidate.token)
    with _dead_lock:
        streak, last = _grace_cut_streak.get(key, (0, 0.0))
        streak = streak + 1 \
            if now - last <= GRACE_CUT_STREAK_MEMORY_SECONDS else 1
        _grace_cut_streak[key] = (streak, now)
        bench = 0
        if streak >= GRACE_CUT_BENCH_THRESHOLD:
            bench = GRACE_CUT_BENCH_LADDER[min(
                streak - GRACE_CUT_BENCH_THRESHOLD,
                len(GRACE_CUT_BENCH_LADDER) - 1)]
            _grace_cut_until[key] = max(
                _grace_cut_until.get(key, 0), now + bench)
    _schedule_bench_flush()
    if bench:
        log.info("grace-cut bench source=%s platform=%s "
                 "quality=%s streak=%d for %ds",
                 source.get("name"), candidate.platform,
                 candidate.token, streak, bench)


def _clear_grace_cut(source, platform, token=None):
    """A delivery clears its own tier's streak and below (the
    same bytes prove those tiers arrive in time); it proves
    nothing about a higher tier's late arrivals, so a 320k
    delivery no longer clears a flac streak (dig round 7).
    token=None clears every tier (legacy callers)."""
    if not source or source.get("id") is None:
        return
    rank = TOKEN_ORDER.index(token) if token in TOKEN_ORDER \
        else None
    changed = False
    with _dead_lock:
        for table in (_grace_cut_streak, _grace_cut_until):
            for key in list(table):
                if key[0] != source["id"] \
                        or key[1] != source.get("script_hash") \
                        or key[2] != platform:
                    continue
                tier = key[3] if len(key) > 3 else None
                if rank is None or tier is None and rank >= 2 \
                        or tier in TOKEN_ORDER \
                        and TOKEN_ORDER.index(tier) <= rank:
                    table.pop(key, None)
                    changed = True
    if changed:
        _schedule_bench_flush()


def _fake_tier_key(source, platform):
    if not source or source.get("id") is None:
        return None
    return (source["id"], source.get("script_hash"), platform)


def _note_fake_tier(source, platform, claimed, actual, title):
    _load_bench()
    """Record one proven claimed>actual verdict, per claimed tier.

    Strikes count DISTINCT songs only, per claimed tier: the
    same song re-raced (prefetch, tap, upgrade) is one
    catalogue gap, not a pattern. At FAKE_TIER_STRIKES that
    CLAIMED tier is benched for FAKE_TIER_BENCH_SECONDS -- the
    source keeps racing every other tier, so playback loses
    nothing, but it stops occupying the first-wave slot of
    the tier it fakes and stops arming the grace clock with
    fast low-tier bytes. A repeat fake after the bench
    expires re-benches at once (strikes are kept until a
    genuine delivery at that tier clears them).

    Per claimed tier, not "everything above the proven
    actual": production 2026-12-21, one qs source faked
    flac24bit as 320k song after song while its flac
    candidate genuinely landed flac/flac24bit bytes. The old
    cap model benched flac too (the tier that really
    worked), then the next genuine flac delivery cleared
    the whole entry -- five fresh "benched 1800s" lines in
    111s, strikes reset to 2 each time, and the poison
    flac24bit candidate back in the first wave between
    every pair of fakes."""
    key = _fake_tier_key(source, platform)
    if key is None or claimed not in TOKEN_ORDER:
        return
    now = time.monotonic()
    # Distinct-song identity, hashed and bounded: comparing only
    # the LAST title counted A,B,A as three distinct songs (two
    # songs benched the source), and title alone merged two
    # same-title recordings by different artists into one
    # strike. Callers pass the no-duration identity key.
    song = hashlib.sha256(str(title).encode("utf-8")).hexdigest()
    with _dead_lock:
        tiers = _fake_tier.setdefault(key, {})
        entry = tiers.setdefault(claimed, {
            "strikes": 0, "cap": actual, "until": 0.0,
            "songs": {}, "last_at": now})
        if entry["until"] <= now and now - entry.get(
                "last_at", now) > FAKE_TIER_STRIKE_MEMORY_SECONDS:
            # A lone strike from long ago is not a pattern with
            # today's fake. The memory outlives the bench: a
            # repeat fake after an idle day still re-benches at
            # once instead of starting the count over.
            entry["strikes"] = 0
            entry["songs"] = {}
        songs = entry.setdefault("songs", {})
        if song not in songs:
            entry["strikes"] += 1
            songs[song] = now
            while len(songs) > 32:
                songs.pop(next(iter(songs)), None)
        entry["last_at"] = now
        entry["cap"] = actual
        benched = entry["strikes"] >= FAKE_TIER_STRIKES
        fresh = benched and entry["until"] <= now
        if benched:
            entry["until"] = now + FAKE_TIER_BENCH_SECONDS
        strikes = entry["strikes"]
    _schedule_bench_flush()
    if fresh:
        log.info("fake tier benched source=%s platform=%s "
                 "claimed=%s cap=%s strikes=%d for %ds",
                 source.get("name"), platform, claimed, actual,
                 strikes, FAKE_TIER_BENCH_SECONDS)


def _clear_fake_tier(source, platform, claimed):
    _load_bench()
    """A genuine delivery at `claimed`: that tier (and any
    lower faked tier, which the same bytes also prove) is
    served after all, so its strikes and bench clear. It
    proves nothing about a HIGHER faked tier -- genuine flac
    used to clear a flac24bit bench wholesale, and the
    source oscillated bench/clear/bench while its fake
    flac24bit candidate kept re-entering the first wave
    (production 2026-12-21, see _note_fake_tier)."""
    key = _fake_tier_key(source, platform)
    if key is None or claimed not in TOKEN_ORDER:
        return
    rank = TOKEN_ORDER.index(claimed)
    with _dead_lock:
        tiers = _fake_tier.get(key)
        if not tiers:
            return
        doomed = [t for t in tiers
                  if TOKEN_ORDER.index(t) <= rank]
        if not doomed:
            return
        for tier in doomed:
            tiers.pop(tier, None)
        if not tiers:
            _fake_tier.pop(key, None)
    _schedule_bench_flush()


def _fake_tier_benched(source, platform, token):
    """Is this source+platform benched for racing `token`
    (that exact claimed tier proven fake on distinct
    songs)? Other tiers are judged on their own verdicts."""
    _load_bench()
    key = _fake_tier_key(source, platform)
    if key is None or token not in TOKEN_ORDER:
        return False
    with _dead_lock:
        entry = (_fake_tier.get(key) or {}).get(token)
    return bool(entry and entry["until"] > time.monotonic())



# -- bench persistence ----------------------------------------------
# Searcher benches (unsupported/error/slow), fake-tier strikes and
# dead-endpoint verdicts are proven facts about a source, paid for
# with timeouts and fake bytes. In memory only, every deploy
# (several a day) forgot them all: the first prefetch batch after
# a restart re-asked the 3.5s-timeout searcher, the fake flac24bit
# candidate re-entered the first wave and re-armed the grace
# clock, and NXDOMAIN hosts were re-probed. Persisted like
# health/identity, load-once, debounced write; monotonic
# expiries convert through wall clock, capped at the longest
# bench any of these tables can hold.
# Longest bench any table can hold: the unsupported long
# bench (fake tier is 24h). A smaller cap silently dropped
# those expiries on restart, resurrecting proven verdicts.
_BENCH_MAX_SECONDS = float(SEARCH_UNSUPPORTED_LONG_COOLDOWN_SECONDS)


def _bench_path():
    return Path(settings.song_cache_dir) / "resolve-bench.json"


def _bench_persist_ready():
    # Same dev/test-box guard as provider_qishui's seen rings:
    # the default cache path holding only persist files is a
    # previous test run, not production.
    path = _bench_path()
    if str(path.parent) != "/opt/imun/cache":
        return True
    try:
        return any(entry.name not in (
            "feed-seen.json", "feed-seen.json.tmp",
            "resolve-bench.json", "resolve-bench.json.tmp")
            for entry in path.parent.iterdir())
    except OSError:
        return False


def _load_bench():
    # Whole load under the lock: a concurrent benched-check
    # returning early mid-merge read "not benched" for a
    # searcher the file was about to restore.
    global _bench_mtime_checked_at
    # Whole check under the lock (dig round 8): the mtime
    # throttle/read used to race _flush_bench's own replace +
    # mtime stamp, so our own write self-triggered a reload
    # merge, and two loaders could both merge the same file.
    with _bench_lock:
        if _bench_loaded:
            # Deploy-overlap reload: another process sharing
            # the cache volume flushed newer benches after
            # our load. Stat at most every 5s (this runs on
            # hot paths); a changed mtime re-merges the file
            # so neither side's verdicts are lost.
            now = time.monotonic()
            if now - _bench_mtime_checked_at < 5.0:
                return
            _bench_mtime_checked_at = now
            try:
                mtime = _bench_path().stat().st_mtime
            except OSError:
                return
            if _bench_file_mtime is not None \
                    and mtime <= _bench_file_mtime:
                return
            _load_bench_locked(reload=True)
            return
        _load_bench_locked()


def _load_bench_locked(reload=False):
    global _bench_loaded, _bench_file_mtime
    if _bench_loaded and not reload:
        return
    _bench_loaded = True
    try:
        _bench_file_mtime = _bench_path().stat().st_mtime
    except OSError:
        pass
    if not _bench_persist_ready():
        return
    try:
        raw = _read_capped(_bench_path())
        data = json.loads(raw)
    except FileNotFoundError:
        return
    except Exception as exc:
        _warn_persist("bench-load",
                      f"{type(exc).__name__}: {exc}")
        return
    if not isinstance(data, dict) or data.get("version") != 1:
        return
    now_wall, now_mono = time.time(), time.monotonic()
    saved = data.get("saved_at")
    if not isinstance(saved, (int, float)) \
            or not math.isfinite(saved) \
            or saved > now_wall + 3600:
        return
    # No lower bound on saved_at: bench expiries filter
    # themselves through until() and fake strikes through
    # their last_at age, but streaks and tier-latency samples
    # have no expiry in memory either. Discarding the whole
    # file when the last bench mutation was >30min before a
    # restart (an idle night, then a deploy) relearned the
    # exposure floor from zero and reset every graduated
    # streak the persistence exists to keep.

    def mono(wall):
        if not isinstance(wall, (int, float)) \
                or not math.isfinite(wall):
            return None
        return now_mono + (wall - now_wall)

    def until(wall):
        value = mono(wall)
        if value is None or value <= now_mono \
                or value > now_mono + _BENCH_MAX_SECONDS:
            return None
        return value

    def key_of(row, width):
        if not isinstance(row, list) or len(row) != width:
            return None
        source_id, script_hash, platform = row[0], row[1], row[2]
        if not isinstance(source_id, int) \
                or isinstance(source_id, bool) \
                or not (script_hash is None
                        or isinstance(script_hash, str)) \
                or not isinstance(platform, str) or not platform:
            return None
        return (source_id, script_hash, platform)

    def streak_of(value):
        return value if isinstance(value, int) \
            and not isinstance(value, bool) \
            and 0 < value <= 1000 else 0

    restored = 0
    for row in (data.get("unsupported") or [])[-512:]:
        key = key_of(row, 7)
        if key is None or not isinstance(row[3], str):
            continue
        key = key + (row[3],)
        exp, streak = until(row[4]), streak_of(row[5])
        # noted restores even when the stored expiry already
        # passed: at the long-bench streak the effective
        # expiry is noted + 7d (see
        # _search_unsupported_until_effective), so dropping
        # noted with an expired 1800s exp resurrected a
        # streak-55 searcher on restart -- the exact bench
        # the long cooldown exists to hold. Streak first,
        # then noted, then the effective expiry recomputed
        # from both.
        noted = mono(row[6])
        if streak:
            _search_unsupported_streak[key] = max(
                _search_unsupported_streak.get(key, 0), streak)
        if noted is not None and noted <= now_mono:
            _search_bench_noted_at[key + ("unsupported",)] = max(
                _search_bench_noted_at.get(
                    key + ("unsupported",), 0), noted)
        if exp is not None:
            _search_unsupported_until[key] = max(
                _search_unsupported_until.get(key, 0), exp)
            restored += 1
        elif _search_unsupported_until_effective(key) \
                > now_mono:
            restored += 1
    for name, untils, streaks, kind in (
            ("error", _search_error_until,
             _search_error_streak, "error"),
            ("slow", _search_slow_until,
             _search_slow_streak, "slow")):
        for row in (data.get(name) or [])[-512:]:
            key = key_of(row, 6)
            if key is None:
                continue
            exp, streak = until(row[3]), streak_of(row[4])
            # Same noted-without-expiry restore as
            # unsupported: probe ageing is measured from
            # noted, and an expired bench whose noted was
            # dropped read as fresh (never probe-aged) or,
            # worse, lost the streak's age entirely.
            noted = mono(row[5])
            if streak:
                streaks[key] = max(streaks.get(key, 0), streak)
            if noted is not None and noted <= now_mono:
                _search_bench_noted_at[key + (kind,)] = max(
                    _search_bench_noted_at.get(key + (kind,), 0),
                    noted)
            if exp is not None:
                untils[key] = max(untils.get(key, 0), exp)
                restored += 1
    for row in (data.get("fake") or [])[-512:]:
        key = key_of(row, 9)
        if key is None or row[3] not in TOKEN_ORDER:
            continue
        strikes = streak_of(row[4])
        last = mono(row[7])
        if not strikes or last is None \
                or now_mono - last > FAKE_TIER_STRIKE_MEMORY_SECONDS:
            continue
        songs = {}
        if isinstance(row[8], list):
            for song in row[8][-32:]:
                if isinstance(song, list) and len(song) == 2 \
                        and isinstance(song[0], str):
                    at = mono(song[1])
                    if at is not None:
                        songs[song[0][:64]] = at
        entry = {"strikes": strikes,
                 "cap": row[5] if row[5] in TOKEN_ORDER else "128k",
                 "until": until(row[6]) or 0.0,
                 "songs": songs, "last_at": last}
        with _dead_lock:
            tiers = _fake_tier.setdefault(key, {})
            current = tiers.get(row[3])
            if current is None or entry["strikes"] > \
                    current.get("strikes", 0) or (
                    entry["strikes"] == current.get("strikes", 0)
                    and entry["until"] > current.get("until", 0)):
                tiers[row[3]] = entry
        restored += 1
    for row in (data.get("dead") or [])[-512:]:
        key = key_of(row, 7) or key_of(row, 5)
        exp = until(row[3]) if key else None
        # Streak-only rows (bench expired, streak memory alive)
        # carry an empty host (dig round 4): they restore the
        # ladder position without resurrecting the bench.
        if key is None or not isinstance(row[4], str):
            continue
        if exp is not None and not row[4]:
            continue
        streak = streak_of(row[5]) if len(row) == 7 else 0
        last = mono(row[6]) if len(row) == 7 else None
        with _dead_lock:
            if exp is not None and exp > \
                    _dead_endpoints.get(key, (0, ""))[0]:
                _dead_endpoints[key] = (exp, row[4][:253])
                restored += 1
            if streak and last is not None \
                    and now_mono - last <= DEAD_STREAK_MEMORY_SECONDS \
                    and streak > _dead_streak.get(key, (0, 0))[0]:
                _dead_streak[key] = (streak, last)
    for row in (data.get("dead_hosts") or [])[-512:]:
        if isinstance(row, list) and len(row) == 2 \
                and isinstance(row[0], str) and row[0]:
            exp = until(row[1])
            if exp is not None:
                with _dead_lock:
                    _dead_hosts[row[0][:253]] = max(
                        _dead_hosts.get(row[0][:253], 0), exp)
    for row in (data.get("maintenance") or [])[-512:]:
        key = key_of(row, 4)
        exp = until(row[3]) if key else None
        if key is None or exp is None:
            continue
        with _dead_lock:
            _maintenance_until[(key[0], key[1])] = max(
                _maintenance_until.get((key[0], key[1]), 0), exp)
        restored += 1
    for row in (data.get("grace_cut") or [])[-512:]:
        # Width 7 carries the tier (dig round 7); width 6 is a
        # legacy tier-less row, restored with tier None.
        key = key_of(row, 7) or key_of(row, 6)
        if key is None:
            continue
        tier = row[6] if len(row) == 7 else None
        if tier is not None and tier not in TOKEN_ORDER:
            continue
        key = key + (tier,)
        exp, streak = until(row[3]), streak_of(row[4])
        last = mono(row[5])
        with _dead_lock:
            if exp is not None:
                _grace_cut_until[key] = max(
                    _grace_cut_until.get(key, 0), exp)
                restored += 1
            if streak and last is not None \
                    and now_mono - last \
                    <= GRACE_CUT_STREAK_MEMORY_SECONDS \
                    and streak > _grace_cut_streak.get(
                        key, (0, 0))[0]:
                _grace_cut_streak[key] = (streak, last)
    for row in (data.get("upgrade") or [])[-1024:]:
        # [no-duration digest, wall expiry, spell seconds]:
        # proven-absent / inconclusive spells survive a restart
        # instead of every 320k-only song re-racing on the
        # first rewarm batch after a deploy (dig round 7).
        if not isinstance(row, list) or len(row) != 3 \
                or not isinstance(row[0], str) or not row[0]:
            continue
        exp = until(row[1])
        spell = row[2]
        if exp is None or not isinstance(spell, (int, float)) \
                or isinstance(spell, bool) \
                or not 0 < spell <= 7 * 86400:
            continue
        current = _upgrade_attempts.get(row[0])
        current_until = (current[0] + current[1]
                         if isinstance(current, tuple)
                         else 0.0)
        if exp > current_until:
            _upgrade_attempts[row[0]] = (exp - float(spell),
                                         float(spell))
            restored += 1
    for row in (data.get("tier_latency") or [])[-512:]:
        key = key_of(row, 5)
        if key is None or row[3] not in TOKEN_ORDER \
                or not isinstance(row[4], list):
            continue
        samples = [value for value in row[4][-TIER_LATENCY_SAMPLES:]
                   if isinstance(value, (int, float))
                   and not isinstance(value, bool)
                   and math.isfinite(value) and 0 < value <= 30]
        if samples:
            if len(samples) > len(
                    _tier_latency.get(key + (row[3],), [])):
                _tier_latency[key + (row[3],)] = samples
            restored += 1
    if restored:
        log.info("bench state restored entries=%d", restored)


def _trim_bench_tables(now_mono):
    """Bound the bench tables in memory, not just on disk.

    Keys carry the script hash, so every script update minted
    fresh streak/noted/fake rows and the old rows were never
    removed (only expired untils were pruned, on note): the
    tables grew for the process lifetime, and the snapshot's
    arbitrary-order [-512:] truncation then dropped ACTIVE
    benches behind hundreds of dead-hash streak rows. Keep
    the 512 most relevant rows per table (live bench first,
    then streak), matching the persisted cap."""
    for untils, streaks, kind in (
            (_search_error_until, _search_error_streak, "error"),
            (_search_slow_until, _search_slow_streak, "slow")):
        keys = set(untils) | set(streaks)
        if len(keys) > 512:
            ranked = sorted(
                keys,
                key=lambda k: (untils.get(k, 0) > now_mono,
                               untils.get(k, 0),
                               streaks.get(k, 0)),
                reverse=True)
            for key in ranked[512:]:
                untils.pop(key, None)
                streaks.pop(key, None)
                _search_bench_noted_at.pop(key + (kind,), None)
    keys = set(_search_unsupported_until) | \
        set(_search_unsupported_streak)
    if len(keys) > 512:
        ranked = sorted(
            keys,
            key=lambda k: (
                _search_unsupported_until.get(k, 0) > now_mono,
                _search_unsupported_until.get(k, 0),
                _search_unsupported_streak.get(k, 0)),
            reverse=True)
        for key in ranked[512:]:
            _search_unsupported_until.pop(key, None)
            _search_unsupported_streak.pop(key, None)
            _search_bench_noted_at.pop(key + ("unsupported",), None)
    with _dead_lock:
        if len(_fake_tier) > 512:
            ranked = sorted(
                _fake_tier,
                key=lambda k: max(
                    (entry.get("last_at", 0)
                     for entry in _fake_tier[k].values()),
                    default=0),
                reverse=True)
            for key in ranked[512:]:
                _fake_tier.pop(key, None)
        for host in [h for h, until in _dead_hosts.items()
                     if until <= now_mono]:
            _dead_hosts.pop(host, None)
        for key in [k for k, (until, _h)
                    in _dead_endpoints.items()
                    if until <= now_mono]:
            _dead_endpoints.pop(key, None)
        # Streak memory outlives the bench (that is its point),
        # but not forever: past the memory window a repeat
        # counts as a first verdict anyway.
        for key in [k for k, (_streak, last)
                    in _dead_streak.items()
                    if now_mono - last
                    > DEAD_STREAK_MEMORY_SECONDS]:
            _dead_streak.pop(key, None)
        if len(_dead_streak) > 512:
            ranked = sorted(
                _dead_streak,
                key=lambda k: _dead_streak[k][1], reverse=True)
            for key in ranked[512:]:
                _dead_streak.pop(key, None)
        for key in [k for k, until in _grace_cut_until.items()
                    if until <= now_mono]:
            _grace_cut_until.pop(key, None)
        for key in [k for k, (_streak, last)
                    in _grace_cut_streak.items()
                    if now_mono - last
                    > GRACE_CUT_STREAK_MEMORY_SECONDS]:
            _grace_cut_streak.pop(key, None)
        if len(_grace_cut_streak) > 512:
            ranked = sorted(
                _grace_cut_streak,
                key=lambda k: _grace_cut_streak[k][1],
                reverse=True)
            for key in ranked[512:]:
                _grace_cut_streak.pop(key, None)
                _grace_cut_until.pop(key, None)


def _bench_snapshot():
    now_wall, now_mono = time.time(), time.monotonic()
    _trim_bench_tables(now_mono)

    def wall(mono_value):
        return now_wall + (mono_value - now_mono) \
            if mono_value else 0.0

    unsupported = []
    for key in set(_search_unsupported_until) | \
            set(_search_unsupported_streak):
        # Effective expiry: a long-bench streak extended from
        # its note must persist as the long bench, or a restart
        # after the old 1800s expiry resurrects the searcher.
        exp = _search_unsupported_until_effective(key)
        if exp <= now_mono and key not in \
                _search_unsupported_streak:
            continue
        unsupported.append([
            key[0], key[1], key[2], key[3], wall(exp),
            _search_unsupported_streak.get(key, 0),
            wall(_search_bench_noted_at.get(
                key + ("unsupported",), 0))])
    unsupported.sort(key=lambda row: (row[4], row[5]), reverse=True)
    payload = {"version": 1, "saved_at": now_wall,
               "unsupported": unsupported[:512]}
    for name, untils, streaks, kind in (
            ("error", _search_error_until,
             _search_error_streak, "error"),
            ("slow", _search_slow_until,
             _search_slow_streak, "slow")):
        rows = []
        for key in set(untils) | set(streaks):
            exp = untils.get(key, 0)
            if exp <= now_mono and key not in streaks:
                continue
            rows.append([key[0], key[1], key[2], wall(exp),
                         streaks.get(key, 0),
                         wall(_search_bench_noted_at.get(
                             key + (kind,), 0))])
        rows.sort(key=lambda row: (row[3], row[4]), reverse=True)
        payload[name] = rows[:512]
    fake = []
    with _dead_lock:
        fake_items = [(key, tier, dict(entry))
                      for key, tiers in _fake_tier.items()
                      for tier, entry in tiers.items()]
        dead_items = list(_dead_endpoints.items())
        host_items = list(_dead_hosts.items())
        maintenance_items = list(_maintenance_until.items())
    for key, tier, entry in fake_items:
        if now_mono - entry.get("last_at", 0) \
                > FAKE_TIER_STRIKE_MEMORY_SECONDS:
            continue
        fake.append([key[0], key[1], key[2], tier,
                     entry.get("strikes", 0), entry.get("cap"),
                     wall(entry.get("until", 0)),
                     wall(entry.get("last_at", 0)),
                     [[song, wall(at)] for song, at in
                      list((entry.get("songs") or {}).items())[-32:]]])
    fake.sort(key=lambda row: row[7], reverse=True)
    payload["fake"] = fake[:512]
    with _dead_lock:
        dead_streak_items = dict(_dead_streak)
    # Union of live benches and streak-only rows (dig round 4):
    # snapshotting only unexpired benches dropped the streak
    # the moment a bench expired, so a restart inside the 7-day
    # streak memory reset the ladder to the 30-minute first
    # rung. Streak-only rows carry expiry 0 + empty host.
    dead_rows = {}
    for key, (exp, host) in dead_items:
        if exp > now_mono:
            streak, last = dead_streak_items.get(key, (0, 0.0))
            dead_rows[key] = [key[0], key[1], key[2], wall(exp),
                              host, streak, wall(last)]
    for key, (streak, last) in dead_streak_items.items():
        if key in dead_rows or not streak:
            continue
        if now_mono - last > DEAD_STREAK_MEMORY_SECONDS:
            continue
        dead_rows[key] = [key[0], key[1], key[2], 0.0, "",
                          streak, wall(last)]
    payload["dead"] = sorted(
        dead_rows.values(),
        key=lambda row: (row[3], row[6]), reverse=True)[:512]
    payload["dead_hosts"] = sorted(
        ([host, wall(exp)] for host, exp in host_items
         if exp > now_mono),
        key=lambda row: row[1], reverse=True)[:512]
    payload["maintenance"] = sorted(
        ([key[0], key[1], "-", wall(exp)]
         for key, exp in maintenance_items if exp > now_mono),
        key=lambda row: row[3], reverse=True)[:512]
    with _dead_lock:
        grace_items = dict(_grace_cut_until)
        grace_streaks = dict(_grace_cut_streak)
    grace_rows = {}
    for key, exp in grace_items.items():
        if exp > now_mono:
            streak, last = grace_streaks.get(key, (0, 0.0))
            grace_rows[key] = [key[0], key[1], key[2], wall(exp),
                               streak, wall(last),
                               key[3] if len(key) > 3 else None]
    for key, (streak, last) in grace_streaks.items():
        if key in grace_rows or not streak:
            continue
        if now_mono - last > GRACE_CUT_STREAK_MEMORY_SECONDS:
            continue
        grace_rows[key] = [key[0], key[1], key[2], 0.0,
                           streak, wall(last),
                           key[3] if len(key) > 3 else None]
    payload["grace_cut"] = sorted(
        grace_rows.values(),
        key=lambda row: (row[3], row[5]), reverse=True)[:512]
    upgrade_rows = []
    for digest, value in list(_upgrade_attempts.items()):
        attempt, spell = value if isinstance(value, tuple) \
            else (value, UPGRADE_RETRY_SECONDS)
        if isinstance(attempt, (int, float)) \
                and isinstance(spell, (int, float)) \
                and attempt + spell > now_mono:
            upgrade_rows.append(
                [digest, wall(attempt + spell), spell])
    payload["upgrade"] = sorted(
        upgrade_rows, key=lambda row: row[1],
        reverse=True)[:1024]
    payload["tier_latency"] = [
        [key[0], key[1], key[2], key[3],
         list(samples[-TIER_LATENCY_SAMPLES:])]
        for key, samples in list(_tier_latency.items())[-512:]
        if samples]
    return payload


def _schedule_bench_flush():
    """Mark dirty + arm the debounce timer; snapshot at flush.

    The snapshot used to be taken here, outside the lock, and
    stored as the pending payload: two concurrent notes (the
    unwrap fetch threads note dead endpoints/fake tiers while
    the event loop notes search benches) could snapshot in
    one order and store in the other, so the OLDER snapshot
    overwrote the newer pending payload and the newest bench
    verdicts vanished on restart. Snapshotting inside the
    flush -- the health/identity discipline -- always writes
    the latest state, and a note landing during the write
    re-dirties and re-arms instead of being lost."""
    global _bench_timer, _bench_pending
    with _bench_lock:
        _bench_pending = True
        if _bench_timer is not None and _bench_timer.is_alive() \
                and not _bench_timer.finished.is_set():
            return
        _bench_timer = threading.Timer(2.0, _flush_bench)
        _bench_timer.daemon = True
        _bench_timer.start()


def _flush_bench():
    global _bench_timer, _bench_pending, _bench_file_mtime
    global _bench_mtime_checked_at
    with _bench_lock:
        if not _bench_pending:
            return
        _bench_pending = None
        if _bench_timer is not None and _bench_timer.ident \
                == threading.get_ident():
            _bench_timer = None
    if not _bench_persist_ready():
        return
    # Merge any newer file from an overlapping process before
    # snapshotting, or this flush overwrites its benches with
    # our older tables (the deploy-overlap loss). Force the
    # mtime check past its 5s throttle.
    _bench_mtime_checked_at = 0.0
    _load_bench()
    payload = None
    for _attempt in range(3):
        try:
            payload = _bench_snapshot()
            break
        except RuntimeError:
            # A note mutated a table mid-iteration (the tables
            # are written from fetch threads and the loop
            # without a common lock); retry the snapshot
            # instead of dropping the flush entirely.
            continue
        except Exception:
            log.warning("bench snapshot failed", exc_info=True)
            return
    if payload is None:
        with _bench_lock:
            _bench_pending = True
        return
    failed = False
    try:
        path = _bench_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        # Unique tmp: a timer flush racing a direct flush
        # wrote the same .tmp interleaved and replaced the
        # bench file with torn JSON (whole table lost on
        # next load).
        tmp = path.with_name(
            f"{path.name}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        # Replace + mtime stamp under the load lock: a loader
        # interleaving between them saw a newer mtime than
        # the recorded one and re-merged our own snapshot.
        with _bench_lock:
            os.replace(tmp, path)
            try:
                _bench_file_mtime = path.stat().st_mtime
            except OSError:
                pass
    except OSError as exc:
        failed = True
        _warn_persist("bench-flush",
                      f"{type(exc).__name__}: {exc}")
    with _bench_lock:
        # Notes that landed during the write re-dirtied the
        # flag and saw this timer still alive, arming
        # nothing: re-arm for them here.
        if _bench_pending and (_bench_timer is None
                               or _bench_timer.finished.is_set()):
            _bench_timer = threading.Timer(2.0, _flush_bench)
            _bench_timer.daemon = True
            _bench_timer.start()
        elif failed:
            _bench_pending = True


def _tokens(quality, declared):
    """Quality tokens to race for one platform, best first.

    A source that declares musicUrl but no quality tier at all
    used to be asked for flac (auto) or the explicit tier: most
    such scripts cannot serve it, so they failed every race and
    were health-demoted for a tier they never claimed. Ask only
    128k -- the tier every LX source can answer -- and let
    _build_buckets mark the candidate undeclared so the answer
    is not health-accounted either way."""
    # Declared tiers from a worker that did not go through
    # decode_capabilities may carry case/space ("FLAC", " flac "):
    # unnormalised they read as no tier at all and the source was
    # asked only for undeclared 128k.
    declared = {str(t).strip().lower() for t in declared or []}
    known = [t for t in TOKEN_ORDER if t in declared]
    if not known:
        return ["128k"]
    if quality == "auto":
        return [t for t in AUTO_ORDER if t in declared]
    # Explicit tier falls downward only, never upward: a source
    # declaring only flac is not asked for flac on a 128k request
    # (the resolved/file caches refuse above-tier hits the same
    # way), so it simply does not race for that request.
    top = TOKEN_ORDER.index(quality)
    return [t for t in reversed(TOKEN_ORDER[:top + 1]) if t in declared]


def _rank(quality, token, tokens):
    # Absolute tier rank, never the position inside one source's
    # token list: a 128k-only source used to rank its 128k at 0,
    # the same as another source's flac, so the 128k hit won
    # instantly with the flac candidate still in flight (the
    # higher-tier grace compares ranks).
    if quality == "auto":
        return AUTO_ORDER.index(token)
    return len(TOKEN_ORDER) - 1 - TOKEN_ORDER.index(token)


def _health_path():
    # The song-cache dir is the mounted volume that survives deploys;
    # the health file rides along (prune/sync only touch audio names).
    return Path(settings.song_cache_dir) / "source-health.json"


def _load_health():
    """Restore persisted health + last winner once, lazily. Any
    failure leaves in-memory state alone and retries on next use.
    The file read/parse happens outside _health_lock (this is called
    from the event loop via scoring): a slow volume must not stall
    every resolve behind the state lock. A concurrent caller while
    a load is in flight just scores without history."""
    global _health_loaded, _health_loading, _last_winner, _last_winner_platform, _last_winner_at
    if _health_loaded:
        return
    if time.monotonic() < _load_retry_at.get("health", 0.0):
        return
    with _health_lock:
        if _health_loaded or _health_loading:
            return
        _health_loading = True
    try:
        try:
            raw = _read_capped(_health_path())
        except FileNotFoundError:
            with _health_lock:
                _health_loaded = True
            return
        except (OSError, ValueError) as exc:
            # Retry, but not on every candidate scoring call:
            # _health_score -> _load_health used to re-read (and
            # re-fail) the file per candidate per resolve.
            _load_retry_at["health"] = time.monotonic() + 60
            _warn_persist("health-load", f"{type(exc).__name__}: {exc}")
            return
        loaded = {}
        winner = None
        winner_platform = None
        winner_at = 0.0
        try:
            data = json.loads(raw)
            now_wall = time.time()
            for key, entry in (data.get("sources") or {}).items():
                # Clamp persisted values: a corrupt/hand-edited file
                # (or a clock jump while it was written) could file
                # a negative streak, counts past the cap, or a
                # last_fail years in the future -- the last demoted
                # the source until that future date + probation.
                # Non-finite values (JSON 1e999 -> inf) must clamp
                # too: int(inf) raises OverflowError, which escaped
                # the corrupt-file handler below and re-raised on
                # every resolve until the file was hand-fixed. One
                # bad entry skips alone, not the whole table.
                def finite(value, cap):
                    number = float(value or 0)
                    if not math.isfinite(number):
                        number = cap if number > 0 else 0.0
                    return min(max(number, 0.0), cap)
                def stamp(field):
                    return finite(entry.get(field), now_wall)
                try:
                    loaded[int(key)] = {
                        "s": finite(entry.get("s"), float(HEALTH_CAP)),
                        "f": finite(entry.get("f"), float(HEALTH_CAP)),
                        "streak": int(finite(entry.get("streak"), 1000)),
                        "last_fail": stamp("last_fail"),
                        "last_ok": stamp("last_ok"),
                        "ss": finite(entry.get("ss"), float(HEALTH_CAP)),
                        "sf": finite(entry.get("sf"), float(HEALTH_CAP)),
                        "last_search": stamp("last_search"),
                        "hash": str(entry.get("hash") or ""),
                    }
                except (ValueError, TypeError, AttributeError,
                        OverflowError):
                    continue
            if isinstance(data.get("last_winner"), int) \
                    and not isinstance(data.get("last_winner"), bool):
                winner = data["last_winner"]
                # Legacy files carry no winner timestamp: stamp
                # the load, so the boost gets one TTL from this
                # deploy instead of expiring (or living) forever.
                raw_at = data.get("last_winner_at")
                # A future stamp is corruption/clock poison,
                # not a legacy file: stamping it "now" gave
                # the boost a fresh TTL it never earned.
                winner_at = float(raw_at) if isinstance(
                    raw_at, (int, float)) and math.isfinite(raw_at) \
                    and 0 < raw_at <= now_wall else \
                    0.0 if isinstance(raw_at, (int, float)) \
                    and math.isfinite(raw_at) and raw_at > now_wall \
                    else now_wall
                # Legacy files carry no platform: the boost then
                # applies nowhere until the next confirmed win
                # records one (same-platform rule).
                if isinstance(data.get("last_winner_platform"), str):
                    winner_platform = data["last_winner_platform"]
        except (ValueError, TypeError, AttributeError,
                OverflowError) as exc:
            # Corrupt file: start fresh, next flush overwrites.
            _warn_persist("health-load",
                          f"corrupt, starting fresh: {exc}")
        with _health_lock:
            for key, entry in loaded.items():
                # Fresh records during the load win over history.
                _health.setdefault(key, entry)
            if _last_winner is None:
                _last_winner = winner
                _last_winner_platform = winner_platform
                _last_winner_at = winner_at
            _health_loaded = True
    finally:
        with _health_lock:
            _health_loading = False


def _flush_health():
    """Atomically persist health (tmp + replace). Best effort.
    Snapshot under the state lock, write under _persist_lock only:
    holding _health_lock across mkdir/write/replace stalled event-
    loop scoring and recording behind volume IO.

    The snapshot is taken inside _persist_lock and clears the
    dirty flag: a record landing during the write re-dirties it
    (its _schedule_health_flush saw this timer still alive and
    queued nothing), and the tail below re-arms a timer for it.
    Without that, records made during a slow flush were in
    neither the file nor any later flush -- lost on restart.
    Snapshot-inside-persist also orders concurrent flushes: an
    older snapshot can no longer overwrite a newer file."""
    global _health_dirty, _health_timer
    path = _health_path()
    failed = False
    with _persist_lock:
        with _health_lock:
            _health_dirty = False
            if _health_timer is not None and _health_timer.ident \
                    == threading.get_ident():
                # This timer is spent: a record during the
                # write must arm a fresh one, not see this
                # thread still alive and queue nothing.
                _health_timer = None
            cutoff = time.time() - 30 * 86400
            payload = {
                "version": 1,
                "last_winner": _last_winner,
                "last_winner_platform": _last_winner_platform,
                "last_winner_at": _last_winner_at,
                "sources": {
                    str(source_id): dict(entry)
                    for source_id, entry in _health.items()
                    if max(entry["last_fail"], entry["last_ok"],
                           entry.get("last_search", 0)) >= cutoff
                },
            }
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            os.replace(tmp, path)
        except OSError as exc:
            failed = True
            _warn_persist("health-flush",
                          f"{type(exc).__name__}: {exc}")
    with _health_lock:
        # Re-arm only for records that landed during the write
        # (and did not already arm a timer themselves); a
        # failed write with nothing new waits for the next
        # record instead of retry-looping on a dead volume.
        if _health_dirty and (_health_timer is None
                              or _health_timer.finished.is_set()):
            _health_timer = threading.Timer(2.0, _flush_health)
            _health_timer.daemon = True
            _health_timer.start()
        elif failed:
            _health_dirty = True


def _schedule_health_flush():
    global _health_timer, _health_dirty
    with _health_lock:
        _health_dirty = True
        # A timer still counting down will snapshot this record;
        # a timer already inside _flush_health re-arms from the
        # dirty flag. A finished timer thread may still report
        # alive for a moment -- that one will do neither.
        if _health_timer is not None and _health_timer.is_alive() \
                and not _health_timer.finished.is_set():
            return
        _health_timer = threading.Timer(2.0, _flush_health)
        _health_timer.daemon = True
        _health_timer.start()


def _health_entry(source_id, script_hash=None):
    global _last_winner, _last_winner_platform, _last_winner_at
    _load_health()
    entry = _health.get(source_id)
    if entry is not None and script_hash:
        if not entry.get("hash"):
            # Pre-hash persisted entry: adopt the current script
            # (its history may belong to an older script, but
            # there is nothing to compare against yet).
            entry["hash"] = script_hash
            _schedule_health_flush()
        elif entry["hash"] != script_hash:
            # The script was updated in place (same row id): the
            # old script's failures/demotion must not bury the
            # new one, and its winner boost must not carry over.
            fresh = {"s": 0, "f": 0, "streak": 0, "last_fail": 0.0,
                     "last_ok": 0.0, "ss": 0, "sf": 0, "last_search": 0.0,
                     "hash": script_hash}
            with _health_lock:
                _health[source_id] = fresh
                if _last_winner == source_id:
                    _last_winner = None
                    _last_winner_platform = None
                    _last_winner_at = 0.0
            _schedule_health_flush()
            return fresh
    return entry


def _is_demoted(source_id, now=None, script_hash=None):
    """Consecutive-failure demotion: after DEMOTE_STREAK straight
    failures the source only launches in the second wave. It still
    races (and a win resets the streak), and after a probation spell
    with no fresh failure it earns a first-wave retry, so a source
    that comes back is not buried forever."""
    entry = _health_entry(source_id, script_hash)
    if not entry or entry["streak"] < DEMOTE_STREAK:
        return False
    age = (now or time.time()) - entry["last_fail"]
    # A last_fail far in the future (clock jump) must not demote
    # until that date + probation; small skew still counts.
    return -DEMOTE_PROBATION_SECONDS < age < DEMOTE_PROBATION_SECONDS


def _health_score(source_id, script_hash=None):
    entry = _health_entry(source_id, script_hash)
    if not entry:
        return 0
    score = (min(entry["s"], HEALTH_CAP) * 2
             - min(entry["f"], HEALTH_CAP))
    last = max(entry.get("last_ok") or 0, entry.get("last_fail") or 0)
    if last:
        age = max(0.0, time.time() - last)
        score *= 0.5 ** (age / HEALTH_HALF_LIFE_SECONDS)
    if _is_demoted(source_id, script_hash=script_hash):
        score -= DEMOTE_PENALTY
    elif entry["streak"] >= DEMOTE_STREAK:
        # Probation expired but the streak never reset: the source
        # earns a first-wave retry (delay uses _is_demoted), not
        # its full historical score back. Restoring it whole put
        # a 9-straight-failures source (s=f=cap, score 20) ahead
        # of every healthy source on its retry, and a grace-cut
        # retry recorded nothing, so it jumped the queue on every
        # race until it happened to complete a call. Half penalty
        # keeps it behind healthy sources until a win resets the
        # streak.
        score -= DEMOTE_PENALTY // 2
    return score


def _search_decay_factor(entry, now=None):
    """Exponential decay for search counts (half-life a week).
    Without it a source whose search died once, long ago, stayed
    ranked behind never-tried sources forever, and a long-dead
    search winner kept its slot. Unknown age (legacy entries
    with no last_search) does not decay until the next record
    stamps it."""
    last = entry.get("last_search") or 0
    if not last:
        return 1.0
    age = max(0.0, (now or time.time()) - last)
    return 0.5 ** (age / SEARCH_HEALTH_HALF_LIFE_SECONDS)


def _search_health_score(source_id, script_hash=None):
    """Identity-search ordering only. Search and musicUrl health
    are tracked apart: a source whose search answers but whose
    musicUrl always dies used to have its failure streak reset
    by every search hit, so it was never demoted; conversely a
    musicUrl winner with broken search kept winning search
    slots. Demotion is a musicUrl concept."""
    entry = _health_entry(source_id, script_hash)
    if not entry:
        return 0
    factor = _search_decay_factor(entry)
    return (min(entry.get("ss", 0), HEALTH_CAP) * 2
            - min(entry.get("sf", 0), HEALTH_CAP)) * factor


def _set_last_winner(source_id, platform):
    """Record a CONFIRMED winner (unconfirmed fallback winners
    never land here). The boost is same-platform only."""
    global _last_winner, _last_winner_platform, _last_winner_at
    if source_id is None:
        return
    _last_winner = source_id
    _last_winner_platform = platform
    _last_winner_at = time.time()
    _schedule_health_flush()


def _winner_bonus(source_id, platform, script_hash=None):
    """First-wave/ordering boost for the last confirmed winner:
    same platform only, and never for a demoted source -- a
    source that won once then failed five straight used to keep
    jumping the queue on the stale win."""
    if source_id is None or source_id != _last_winner:
        return 0
    if not platform or platform != _last_winner_platform:
        return 0
    if not _last_winner_at or time.time() - _last_winner_at \
            > WINNER_BONUS_TTL_SECONDS:
        # No stamp (corrupt/future-stamped load) earns no
        # boost: the falsy check used to let at=0 boost
        # forever.
        return 0
    entry = _health_entry(source_id, script_hash)
    # The streak, not just the probation window: after probation
    # the bonus used to resurrect whole for a source whose last
    # five-plus calls all failed and which had not won since.
    if entry and entry["streak"] >= DEMOTE_STREAK:
        return 0
    return 1000


def _record_health(source_id, success, kind="music", script_hash=None):
    if source_id is None:
        return
    _health_entry(source_id, script_hash)  # script-change reset
    with _health_lock:
        entry = _health.setdefault(source_id, {
            "s": 0, "f": 0, "streak": 0, "last_fail": 0.0,
            "last_ok": 0.0, "ss": 0, "sf": 0, "last_search": 0.0,
            "hash": script_hash or ""})
        if kind == "search":
            # Decay the stored counts themselves so the score
            # decay is not double-counted after this record
            # re-stamps last_search.
            factor = _search_decay_factor(entry)
            entry["ss"] = entry.get("ss", 0) * factor
            entry["sf"] = entry.get("sf", 0) * factor
            key = "ss" if success else "sf"
            entry[key] = min(entry.get(key, 0) + 1, HEALTH_CAP)
            entry["last_search"] = time.time()
        else:
            # Decay the stored counts themselves (the search
            # side already does): _health_score decays by age,
            # but recording re-stamped last_ok/last_fail, so one
            # success after 60 idle days resurrected a capped
            # s=20 history whole (score 10 -> 40) and buried
            # every currently-healthy source again.
            last = max(entry.get("last_ok") or 0,
                       entry.get("last_fail") or 0)
            if last:
                age = max(0.0, time.time() - last)
                factor = 0.5 ** (age / HEALTH_HALF_LIFE_SECONDS)
                entry["s"] = entry.get("s", 0) * factor
                entry["f"] = entry.get("f", 0) * factor
            if success:
                entry["s"] = min(entry["s"] + 1, HEALTH_CAP)
                entry["streak"] = 0
                entry["last_ok"] = time.time()
            else:
                entry["f"] = min(entry["f"] + 1, HEALTH_CAP)
                entry["streak"] += 1
                entry["last_fail"] = time.time()
    _schedule_health_flush()


def _interval(duration_ms):
    seconds = max(0, duration_ms // 1000)
    return f"{seconds // 60:02d}:{seconds % 60:02d}"


def _music_info(req, platform, song_id, extra=None, token=None):
    """LX musicInfo, built like CustomUnblockSource.musicInfo."""
    info = {
        "name": req.title,
        "singer": "、".join(req.artists),
        "albumName": req.album,
        "interval": _interval(req.duration_ms),
        "source": platform,
        "img": "",
        "albumId": "",
        # The requested tier, declared present: scripts that gate
        # on musicInfo._types[type] (the LX search-result shape)
        # refused every candidate when these were always empty.
        # Only the requested tier is listed, never the source's
        # whole declaration, so a script picking types[0] cannot
        # break an explicit quality ceiling.
        "types": [{"type": token, "size": ""}] if token else [],
        "_types": {token: {"size": ""}} if token else {},
        "typeUrl": {},
        "songmid": song_id,
        "id": song_id,
    }
    extra = extra or {}
    # Request-carried handles belong to the carried ID only.
    # An identity pick on the same platform is a DIFFERENT
    # platform recording of the song: borrowing the carried
    # strMediaMid/songId/albumAudioId built a musicInfo whose
    # songmid named the pick while its media handles named
    # the old recording, and sources fetching by those handles
    # returned the wrong take.
    carried = _carried_ids(req)
    if platform == "tx":
        own = song_id in {carried.get("tx"), req.qq_mid,
                          req.platform_id
                          if req.platform == "tx" else ""} - {""}
        info["strMediaMid"] = str(extra.get("strMediaMid") or "") \
            or (req.qq_media_mid if own else "") or song_id
        def _song_id_number(text):
            # isdigit() accepts superscripts ("\u00b2") that int()
            # then rejects -- one such carried handle crashed
            # _build_buckets and lost the whole carried phase.
            # Cap the length too: a 256-digit id is not a platform
            # id and loses precision crossing into the worker.
            text = str(text or "").strip()
            if not text.isdigit() or len(text) > 19:
                return None
            try:
                return int(text)
            except ValueError:
                return None

        extra_song_id = _song_id_number(extra.get("songId"))
        carried_song_id = _song_id_number(req.platform_id) \
            if own and req.platform == "tx" else None
        info["songId"] = extra_song_id if extra_song_id is not None \
            else carried_song_id if carried_song_id is not None else 0
    elif platform == "kg":
        song_hash = str(extra.get("hash") or song_id).upper()
        own = song_hash in {
            (carried.get("kg") or "").upper(),
            (req.kugou_hash or "").upper()} - {""}
        album_audio_id = str(extra.get("albumAudioId") or "") \
            or (req.kugou_album_audio_id if own else "")
        info["hash"] = song_hash
        info["songmid"] = album_audio_id or song_hash
        info["albumAudioId"] = album_audio_id or ""
    return info


def _carried_ids(req):
    """platform -> song ID the request already carries."""
    carried = {}
    if req.platform and req.platform_id:
        carried[req.platform] = req.platform_id
    if req.qq_mid:
        carried.setdefault("tx", req.qq_mid)
    if req.kugou_hash:
        carried.setdefault("kg", req.kugou_hash)
    return {p: i for p, i in carried.items() if i.strip()}


_VERSION_MARKERS = (
    ("live", ("live", "现场", "现场版", "演唱会", "演唱会版")),
    ("remix", ("remix", "混音", "混音版", "dj版", "dj")),
    ("acoustic", ("acoustic", "unplugged", "不插电", "不插电版")),
    ("demo", ("demo", "试听版")),
    ("instrumental", ("instrumental", "伴奏", "伴奏版", "纯音乐",
                      "纯音乐版", "off vocal", "mr版")),
    ("cover", ("翻唱", "翻唱版", "cover")),
    ("rerecord", ("重录", "重录版", "re-record", "re-recorded",
                  "rerecord", "rerecorded")),
    ("sped", ("sped up", "spedup", "speed up", "nightcore",
              "加速", "加速版")),
    ("slowed", ("slowed", "降速", "降速版")),
    # Production 2026-12-19: 天地龙鳞 (王力宏) identity-picked
    # 天地龙鳞 (童声版) by 胡义南&君正樱跃下的我们 -- the parenthetical
    # is stripped from the title core, 童声 was no version marker,
    # and the close duration passed the artist gate. Child-voice /
    # gender-voice / choir / solo-instrument takes are different
    # recordings from the studio cut, exactly like Live.
    ("child", ("童声", "童声版", "儿童", "儿童版", "儿歌", "儿歌版")),
    ("female", ("女声", "女声版", "女版")),
    ("male", ("男声", "男声版", "男版")),
    ("acapella", ("清唱", "清唱版")),
    ("choir", ("合唱", "合唱版", "合唱团", "合唱团版")),
    # Bare instrument names too: "晴天 (钢琴)" / "晴天 吉他" are
    # solo-instrument takes exactly like 钢琴版.
    ("piano", ("钢琴", "钢琴版")),
    ("guitar", ("吉他", "吉他版")),
    ("violin", ("小提琴", "小提琴版")),
    ("strings", ("弦乐", "弦乐版", "管弦乐", "管弦乐版")),
    # Language takes are different recordings (different singer
    # and lyrics); each language tags separately so a 粤语版
    # never shares identity with the 国语版 either.
    ("cantonese", ("粤语",)),
    ("mandarin", ("国语",)),
    ("english", ("英文", "英语", "英语版")),
    ("japanese", ("日语", "日文")),
    ("korean", ("韩语", "韩文")),
    ("minnan", ("闽南语", "台语")),
    ("hakka", ("客家语", "客语")),
    ("french", ("法语", "法文")),
    ("german", ("德语", "德文")),
    ("russian", ("俄语", "俄文")),
    ("spanish", ("西班牙语", "西语")),
    ("thai", ("泰语",)),
    ("vietnamese", ("越南语",)),
    ("mongolian", ("蒙古语", "蒙语")),
    ("tibetan", ("藏语",)),
    ("uyghur", ("维吾尔语",)),
    ("ktv", ("ktv", "伴唱", "伴唱版")),
    ("speed", ("倍速", "倍速版")),
    ("ringtone", ("铃声", "铃声版")),
    ("clip", ("片段", "片段版")),
    ("intro", ("intro", "前奏")),
    ("outro", ("outro", "尾奏")),
    ("interlude", ("interlude", "间奏")),
    ("explicit", ("explicit",)),
    ("clean", ("clean",)),
    # Arrangement / production takes that used to share the
    # studio identity whole: the parenthetical is stripped from
    # the core and none of these was a marker, so e.g. a
    # Remastered or Radio Edit pick served for the album cut
    # (and vice versa) through every cache keyed by this tag.
    ("remaster", ("remaster", "remastered", "重制", "重制版")),
    ("edit", ("radio edit", "剪辑版", "编辑版", "删减版", "未删减")),
    ("extended", ("extended", "加长", "加长版")),
    ("full", ("完整版",)),
    ("reverb", ("reverb", "混响", "混响版")),
    ("eightd", ("8d", "8d版")),
    ("rock", ("摇滚", "摇滚版")),
    ("jazz", ("爵士", "爵士版")),
    ("folk", ("民谣", "民谣版")),
    ("electronic", ("电音", "电音版")),
    ("rap", ("说唱", "说唱版", "rap")),
    ("opera", ("戏腔", "戏腔版")),
    ("gufeng", ("古风", "古风版")),
    ("symphony", ("交响", "交响版")),
    ("newver", ("新版",)),
    ("oldver", ("旧版",)),
)

# Markers unambiguous enough to count anywhere in the title.
# Every other non-ASCII marker counts only in version context
# (a parenthetical, or a suffix token after the title core):
# bare substring matching tagged the songs 案发现场 / 记忆片段 /
# 铃声响起 / 钢琴键上 / 吉他手 as live/clip/ringtone/piano/guitar
# takes, merging each with its actual version take in every
# cache. A marker glued to the core without parentheses or a
# separator (晴天钢琴) needs no tag: the core itself differs.
_VERSION_ANYWHERE = frozenset({
    "演唱会", "混音", "不插电", "伴奏", "纯音乐", "翻唱", "重录",
    "重制", "加长", "未删减",
})

# Round-6 English version markers: "(Piano Version)" etc. used to
# share the studio identity (parenthetical stripped, no marker).
# Kept apart from _VERSION_MARKERS so the pre-round-6 identity
# stays computable for fallback-digest gating. These count only
# in version context (parenthetical / suffix tokens), never as a
# bare title word: "Piano Man" is a song, not a piano take.
_VERSION_MARKERS_R6 = (
    ("piano", ("piano",)),
    ("guitar", ("guitar",)),
    ("violin", ("violin",)),
    ("orchestral", ("orchestral", "orchestra")),
    ("strings", ("strings", "string quartet")),
    ("choir", ("choir", "choral")),
    ("acapella", ("a cappella", "acapella")),
    ("karaoke", ("karaoke",)),
    ("backing", ("backing track", "backing")),
    ("male", ("male",)),
    ("female", ("female",)),
    ("cantonese", ("cantonese",)),
    ("mandarin", ("mandarin",)),
    ("english", ("english",)),
    ("japanese", ("japanese",)),
    ("korean", ("korean",)),
    ("french", ("french",)),
    ("german", ("german",)),
    ("spanish", ("spanish",)),
    ("russian", ("russian",)),
    ("thai", ("thai",)),
    ("vietnamese", ("vietnamese",)),
    ("hindi", ("hindi",)),
    ("arabic", ("arabic",)),
    ("portuguese", ("portuguese",)),
    ("italian", ("italian",)),
)


@lru_cache(maxsize=4096)
def _version_tag_cached(title, legacy):
    return _version_tag_compute(title, legacy)


def _version_tag(title, legacy=False):
    if len(title or "") <= 256:
        return _version_tag_cached(title or "", legacy)
    return _version_tag_compute(title, legacy)


def _version_tag_compute(title, legacy=False):
    """Recording-version markers that must not share a cache entry
    with the studio cut (a Live take served for the album track is a
    wrong-song hit, worse than a miss)."""
    folded = unicodedata.normalize("NFKC", title or "").casefold()
    # Version context: parenthetical contents plus suffix tokens
    # after the first title token ("晴天 吉他", "晴天 - Live").
    parenthetical = " ".join(re.findall(
        r"[\(\[（【]([^\)\]）】]*)[\)\]）】]", folded))
    rest = re.sub(r"\s*[\(\[（【][^\)\]）】]*[\)\]）】]", "", folded)
    suffix_tokens = re.split(r"[\s\-–—/]+", rest.strip())
    context = parenthetical + " " + " ".join(suffix_tokens[1:])

    def present(marker):
        if marker.isascii():
            # Word boundaries: "Alive" is not Live and
            # "Discovery" is not a cover; substring matching
            # tagged both, merging them with the real Live/cover
            # takes in every cache keyed by this tag. The boundary
            # is ASCII-only: \b fails between "live" and 版
            # (both are \w), so Live版/KTV版 went untagged.
            # Version context only, like the R6 markers: a bare
            # title word is the song's name, not a take claim --
            # "Live Forever" / "Clean" / "Intro" / "Cover Me"
            # were tagged live/clean/intro/cover and merged with
            # their actual version takes in every cache. Suffix
            # tokens and parentheticals still count ("Song -
            # Live", "Song Live版", "Song (Live)").
            # Marker + 版 anywhere ("晴天Live版", "Live版 晴天")
            # is an unambiguous version claim even glued to the
            # core or leading it, where the context window (suffix
            # tokens after the first) never sees it.
            return re.search(
                r"(?<![a-z0-9])" + re.escape(marker) + r"(?![a-z0-9])",
                context) is not None or re.search(
                r"(?<![a-z0-9])" + re.escape(marker) + r"版",
                folded) is not None
        if marker.endswith("版") or marker in _VERSION_ANYWHERE:
            return marker in folded
        return marker in context

    tags = [tag for tag, markers in _VERSION_MARKERS
            if any(present(marker) for marker in markers)]
    if not legacy:
        def present_r6(marker):
            return re.search(
                r"(?<![a-z0-9])" + re.escape(marker) + r"(?![a-z0-9])",
                context) is not None or re.search(
                r"(?<![a-z0-9])" + re.escape(marker) + r"版",
                folded) is not None
        for tag, markers in _VERSION_MARKERS_R6:
            if tag not in tags and any(
                    present_r6(marker) for marker in markers):
                tags.append(tag)
        # Remaster year: (Remastered 2024) and (Remastered 2011)
        # are different masters; the bare "remaster" tag merged
        # them (and each with the other) in every cache.
        remaster_year = re.search(
            r"remaster(?:ed)?[^a-z0-9]{0,3}((?:19|20)\d{2})", folded) \
            or re.search(
                r"((?:19|20)\d{2})[^a-z0-9]{0,3}remaster", folded)
        if remaster_year:
            tags.append(f"remaster{remaster_year.group(1)}")
    # Valued discriminators: Part 1 vs Part 2, 上 vs 下 are
    # different recordings sharing one title core (parentheticals
    # are stripped), artist and often duration bucket, so they
    # shared every cache identity and served each other.
    part = re.search(
        r"\b(?:part|pt)\.?\s*(" + _PART_VALUE + r")\b", folded) \
        or re.search(r"第\s*(\d+|[一二两三四五六七八九十]+)\s*"
                     r"(?:部分|段|部|集)", folded)
    if part:
        number = _part_number(part.group(1))
        if number:
            tags.append(f"part{number}")
    # A year version (2024版) is a re-recording/reissue take, and
    # different years are different takes again.
    year = re.search(r"((?:19|20)\d{2})\s*版", folded)
    if year:
        tags.append(f"year{year.group(1)}")
    half = re.search(r"[（(\[【]\s*(上|下)\s*[）)\]】]", folded) \
        or re.search(r"(上|下)(?:篇|集|部)", folded) \
        or re.search(r"[\s\-\u2013\u2014](上|下)\s*$", folded)
    if half:
        tags.append("upper" if half.group(1) == "上" else "lower")
    return "+".join(tags)


def _artist_key(artists, table=None):
    """Order/format-insensitive artist identity: ['A/B'], ['B','A']
    and ['A、 B'] are the same billing."""
    parts = set()
    for artist in artists or []:
        for part in re.split(
                r"[/、,&]|\bfeat\.?\b|\bft\.?\b|\bfeaturing\b",
                artist or "", flags=re.I):
            normalized = _normalized(part, table)
            if normalized:
                parts.add(normalized)
    return "+".join(sorted(parts))


# Trailing version words that can ride after a bare title feat
# ("晴天 feat. 蔡依林 现场版"): not part of the guest's name.
_FEAT_TAIL = re.compile(
    r"[\s\-\u2013\u2014]+(?:现场版|现场|演唱会版|"
    r"(?:live|remix|acoustic|demo|instrumental|cover|"
    r"remaster(?:ed)?(?:\s+(?:19|20)\d{2})?|"
    r"piano|guitar|karaoke|version)版?|版)\s*$", re.I)


@lru_cache(maxsize=4096)
def _title_feat_artists_cached(title):
    return tuple(_title_feat_artists_compute(title))


def _title_feat_artists(title):
    if len(title or "") <= 256:
        return list(_title_feat_artists_cached(title or ""))
    return _title_feat_artists_compute(title)


def _title_feat_artists_compute(title):
    """Guest billing carried in the title: "晴天 (feat. 蔡依林)",
    "晴天 feat. 蔡依林 & 林俊杰". The parenthetical is stripped
    from the title core, so without this the feat take shared the
    studio cut's identity whole (and feat.蔡依林 shared with
    feat.林俊杰); the same guest billed in the artist column
    already counted via _artist_key, so title-feat and
    column-feat now unify."""
    folded = unicodedata.normalize("NFKC", title or "")
    guests = []

    def add_segment(segment):
        segment = re.split(r"\s+-\s+", segment)[0]
        for part in re.split(r"[/、,&]|\band\b", segment, flags=re.I):
            part = part.strip()
            while True:
                stripped = _FEAT_TAIL.sub("", part).strip()
                if stripped == part:
                    break
                part = stripped
            if part and part not in guests:
                guests.append(part)

    for match in re.finditer(
            # "feat.蔡依林" (no space) is the common Chinese
            # catalogue spelling; requiring \s+ dropped the guest
            # whole, so the feat take shared the studio cut's
            # identity, cache key and file digest. The dotted
            # forms may glue to the name; the bare words still
            # need a separator.
            r"(?<![a-z0-9])(?:(?:feat|ft)\.\s*"
            r"|(?:feat|ft|featuring)\s+)"
            r"([^)\]）】\[\(（【]+)", folded, flags=re.I):
        add_segment(match.group(1))
    # Other guest spellings catalogues use in the title:
    # "(with 蔡依林)", "(duet with 蔡依林)", "(合唱：蔡依林)".
    # The parenthetical strips from the core like feat does, so
    # unparsed they merged with the studio cut whole -- and
    # 合唱：蔡依林 merged with 合唱：林俊杰 under the choir tag.
    # Parenthetical/bracketed context only: a bare "with" is
    # ordinary title words ("Song with No Name").
    for match in re.finditer(
            r"[\(\[（【]\s*(?:duet\s+with|with)\s+"
            r"([^)\]）】\[\(（【]+)[\)\]）】]", folded, flags=re.I):
        add_segment(match.group(1))
    for match in re.finditer(
            r"合唱\s*[:：]\s*([^)\]）】\[\(（【]+)", folded):
        add_segment(match.group(1))
    return guests


def _identity_parts(req, legacy=False):
    """(core, tag set, artist set, carried identity) for one
    recording. legacy=True recomputes the pre-round-6 identity
    (old t2s table, no title-feat guests, no English version
    markers / remaster year, no live-prefix strip) so files
    cached under it stay findable -- see _fallback_song_digests
    for when that old digest may safely serve."""
    table = _T2S_LEGACY if legacy else None
    core = _normalized(_title_core_raw(req.title, legacy=legacy),
                       table)
    billing = list(req.artists or [])
    if not legacy:
        billing += _title_feat_artists(req.title)
    artists = _artist_key(billing, table)
    tags = frozenset(filter(None, _version_tag(
        req.title, legacy=legacy).split("+")))
    carried = _carried_ids(req)
    identity = ",".join(f"{p}:{i}" for p, i in sorted(carried.items()))
    return core, tags, frozenset(filter(None, artists.split("+"))), \
        identity


def _identity_key(req, include_duration=True, legacy=False):
    """Cache identity for one recording, platform-independent.

    The carried platform ID used to be part of the key, so the same
    song queued once as a wy track and once as a tx track missed
    both caches and downloaded twice. Title core + version tag +
    full artist billing + a coarse duration bucket identifies the
    recording across platforms; carried IDs only disambiguate when
    no artist is known. Duration buckets are 15s wide: cross-platform
    metadata for one recording agrees within a couple of seconds,
    while a different take usually differs by more."""
    core, tags, artists, identity = _identity_parts(req, legacy)
    # Tag order is table order, not set order: keep the exact
    # pre-round-6 string for unchanged recordings (their file
    # digest must not move), so re-derive the ordered tag.
    tag = _version_tag(req.title, legacy=legacy)
    who = "+".join(sorted(artists)) if artists else identity
    base = f"{core}|{tag}|{who}"
    if include_duration and req.duration_ms:
        base += f"|d{round(req.duration_ms / 15000)}"
    return base


# --- candidate race ----------------------------------------------------------

class _Candidate:
    __slots__ = ("source", "platform", "token", "info", "delay",
                 "started", "called", "called_at", "rank", "seq",
                 "undeclared", "claimed_token", "delivered",
                 "launch_event", "size_bytes", "ext",
                 "qs_gate_wait_ms")

    def __init__(self, source, platform, token, info, rank=0):
        self.source = source
        self.platform = platform
        self.token = token
        # Tier the source was ASKED for; _demote_to_actual moves
        # token/rank to the proven tier but claimed_token keeps
        # the lie on record, so health/winner accounting can
        # tell a genuine win from a fake-tier one.
        self.claimed_token = token
        self.info = info
        self.delay = 0.0
        # Set by _race_buckets for a delayed candidate: the race
        # sets it to launch the candidate early once every
        # earlier-delay candidate has finished (see
        # release_delayed there). None outside a race, where the
        # plain delay sleep applies.
        self.launch_event = None
        self.started = False
        # pool.call actually issued. A candidate still in its
        # launch delay (or cut off before issuing) was never
        # asked and must not record a health failure.
        self.called = False
        self.called_at = None
        # The source returned an address; unwrap/probe (our
        # network) is what is still running. A budget-end cut
        # of such a candidate is not the source failing.
        self.delivered = False
        self.rank = rank
        self.seq = 0   # health order within the race (tie-break)
        # Asked at 128k despite declaring no tier (see _tokens):
        # its result is never health-accounted.
        self.undeclared = False
        # Measured address facts from the probe verdict
        # (total bytes + container ext), for the resolve
        # reply's size_bytes/ext on cold/address hits.
        self.size_bytes = None
        self.ext = ""
        # qs rate-gate wait (our pacing, excluded from attempt
        # duration): recorded so a slow qs win can be told
        # apart from gate queueing in the playback log.
        self.qs_gate_wait_ms = 0

    def attempt(self, result, reason, duration_ms):
        row = {
            "source_name": self.source["name"],
            "source_id": self.source["id"],
            "platform": self.platform,
            "quality": self.token,
            "result": result,
            "reason": reason,
            "duration_ms": duration_ms,
        }
        if self.qs_gate_wait_ms:
            row["qs_gate_wait_ms"] = self.qs_gate_wait_ms
        return row


def _cancel_background(tasks):
    """Cancel tasks without awaiting them: pool.call cancellation waits
    out a worker ping grace (~1.5s), which must not sit on the
    playback path once a winner is known."""
    tasks = [t for t in tasks if not t.done()]
    for task in tasks:
        task.cancel()
    if tasks:
        _spawn(asyncio.gather(*tasks, return_exceptions=True))


def _build_buckets(req, sources, capabilities, ids, extra_by_platform=None,
                   wave_delay=None, tier_delays=None, skipped=None):
    """rank -> candidates (source x platform x quality), health-ordered.

    skipped, when a list is passed, collects one non-verdict
    row per bench-skipped candidate (maintenance / dead
    endpoint / grace-cut bench): those sources were never
    asked, so an upgrade race landing low beside their
    definitive-failing peers has not proven the higher tier
    absent (dig round 8). Fake-tier skips are proven verdicts
    and are not collected."""
    buckets = {}
    for source in sources:
        caps = capabilities.get(source["id"]) or {}
        for platform, song_id in ids.items():
            declared = caps.get(platform)
            if not declared or "musicUrl" not in declared.get("actions", []):
                continue
            tokens = _tokens(req.quality, declared.get("qualitys", []))
            extra = (extra_by_platform or {}).get(platform)
            undeclared = not any(
                str(t).strip().lower() in TOKEN_ORDER
                for t in declared.get("qualitys", []))
            if _maintenance_benched(source):
                # Backend announced maintenance: asking only
                # collects the same refusal per tier/platform
                # and health-fails the source for downtime it
                # declared. It races again at bench expiry.
                _warn_throttled(
                    f"maintenance-bench-skip:{source['id']}",
                    "maintenance bench skip source=%s",
                    source.get("name"))
                if skipped is not None:
                    for token in tokens:
                        skipped.append({
                            "source_name": source.get("name") or "",
                            "source_id": source.get("id"),
                            "platform": platform,
                            "quality": token,
                            "result": "fail",
                            "reason": "音源维护中",
                            "duration_ms": 0})
                continue
            if _dead_endpoint_benched(source, platform):
                # Proven NXDOMAIN host: asking again only pays a
                # musicUrl call for an address on a host that does
                # not exist, and holds a worker (second-wave
                # demotion still launched it whenever the healthy
                # wave took over the 0.35s background wave delay,
                # and an all-dead tier bucket launched it
                # first-wave). It races again at bench expiry or
                # on a script-hash change. Other platforms of the
                # same source are unaffected.
                _warn_throttled(
                    f"dead-bench-skip:{source['id']}:{platform}",
                    "dead endpoint bench skip source=%s platform=%s",
                    source.get("name"), platform)
                if skipped is not None:
                    for token in tokens:
                        skipped.append({
                            "source_name": source.get("name") or "",
                            "source_id": source.get("id"),
                            "platform": platform,
                            "quality": token,
                            "result": "fail",
                            "reason": "地址域名不存在",
                            "duration_ms": 0})
                continue
            for token in tokens:
                if _grace_cut_benched(source, platform, token):
                    # Per-tier bench: the late tier sits out,
                    # the tiers that deliver in time still race.
                    _warn_throttled(
                        f"grace-cut-bench-skip:{source['id']}:"
                        f"{platform}:{token}",
                        "grace-cut bench skip source=%s "
                        "platform=%s quality=%s",
                        source.get("name"), platform, token)
                    if skipped is not None:
                        skipped.append({
                            "source_name": source.get("name") or "",
                            "source_id": source.get("id"),
                            "platform": platform,
                            "quality": token,
                            "result": "fail",
                            "reason": "高档等待超时",
                            "duration_ms": 0})
                    continue
                if _fake_tier_benched(source, platform, token):
                    # Proven fake at this tier on distinct
                    # songs: asking again only re-delivers
                    # the low tier fast, arms the grace clock
                    # against the genuine higher candidate,
                    # and holds a first-wave slot. Its real
                    # tier below still races.
                    continue
                rank = _rank(req.quality, token, tokens)
                candidate = _Candidate(
                    source, platform, token,
                    _music_info(req, platform, song_id, extra, token), rank)
                candidate.undeclared = undeclared
                buckets.setdefault(rank, []).append(candidate)
    # Launch stagger is relative to the best tier actually in
    # this race: when every candidate is 128k (or an explicit
    # 128k request), the absolute rank used to delay the whole
    # field by 0.6s for nobody's benefit.
    best_rank = min(buckets) if buckets else 0
    # Upgrade delays are keyed to the DESIRED tier, not to rank
    # distance: the list [0, .15, 1.2, 1.6] was designed for
    # auto (flac 0, flac24bit .15, 320k 1.2), so an explicit
    # flac24bit upgrade launched its below-desired flac tier at
    # +0.15s -- the flac win started the grace clock almost at
    # once and flac24bit was cut by it on production, exactly
    # what the delay existed to prevent. Desired tiers stagger
    # 0/.15; the first below-desired tier launches at 1.2, the
    # rest at 1.6. No desired candidate in this bucket set:
    # collapse to the relative stagger (delaying the whole
    # field buys nothing; the sibling phase may still hold the
    # desired tier and its own delays apply there).
    upgrade_delays = tier_delays is UPGRADE_TIER_LAUNCH_DELAYS
    # Kept before the no-desired-tier reset below: qs launch
    # slimming must know this is an upgrade hunt even when no
    # desired tier is present in this bucket set.
    qs_upgrade = upgrade_delays
    desired_tokens = (("flac", "flac24bit") if req.quality == "auto"
                      else (req.quality,))
    present_tokens = {c.token for bucket in buckets.values()
                      for c in bucket}
    below_tokens = [t for t in reversed(TOKEN_ORDER)
                    if t in present_tokens
                    and t not in desired_tokens]
    if not any(t in present_tokens for t in desired_tokens):
        upgrade_delays = False
    for rank, bucket in buckets.items():
        bucket.sort(key=lambda c: -(
            _health_score(c.source["id"], c.source.get("script_hash"))
            + _winner_bonus(c.source["id"], c.platform,
                            c.source.get("script_hash"))))
        delays = tier_delays or TIER_LAUNCH_DELAYS
        if upgrade_delays and bucket[0].token in below_tokens:
            launch = 1.2 if below_tokens.index(
                bucket[0].token) == 0 else 1.6
        elif upgrade_delays:
            launch = delays[min(rank - best_rank, 1)]
        else:
            launch = delays[min(rank - best_rank, len(delays) - 1)]
        demoted = [_is_demoted(c.source["id"],
                                script_hash=c.source.get("script_hash"))
                   for c in bucket]
        any_healthy = not all(demoted)
        # Demoted (consecutive-failure) sources launch only in
        # the second wave: they no longer burn upstream calls in
        # the first wave of every resolve, but still race if the
        # healthy wave has not won by WAVE_DELAY. The two best
        # candidates launch at once only when the whole bucket
        # is demoted, so it is not delayed wholesale; with even
        # one healthy candidate present, index<2 used to wave a
        # demoted source straight back into the first wave
        # (a 1-healthy + 1-demoted bucket never demoted at all).
        # First-wave slots are source-diverse: one healthy source
        # declaring wy/tx/kg/kw used to fill all four slots with
        # itself (one worker, one upstream account) while every
        # other source waited out the wave delay -- the wave
        # existed to race independent sources, not one source
        # four times. Unique sources fill first, duplicates of
        # an already-launched source only take leftover slots.
        first_wave_ids = set()
        for index, candidate in enumerate(bucket):
            if not demoted[index] and _winner_bonus(
                    candidate.source["id"], candidate.platform,
                    candidate.source.get("script_hash")) > 0:
                first_wave_ids.add(id(candidate))
        slots = FIRST_WAVE if any_healthy else 2
        for unique_only in (True, False):
            seen_sources = {c.source["id"] for c in bucket
                            if id(c) in first_wave_ids}
            for index, candidate in enumerate(bucket):
                if len(first_wave_ids) >= slots:
                    break
                if id(candidate) in first_wave_ids:
                    continue
                if any_healthy and demoted[index]:
                    continue
                if unique_only and candidate.source["id"] in seen_sources:
                    continue
                first_wave_ids.add(id(candidate))
                seen_sources.add(candidate.source["id"])
        for candidate in bucket:
            candidate.delay = launch + (
                0.0 if id(candidate) in first_wave_ids
                else WAVE_DELAY if wave_delay is None else wave_delay)
            if candidate.platform == "qs":
                # qs direct races first (owner decision
                # 2026-12-27): no second-wave demotion delay.
                # But not every tier at once: measured
                # 2026-12-27, one qs musicUrl call is one
                # backend request (Molan qishui2.php answers
                # in 1.2-1.9s whatever the tier, flac24bit
                # slowest at 2.3-2.9s and proven fake), so
                # launching all four tiers quadruples the
                # load on that one backend and each tier
                # then probes the same CDN host in parallel.
                # The real tiers (flac, 320k) launch at once;
                # 128k/flac24bit wait 1.2s -- release_delayed
                # wakes them early if the real tiers all fail,
                # and a confirmed qs win ends the race before
                # they ever fire.
                # Explicit flac24bit launches flac beside it,
                # NOT 320k: the old (desired, 320k) pair left
                # the genuine flac asleep for 1.2s while the
                # 320k confirmed and ended the race -- the
                # listener asked for the top tier and got the
                # fallback the fake flac24bit already yields.
                # The upgrade hunt launches only its desired
                # real tier: upgrade_delays used to exempt qs
                # from slimming entirely, firing all four
                # tiers at t=0 on the one backend the slimming
                # exists to protect. Fake/low tiers wait 1.2s
                # and release early if the desired tier fails.
                if qs_upgrade:
                    qs_immediate = {
                        "auto": ("flac",),
                        "flac24bit": ("flac24bit",),
                        "flac": ("flac",),
                        "320k": ("320k",),
                        "128k": ("128k",),
                    }[req.quality]
                elif req.quality in ("auto", "flac"):
                    qs_immediate = ("flac", "320k")
                elif req.quality == "flac24bit":
                    qs_immediate = ("flac24bit", "flac")
                else:
                    qs_immediate = (req.quality,)
                candidate.delay = 0.0 if candidate.token in \
                    qs_immediate else 1.2
    # A qs source declaring ONLY a delayed tier (Feichangdao
    # qs is 128k-only) must not sit out the delay: it is that
    # source's whole qs offer.
    qs_by_source = {}
    for bucket in buckets.values():
        for candidate in bucket:
            if candidate.platform == "qs":
                qs_by_source.setdefault(
                    candidate.source["id"], []).append(candidate)
    for group in qs_by_source.values():
        if all(c.delay > 0 for c in group):
            # Prefer a real tier over the claimed fake one:
            # an upgrade source declaring only flac24bit+320k
            # used to launch the fake first by rank.
            real = [c for c in group
                    if c.token in ("flac", "320k")]
            min(real or group, key=lambda c: c.rank).delay = 0.0
    return buckets


async def _probe(url, duration_ms, timeout):
    """probe_media verdict, bounded; thread keeps running if abandoned."""
    loop = asyncio.get_running_loop()
    try:
        verdict = await asyncio.wait_for(
            loop.run_in_executor(
                EXECUTOR, audio_sources.probe_media, url,
                duration_ms, timeout),
            timeout)
    except asyncio.TimeoutError:
        return {"ok": False, "kind": "timeout", "message": "后端无响应（超时）"}
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        # A probe-side bug/transport surprise is inconclusive,
        # exactly as _probe_resolved_entry and _confirm_unconfirmed
        # already treat it: the race used to read it as a dead
        # address, discard a playable fallback, and record a
        # health failure against the source for our own error.
        _warn_throttled(f"probe-exception:{type(exc).__name__}",
                        "probe failed: %s", type(exc).__name__)
        return {"ok": False, "kind": "network", "message": "网络错误"}
    if not isinstance(verdict, dict):
        return {"ok": False, "kind": "network", "message": "网络错误"}
    return verdict


async def _unwrap_endpoint(url, timeout, source_name="",
                           platform="", quality="", source=None):
    """Client resolveAudioUrl: an /api/ or type=url answer may be an
    endpoint whose redirect/JSON carries the real address. Anything
    unrecognised returns the original; probe_media still decides.

    Failures log source/platform/host and the ScriptError reason:
    production 2026-12-20 showed only "unwrap HEAD/GET failed:
    ScriptError" for 枕边童话, which cannot distinguish a dead
    host from a timeout from a refused address, nor name the
    source. The signed URL itself (query carries credentials) is
    never logged -- host only."""
    if "/api/" not in url and not ("?" in url and "type=url" in url):
        return url
    try:
        host = urlsplit(url).hostname or "-"
    except ValueError:
        host = "-"
    label = f"source={source_name or '-'} platform={platform or '-'} " \
            f"quality={quality or '-'} host={host}"

    def describe(exc):
        # ScriptError messages are client-safe by construction and
        # carry the classification probe_media uses (kind/status).
        text = " ".join(str(exc).split())[:160]
        kind = getattr(exc, "kind", None)
        status = getattr(exc, "status", None)
        return (f"{type(exc).__name__}: {text} "
                f"kind={kind or '-'} status={status or '-'}")

    def warn(stage, detail):
        # Throttle per source+host: one dead endpoint must not
        # suppress the first sighting of another source's failure
        # for five minutes (the old fixed key did exactly that).
        _warn_throttled(f"unwrap-{stage}:{source_name}:{host}",
                        "unwrap %s failed %s %s",
                        stage.upper(), label, detail)

    loop = asyncio.get_running_loop()

    def fetch():
        # HEAD + GET share the caller's budget: each fetch used to
        # default to its own 10s-per-hop allowance, so an abandoned
        # unwrap thread held an executor slot for ~80s after the
        # candidate that asked for it had already timed out.
        deadline = time.monotonic() + timeout
        try:
            result = audio_sources.fetch_public(
                url, method="HEAD", headers={"User-Agent": "Mozilla/5.0"},
                max_bytes=65536,
                timeout=max(0.05, deadline - time.monotonic()))
            status = result["status"]
            if 200 <= status <= 299:
                # fetch_public follows redirects; a landed URL is
                # the answer only when it landed on audio. A
                # redirect to ANOTHER envelope endpoint (JSON
                # content-type at a different URL) used to return
                # that endpoint as the address, and the probe then
                # killed a playable candidate on the JSON page.
                # A direct audio content-type needs no GET at all
                # (the old code always paid a second request even
                # when HEAD had already answered).
                content_type = (result["headers"].get(
                    "content-type") or "").lower()
                if "audio/" in content_type or \
                        "application/octet-stream" in content_type:
                    return result["url"]
                landed_path = urlsplit(result["url"]).path.lower()
                if result["url"] != url and \
                        "json" not in content_type and landed_path.endswith(
                            (".flac", ".mp3", ".m4a", ".aac", ".wav", ".aiff",
                             ".ogg", ".opus", ".ape", ".wma")):
                    return result["url"]
                # A redirect landing on an HTML/JSON envelope page
                # (text/html, no audio suffix) is not the address:
                # returning it sent the probe at the envelope and
                # killed a playable candidate. The GET below reads
                # the envelope body; if that fails the probe still
                # follows the redirect from the original URL itself.
                # JSON (or unlabelled) envelope: GET below reads it.
            elif status in (404, 410):
                # Definitive: a GET to the same endpoint will not
                # resurrect it, it only burns the candidate's
                # remaining budget ahead of the probe verdict.
                warn("head", f"http-{status}")
                return url
            # 403/405/429/5xx: HEAD may be refused where GET works.
        except Exception as exc:
            warn("head", describe(exc))
            if getattr(exc, "kind", None) == "dead" \
                    and "域名不存在" in str(exc) and source is not None:
                # Noted here, in the fetch thread: the candidate
                # awaiting this unwrap is usually cancelled by the
                # winner's grace before it can record anything,
                # which is why the dead source never demoted.
                _note_dead_endpoint(source, platform, host)
            # Dead/invalid addresses (NXDOMAIN, refused, bad cert,
            # redirect loop, non-public, malformed) fail the GET
            # identically; retrying held an executor thread and
            # delayed the probe's dead verdict. Transient kinds
            # (timeout/network) still get the GET if budget remains.
            if getattr(exc, "kind", None) == "dead" or \
                    getattr(exc, "status", None) == 422:
                return url
        remaining = deadline - time.monotonic()
        if remaining <= 0.05:
            return url
        try:
            result = audio_sources.fetch_public(
                url, headers={"User-Agent": "Mozilla/5.0", "Range": "bytes=0-65535"},
                max_bytes=65536,
                timeout=remaining)
        except Exception as exc:
            warn("get", describe(exc))
            if getattr(exc, "kind", None) == "dead" \
                    and "域名不存在" in str(exc) and source is not None:
                # Noted here, in the fetch thread: the candidate
                # awaiting this unwrap is usually cancelled by the
                # winner's grace before it can record anything,
                # which is why the dead source never demoted.
                _note_dead_endpoint(source, platform, host)
            return url
        if not 200 <= result["status"] <= 299:
            warn("get", f"http-{result['status']}")
            return url
        content_type = (result["headers"].get("content-type") or "").lower()
        if "audio/" in content_type or "application/octet-stream" in content_type:
            return result["url"]
        # Envelope JSON is not always labelled JSON: text/plain
        # (and unlabelled) bodies carrying a JSON object were
        # returned as the address itself and the probe killed a
        # playable candidate on the envelope page. Sniff the
        # body shape when the label does not say audio.
        body = result["body"] or b""
        if "json" in content_type or body.lstrip()[:1] in (b"{", b"["):
            try:
                data = json.loads(body.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                return url
            # Walk the envelope shapes backends actually use:
            # top-level list, data/result as string/list/dict,
            # and one more nesting level (data.data.url).
            containers = []
            queue = [data]
            while queue and len(containers) < 8:
                node = queue.pop(0)
                if isinstance(node, list):
                    queue.extend(node[:3])
                elif isinstance(node, dict):
                    containers.append(node)
                    for key in ("data", "result"):
                        child = node.get(key)
                        if isinstance(child, (dict, list)):
                            queue.append(child)
                        elif isinstance(child, str) and child.strip():
                            containers.append({"url": child})
            # Key priority across containers, audio suffix first,
            # image suffix last: {"url": cover.jpg,
            # "audio_url": song.flac} used to return the cover
            # (generic "url" was scanned first) and the probe
            # killed a playable candidate as not_audio.
            ranked = []
            for order, node in enumerate(containers):
                for key_rank, key in enumerate((
                        "audio_url", "play_url", "music_url",
                        "download_url", "url", "link", "src")):
                    value = node.get(key)
                    if not isinstance(value, str) \
                            or not value.strip():
                        continue
                    value = value.strip()
                    if not value.lower().startswith((
                            "http://", "https://")) and \
                            not value.startswith(("/", "./", "../")):
                        continue
                    path = urlsplit(value).path.lower()
                    if path.endswith((".flac", ".mp3", ".m4a",
                                      ".aac", ".wav", ".aiff", ".ogg",
                                      ".opus", ".ape", ".wma")):
                        kind_rank = 0
                    elif path.endswith((".jpg", ".jpeg", ".png",
                                        ".gif", ".webp", ".svg",
                                        ".bmp", ".ico")):
                        kind_rank = 2
                    else:
                        kind_rank = 1
                    ranked.append((kind_rank, key_rank, order, value))
            if ranked:
                value = min(ranked)[3]
                if value.lower().startswith(("http://", "https://")):
                    return value
                # Relative / protocol-relative envelope URLs
                # are still the real address; returning the
                # endpoint instead sent the probe at a JSON
                # page and killed a playable candidate.
                return urljoin(result["url"], value)
        return url

    try:
        return await asyncio.wait_for(loop.run_in_executor(EXECUTOR, fetch), timeout)
    except asyncio.TimeoutError:
        warn("timeout", f"exceeded {timeout:.2f}s")
        return url



def _stamp_probe_facts(candidate, verdict, url):
    """size_bytes/ext from a probe verdict: total is the
    measured Content-Range/Content-Length total, ext from
    content_type (falling back to the URL suffix). Only
    plausible values stamp; unknown stays None/"" so the
    client never sizes a download off a lying header the
    probe itself distrusted."""
    total = verdict.get("total")
    if isinstance(total, int) and not isinstance(total, bool) \
            and 0 < total <= 256 * 1024 * 1024:
        candidate.size_bytes = total
    content_type = str(verdict.get("content_type") or "") \
        .split(";")[0].strip().lower()
    ext = song_cache.CTYPE_EXT.get(content_type, "")
    if not ext:
        try:
            suffix = urlsplit(url).path.rsplit(".", 1)[-1].lower()
        except ValueError:
            suffix = ""
        # A lossless URL suffix is not container evidence (dig
        # round 7): a fake-flac source names its MP3 bytes
        # .flac, and stamping that ext let the unconfirmed
        # demotion below treat the claim as proven. Lossy
        # suffixes still stamp (they only ever demote).
        if suffix in song_cache.PLAYABLE_EXTS \
                and suffix not in _LOSSLESS_EXTS:
            ext = suffix
    if ext:
        candidate.ext = ext


def _demote_to_actual(candidate, verdict, req):
    """Re-tier a candidate to the tier its probed bytes prove
    (probe_actual_quality), when that is below the claimed
    token. A fake-flac address (320k MP3 bytes) used to win AS
    flac: it started the higher-tier grace clock, filed the
    resolved cache under flac, and for auto -- flac is
    desired -- scheduled no upgrade; the download then landed
    a 320k file under a song the caches believed was lossless
    (production 2026-12-20 寂静之空). Demoted before the race
    judges it, the same address competes, is cached, is
    downloaded and is upgrade-scheduled at its true tier.
    Never promotes: bytes above the claimed tier stay labelled
    claimed (the explicit ceiling; the download landing files
    the true tier plus a claimed-tier alias). Returns True
    when demoted. The verdict also feeds the fake-tier bench
    (_note_fake_tier): demoting the candidate alone left the
    source claiming the same fake tier on the next song, and
    the next, earning health success each time."""
    actual = verdict.get("actual_quality")
    claimed = candidate.claimed_token
    if actual not in TOKEN_ORDER or claimed not in TOKEN_ORDER:
        return False
    if TOKEN_ORDER.index(actual) >= TOKEN_ORDER.index(claimed):
        if not candidate.undeclared:
            _clear_fake_tier(candidate.source, candidate.platform,
                             claimed)
        return False
    if candidate.token == actual:
        return False  # already demoted by an earlier probe
    log.info("claimed quality corrected title=%s claimed=%s "
             "actual=%s source=%s platform=%s",
             req.title[:64], claimed, actual,
             candidate.source.get("name"), candidate.platform)
    if not candidate.undeclared:
        _note_fake_tier(candidate.source, candidate.platform,
                        claimed, actual,
                        _identity_key(req, include_duration=False))
    candidate.token = actual
    candidate.rank = _rank(req.quality, actual, [actual])
    return True


_LOSSLESS_EXTS = frozenset(
    ("flac", "wav", "wave", "aiff", "aif", "ape", "wv", "alac"))
# Containers AVPlayer cannot play: an address ending in one
# is dead on the phone however good the tier claim (ape/wma
# used to slip through and land as poison cache files).
_UNPLAYABLE_SUFFIXES = (".ogg", ".opus", ".ogv", ".webm",
                        ".ape", ".wma", ".wv", ".tta", ".tak",
                        ".dsf", ".dff", ".mka", ".ra", ".amr",
                        ".mid", ".midi")


def _unplayable_suffix(url):
    try:
        path = urlsplit(url).path.lower()
    except ValueError:
        return False
    return path.endswith(_UNPLAYABLE_SUFFIXES)


def _demote_unconfirmed(candidate, req, url=""):
    """An unreachable (probe-unconfirmed) winner must not
    report a lossless tier it never proved (dig round 6:
    海阔天空 claimed flac, the address was ogg, probe timed
    out, and the unreachable fallback won AS flac with empty
    size/ext -- cached and reported lossless, no upgrade
    scheduled). Without container evidence -- a lossless ext
    the probe itself measured; a .flac URL suffix is the
    source's own claim and proves nothing (dig round 7) -- a
    claimed flac/flac24bit competes and reports as 320k; the
    address still serves, the confirm re-probe can still prove
    it, and the upgrade spell stays honest. Returns True when
    demoted."""
    if candidate.token not in ("flac", "flac24bit"):
        return False
    if candidate.ext in _LOSSLESS_EXTS:
        return False
    log.info("unconfirmed quality demoted title=%s claimed=%s "
             "reported=320k source=%s platform=%s",
             req.title[:64], candidate.token,
             candidate.source.get("name"), candidate.platform)
    candidate.token = "320k"
    candidate.rank = _rank(req.quality, "320k", ["320k"])
    return True


def _normalize_music_url(url):
    """Canonicalise a source-returned address before probe/cache/
    phone: padded and protocol-relative spellings are playable
    addresses the worker/probe/phone each rejected differently
    (worker regex, validate strip-but-return-original, AVPlayer),
    and an uppercase scheme passed the probe yet was refused by
    schedule_download's startswith check, so the song never
    landed in the file cache. Scheme only is lowercased; the
    path/query are case-sensitive signed material."""
    if not isinstance(url, str):
        return ""
    # Embedded tab/newline/control (copy-paste and script string
    # joins produce them) and literal spaces: validate_public_url
    # refuses any of them, so the candidate died as invalid even
    # though the address is playable once canonicalised the way
    # browsers do (strip tab/newline, percent-encode spaces).
    value = re.sub(r"[\x00-\x1f\x7f]+", "", url).strip()
    value = value.replace(" ", "%20")
    if value.startswith("//"):
        value = "https:" + value
    match = re.match(r"(?i)(https?)://", value)
    if match:
        value = match.group(1).lower() + value[match.end(1):]
    return value


# --- qs per-source rate gate --------------------------------------
# Molan's qs backend rate-limits at ~3 calls/second: a prefetch
# batch fanning flac+320k (+128k/flac24bit on release) for five
# songs at one source fired 10+ calls in the same second and
# collected limiter refusals that read as source failures. A
# per-source token bucket (3/s, burst 3 -- one song's real tiers
# plus headroom, so a cold foreground tap never waits on a full
# bucket) plus an in-flight cap paces starts; background
# (prefetch) waiters yield to foreground waiters, and a qs 128k
# candidate waits (bounded) while the same source's flac+320k
# are in flight, since 128k is the fallback tier and its call
# only competes with the tiers that would beat it.
# Sliding window, not a token bucket: burst=3 + 3/s refill
# admitted 6 starts inside one second (3 at t=0 plus refills
# at .33/.66/.99), over the upstream "3 per second" limit
# the gate exists to respect. At most QS_GATE_MAX_STARTS
# starts in any QS_GATE_WINDOW_SECONDS window.
QS_GATE_MAX_STARTS = 3
QS_GATE_WINDOW_SECONDS = 1.05
QS_GATE_MAX_INFLIGHT = 6
QS_GATE_BG_MAX_INFLIGHT_WITH_FG = 4
QS_GATE_LOW_TIER_WAIT_SECONDS = 1.2
_qs_gate = {}  # source_id -> {tokens, updated, inflight{token:n},
               # fg_inflight, fg_waiters}


def _qs_gate_state(source_id):
    state = _qs_gate.get(source_id)
    if state is None:
        if len(_qs_gate) >= 128:
            _qs_gate.pop(next(iter(_qs_gate)), None)
        state = {"starts": [],
                 "inflight": {}, "fg_inflight": 0,
                 "fg_waiters": 0}
        _qs_gate[source_id] = state
    return state


async def _qs_gate_acquire(candidate, background, deadline_at):
    """True when the qs call may start (release owed)."""
    if candidate.platform != "qs" \
            or candidate.source.get("id") is None:
        return True
    state = _qs_gate_state(candidate.source["id"])
    gate_started = time.monotonic()
    if not background:
        state["fg_waiters"] += 1
    low_wait_until = time.monotonic() \
        + QS_GATE_LOW_TIER_WAIT_SECONDS
    try:
        while True:
            now = time.monotonic()
            starts = state["starts"]
            while starts and starts[0] <= now - QS_GATE_WINDOW_SECONDS:
                starts.pop(0)
            inflight = state["inflight"]
            total = sum(inflight.values())
            cap = QS_GATE_MAX_INFLIGHT
            if background and (state["fg_waiters"]
                               or state["fg_inflight"]):
                cap = QS_GATE_BG_MAX_INFLIGHT_WITH_FG
            low_blocked = (
                candidate.token == "128k"
                and inflight.get("flac", 0) > 0
                and inflight.get("320k", 0) > 0
                and now < low_wait_until)
            # Prefetch yields the next token to a waiting tap.
            fg_blocked = background and state["fg_waiters"] > 0
            if len(starts) < QS_GATE_MAX_STARTS and total < cap \
                    and not low_blocked and not fg_blocked:
                starts.append(now)
                inflight[candidate.token] = \
                    inflight.get(candidate.token, 0) + 1
                if not background:
                    state["fg_inflight"] += 1
                candidate.qs_gate_wait_ms = int(
                    (now - gate_started) * 1000)
                if candidate.qs_gate_wait_ms >= 200:
                    log.info("qs gate wait source=%s token=%s "
                             "wait_ms=%d background=%s",
                             candidate.source.get("name"),
                             candidate.token,
                             candidate.qs_gate_wait_ms,
                             background)
                return True
            remaining = deadline_at - now
            if remaining < 0.25:
                candidate.qs_gate_wait_ms = int(
                    (now - gate_started) * 1000)
                return False
            await asyncio.sleep(min(0.05, remaining))
    finally:
        if not background:
            state["fg_waiters"] = max(
                0, state["fg_waiters"] - 1)


def _qs_gate_release(candidate, background):
    if candidate.platform != "qs" \
            or candidate.source.get("id") is None:
        return
    state = _qs_gate.get(candidate.source["id"])
    if state is None:
        return
    inflight = state["inflight"]
    if inflight.get(candidate.token, 0) > 1:
        inflight[candidate.token] -= 1
    else:
        inflight.pop(candidate.token, None)
    if not background:
        state["fg_inflight"] = max(0, state["fg_inflight"] - 1)


async def _run_candidate(candidate, req, deadline_at, background=False):
    """(kind, url, reason, duration_ms); kind live|unreachable|dead."""
    # Initialised before the try: a failure in the launch-delay
    # sleep itself used to reach the generic handler with
    # `started` unbound, and the NameError replaced the real
    # verdict (the race then rowed a handler bug, not the source).
    started = time.monotonic()
    call_timeout = 0.0
    try:
        if candidate.delay:
            if candidate.launch_event is not None:
                # The stagger/wave delay is a head start for the
                # earlier field, not a fixed sleep: _race_buckets
                # sets this event when that field has finished
                # without settling the race, and waiting out the
                # rest of the delay then is pure serial latency
                # (first wave dead at 0.2s, second wave still
                # asleep until 1.0s).
                try:
                    await asyncio.wait_for(
                        candidate.launch_event.wait(),
                        candidate.delay)
                except asyncio.TimeoutError:
                    pass
            else:
                await asyncio.sleep(candidate.delay)
        candidate.started = True
        if _maintenance_benched(candidate.source):
            # Built before the bench landed (a sibling tier
            # just collected the maintenance refusal): never
            # asked, no health failure.
            return ("maintenance", "", "音源维护中", 0)
        if _fake_tier_benched(candidate.source,
                              candidate.platform,
                              candidate.token):
            # Built before the bench landed (a concurrent race
            # just proved this tier fake on distinct songs):
            # do not pay the musicUrl call for known fake bytes
            # (dig round 4; maintenance/dead already re-checked
            # here, fake only filtered at bucket build).
            return ("truncated", "", "音质档位已证伪", 0)
        if _dead_endpoint_benched(candidate.source,
                                  candidate.platform):
            # Built before the bench landed (a concurrent race
            # proved the host NXDOMAIN while this candidate sat
            # in its launch delay): do not pay the musicUrl call.
            # Never asked, so no health failure; the reason is a
            # non-verdict for the pick (the ID may be fine, the
            # source's host is what is dead).
            return ("truncated", "", "地址域名不存在", 0)
        if _grace_cut_benched(candidate.source,
                              candidate.platform,
                              candidate.token):
            return ("truncated", "", "高档等待超时", 0)
        if deadline_at - time.monotonic() < 0.25:
            # Launch floor (the search side has one; the race did
            # not): a second-wave candidate whose delay overshot
            # the budget was still called with a 0.1s timeout,
            # burning a worker slot and an attempt row for a call
            # that could not answer. Never asked, no health hit.
            return ("truncated", "", "音源请求超时", 0)
        # qs rate gate (see _qs_gate_acquire): pacing is our
        # scheduling, excluded from the attempt duration like
        # the launch delay. A candidate the gate cannot admit
        # inside the budget was never asked: busy, no health.
        # `called` is set only once the gate admits (dig
        # round 8): it used to be set before the gate wait, so
        # a candidate still queueing at budget end (called_at
        # None) was rowed 超时未响应 and health-failed for a
        # call that was never issued.
        if not await _qs_gate_acquire(candidate, background,
                                      deadline_at):
            return ("busy", "", "音源繁忙", 0)
        candidate.called = True
        try:
            remaining = max(0.1, deadline_at - time.monotonic())
            # Attempt duration is measured from the actual call: the
            # launch stagger / second-wave delay is our scheduling,
            # not the source's latency, and counting it inflated
            # demoted sources' average耗时 by the full wave delay
            # (the log schema documents duration as wave-excluded).
            candidate.called_at = time.monotonic()
            started = candidate.called_at
            call_timeout = min(CANDIDATE_TIMEOUT, remaining)
            reply = await pool.call(
                candidate.source, candidate.platform, "musicUrl",
                {"type": candidate.token,
                 "musicInfo": candidate.info},
                timeout=call_timeout,
                background=background)
        finally:
            _qs_gate_release(candidate, background)
        url = _normalize_music_url(
            reply.get("url") if isinstance(reply, dict) else "")
        if not url:
            message = ""
            if isinstance(reply, dict):
                message = str(reply.get("error")
                              or reply.get("message") or "")
            if _is_maintenance(message):
                _note_maintenance(candidate.source, message)
                return ("maintenance", "", _clean_reason(message),
                        int((time.monotonic() - started) * 1000))
            return ("dead", "", "音源没有返回有效地址",
                    int((time.monotonic() - started) * 1000))
        # A host already proven NXDOMAIN (by any source) cannot
        # answer unwrap or probe; both used to re-pay the DNS dead
        # verdict serially on every song.
        try:
            url_host = urlsplit(url).hostname or ""
        except ValueError:
            url_host = ""
        _load_bench()
        with _dead_lock:
            host_dead = _dead_hosts.get(url_host, 0) > time.monotonic()
        if host_dead:
            _note_dead_endpoint(candidate.source, candidate.platform,
                                url_host)
            return ("dead", "", "地址域名不存在",
                    int((time.monotonic() - started) * 1000))
        candidate.delivered = True
        # No 0.1s floors past the deadline: a call returning
        # at the budget end used to stack unwrap 0.1s + probe
        # 0.1s beyond it (and the abandoned probe thread then
        # ran its full fetch). The address is in hand; serve
        # it unconfirmed instead of verifying past budget.
        remaining = deadline_at - time.monotonic()
        if remaining <= 0.05:
            if _unplayable_suffix(url):
                return ("dead", "", "地址容器 iOS 无法播放",
                        int((time.monotonic() - started) * 1000))
            _demote_unconfirmed(candidate, req, url)
            return ("unreachable", url, "验活未确认",
                    int((time.monotonic() - started) * 1000))
        url = await _unwrap_endpoint(
            url, min(1.0, remaining),
            source_name=candidate.source["name"],
            platform=candidate.platform,
            quality=candidate.token,
            source=candidate.source)
        url = _normalize_music_url(url)
        remaining = deadline_at - time.monotonic()
        if remaining <= 0.05:
            if _unplayable_suffix(url):
                return ("dead", "", "地址容器 iOS 无法播放",
                        int((time.monotonic() - started) * 1000))
            _demote_unconfirmed(candidate, req, url)
            return ("unreachable", url, "验活未确认",
                    int((time.monotonic() - started) * 1000))
        verdict = await _probe(url, req.duration_ms, min(
            BACKGROUND_PROBE_TIMEOUT if background
            else QS_PROBE_TIMEOUT if candidate.platform == "qs"
            else PROBE_TIMEOUT,
            remaining))
        ms = int((time.monotonic() - started) * 1000)
        if verdict.get("ok"):
            _stamp_probe_facts(candidate, verdict, url)
            _demote_to_actual(candidate, verdict, req)
            return ("live", url, "", ms)
        if verdict.get("kind") == "dead" and "域名不存在" in str(
                verdict.get("message") or ""):
            # Direct (non-/api/) address on a dead host: same bench
            # as the unwrap path, so it stops launching first-wave.
            try:
                _note_dead_endpoint(
                    candidate.source, candidate.platform,
                    urlsplit(url).hostname or "")
            except ValueError:
                pass
        if verdict.get("kind") in ("timeout", "network", "unverified"):
            # Server could not confirm (incl. unknown total size);
            # the phone still might play it.
            # Kept only as a last-resort fallback, like the client.
            # An unverified verdict still saw the head bytes: a
            # proven-lossy container demotes even here, or the
            # upgrade race's prefer-tier rule crowns a fake flac
            # over a confirmed 320k.
            _stamp_probe_facts(candidate, verdict, url)
            if not _demote_to_actual(candidate, verdict, req):
                # No proven tier either: an unconfirmed lossless
                # claim with empty size/ext does not report flac.
                _demote_unconfirmed(candidate, req, url)
            return ("unreachable", url, _clean_reason(verdict.get("message")), ms)
        return ("dead", "", _clean_reason(verdict.get("message")), ms)
    except asyncio.CancelledError:
        raise
    except LXTimeout:
        # A timeout imposed by the race budget truncating the
        # candidate's own timeout to a sliver (identity race
        # starting late, follower-capped budget) is our deadline,
        # not the source failing: attempt row, no health failure.
        kind = "truncated" if call_timeout < 1.0 else "dead"
        return (kind, "", "音源请求超时",
                int((time.monotonic() - started) * 1000))
    except LXError as exc:
        if _is_busy(exc):
            return ("busy", "", "音源繁忙",
                    int((time.monotonic() - started) * 1000))
        if _is_maintenance(exc):
            _note_maintenance(candidate.source, exc)
            return ("maintenance", "", _clean_reason(exc),
                    int((time.monotonic() - started) * 1000))
        _note_downgrade_refusal(candidate, req, exc)
        return ("dead", "", _clean_reason(exc),
                int((time.monotonic() - started) * 1000))
    except Exception as exc:
        # Unexpected (not an LXError): the attempt reason stays
        # generic for the client, but the server log names it --
        # a bug here used to look exactly like a dead source.
        log.warning("candidate failed source=%s platform=%s "
                    "quality=%s: %s", candidate.source["name"],
                    candidate.platform, candidate.token,
                    type(exc).__name__)
        return ("dead", "", "音源没有返回有效地址",
                int((time.monotonic() - started) * 1000))


def _note_tier_latency(candidate, ms):
    """Record one genuine live delivery for the adaptive floor.

    Only claimed == proven token counts: a demoted fake-tier
    delivery says nothing about how fast the source serves the
    tier it claimed, and letting it shrink that tier's floor
    would let the fake cut the genuine candidate sooner."""
    if candidate.source.get("id") is None or candidate.undeclared \
            or candidate.claimed_token != candidate.token or ms <= 0:
        return
    # Load first: scheduling a flush from an unloaded process
    # would snapshot empty bench tables over the persisted ones.
    _load_bench()
    key = (candidate.source["id"],
           candidate.source.get("script_hash"),
           candidate.platform, candidate.token)
    samples = _tier_latency.pop(key, [])
    samples.append(ms / 1000.0)
    del samples[:-TIER_LATENCY_SAMPLES]
    while len(_tier_latency) >= 512:
        _tier_latency.pop(next(iter(_tier_latency)), None)
    _tier_latency[key] = samples
    _schedule_bench_flush()


def _candidate_exposure(candidate, full):
    """This candidate's exposure floor: the full floor, shrunk
    only for a source+platform+tier with enough proven genuine
    deliveries, to a generous multiple of its slowest one."""
    samples = _tier_latency.get((
        candidate.source.get("id"),
        candidate.source.get("script_hash"),
        candidate.platform, candidate.token)) or []
    if len(samples) < TIER_LATENCY_MIN_SAMPLES:
        return full
    return min(full, max(
        TIER_LATENCY_MIN_FLOOR,
        max(samples) * TIER_LATENCY_MARGIN
        + TIER_LATENCY_SLACK_SECONDS))


async def _race_buckets(buckets, req, budget_end, attempts, wait_cap=None,
                        background=False, tier_grace=None,
                        prefer_tier_over_confirmed=False,
                        min_higher_exposure=None):
    """Race every tier concurrently; first verified address wins.

    Tiers only stagger their launch (250ms apart) so a slow flac
    upstream cannot hold 320k/128k hostage, and a live hit waits at
    most tier_grace for a higher tier already in flight before
    winning (foreground HIGHER_TIER_GRACE, background the longer
    BACKGROUND_HIGHER_TIER_GRACE, tier-upgrade races pass
    UPGRADE_HIGHER_TIER_GRACE) -- but never less than
    min_higher_exposure from the earliest pending higher
    candidate's own call (promoted as earlier ones fail):
    the grace clock starts when the LOW tier wins, so a fast
    low win (a fake flac is just 320k bytes with a fast probe)
    used to leave the real flac24bit candidate less total time
    than its call+unwrap+probe pipeline needs, in prefetch
    (grace 1.2s) and upgrade (4s) alike. Foreground keeps no
    floor: a listener is waiting. Cancelling the race (the
    sibling phase won) cancels all candidates without
    recording health or timeout attempts."""
    if tier_grace is None:
        tier_grace = (BACKGROUND_HIGHER_TIER_GRACE if background
                      else HIGHER_TIER_GRACE)
    # Only the default background floor shrinks under queue
    # pressure; an explicit floor (upgrade races pass 6.0, they
    # hold no prefetch slot) is honoured as given.
    pressure_shrinkable = background and min_higher_exposure is None
    if min_higher_exposure is None:
        min_higher_exposure = (BACKGROUND_MIN_HIGHER_EXPOSURE
                               if background else 0.0)

    # Latched: pressure that forced this race to settle must
    # not lift mid-hunt just because the queue drained (it
    # drained BECAUSE batch-mates settled) and re-extend the
    # deadline to the full floor on the next candidate wake.
    _pressure_seen = False

    def queue_pressure():
        nonlocal _pressure_seen
        if not _pressure_seen and _prefetch_queue_pressure():
            _pressure_seen = True
        return _pressure_seen

    def effective_exposure():
        if pressure_shrinkable and queue_pressure():
            return min(min_higher_exposure,
                       BACKGROUND_PRESSURE_EXPOSURE)
        return min_higher_exposure
    fallback = None
    race_started = time.monotonic()
    failed_sources = set()   # (source_id, script_hash)
    # Every source that delivered a playable-looking but
    # unconfirmed address this race, not just the current
    # fallback holder: a displaced/losing fallback delivered
    # too, and health-failing it for a sibling candidate's
    # death demoted a source that had just produced an
    # address (the fallback-winner protection only covered
    # whichever fallback happened to be current at settle).
    delivered_unconfirmed_ids = set()
    if wait_cap is not None:
        budget_end = min(budget_end, time.monotonic() + wait_cap)
    pending = {}          # task -> candidate
    live = []             # (rank, finished_at, seq, outcome)
    grace_end = None
    effective_grace = tier_grace  # grace actually in force
                                  # (qs short grace / pressure
                                  # shrink differ from the nominal
                                  # tier_grace the cut log used
                                  # to print, hiding which clock
                                  # really cut the higher tier)
    grace_rank = None     # best rank grace_end was computed for
    grace_since = None    # first live winner's finish: the
                          # pressure-shrunk deadline anchors here
                          # so it can move EARLIER when next
                          # items queue mid-hunt (the max()-
                          # accumulated grace_end never could)
    fallback_at = None
    fallback_key = None   # (rank, batch_at, seq) of the fallback
    seq = 0
    all_candidates = []
    for rank in sorted(buckets):
        for candidate in buckets[rank]:
            candidate.seq = seq
            seq += 1
            all_candidates.append(candidate)
            if candidate.delay:
                candidate.launch_event = asyncio.Event()
            task = asyncio.create_task(
                _run_candidate(candidate, req, budget_end, background))
            pending[task] = candidate

    def release_delayed():
        """Launch a delayed candidate early once its head-start
        field is gone.

        Tier stagger / second-wave delay exists so the earlier
        field can win without contention. When every candidate
        with a smaller delay has already finished, nobody is
        left for the delay to protect: the delayed candidate
        would launch at delay expiry anyway (no winner yet), so
        sleeping the remainder only serialises the race behind
        a field that already lost (foreground wave 1.0s: first
        wave dead at ~0.2s, winner asleep until 1.0s, then its
        call+probe on top). With a live winner in hand only a
        HIGHER tier is released -- it is what the grace clock
        is waiting to judge, and a second-wave higher tier used
        to sleep straight through the whole 0.3s foreground
        grace; same/lower tiers stay asleep for the grace cut.
        An unconfirmed fallback releases any tier: a confirmed
        address inside the fallback grace still beats it."""
        pending_ids = {id(c) for c in pending.values()}
        best_live_rank = min((item[0] for item in live),
                             default=None)
        for candidate in pending.values():
            event = candidate.launch_event
            if not candidate.delay or event is None \
                    or event.is_set() or candidate.started:
                continue
            if best_live_rank is not None \
                    and candidate.rank >= best_live_rank:
                continue
            earlier = [c for c in all_candidates
                       if c.delay < candidate.delay - 1e-9]
            if earlier and not any(id(c) in pending_ids
                                   for c in earlier):
                event.set()

    def best_live():
        # Same-batch ties break by health order (seq), not by set
        # iteration order over the done tasks: the winner becomes
        # the last-winner boost holder, so it should be the
        # healthiest of the tied sources, deterministically.
        return min(live, key=lambda item: item[:3])[3] if live else None

    def exposure_floor(best_rank):
        # Earliest moment the pending higher TIER may be cut:
        # the earliest-starting pending higher candidate's call
        # start + the exposure floor. A candidate still in its
        # launch delay has not been called; its delay is our
        # scheduling, so its start is race start + delay.
        # Tier-level, not latest-candidate: the max-start rule
        # let every second-wave candidate extend the whole
        # race by its wave delay (production tier grace cut
        # winner=flac best_cut=flac24bit grace=1.2s
        # exposure=4.5s waited=4.9s -- 0.35s wave + 4.5s floor,
        # a prefetch slot held past the tier's full exposure
        # for a backup source). The floor is recomputed as
        # candidates complete, so when the earliest candidate
        # fails or demotes as fake, the genuine candidate
        # behind it is promoted and owed its own full floor
        # from its own start -- the case max-start was added
        # for. Starts are fixed at call time and delays are
        # bounded (tier stagger + wave), so the floor cannot
        # extend a race indefinitely: background explicit
        # flac24bit caps at race start + 4.5s while a
        # first-wave candidate is still pending.
        higher = [c for c in pending.values() if c.rank < best_rank]
        exposure = effective_exposure()
        if not higher or not exposure:
            return 0.0
        starts = {id(c): (c.called_at if c.called_at is not None
                          else race_started + c.delay)
                  for c in higher}
        # Adaptive per-candidate floors (see TIER_LATENCY_*):
        # the race may cut only once EVERY pending higher
        # candidate has had its own floor, so the deadline is
        # the latest per-candidate floor -- capped at the
        # tier-level full exposure from the earliest start, so
        # an unknown second-wave candidate never extends the
        # race past what it waited before, and a proven-fast
        # field stops holding the prefetch slot for the full
        # 4.5s on a hang.
        return min(
            min(starts.values()) + exposure,
            max(starts[id(c)] + _candidate_exposure(
                c, exposure) for c in higher))

    def record_completed_health():
        # Candidates that already completed really did fail (or
        # deliver) even when the race itself is torn down.
        live_sources = {(item[3][0].source["id"],
                         item[3][0].source.get("script_hash"))
                        for item in live
                        if not item[3][0].undeclared
                        and item[3][0].claimed_token
                        == item[3][0].token}
        for source_id, script_hash in live_sources:
            _record_health(source_id, True, script_hash=script_hash)
        delivered_ids = {item[3][0].source["id"] for item in live
                         if not item[3][0].undeclared}
        # Same rule as the fallback-winner path below: a
        # source that delivered a playable-looking
        # (unconfirmed) address is not health-failed for
        # its sibling candidate's death -- including a
        # fallback since displaced by a better one.
        delivered_ids |= delivered_unconfirmed_ids
        for source_id, script_hash in failed_sources:
            if source_id not in delivered_ids:
                _record_health(source_id, False,
                               script_hash=script_hash)

    try:
        while pending:
            now = time.monotonic()
            if live:
                best_rank = min(item[0] for item in live)
                if not any(c.rank < best_rank for c in pending.values()):
                    # Best confirmed tier is at/above everything
                    # still racing -- a qs win here (owner
                    # decision 2026-12-27, qs direct first)
                    # wins at once, no grace owed.
                    break
                # A qs win BELOW a pending higher tier used to
                # break outright regardless of rank: a 128k-only
                # qs source, or Molan's fake flac24bit demoted
                # to 320k, confirming first cut a genuine flac
                # already in flight. It now gets only a short
                # grace (no exposure floor) for that higher
                # tier to confirm. A non-qs best win keeps the
                # normal grace/exposure below, and the upgrade
                # hunt (prefer_tier_over_confirmed) is exempt.
                qs_grace_end = None
                if not prefer_tier_over_confirmed:
                    best_items = [item for item in live
                                  if item[0] == best_rank]
                    if all(item[3][0].platform == "qs"
                           for item in best_items):
                        grace = (QS_HIGHER_TIER_GRACE
                                 if not background
                                 or queue_pressure()
                                 else QS_BACKGROUND_HIGHER_TIER_GRACE)
                        effective_grace = grace
                        qs_grace_end = min(
                            item[1] for item in best_items) + grace
                        if now >= qs_grace_end:
                            break
                        # Judge the higher tier, do not let it
                        # sleep through the short grace in its
                        # launch delay (second wave / qs tier
                        # slimming): release it now.
                        for candidate in pending.values():
                            if candidate.rank < best_rank and \
                                    candidate.launch_event \
                                    is not None:
                                candidate.launch_event.set()
                if grace_since is None:
                    grace_since = min(item[1] for item in live)
                if qs_grace_end is not None:
                    grace_end = qs_grace_end
                elif pressure_shrinkable:
                    # Recompute from the current pending set +
                    # current pressure every wake: promotion
                    # (earliest higher candidate gone) can push
                    # the floor later, queue pressure arriving
                    # mid-hunt pulls it earlier.
                    grace_rank = best_rank
                    # Under pressure the grace from the low
                    # win shrinks to the foreground grace too:
                    # the 1.2s exposure from the higher
                    # candidate's own call is the floor that
                    # still protects a genuinely fast flac.
                    grace = (min(tier_grace, HIGHER_TIER_GRACE)
                             if queue_pressure()
                             else tier_grace)
                    effective_grace = grace
                    grace_end = max(
                        grace_since + grace,
                        exposure_floor(best_rank))
                elif grace_end is None or best_rank < grace_rank:
                    # A better tier landing inside the first
                    # grace re-arms it: the clock computed for
                    # the 320k win used to cut a flac24bit
                    # candidate a sliver after the flac win it
                    # was racing, instead of a full grace from
                    # that win. But with an exposure floor the
                    # higher candidate has already been exposed
                    # since its own call, and the deadline in
                    # force already covers that floor: stacking
                    # a fresh full grace on the intermediate win
                    # held the race past the floor for nothing
                    # (flac at ~3.7s + 1.2s grace = waited 4.9s
                    # on a 4.5s floor; the 4s upgrade grace
                    # stacked proportionally worse). Keep the
                    # existing deadline, extended only if the
                    # promoted floor (earliest candidate gone)
                    # now runs later. Foreground has no floor,
                    # so its re-arm is unchanged.
                    grace_rank = best_rank
                    if grace_end is not None \
                            and min_higher_exposure:
                        grace_end = max(
                            grace_end, exposure_floor(best_rank))
                    else:
                        grace_end = max(
                            now + tier_grace,
                            exposure_floor(best_rank))
                else:
                    # Recompute against the candidates still
                    # pending: if the higher candidate the
                    # floor was computed for has since failed
                    # or demoted as fake, the genuine one
                    # behind it (later start) is owed its own
                    # full floor, not the remainder of the
                    # first candidate's.
                    grace_end = max(grace_end,
                                    exposure_floor(best_rank))
                wait_until = min(budget_end, grace_end)
            elif fallback is not None:
                # An unconfirmed (probe-timeout) address is probably
                # playable on the phone; do not wait out every slow
                # candidate hoping for a confirmed one. But when a
                # HIGHER tier is still in flight, the fallback clock
                # must not undercut the tier grace: an unconfirmed
                # 320k landing first used to end a background race
                # 0.7s later (upgrade: despite its 4s grace and
                # prefer-tier rule, which only judged candidates
                # already in hand), cutting the flac candidate the
                # race existed to wait for. Foreground tier_grace
                # (0.3s) stays under FALLBACK_GRACE, so a tap is
                # unchanged.
                wait = FALLBACK_GRACE
                if any(c.rank < fallback[0].rank
                       for c in pending.values()):
                    wait = max(wait, tier_grace)
                wait_until = min(
                    budget_end,
                    max(fallback_at + wait,
                        exposure_floor(fallback[0].rank)))
            else:
                wait_until = budget_end
            remaining = wait_until - now
            if remaining <= 0:
                break
            # Pressure can arrive while this race tier-hunts
            # (the next batch queues behind the full gate):
            # wake in slices to shrink the deadline instead of
            # sleeping out the full exposure. Only while a
            # playable winner/fallback is in hand -- with
            # nothing playable there is nothing to settle for.
            poll = (pressure_shrinkable
                    and (live or fallback is not None)
                    and not queue_pressure())
            done, _ = await asyncio.wait(
                set(pending),
                timeout=min(remaining, 0.25) if poll else remaining,
                return_when=asyncio.FIRST_COMPLETED)
            if not done:
                if poll and time.monotonic() < wait_until:
                    continue
                break
            batch_at = time.monotonic()
            for task in done:
                candidate = pending.pop(task)
                if task.cancelled():
                    continue
                if task.exception() is not None:
                    # _run_candidate catches its own failures, so
                    # an exception here is a handler bug: it used
                    # to propagate out of the race, orphan every
                    # still-pending candidate (they kept calling
                    # sources with no health/attempt accounting),
                    # and 500 the phase. Row it as a dead
                    # candidate and keep racing the field.
                    log.warning(
                        "candidate task failed source=%s "
                        "platform=%s quality=%s: %s",
                        candidate.source.get("name"),
                        candidate.platform, candidate.token,
                        type(task.exception()).__name__)
                    attempts.append(candidate.attempt(
                        "fail", "音源没有返回有效地址",
                        int((time.monotonic() - (
                            candidate.called_at
                            or race_started)) * 1000)))
                    if candidate.called \
                            and candidate.called_at is not None \
                            and not candidate.undeclared \
                            and not candidate.delivered:
                        failed_sources.add(
                            (candidate.source["id"],
                             candidate.source.get("script_hash")))
                    continue
                kind, url, reason, ms = task.result()
                if kind in ("live", "unreachable") \
                        and not candidate.undeclared:
                    _clear_grace_cut(candidate.source,
                                     candidate.platform,
                                     candidate.token)
                if kind == "live":
                    _note_tier_latency(candidate, ms)
                    live.append((candidate.rank, batch_at, candidate.seq,
                                 (candidate, url, True, ms)))
                elif kind == "unreachable":
                    if not candidate.undeclared:
                        delivered_unconfirmed_ids.add(
                            candidate.source["id"])
                    # Best tier wins among unconfirmed addresses
                    # too: the first to arrive used to win even
                    # when a higher-tier unconfirmed address was
                    # already in hand. The grace clock still runs
                    # from the first fallback, bounding latency.
                    # Same-tier same-batch ties break by health
                    # order, like live ties.
                    if fallback is None:
                        fallback = (candidate, url, False, ms)
                        fallback_at = time.monotonic()
                        fallback_key = (candidate.rank, batch_at,
                                        candidate.seq)
                    elif (candidate.rank, batch_at, candidate.seq) < (
                            fallback_key[0],
                            fallback_key[1] if candidate.rank
                            == fallback_key[0] else batch_at,
                            fallback_key[2]):
                        # Higher tier always displaces; same tier
                        # only a same-batch health-order tie does
                        # (a later same-tier arrival does not).
                        attempts.append(fallback[0].attempt(
                            "fail", "验活未确认", fallback[3]))
                        fallback = (candidate, url, False, ms)
                        fallback_key = (candidate.rank, batch_at,
                                        candidate.seq)
                    else:
                        # Losing unconfirmed candidates used to
                        # leave no attempt row at all.
                        attempts.append(
                            candidate.attempt("fail", reason, ms))
                elif kind in ("busy", "truncated", "maintenance"):
                    # Never asked (worker busy / prefetch yield) or
                    # cut off by our own budget sliver: an attempt
                    # for the log, not a health failure.
                    attempts.append(candidate.attempt("fail", reason, ms))
                else:
                    attempts.append(candidate.attempt("fail", reason, ms))
                    if not candidate.undeclared:
                        failed_sources.add(
                            (candidate.source["id"],
                             candidate.source.get("script_hash")))
            # This batch may have exhausted the earlier field a
            # delayed candidate was giving a head start to.
            release_delayed()
    except asyncio.CancelledError:
        # The sibling phase won and cancelled this race, but
        # candidates that already completed really did fail (or
        # deliver): their health used to vanish with the
        # cancellation, so a dead source racing only as the
        # identity/carried loser was never demoted. A demoted
        # delivery earns no credit, but a sibling candidate's
        # failure must not count against its source either
        # (record_completed_health excludes delivered sources).
        record_completed_health()
        _cancel_background(pending)
        raise
    except Exception:
        # Never orphan pending candidates on a race bug.
        record_completed_health()
        _cancel_background(pending)
        raise
    outcome = best_live()
    won = outcome is not None
    # Pending candidates cut off by a grace deadline (fallback in
    # hand, budget not exhausted) did not fail -- we stopped
    # waiting. Only a truly exhausted budget counts as timeout.
    grace_cut = fallback is not None and time.monotonic() < budget_end
    timed_out = set()  # candidates already carrying a timeout row
    for task, candidate in list(pending.items()):
        if candidate.started and not candidate.called \
                and not won and not grace_cut:
            # Still queueing at the qs gate (or in a bench
            # re-check) when the budget ended: never asked, so
            # a busy non-verdict row -- not a timeout, and no
            # health failure (dig round 8).
            attempts.append(candidate.attempt(
                "fail", "音源繁忙",
                int((time.monotonic() - race_started) * 1000)))
            continue
        if candidate.called and not won and not grace_cut:
            timed_out.add(id(candidate))
            # A candidate that already delivered an address was
            # cut in unwrap/probe -- our network, not the source
            # failing (the fallback-winner rule). Row it as
            # unconfirmed (a non-verdict for pick eviction and
            # the upgrade spell) and record no health failure.
            attempts.append(candidate.attempt(
                "fail",
                "验活未确认" if candidate.delivered else "超时未响应",
                int((time.monotonic()
                     - (candidate.called_at or race_started)) * 1000)))
            # A candidate called only a sliver before the budget
            # ended (late identity race, second wave near the
            # deadline) never had a fair exposure: log the
            # timeout, do not count it toward demotion.
            if not candidate.undeclared and not candidate.delivered and (
                    candidate.called_at is not None and
                    budget_end - candidate.called_at >= 1.0):
                failed_sources.add((candidate.source["id"],
                                    candidate.source.get("script_hash")))
    winner = outcome if outcome is not None else fallback
    if winner is not None and pending:
        # Grace-cut higher-tier candidates used to vanish with no
        # attempt row, so production data could not say how often
        # flac loses to the grace clock rather than to a real
        # failure -- and an upgrade race landing 320k looked
        # exactly like "flac does not exist", burning the long
        # retry spell (see _schedule_upgrade). One log line plus
        # a non-verdict attempt row per cut candidate makes it
        # countable and keeps the spell honest. This also covers
        # an unconfirmed fallback winner cutting a higher tier,
        # which the old live-only check never reported.
        cut = [c for c in pending.values() if c.rank < winner[0].rank]
        if cut:
            # grace= is the nominal tier grace; waited= is how
            # long the race actually ran before cutting (the
            # exposure floor usually extends it well past the
            # grace, which the old line hid).
            log.info("tier grace cut title=%s winner=%s cut=%d "
                     "best_cut=%s grace=%.1fs nominal_grace=%.1fs "
                     "waited=%.1fs "
                     "exposure=%.1fs background=%s",
                     req.title[:64], winner[0].token, len(cut),
                     min(cut, key=lambda c: c.rank).token,
                     effective_grace, tier_grace,
                     time.monotonic() - race_started,
                     effective_exposure(), background)
            noted_cut = set()
            for candidate in cut:
                cut_key = (candidate.source.get("id"),
                           candidate.platform)
                if candidate.called and cut_key not in noted_cut:
                    noted_cut.add(cut_key)
                    _note_grace_cut(candidate)
                # A fallback winner at budget end already rowed
                # these as 超时未响应 above; a second
                # 高档等待超时 row for the same candidate
                # double-counted it in the playback log.
                if id(candidate) in timed_out:
                    continue
                attempts.append(candidate.attempt(
                    "fail", "高档等待超时",
                    int((time.monotonic() - (
                        candidate.called_at or race_started)) * 1000)))
        # Same-tier late arrivals count too (dig round 7): a
        # flac candidate still pending when another flac won
        # had the same fair exposure and lost on latency, but
        # only higher-tier cuts were counted, so a chronically
        # slow same-tier source never benched and held a
        # first-wave slot every race. Streak only, no attempt
        # row: it is not a higher-tier non-verdict and must not
        # pollute the upgrade-spell inconclusive check.
        noted_same = set()
        for candidate in pending.values():
            if candidate.rank != winner[0].rank \
                    or not candidate.called:
                continue
            same_key = (candidate.source.get("id"),
                        candidate.platform, candidate.token)
            if same_key not in noted_same:
                noted_same.add(same_key)
                _note_grace_cut(candidate)
    _cancel_background(pending)
    if outcome is not None:
        prefer_fallback = bool(
            prefer_tier_over_confirmed and fallback is not None
            and fallback[0].rank < outcome[0].rank)
        if fallback is not None and not prefer_fallback \
                and fallback[0] is not outcome[0]:
            # Not when the fallback IS the winner (prefer-tier):
            # it used to carry both a fail row here and the
            # success row finish() appends, so the log showed
            # the winning source failing and succeeding at once
            # and _upgrade_inconclusive read its own winner's
            # row as a non-verdict higher-tier attempt.
            attempts.append(fallback[0].attempt(
                "fail", "验活未确认", fallback[3]))
        # Every source that delivered a verified address in this
        # race earns the success, not just the winner: live losers
        # used to get no credit (and no attempt row), so a source
        # at streak 4 that kept delivering live addresses in the
        # same batch as the winner stayed one failure from
        # demotion. One credit per source, winner included.
        # A demoted (claimed>actual) delivery earns NO credit:
        # it is playable, so it is not a failure either, but
        # crediting it let a fake-flac24bit source climb the
        # health order and hold the first-wave slot of the
        # tier it fakes, song after song.
        live_sources = {(item[3][0].source["id"],
                         item[3][0].source.get("script_hash"))
                        for item in live
                        if not item[3][0].undeclared
                        and item[3][0].claimed_token
                        == item[3][0].token}
        for source_id, script_hash in live_sources:
            _record_health(source_id, True, script_hash=script_hash)
        # Live losers earned health credit above but left no
        # attempt row, so the playback log under-counted exactly
        # the sources that delivered (and a same-batch tie looked
        # like a solo win). Row them; finish() still appends the
        # winner last. Prefer-fallback: the confirmed outcome is
        # itself a loser here and gets its row the same way.
        winner_candidate = fallback[0] if prefer_fallback \
            else outcome[0]
        for item in live:
            loser = item[3][0]
            if loser is not winner_candidate:
                attempts.append(loser.attempt(
                    "success", "验活通过（未胜出）", item[3][3]))
        delivered_ids = {item[3][0].source["id"] for item in live
                         if not item[3][0].undeclared}
        # Unconfirmed deliverers (current, displaced, or
        # losing fallback) delivered too: recording a sibling
        # candidate's failure demoted a source whose address
        # was playable-looking, exactly what the
        # fallback-winner rule forbids.
        delivered_ids |= delivered_unconfirmed_ids
        failed_sources = {item for item in failed_sources
                          if item[0] not in delivered_ids}
        for source_id, script_hash in failed_sources:
            _record_health(source_id, False, script_hash=script_hash)
        if prefer_fallback:
            # Tier-upgrade race: an unconfirmed (probe-timeout)
            # higher-tier address beats a confirmed low-tier one.
            # The playable low copy already exists, the download
            # verifies the bytes, and the background confirm
            # re-probe evicts the address if it is truly dead --
            # settling for the confirmed low tier here is what
            # left songs at 320k for the whole retry spell.
            log.info("upgrade prefers unconfirmed %s over "
                     "confirmed %s title=%s",
                     fallback[0].token, outcome[0].token,
                     req.title[:64])
            return fallback
        return outcome
    # The unconfirmed fallback winner delivered a playable-looking
    # address; the probe timeout is the server's network, not the
    # source's failure. Recording it as a health failure demoted
    # exactly the sources that were winning slow-CDN songs.
    # An undeclared-tier delivery earns no health accounting
    # (see _tokens) and is excluded from the delivered set, so
    # it must not suppress a genuine declared-tier failure of
    # the same source either.
    if delivered_unconfirmed_ids:
        failed_sources = {item for item in failed_sources
                          if item[0] not in delivered_unconfirmed_ids}
    for source_id, script_hash in failed_sources:
        _record_health(source_id, False, script_hash=script_hash)
    return fallback


# --- identity fallback -------------------------------------------------------

def _identity_keywords(req):
    core = _title_core_raw(req.title)
    artist = ""
    if req.artists:
        artist = re.split(r"[/、,&]", req.artists[0])[0].strip()
    keywords = []
    if artist:
        keywords.append(f"{core} {artist}")
    keywords.append(core)
    if core != req.title:
        keywords.append(req.title)
    return list(dict.fromkeys(k for k in keywords if k))


def _hit_id(platform, hit):
    meta = hit.get("meta") if isinstance(hit.get("meta"), dict) else {}
    nested = meta.get(platform) if isinstance(meta.get(platform), dict) else {}
    for value in (nested.get("id"), meta.get(f"{platform}.id"),
                  hit.get("songmid"), hit.get("id")):
        # bool is an int subclass: a script answering id:true
        # used to file the pick under the literal id "True" and
        # race it for 24h.
        if isinstance(value, bool):
            continue
        if isinstance(value, (str, int)) and str(value).strip():
            return str(value)
    return ""


def _hit_duration_ms(hit):
    """Hit duration in ms, or 0 unknown. Sources answer the LX
    interval as "04:29", but some answer bare seconds (269 /
    "269") or bare milliseconds; reading those as unknown lost
    the duration gate, and a negative component ("-04:29")
    produced a negative duration that passed every
    far-off check as "close"."""
    # Clamp before int(): "1e308:00" overflowed the multiplication
    # to inf and int(inf) raised OverflowError inside identity
    # search, crashing the whole resolve; a bare 1e308 became a
    # 309-digit duration filed in the pick. Four hours is past
    # any song and still far from every real request duration,
    # so the gate rejects it like any far-off take.
    cap_ms = 4 * 3600 * 1000

    def bare(value):
        if not math.isfinite(value) or value <= 0:
            return 0
        # Bare milliseconds vs bare seconds: five digits cannot
        # be seconds for a song (10000s is 2.7 hours, past the
        # request duration cap), so a 10-20s interlude answered
        # as 15000ms is milliseconds -- the old 20000 threshold
        # read it as 15000 seconds and capped it at 4 hours,
        # failing every duration gate for the short track.
        ms = value if value >= 10000 else value * 1000
        return cap_ms if ms > cap_ms else int(ms)

    raw = hit.get("interval")
    if isinstance(raw, bool):
        return 0
    if isinstance(raw, (int, float)):
        return bare(float(raw))
    interval = str(raw or "").strip()
    if not interval:
        return 0
    # Chinese clock spelling some catalogues answer with
    # ("4分29秒" / "4分29" / "29秒"): unknown duration lost
    # the gate exactly like a missing interval.
    cn = re.fullmatch(
        r"(?:(\d+(?:\.\d+)?)\s*分)?\s*(?:(\d+(?:\.\d+)?)\s*秒?)?",
        interval)
    if cn and ("分" in interval or "秒" in interval) \
            and (cn.group(1) or cn.group(2)):
        minutes = float(cn.group(1) or 0)
        seconds = float(cn.group(2) or 0)
        if seconds >= 60 and cn.group(1):
            return 0
        total_ms = int((minutes * 60 + seconds) * 1000)
        return cap_ms if total_ms > cap_ms else total_ms
    if ":" not in interval:
        try:
            return bare(float(interval))
        except ValueError:
            return 0
    parts = interval.split(":")
    try:
        numbers = [float(part) for part in parts]
    except ValueError:
        return 0
    if any(not math.isfinite(n) or n < 0 for n in numbers):
        return 0
    # A component past 59 ("4:75", "1:99:00") is not a clock
    # interval; reading it as one invented a duration the gate
    # then trusted. Unknown is the honest verdict.
    if len(parts) == 2 and numbers[1] < 60:
        seconds = numbers[0] * 60 + numbers[1]
    elif len(parts) == 3 and numbers[1] < 60 and numbers[2] < 60:
        seconds = (numbers[0] * 60 + numbers[1]) * 60 + numbers[2]
    else:
        return 0
    if not math.isfinite(seconds) or seconds * 1000 > cap_ms:
        return cap_ms
    return int(seconds * 1000)


def _identity_cache_key(req, platforms):
    # Version tag included: the pick cache used to key on title
    # core + artist only, so a Live/童声版 request and the studio
    # cut shared one cached pick and served each other's recording.
    # Title-feat guests are part of the billing: keying on the
    # artist column alone filed the feat take's pick under the
    # studio cut's key (and vice versa) for 24h, even though
    # _identity_key already separated them.
    billing = list(req.artists or []) + _title_feat_artists(req.title)
    return (f"{_normalized(_title_core_raw(req.title))}"
            f"|{_version_tag(req.title)}‖"
            f"{_artist_key(billing)}|{','.join(platforms)}")


def _load_identity_cache():
    """Restore persisted identity picks once, lazily. The in-memory
    cache alone meant every deploy re-paid the cross-platform search
    (the slowest part of a qs resolve) for every song again. Read
    and validation run outside _health_lock (called from the event
    loop); a concurrent caller just misses the cache once."""
    global _identity_loaded, _identity_loading
    if _identity_loaded:
        return
    if time.monotonic() < _load_retry_at.get("identity", 0.0):
        return
    with _health_lock:
        if _identity_loaded or _identity_loading:
            return
        _identity_loading = True
    try:
        try:
            raw = _read_capped(Path(settings.song_cache_dir)
                               / "identity-cache.json")
        except FileNotFoundError:
            with _health_lock:
                _identity_loaded = True
            return
        except (OSError, ValueError) as exc:
            _load_retry_at["identity"] = time.monotonic() + 60
            _warn_persist("identity-load",
                          f"{type(exc).__name__}: {exc}")
            return
        loaded = {}
        try:
            data = json.loads(raw)
            if data.get("version") != 2:
                # v1 picks were gated by duration alone (a close
                # duration passed a wrong singer: 天地龙鳞 picked
                # the 童声版) and keyed without the version tag.
                # They are not trustworthy for another 24h; drop
                # the table and re-search. Next flush writes v2.
                log.info("identity cache v1 dropped (%d picks)",
                         len(data.get("picks") or {}))
                with _health_lock:
                    _identity_loaded = True
                return
            now_wall, now_mono = time.time(), time.monotonic()
            for key, entry in (data.get("picks") or {}).items():
                try:
                    expires = float(entry.get("expires") or 0)
                except (ValueError, TypeError, AttributeError):
                    continue
                # Field types are rebuilt, not trusted: a string
                # duration_ms / numeric singer / non-dict extra in
                # the file crashed resolve for that song on every
                # tap until the pick expired.
                pick = _sanitize_pick(entry.get("pick"))
                # A non-finite or far-future expiry (corrupt file,
                # clock jump) filed a pick that never expired and
                # re-flushed as invalid JSON Infinity. Picks live
                # 24h; anything beyond that from now is not ours.
                if not math.isfinite(expires) \
                        or expires <= now_wall \
                        or expires > now_wall + 24 * 3600 \
                        or pick is None:
                    continue
                # Re-validate against the key's artist billing: a
                # pick whose singer contradicts it never loads,
                # however it got filed.
                artist_segment = key.rsplit("‖", 1)[-1] \
                    .rsplit("|", 1)[0]
                singer = pick["singer"]
                # The guest may be billed in the pick's title,
                # not its singer column (the cache key now
                # carries title-feat guests).
                guests = _title_feat_artists(pick["name"])
                billed = "、".join([singer, *guests]) if singer \
                    else "、".join(guests)
                if artist_segment and billed and not _artist_coverage(
                        artist_segment.split("+"), billed):
                    log.warning("identity cache pick dropped "
                                "key=%s singer=%s", key[:80], singer)
                    continue
                loaded[key] = (now_mono + (expires - now_wall), pick)
        except (ValueError, TypeError, AttributeError,
                OverflowError) as exc:
            _warn_persist("identity-load",
                          f"corrupt, starting fresh: {exc}")
        # Cap the loaded table at CACHE_LIMIT, longest-lived
        # first: an unbounded persisted table used to reload
        # whole and then evict live picks one store at a time.
        loaded_items = sorted(loaded.items(),
                              key=lambda item: item[1][0],
                              reverse=True)[:CACHE_LIMIT]
        with _health_lock:
            for key, entry in reversed(loaded_items):
                _identity_cache.setdefault(key, entry)
            _prune_identity_caches_locked()
            _identity_loaded = True
    finally:
        with _health_lock:
            _identity_loading = False


def _flush_identity_cache():
    """Persist identity picks; same dirty-flag discipline as
    _flush_health (a pick filed during the write re-arms a
    timer instead of vanishing until the next pick)."""
    global _identity_dirty, _identity_timer
    path = Path(settings.song_cache_dir) / "identity-cache.json"
    failed = False
    with _persist_lock:
        with _health_lock:
            _identity_dirty = False
            if _identity_timer is not None \
                    and _identity_timer.ident \
                    == threading.get_ident():
                _identity_timer = None
            _prune_identity_caches_locked()
            now_wall, now_mono = time.time(), time.monotonic()
            entries = list(_identity_cache.items())
        payload = {"version": 2, "picks": {
            key: {"expires": now_wall + (expires - now_mono),
                  "pick": pick}
            for key, (expires, pick) in entries
            # Short picks are a prefetch-to-tap bridge, never
            # persisted: on disk they would reload without the
            # filing-duration gate that makes them safe.
            if expires > now_mono and not pick.get("_short")}}
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False),
                           encoding="utf-8")
            os.replace(tmp, path)
        except OSError as exc:
            failed = True
            _warn_persist("identity-flush",
                          f"{type(exc).__name__}: {exc}")
    with _health_lock:
        if _identity_dirty and (_identity_timer is None
                                or _identity_timer.finished.is_set()):
            _identity_timer = threading.Timer(
                2.0, _flush_identity_cache)
            _identity_timer.daemon = True
            _identity_timer.start()
        elif failed:
            _identity_dirty = True


def _schedule_identity_flush():
    global _identity_timer, _identity_dirty
    with _health_lock:
        _identity_dirty = True
        if _identity_timer is not None \
                and _identity_timer.is_alive() \
                and not _identity_timer.finished.is_set():
            return
        _identity_timer = threading.Timer(2.0, _flush_identity_cache)
        _identity_timer.daemon = True
        _identity_timer.start()


def _identity_retry_key(cache_key):
    """Busy/error/abandoned cooldown key, kept in the miss table
    under a distinct key: absence was not proven, so it must
    never read as the catalog-absence negative cache (shorter
    TTL, and a tap ignores both)."""
    return cache_key + "\x00retry"


def _prune_identity_caches_locked():
    """Drop expired identity picks/misses. Caller holds
    _health_lock (or is on the event loop, the only writer).
    Expired entries used to sit in the bounded tables until
    eviction happened to reach them, pushing live picks out."""
    now = time.monotonic()
    for key in [k for k, (expires, _pick) in _identity_cache.items()
                if expires <= now]:
        _identity_cache.pop(key, None)
    for key in [k for k, expires in _identity_miss_cache.items()
                if expires <= now]:
        _identity_miss_cache.pop(key, None)
    while len(_identity_cache) > CACHE_LIMIT:
        _identity_cache.pop(next(iter(_identity_cache)), None)
    while len(_identity_miss_cache) > CACHE_LIMIT:
        _identity_miss_cache.pop(next(iter(_identity_miss_cache)), None)
    for key in [k for k, (_streak, written)
                in _identity_retry_streak.items()
                if now - written > 1800]:
        _identity_retry_streak.pop(key, None)
    while len(_identity_retry_streak) > CACHE_LIMIT:
        _identity_retry_streak.pop(
            next(iter(_identity_retry_streak)), None)
    for key in [k for k, expires in _identity_retry_logged.items()
                if expires <= now]:
        _identity_retry_logged.pop(key, None)
    while len(_identity_retry_logged) > CACHE_LIMIT:
        _identity_retry_logged.pop(
            next(iter(_identity_retry_logged)), None)


def _write_identity_retry_cooldown(cache_key):
    """Back prefetch off briefly without claiming absence.

    Written from foreground searches too: the cooldown is only
    consulted by background searches, and a tap that just proved
    every searcher benched/incapable should spare the next
    prefetch batch the same empty round. Consecutive unproven
    misses of the same song double the cooldown (45/90/180,
    capped at IDENTITY_RETRY_COOLDOWN_MAX_SECONDS): at a fixed
    45s a song whose searchers stayed dead was re-searched and
    re-logged every 45s indefinitely. Returns the cooldown
    seconds written, for the miss log line."""
    _prune_identity_caches_locked()
    now = time.monotonic()
    streak, written = _identity_retry_streak.get(cache_key, (0, 0))
    # A streak from a long-finished queue stay does not carry
    # over: the song returning much later starts at the base.
    streak = streak + 1 if now - written <= 1800 else 1
    _identity_retry_streak.pop(cache_key, None)
    while len(_identity_retry_streak) >= CACHE_LIMIT:
        _identity_retry_streak.pop(
            next(iter(_identity_retry_streak)), None)
    _identity_retry_streak[cache_key] = (streak, now)
    duration = min(
        IDENTITY_RETRY_COOLDOWN_SECONDS * 2 ** (streak - 1),
        IDENTITY_RETRY_COOLDOWN_MAX_SECONDS)
    _identity_miss_cache.pop(_identity_retry_key(cache_key), None)
    while len(_identity_miss_cache) >= CACHE_LIMIT:
        _identity_miss_cache.pop(
            next(iter(_identity_miss_cache)), None)
    _identity_miss_cache[_identity_retry_key(cache_key)] = (
        now + duration)
    return duration


def _clear_identity_retry(cache_key):
    """A pick or a proven-absence negative cache ends the
    unproven-miss streak: the next unproven miss of this song
    starts again at the base cooldown."""
    _identity_miss_cache.pop(_identity_retry_key(cache_key), None)
    _identity_retry_streak.pop(cache_key, None)
    _identity_retry_logged.pop(cache_key, None)


def _identity_key_prefix(req):
    """Cache key without the platforms suffix. The platforms a
    search happened to cover depend on which IDs the request
    carried (prefetch vs tap can differ), but the pick itself --
    title core + version + artist -- does not: keying reuse on
    the exact platform list made a pick filed by prefetch
    invisible to the tap, which re-searched from zero."""
    return _identity_cache_key(req, []).rsplit("|", 1)[0] + "|"


# Attempt reasons that prove nothing about the pick itself:
# never asked (busy), cut off by our own budget sliver
# (truncated / pending at budget end / grace cut), or an
# address the server probe could not confirm either way.
_PICK_NON_VERDICT_REASONS = frozenset({
    "音源繁忙", "音源请求超时", "超时未响应", "高档等待超时",
    "验活未确认", "后端无响应（超时）", "网络错误",
    "无法确认音频大小，疑似试听/占位音频",
    # The source's address host is NXDOMAIN: the pick ID itself
    # was never proven dead, and evicting it would force a
    # re-search that lands on the same ID.
    "地址域名不存在",
})


def _identity_pick_proven_dead(attempts):
    """A pick race failed with at least one definitive verdict.

    Only busy used to exempt the pick from eviction, so a race
    that started late (identity search ate the budget) and
    truncated every candidate at a sliver evicted a healthy
    24h pick that was never fairly asked, forcing a re-search
    on the next tap."""
    return bool(attempts) and any(
        attempt.get("reason") not in _PICK_NON_VERDICT_REASONS
        for attempt in attempts)


def _evict_identity_pick(req, platforms, pick):
    """Drop a cached pick whose race just failed on every
    candidate: it is dead (or the ID rotted), and keeping it
    meant every later resolve re-raced the same dead ID for
    24h instead of re-searching. Only the exact pick is
    dropped; a newer pick filed meanwhile stays. Every
    platform-variant key holding it goes, or peek would serve
    the dead pick again under the other key."""
    prefix = _identity_key_prefix(req)
    doomed = [key for key, cached in _identity_cache.items()
              if key.startswith(prefix)
              and cached[1].get("platform") == pick.get("platform")
              and cached[1].get("id") == pick.get("id")]
    if not doomed:
        return False
    for key in doomed:
        _identity_cache.pop(key, None)
    _schedule_identity_flush()
    log.info("identity pick evicted title=%s platform=%s id=%s",
             req.title[:64], pick.get("platform"), pick.get("id"))
    return True


def _pick_usable(req, pick):
    """Duration gate for a cached pick. The key carries no
    duration: a pick filed for one take must not serve a
    same-title/artist request whose duration is far off (the
    search gate would have rejected it)."""
    if pick.get("_short"):
        # Filed briefly for one specific request: serve only a
        # request of (nearly) that duration that still passes
        # the acceptability gate. The pick's own duration may
        # be far off -- that is why it is short, not 24h.
        filed_duration = pick.get("_req_duration_ms") or 0
        if filed_duration and req.duration_ms and abs(
                filed_duration - req.duration_ms) > 15000:
            return False
        if filed_duration and not req.duration_ms:
            return False
        return _identity_acceptable(req, pick)
    pick_duration = pick.get("duration_ms") or 0
    if req.duration_ms and not pick_duration:
        # A pick filed without a duration (legacy poisoned
        # entries included) cannot be checked against this
        # request's take: serving it unchecked is how a
        # different-length recording rode the 24h cache. Skip
        # (do not evict); a duration-less request may still
        # use it, and the fresh search re-files with duration.
        return False
    if pick_duration and req.duration_ms and abs(
            pick_duration - req.duration_ms) > 15000:
        return False
    return True


def _identity_miss_until(req, platforms, retry=False):
    """Latest background miss/cooldown expiry covering platforms.

    A proven-absence miss filed under a SUPERSET of the
    requested platforms proves absence for the subset too, but
    the exact-key check re-searched it: prefetch carrying a qs
    ID searched [tx,kg,kw] and negative-cached, the same song
    queued without that ID (or with a tx ID, searching
    [kg,kw]) paid the full search again on the same 1-2
    searchers. A subset miss proves nothing about the
    platforms it never searched, so only supersets count.
    Same for the retry cooldown: the superset search already
    found those searchers busy/dead."""
    prefix = _identity_key_prefix(req)
    marker = "\x00retry" if retry else ""
    want = set(platforms)
    now = time.monotonic()
    best = 0.0
    for key, until in _identity_miss_cache.items():
        if until <= now or key.endswith("\x00retry") != retry:
            continue
        base = key[:-len(marker)] if marker else key
        if not base.startswith(prefix):
            continue
        filed = base[len(prefix):]
        if (want <= set(filed.split(","))) if filed else not want:
            best = max(best, until)
    return best


def _note_identity_cache_hit(req, variant=False):
    _identity_hit_log["count"] += 1
    now = time.monotonic()
    if now - _identity_hit_log["last"] < 60:
        return
    count = _identity_hit_log["count"]
    _identity_hit_log.update(count=0, last=now)
    log.info("identity cache hit title=%s variant=%s "
             "hits_since_last=%d", req.title[:64], variant, count)


def _identity_cache_peek(req, platforms):
    _load_identity_cache()
    key = _identity_cache_key(req, platforms)
    now = time.monotonic()
    cached = _identity_cache.get(key)
    if cached is not None and cached[0] <= now:
        _identity_cache.pop(key, None)
        _schedule_identity_flush()
        cached = None
    if cached is not None and _pick_usable(req, cached[1]):
        # LRU touch: a pick served every day must not be the next
        # eviction victim behind one-off picks.
        _identity_cache[key] = _identity_cache.pop(key)
        _note_identity_cache_hit(req)
        return cached[1]
    # Platform-variant fallback: prefetch searched [tx,kg,kw]
    # (carried qs) and filed the pick; the tap carrying no ID
    # searches [wy,tx,kg,kw] under a different key and used to
    # re-search the same song from zero. Same title/version/
    # artist prefix, same duration gate -- reuse it.
    prefix = _identity_key_prefix(req)
    best_key = None
    best = None
    for variant_key, variant in list(_identity_cache.items()):
        if variant_key == key \
                or not variant_key.startswith(prefix):
            continue
        if variant[0] <= now:
            _identity_cache.pop(variant_key, None)
            continue
        if _pick_usable(req, variant[1]) and (
                best is None or variant[0] > best[0]):
            best_key, best = variant_key, variant
    if best is None:
        return None
    _identity_cache[best_key] = _identity_cache.pop(best_key)
    _note_identity_cache_hit(req, variant=True)
    return best[1]


def _guest_billing_ok(req, hit):
    """Title-feat guests agree between request and hit.

    The title core strips the feat parenthetical, so without
    this a feat.蔡依林 request exact-matched the studio cut (and
    feat.林俊杰) on title+main-artist alone. A guest billed in
    either side's title must appear in the other side's title
    guests or artist/singer column."""
    req_guests = _title_feat_artists(req.title)
    hit_guests = _title_feat_artists(hit.get("name") or "")
    if req_guests and not _artist_coverage(
            req_guests, "、".join([hit.get("singer") or "",
                                   *hit_guests])):
        return False
    if hit_guests and not _artist_coverage(
            hit_guests, "、".join([*(req.artists or []),
                                   *req_guests])):
        return False
    return True


def _extra_guest_billing(req, hit):
    """Hit singer column bills someone the request does not.

    The title-feat check only reads feat spellings in the
    title; a guest billed in the singer column (光年之外 kw
    热爱版: 邓紫棋、艾热 for a solo 邓紫棋 request) passed
    _artist_matches on the main artist alone. Each billed part
    must match the request billing (artists + title guests);
    an alias part (Jay Chou beside 周杰伦) also counts extra,
    so callers only use this as a far-off-duration corroborator,
    never as a standalone reject."""
    billing = "、".join([*(req.artists or []),
                         *_title_feat_artists(req.title)])
    if not billing.strip():
        return False
    for part in re.split(r"[/、,&]|\bfeat\.?\b|\bft\.?\b"
                         r"|\bfeaturing\b",
                         hit.get("singer") or "", flags=re.I):
        part = part.strip()
        if part and not _single_artist_matches(part, billing) \
                and not _artist_matches(req.artists, part):
            return True
    return False


_KNOWN_VERSION_CLAIMS = frozenset(
    list(_CN_VERSION_BAN_SUFFIXES)
    + [marker for _tag, markers in
       _VERSION_MARKERS + _VERSION_MARKERS_R6
       for marker in markers])


def _unknown_version_claim(req, hit):
    """Hit title carries a version claim the tables do not know
    and the request does not carry either (光年之外（热爱版）:
    the parenthetical strips from the core and no marker tags
    it, so it exact-matched the studio cut). Known claims are
    already separated by _version_tag; an unknown X版 claim in
    a parenthetical or suffix is a different take until proven
    otherwise. A claim the request itself carries is the same
    take."""
    name = hit.get("name") or ""
    claims = []
    for inner in re.findall(r"[\(\[（【]([^\)\]）】]*)[\)\]）】]",
                            name):
        claims.extend(re.split(r"[\s\-–—/]+", inner.strip()))
    rest = re.sub(r"\s*[\(\[（【][^\)\]）】]*[\)\]）】]", "", name)
    tokens = re.split(r"[\s\-–—/]+", rest.strip())
    claims.extend(tokens[1:])
    # Glued suffix behind a separator-less core tail is already
    # a different core; only parenthetical/suffix claims hide.
    req_folded = unicodedata.normalize(
        "NFKC", req.title or "").casefold()
    for claim in claims:
        claim = claim.strip().casefold()
        if not claim.endswith("版") or len(claim) < 3:
            continue
        if claim in _KNOWN_VERSION_CLAIMS \
                or claim[:-1] in _KNOWN_VERSION_CLAIMS:
            continue
        if re.fullmatch(r"(?:19|20)\d{2}版", claim):
            continue
        if claim in req_folded:
            continue
        return True
    return False


def _identity_confident(req, hit):
    """Exact title + artist, duration not wildly off: safe to stop
    searching instead of waiting for the slowest searcher.

    Confident must never outrun acceptable (dig round 6): the
    热爱版 hit (unknown version claim + extra guest, duration
    metadata lying close) was acceptable=False under the
    two-signal rule yet confident=True, so the search stopped
    early on a pick it then refused -- and never waited for the
    studio cut still in flight. Any different-take signal
    (unknown claim, extra guest) also bars confident on its
    own: stopping the search is a stronger claim than serving
    the pick once."""
    if not _identity_acceptable(req, hit):
        return False
    if _unknown_version_claim(req, hit) \
            or _extra_guest_billing(req, hit):
        return False
    if not _artist_matches(req.artists, hit["singer"]):
        return False
    if hit["duration_ms"] and req.duration_ms:
        return abs(hit["duration_ms"] - req.duration_ms) <= 15000
    return True


def _identity_acceptable(req, hit):
    """Pick gate: exact title alone is not identity. A singer
    who is present and does not match the request is a
    different recording however close the duration is --
    production 天地龙鳞 (王力宏) picked the 童声版 by
    胡义南&君正樱跃下的我们 on duration alone and cached it
    for 24h. Duration only substitutes for a MISSING singer.
    With neither artist nor duration on the request there is
    nothing to check against, so the exact title is accepted
    but (see _identity_cacheable) not cached. Also re-checked
    on a shared inflight pick: the cache key carries no
    duration, so a pick gated for the leader's take must not
    serve a follower whose duration it contradicts."""
    if not _guest_billing_ok(req, hit):
        return False
    if _artist_matches(req.artists, hit["singer"]):
        # Artist-confirmed: a far-off duration alone does not
        # reject (queue duration metadata can be off; the
        # version tag already separates Live/童声版 takes).
        # But far-off PLUS a corroborating different-take
        # signal -- an extra guest in the singer column, or an
        # unknown version claim in the title -- is not the
        # requested recording however well the main artist
        # matches (production 光年之外 235.5s picked the kw
        # 热爱版 217.5s billed 邓紫棋、艾热 on the singer
        # alone, and the wrong take landed under the studio
        # digest). Duration >15s off must not pass on the
        # singer alone when the billing/title say otherwise.
        unknown_claim = _unknown_version_claim(req, hit)
        extra_guest = _extra_guest_billing(req, hit)
        if unknown_claim and extra_guest:
            # Both signals together are a different take
            # whatever the search metadata claims for duration
            # (production re-check 2026-12-28: kw's 热爱版 hit
            # carried a close/unknown duration, passed the
            # far-off gate, and only the landing duration
            # check caught the 217.5s file).
            return False
        if hit["duration_ms"] and req.duration_ms and abs(
                hit["duration_ms"] - req.duration_ms) > 15000 \
                and (extra_guest or unknown_claim):
            return False
        return True
    if req.artists and hit["singer"].strip():
        return False
    if hit["duration_ms"] and req.duration_ms:
        return abs(hit["duration_ms"] - req.duration_ms) <= 15000
    return not req.artists and not req.duration_ms


def _identity_cacheable(req, hit):
    # Only a fully artist-covered pick, or a singer-less hit
    # whose duration confirms it, may poison the 24h cache.
    # A far-off duration never caches even with the right
    # singer: it is likely a different take, and the key
    # carries no duration to tell them apart later (unknown
    # duration on either side may still cache). A duet hit
    # naming only one artist likewise serves once, uncached.
    if hit["duration_ms"] and req.duration_ms and abs(
            hit["duration_ms"] - req.duration_ms) > 15000:
        return False
    if _unknown_version_claim(req, hit):
        # An unknown version claim (热爱版) is a different take
        # until proven otherwise: serve once if acceptable,
        # never file it as the studio cut for 24h.
        return False
    if req.duration_ms and not hit["duration_ms"]:
        # The request knows its duration, the hit does not:
        # filing it for 24h poisons every later request,
        # whose duration then has nothing to check against
        # (peek now refuses such picks, but they would also
        # shadow a duration-known pick filed later under
        # the same key until eviction). Serve once, uncached.
        return False
    if _artist_coverage(req.artists, hit["singer"]) \
            and _guest_billing_ok(req, hit):
        return True
    return (not hit["singer"].strip()
            and _guest_billing_ok(req, hit)
            and bool(hit["duration_ms"] and req.duration_ms))


async def _run_identity_search(req, sources, capabilities, platforms,
                               timeout, background, entry=None):
    """One actual search, with search-health accounting.

    Search health is aggregated per source over the whole
    search and recorded once: one source searched under two
    keywords (and possibly two platforms) used to earn two
    successes or two failures for what is one observation of
    its search health, doubling its score movement against
    sources searched once. A success anywhere in the search
    outweighs a failure elsewhere in it (the searcher
    demonstrably answers); the flush runs on cancellation
    too, so completed searchers still count when the sibling
    phase wins."""
    outcomes = {}   # (source_id, script_hash) -> success bool
    try:
        return await _search_identity_inner(
            req, sources, capabilities, platforms, timeout,
            background, outcomes, entry)
    finally:
        for (source_id, script_hash), success in outcomes.items():
            _record_health(source_id, success, kind="search",
                           script_hash=script_hash)


async def _search_identity(req, sources, capabilities, platforms, timeout,
                           background=False, _retried=0,
                           _deadline=None):
    """Concurrent search across sources declaring search on tx/kg/kw
    (+wy when the track carries no ID at all). Exact title core plus
    artist first, exact title core second; never a fuzzy pick.

    Concurrent searches of the same song (same identity cache
    key) merge into one shared search: prefetch, the tap, and
    a tap racing its own resolve beside a background leader
    used to each launch their own search on the same two kw
    workers, and the contention made every one of them miss
    its keyword cap unanswered. The shared search is shielded
    per waiter -- cancelling one waiter (a skip, a sibling
    phase winning) never kills it while another waiter
    remains; the last waiter leaving cancels it, preserving
    the old stop-searching-when-carried-wins behaviour. A
    foreground waiter promotes a background leader past the
    background concurrency cap. A foreground follower of a
    background leader that found nothing searches once more
    itself: the background run may have been answered by the
    negative cache or the queue, and a tap always searches
    fresh (the same rule the negative cache already had)."""
    if _deadline is None:
        # Whole-call budget across leader-wait + retries: a
        # follower waited out a background leader (timeout+2)
        # and then retried with a FRESH full timeout, twice --
        # up to ~3x the identity budget, eating the race
        # budget the timeout exists to protect and holding a
        # background identity slot long after the phase that
        # asked was cancelled at its total budget. Foreground
        # keeps the leader-wait allowance (+2s); background
        # keeps one full retry allowance.
        _deadline = time.monotonic() + timeout + (
            timeout if background else 2.0)
    cache_key = _identity_cache_key(req, platforms)
    entry = _identity_inflight.get(cache_key)
    if entry is None or entry["task"].done():
        # Same song, different platform list (carried IDs differ
        # between prefetch and tap): join that search instead of
        # running a second one on the same searchers. The
        # follower re-gates the pick below as usual.
        prefix = _identity_key_prefix(req)
        for variant_key, variant in _identity_inflight.items():
            if variant_key.startswith(prefix) \
                    and not variant["task"].done():
                entry = variant
                break
    leader = entry is None or entry["task"].done()
    if leader:
        entry = {"task": None, "waiters": 0, "fg_waiters": 0,
                 "background": background, "promoted": False,
                 # Set on promotion so the keyword loop wakes
                 # and re-paces its hedge (see
                 # _identity_keyword_search); without it a tap
                 # joining mid-keyword only took effect at the
                 # next completion or the soft cap.
                 "promote_event": asyncio.Event(),
                 "platforms": list(platforms),
                 "duration_ms": req.duration_ms,
                 "deadline": time.monotonic() + timeout}
        task = asyncio.create_task(_run_identity_search(
            req, sources, capabilities, platforms, timeout,
            background, entry))
        entry["task"] = task
        _identity_inflight[cache_key] = entry

        def _forget(done, key=cache_key, entry=entry):
            if _identity_inflight.get(key) is entry:
                _identity_inflight.pop(key, None)
            if not done.cancelled():
                done.exception()  # silence if every waiter left
        task.add_done_callback(_forget)
    entry["waiters"] += 1
    if not background:
        entry["fg_waiters"] += 1
        if entry["background"]:
            entry["promoted"] = True
            event = entry.get("promote_event")
            if event is not None:
                event.set()
    # A follower waits out the leader's own deadline (bounded):
    # a tap (5s, no carried ID) joining a prefetch leader (6s)
    # used to time out at 5s and return None with the pick
    # landing inside the leader's last second, well within the
    # tap's total budget. The leader itself gets timeout+1 for
    # filing/logging past its search deadline.
    if leader:
        wait_timeout = timeout + 1.0
    else:
        wait_timeout = min(
            timeout + 2.0,
            max(timeout,
                entry["deadline"] - time.monotonic() + 0.5))
    try:
        pick = await asyncio.wait_for(
            asyncio.shield(entry["task"]), wait_timeout)
    except asyncio.TimeoutError:
        # Our own budget ran out waiting on a leader with a
        # longer one; the shared search keeps filling the
        # identity cache for the next attempt.
        log.info("identity dedupe wait timeout title=%s "
                 "background=%s leader_background=%s",
                 req.title[:64], background, entry["background"])
        return None
    finally:
        entry["waiters"] -= 1
        if not background:
            entry["fg_waiters"] -= 1
            if entry["fg_waiters"] <= 0:
                # Promotion is rented by the foreground waiters
                # present: a tap that joined, promoted a queued
                # prefetch leader past the cap, then skipped
                # away used to leave it bypassing the cap with
                # nobody waiting on it.
                entry["promoted"] = False
                event = entry.get("promote_event")
                if event is not None:
                    event.clear()
        if entry["waiters"] <= 0 and not entry["task"].done():
            entry["task"].cancel()
            if _identity_inflight.get(cache_key) is entry:
                _identity_inflight.pop(cache_key, None)
    async def _retry_identity():
        remaining = _deadline - time.monotonic()
        if remaining < SEARCH_LAUNCH_FLOOR_SECONDS:
            return None
        return await _search_identity(
            req, sources, capabilities, platforms,
            min(timeout, remaining), background,
            _retried=_retried + 1, _deadline=_deadline)

    if leader:
        return pick
    if pick is not None and not _identity_acceptable(req, pick):
        # Gated for the leader's duration/billing, not ours.
        # The retry itself may be joined by a third duration,
        # whose gate the retry leader's pick also fails: that
        # follower used to return the wrong take unchecked
        # because it had "already retried". Retry is bounded,
        # and an exhausted retry returns None, never a pick
        # this request's gate rejected.
        if _retried >= 2:
            return None
        return await _retry_identity()
    if pick is None and not background and entry["background"] \
            and _retried < 2:
        return await _retry_identity()
    if pick is None and _retried < 2 and not set(platforms) \
            <= set(entry.get("platforms") or platforms):
        # Joined a variant search that never covered every
        # platform this request needs (leader carried IDs the
        # follower does not): its miss proves nothing about the
        # uncovered platforms, so search them ourselves instead
        # of inheriting the miss.
        return await _retry_identity()
    leader_duration = entry.get("duration_ms") or 0
    if pick is None and _retried < 2 and leader_duration \
            and req.duration_ms and abs(
                leader_duration - req.duration_ms) > 15000:
        # The leader's miss may be duration-gated (an exact hit
        # far from the LEADER's duration, acceptable for ours):
        # inheriting it failed a follower whose take the search
        # never judged. Search once for our own duration.
        return await _retry_identity()
    return pick


async def _search_identity_inner(req, sources, capabilities, platforms,
                                 timeout, background, outcomes,
                                 entry=None):
    global _background_identity_active, _background_identity_seq

    def note_search(source, success):
        key = (source["id"], source.get("script_hash"))
        if success or key not in outcomes:
            outcomes[key] = success

    search_started = time.monotonic()
    cache_key = _identity_cache_key(req, platforms)
    cached_pick = _identity_cache_peek(req, platforms)
    if cached_pick is not None:
        return cached_pick
    if background and _identity_miss_cache.get(cache_key, 0) \
            <= time.monotonic():
        _identity_miss_cache.pop(cache_key, None)
    if background and _identity_miss_until(req, platforms) \
            > time.monotonic():
        # Every platform answered and the catalog simply has no
        # acceptable exact hit (我把思念托付给雪 missed three times
        # in two minutes, each search hogging the two kw searcher
        # workers for seconds and contending with real races).
        # Prefetch does not re-pay that; a foreground tap ignores
        # the negative cache and searches fresh.
        log.info("identity miss title=%s platforms=%s background=%s "
                 "ms=0 cached_miss=True", req.title[:64],
                 ",".join(platforms), background)
        return None
    retry_until = _identity_miss_until(req, platforms, retry=True)
    if background and retry_until > time.monotonic():
        # Last search was busy/error/abandoned without proving
        # absence: prefetch backs off briefly instead of
        # re-asking saturated/dead searchers on every batch
        # (five sequential busy prefetches paid twenty search
        # calls). A tap ignores the cooldown and searches fresh.
        # Log once per cooldown window: every batch that found
        # the song cooling used to emit the same miss line, so
        # the log showed a miss per batch for one backed-off
        # song. The search that wrote the cooldown already
        # logged its own miss with the duration.
        if _identity_retry_logged.get(cache_key) != retry_until:
            _identity_retry_logged[cache_key] = retry_until
            log.info("identity miss title=%s platforms=%s "
                     "background=%s ms=0 reason=retry-cooldown",
                     req.title[:64], ",".join(platforms),
                     background)
        return None
    _load_bench()
    searchers = []
    # Filter accounting for the log line: "no searchers" used to
    # conflate nobody-declares-search with everybody-benched,
    # and the benches could filter the set EMPTY -- every
    # prefetch batch then re-entered, found nobody, and (the
    # branch writing no cache at all) re-entered again next
    # batch, forever, with no search ever running.
    declared = 0
    # Benched searchers that may be probed back in (see
    # SEARCH_MIN_SEARCHERS / SEARCH_BENCH_PROBE_AFTER_SECONDS):
    # slow/error benches filter background only, unsupported
    # filters everyone, but none of them may deplete the pool --
    # restoring only when the set was EMPTY left production at
    # declared=5 searchers=1 with no hedge and one platform.
    restorable = []  # (until, kind, source, platform, action,
                     #  effective, probe_aged)
    now = time.monotonic()
    maintenance_benched = 0
    for source in sources:
        if _maintenance_benched(source):
            # Declared downtime: the race buckets already skip
            # it, but identity search kept asking it to search
            # (and health-failing the refusal). Not restorable
            # either -- maintenance ends at bench expiry or a
            # script change, not by probing.
            maintenance_benched += 1
            continue
        caps = capabilities.get(source["id"]) or {}
        for platform in platforms:
            actions = (caps.get(platform) or {}).get("actions", [])
            effective = _search_effective_actions(actions)
            if not effective:
                continue
            declared += 1
            # Declared search, proven incapable (see
            # _note_search_unsupported): do not ask that SPELLING
            # again until the bench expires or the script changes
            # (hash is part of the key). Only when every spelling
            # is benched does the searcher leave, and with it its
            # platform leaves the absence proof below when no
            # other searcher covers it, so a proven kw miss can
            # negative-cache instead of re-searching every round.
            available = [a for a in effective
                         if not _search_unsupported_benched(
                             source, platform, a, now)]
            if not available:
                # Every spelling benched. Probe-aged only when
                # EVERY spelling's bench is old enough: probing
                # re-asks the first spelling, then the second.
                until = min(
                    _search_unsupported_until_effective(
                        (source["id"], source.get("script_hash"),
                         platform, a)) or now
                    for a in effective)
                aged = all(
                    _bench_probe_aged(source, platform,
                                      "unsupported", a, now)
                    for a in effective)
                restorable.append((until, "unsupported", source,
                                   platform, effective[0],
                                   effective, aged))
                continue
            action = available[0]
            key = (source["id"], source.get("script_hash"), platform)
            # Proven too slow to answer inside the cap (see
            # _note_search_slow) or error/timeout-benched (see
            # _note_search_error): prefetch does not re-ask it
            # until the bench expires, and its platform leaves
            # the absence proof with it. A foreground tap still
            # asks: one song, full budget.
            if background and _search_slow_until.get(key, 0) > now:
                restorable.append((
                    _search_slow_until[key], "slow", source,
                    platform, action, effective,
                    _bench_probe_aged(source, platform, "slow",
                                      now=now)))
                continue
            if background and _search_error_until.get(key, 0) > now:
                restorable.append((
                    _search_error_until[key], "error", source,
                    platform, action, effective,
                    _bench_probe_aged(source, platform, "error",
                                      now=now)))
                continue
            searchers.append((source, platform, action, effective))
    slow_benched = sum(1 for item in restorable if item[1] == "slow")
    unsupported_benched = sum(
        1 for item in restorable if item[1] == "unsupported")
    error_benched = len(restorable) - slow_benched \
        - unsupported_benched
    # Half-open restore. Restored searchers queue BEHIND every
    # healthy one (appended after the health sort/cap below), so
    # a probe is a hedge: it launches only when the healthy
    # searcher of its platform errors, answers without an exact
    # hit, or outwaits the hedge window -- or first-wave when
    # its platform has no healthy searcher at all. A probe that
    # answers clears its bench in one(); one that fails
    # re-benches fresh and is not probed again for
    # SEARCH_BENCH_PROBE_AFTER_SECONDS.
    restored_items = []
    covered = {platform for _s, platform, _a, _e in searchers}
    # Aged benches another search is already probing: counted
    # for the log line, so searchers=1 below the floor says
    # whether the probe is in flight or the benches are fresh.
    probe_claimed = sum(
        1 for item in restorable if item[6]
        and _search_probe_claimed(item[2], item[3], item[1], now))

    def restore(item):
        # Single-flight: claim this bench's probe for the whole
        # search (queue wait + deadline extension included).
        # Concurrent background searches skip a claimed bench
        # instead of piling duplicate probes onto its worker;
        # a foreground tap still probes (one song, and it
        # ignores slow/error benches outright), but its claim
        # still holds background duplicates off. The claim is
        # the atomic verdict (probe_available above is only a
        # pre-filter): losing the race means another search
        # is already probing this bench, so do not restore.
        if background or proven_unsupported(item):
            if not _try_claim_search_probe(
                    item[2], item[3], item[1],
                    timeout + 3.0, now):
                return False
        else:
            _claim_search_probe(item[2], item[3], item[1],
                                timeout + 3.0, now)
        restored_items.append(item)
        covered.add(item[3])
        return True

    def proven_unsupported(item):
        return item[1] == "unsupported" and \
            _search_unsupported_streak_value(
                item[2], item[3], item[5]) \
            >= SEARCH_UNSUPPORTED_PROVEN_STREAK

    def probe_available(item):
        # A proven-incapable searcher's probe is single-flight
        # for foreground taps too: the tap bypass let two
        # concurrent taps probe the same streak-14 bench at
        # once, on the same worker, for a verdict already known.
        # Capable slow/error benches keep the tap bypass.
        if background or proven_unsupported(item):
            return not _search_probe_claimed(
                item[2], item[3], item[1], now)
        return True

    if not searchers and restorable:
        # Never bench the last searcher: the earliest-expiring
        # slow/error bench comes back regardless of age (that
        # searcher can search, it was just slow/dead for
        # prefetch). Unsupported comes back only probe-aged: a
        # fresh unsupported verdict is respected, an aged one
        # may have been a misread refusal and gets one probe
        # instead of sitting out the whole cooldown.
        candidates = [item for item in restorable
                      if item[1] != "unsupported"
                      and probe_available(item)] or \
            [item for item in restorable
             if item[6] and probe_available(item)]
        if candidates:
            restore(min(candidates, key=lambda item: item[0]))
    # Top the pool up to the floor, and give a platform with no
    # healthy searcher its benched searcher back, probe-aged
    # only. Uncovered platforms first (diversity over a second
    # hedge on a covered platform), earliest expiry breaks ties.
    # Unsupported used to be excluded from the uncovered clause:
    # with the pool at the floor (say 2 kw) an aged unsupported
    # tx/kg/wy searcher (production 裤佬) was never probed and
    # sat out its whole 300/1800s cooldown while still counting
    # in declared= -- declared=5 searchers=2 forever, its
    # platform never recovering. One aged unsupported probe per
    # search beyond the floor is enough to test recovery
    # without launching every incapable searcher at once; the
    # single-flight claim still dedupes across searches. That
    # recovery probe is for a bench that may be a misread
    # refusal, though: at SEARCH_UNSUPPORTED_PROVEN_STREAK the
    # incapability is proven (production 2026-12-22 裤佬SVIP
    # streak 14 still restored/probed beyond the floor, as its
    # platform's sole searcher launching first-wave), so a
    # proven bench is restored only when the pool is below the
    # floor -- with a healthy pool it sits out its bench, and
    # recovery is bench expiry or a script-hash change.
    unsupported_beyond_floor = 0
    for item in sorted(
            (item for item in restorable
             if item not in restored_items),
            key=lambda item: (item[3] in covered, item[0])):
        if not item[6] or not probe_available(item):
            continue
        if len(searchers) + len(restored_items) \
                < SEARCH_MIN_SEARCHERS:
            restore(item)
        elif proven_unsupported(item):
            continue
        elif item[3] not in covered and (
                item[1] != "unsupported"
                or not unsupported_beyond_floor):
            restore(item)
            if item[1] == "unsupported":
                unsupported_beyond_floor += 1
    restored = ",".join(
        f"{item[2].get('name')}/{item[3]}/{item[1]}"
        for item in restored_items) or None
    if slow_benched or unsupported_benched or error_benched \
            or maintenance_benched:
        log.info("identity searchers declared=%d searchers=%d "
                 "slow_benched=%d unsupported_benched=%d "
                 "error_benched=%d maintenance_benched=%d "
                 "restored=%s probe_claimed=%d "
                 "background=%s",
                 declared, len(searchers) + len(restored_items),
                 slow_benched, unsupported_benched,
                 error_benched, maintenance_benched,
                 restored or "-", probe_claimed,
                 background)
    if not searchers and not restored_items:
        # Nobody declares search, or every declared searcher is
        # unsupported-benched: the alternate chain cannot run.
        # Write the retry-cooldown so prefetch does not re-enter
        # this empty round on every batch (it wrote nothing
        # before); a tap ignores the cooldown and re-checks.
        cooldown = _write_identity_retry_cooldown(cache_key)
        log.info("identity miss title=%s platforms=%s background=%s "
                 "ms=%d answered=0 busy=0 error=0 abandoned=0 "
                 "declared=%d slow_benched=%d "
                 "unsupported_benched=%d error_benched=%d "
                 "reason=no-searchers retry_cooldown=%ds",
                 req.title[:64], ",".join(platforms), background,
                 int((time.monotonic() - search_started) * 1000),
                 declared, slow_benched, unsupported_benched,
                 error_benched, cooldown)
        return None
    searchers.sort(key=lambda item: -_search_health_score(
        item[0]["id"], item[0].get("script_hash")))
    # Cap searchers per platform at two, healthiest first; per
    # keyword only the first launches, the second is the hedge
    # (see the keyword loop). Launching both up front put two
    # search calls per song on each kw worker, and with three
    # prefetches plus a tap every call queued past its cap.
    capped = []
    per_platform = {}
    for item in searchers:
        count = per_platform.get(item[1], 0)
        if count >= 2:
            continue
        per_platform[item[1]] = count + 1
        capped.append(item)
    # Restored probes queue behind the healthy capped set (see
    # the restore block above): per platform they are the hedge,
    # never first-wave ahead of a healthy searcher.
    searchers = capped + [
        (item[2], item[3], item[4], item[5])
        for item in restored_items]
    restored_keys = {(item[2]["id"], item[3])
                     for item in restored_items}
    # Only unsupported probes are cut early by the keyword loop:
    # they proved they cannot search at all. A slow/error probe
    # is a capable searcher recovering -- it may hold the only
    # pick (its platform has no healthy searcher), so it keeps
    # the full soft-cap window.
    unsupported_keys = {(item[2]["id"], item[3])
                        for item in restored_items
                        if item[1] == "unsupported"}
    deadline_at = time.monotonic() + timeout
    # Per-searcher outcome counts for the miss/pick log line.
    # answered: the searcher replied (hits or empty). busy:
    # refused before asking (worker pending reserve full, or
    # the background queue below). error: asked and failed.
    # abandoned: launched but cut off by a cap/deadline, or
    # never asked because the deadline had already passed.
    # The old single all_answered bool conflated all four, and
    # one abandoned straggler poisoned it, so catalog absence
    # was never negative-cached and prefetch re-searched the
    # same miss every round.
    counts = {"answered": 0, "busy": 0, "error": 0, "abandoned": 0}
    # Searchers benched DURING this search (unsupported spellings
    # exhausted, error/timeout short bench; the keyword loop adds
    # slow benches). A bench takes effect in the round it lands:
    # its platform leaves this round's absence proof, so
    # answered=1 abandoned=1 negative-caches NOW instead of
    # after a retry-cooldown round that only re-proves it.
    benched_round = set()  # (source_id, platform)

    async def one(source, platform, action, keyword, effective):
        """(hits, status) for one searcher call."""
        if _search_unsupported_benched(source, platform, action):
            # This spelling was benched under an earlier keyword
            # of this same search (the queue tuple still carries
            # it): go straight to a spelling still askable.
            available = [a for a in effective
                         if not _search_unsupported_benched(
                             source, platform, a)]
            if available:
                action = available[0]
        remaining = deadline_at - time.monotonic()
        if remaining < SEARCH_LAUNCH_FLOOR_SECONDS:
            # Barely-asked launch (next keyword at the deadline,
            # hedge at the cap): it cannot answer in time, and
            # its timeout counted as a search-health failure.
            return [], "abandoned"

        def call_background():
            # A promoted leader serves a waiting tap: its calls
            # take foreground priority (the worker pending
            # reserve included), not just a bypass of the
            # background cap. Re-read per call: promotion can
            # land between keywords.
            return background and not (
                entry and entry.get("promoted"))

        def mark_benched_if_exhausted():
            # Every spelling benched: the searcher as a whole is
            # out, this round. One spelling benched with the
            # other untried is NOT -- that spelling gets its
            # chance next round, and the platform keeps blocking
            # the absence proof until it has had it.
            if all(_search_unsupported_benched(source, platform, a)
                   for a in effective):
                benched_round.add((source["id"], platform))

        def note_error_bench(category):
            if _note_search_error(source, platform, category):
                benched_round.add((source["id"], platform))

        async def attempt(act):
            # yield_wait=False: the background yield wait ate
            # the keyword budget before the search was asked.
            # Search is one call per platform and background
            # searches are globally capped below, so it takes
            # its own priority instead of yielding; the worker
            # pending reserve still protects playback slots.
            # The call timeout is capped well under the identity
            # deadline (SEARCH_CALL_TIMEOUT_SECONDS): one hung
            # searcher must not eat the whole 6s.
            started = time.monotonic()
            try:
                return await pool.call(
                    source, platform, act,
                    {"keyword": keyword, "page": 1, "limit": 20},
                    timeout=min(deadline_at - started,
                                SEARCH_CALL_TIMEOUT_SECONDS),
                    background=call_background(), yield_wait=False)
            except LXError as exc:
                # Every LXError lands in the log with its
                # category: error=2 on a miss line used to say
                # nothing about which source, which spelling, or
                # why, so dead searchers were invisible.
                category = _search_error_category(exc)
                log.log(
                    logging.INFO if category in (
                        "busy", "empty", "maintenance")
                    else logging.WARNING,
                    "identity search error source=%s platform=%s "
                    "action=%s ms=%d category=%s reason=%s",
                    source.get("name"), platform, act,
                    int((time.monotonic() - started) * 1000),
                    category, str(exc)[:160])
                raise

        answered_action = action
        try:
            reply = await attempt(action)
        except LXError as exc:
            # Identity search counts toward SEARCH health (a
            # source whose search always dies should not keep
            # winning first-wave search slots), never toward
            # the musicUrl streak, and busy refusals never
            # asked it at all.
            category = _search_error_category(exc)
            if category == "maintenance":
                # Declared downtime: bench the source, count
                # nothing against search health, and report a
                # non-verdict like busy.
                _note_maintenance(source, exc)
                return [], "busy"
            if category == "busy":
                return [], "busy"
            if category == "empty":
                # Answered, no such song in this catalog (see
                # _SEARCH_EMPTY_RE): counts toward the absence
                # proof, clears benches like any answer, and is
                # health-neutral exactly like an empty results
                # list. It used to error-bench the kw searchers
                # and block the negative cache.
                _clear_search_error(source, platform)
                _clear_search_slow(source, platform)
                _clear_search_unsupported(source, platform, action)
                return [], "answered"
            if category == "unsupported":
                # Bench this SPELLING only. Some scripts declare
                # search but only answer musicSearch.
                _note_search_unsupported(source, platform, action)
                if action == "search" and "musicSearch" in effective:
                    if deadline_at - time.monotonic() \
                            < SEARCH_LAUNCH_FLOOR_SECONDS:
                        # No time to try the other spelling: it
                        # stays un-benched and askable next round
                        # instead of the whole source benched for
                        # a spelling never tried.
                        note_search(source, False)
                        return [], "error"
                    try:
                        reply = await attempt("musicSearch")
                        answered_action = "musicSearch"
                    except LXError as retry_exc:
                        retry_category = _search_error_category(
                            retry_exc)
                        if retry_category == "maintenance":
                            _note_maintenance(source, retry_exc)
                            return [], "busy"
                        if retry_category == "busy":
                            return [], "busy"
                        if retry_category == "empty":
                            _clear_search_error(source, platform)
                            _clear_search_slow(source, platform)
                            _clear_search_unsupported(
                                source, platform, "musicSearch")
                            return [], "answered"
                        if retry_category == "unsupported":
                            _note_search_unsupported(
                                source, platform, "musicSearch")
                            mark_benched_if_exhausted()
                        else:
                            note_error_bench(retry_category)
                        note_search(source, False)
                        return [], "error"
                    except asyncio.CancelledError:
                        raise
                    except Exception as retry_exc:
                        log.warning("identity search failed source=%s "
                                    "platform=%s action=musicSearch: %s",
                                    source["name"], platform,
                                    type(retry_exc).__name__)
                        note_error_bench("error")
                        note_search(source, False)
                        return [], "error"
                else:
                    mark_benched_if_exhausted()
                    note_search(source, False)
                    return [], "error"
            else:
                # Timeout benches at once, repeated generic
                # errors bench short (background filter; the
                # bench floor/probe restore keeps it from
                # depleting the pool).
                note_error_bench(category)
                note_search(source, False)
                return [], "error"
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("identity search failed source=%s "
                        "platform=%s action=%s: %s", source["name"],
                        platform, action, type(exc).__name__)
            note_error_bench("error")
            note_search(source, False)
            return [], "error"
        if not isinstance(reply, dict) \
                or not isinstance(reply.get("results"), list):
            # A non-dict / non-list reply crashed the whole
            # identity search on .get, or counted as an answered
            # empty search toward the absence proof; it is this
            # searcher's error, nobody else's. Validated BEFORE
            # the bench clears below: garbage used to lift its
            # own error/slow/unsupported benches and reset the
            # error streak, so it could never be benched.
            note_error_bench("error")
            note_search(source, False)
            return [], "error"
        _clear_search_error(source, platform)
        # An answer inside the cap also lifts a slow bench and
        # the answering spelling's unsupported bench (a probed
        # searcher answering is exactly that proof; the other
        # spelling's fresh bench, if any, stays).
        _clear_search_slow(source, platform)
        _clear_search_unsupported(source, platform,
                                  answered_action)
        hits = []
        results = reply.get("results")
        for hit in results:
            if not isinstance(hit, dict):
                continue
            song_id = _hit_id(platform, hit)
            if not song_id:
                continue
            hits.append({
                "platform": platform,
                "id": song_id,
                "name": str(hit.get("name") or ""),
                "singer": str(hit.get("singer") or ""),
                "duration_ms": _hit_duration_ms(hit),
                "extra": {
                    "hash": str(hit.get("hash") or ""),
                    "albumAudioId": str(hit.get("albumAudioId") or ""),
                    "strMediaMid": str(hit.get("strMediaMid") or ""),
                    "songId": str(hit.get("songId") or ""),
                },
            })
        if hits:
            # Answered with results: healthy. An empty answer
            # is neutral (the song may simply not be there).
            note_search(source, True)
        return hits, "answered"

    want_title = _normalized(_title_core_raw(req.title))
    # qs first (owner decision 2026-12-27): the catalog is Qishui
    # itself, so a qs hit needs no cross-platform identity match.
    platform_pref = {p: i for i, p in enumerate(["qs", "tx", "kg", "kw", "wy", "mg"])}
    # Prefer the platform whose musicUrl sources are healthiest right
    # now (production: kw wins while tx was preferred on paper, so a
    # tx pick raced dead sources first); static order breaks ties.
    platform_health = {}
    for source in sources:
        caps = capabilities.get(source["id"]) or {}
        for platform, declared in caps.items():
            if "musicUrl" in (declared or {}).get("actions", []):
                score = _health_score(
                    source["id"], source.get("script_hash")) + \
                    _winner_bonus(source["id"], platform,
                                  source.get("script_hash"))
                if score > platform_health.get(platform, -10 ** 9):
                    platform_health[platform] = score

    def sort_key(hit):
        artist_ok = _artist_matches(req.artists, hit["singer"])
        duration_gap = (abs(hit["duration_ms"] - req.duration_ms)
                        if hit["duration_ms"] and req.duration_ms else 10 ** 9)
        # Duration agreement outranks platform health: an exact-
        # duration hit on a weaker platform is this recording,
        # a far-off hit on the healthiest platform may be a
        # different take by the same singer. Health decides
        # among duration-agreeing hits (the original reason for
        # the health term: tx picks raced dead sources).
        duration_tier = (0 if duration_gap <= 15000
                         else 1 if duration_gap >= 10 ** 9 else 2)
        # Raceable first: a platform no source declares musicUrl
        # on (platform_health has no entry) cannot race at all,
        # yet an exact-duration pick there used to beat a
        # raceable pick, build zero buckets, and fail the whole
        # identity phase -- then cache that pick for 24h.
        raceable = 0 if hit["platform"] in platform_health else 1
        # Unknown version claim / extra guest: a different take
        # until proven otherwise. It may still serve when it is
        # the only acceptable pick, but never outrank a clean
        # hit on platform health (dig round 6: the 热爱版 pick
        # beat the studio cut this way).
        suspect = 1 if (_unknown_version_claim(req, hit)
                        or _extra_guest_billing(req, hit)) else 0
        return (raceable, suspect, 0 if artist_ok else 1,
                duration_tier,
                -platform_health.get(hit["platform"], -10 ** 9),
                platform_pref.get(hit["platform"], 9), duration_gap)

    def is_exact(hit):
        return (_normalized(_title_core_raw(hit["name"])) == want_title
                and _version_tag(hit["name"]) == _version_tag(req.title)
                and _guest_billing_ok(req, hit))

    # Background concurrency cap: at most this many prefetch
    # identity searches run at once, however many prefetches
    # are in flight; foreground searches (and a background
    # search a foreground waiter promoted) bypass it. A search
    # that never got a slot inside its timeout is a busy miss,
    # never negative-cached; one that queued briefly gets its
    # deadline from slot acquisition (capped below), because
    # queue wait eating the search budget truncated searches
    # into abandoned misses that then retry-cooled-down.
    slot_counted = False
    if background:
        # Priority ticket: only the front of the (priority,
        # arrival) queue may take a freed slot. Polling the
        # counter alone let a search arriving in the 50ms
        # between a slot freeing and the queued search's next
        # poll steal it, repeatedly starving the queued search
        # to a busy miss; plain FIFO let head/upgrade searches
        # hold identity slots ahead of next-track searches
        # queued later (see _background_priority_var).
        _background_identity_seq += 1
        ticket = {"priority": _background_priority_var.get(),
                  "seq": _background_identity_seq,
                  "queued_at": time.monotonic()}
        _background_identity_queue.append(ticket)

        def queue_rank():
            now = time.monotonic()

            def effective(item):
                aged = now - item["queued_at"] \
                    >= BACKGROUND_IDENTITY_AGING_SECONDS
                return (max(PREFETCH_PRIORITY_NEXT,
                            item["priority"] - 1) if aged
                        else item["priority"], item["seq"])
            ordered = sorted(_background_identity_queue,
                             key=effective)
            return ordered.index(ticket)

        try:
            while not (entry and entry.get("promoted")) and not (
                    queue_rank()
                    < BACKGROUND_IDENTITY_CONCURRENCY
                    - _background_identity_active):
                remaining = deadline_at - time.monotonic()
                if remaining <= 0:
                    counts["busy"] += 1
                    # Through the shared writer: this busy miss
                    # escalates the same per-song cooldown as
                    # any other unproven miss instead of
                    # resetting it to a fixed 45s.
                    cooldown = _write_identity_retry_cooldown(
                        cache_key)
                    log.info("identity miss title=%s platforms=%s "
                             "background=%s ms=%d answered=%d busy=%d "
                             "error=%d abandoned=%d "
                             "reason=background-queue "
                             "retry_cooldown=%ds",
                             req.title[:64], ",".join(platforms),
                             background,
                             int((time.monotonic() - search_started)
                                 * 1000),
                             counts["answered"], counts["busy"],
                             counts["error"], counts["abandoned"],
                             cooldown)
                    return None
                await asyncio.sleep(min(0.05, remaining))
            if not (entry and entry.get("promoted")):
                _background_identity_active += 1
                slot_counted = True
            # Deadline from slot acquisition, not from queueing:
            # the wait was our scheduling, not the searchers'
            # latency. Capped at start+timeout+2s so the pick
            # still lands with race budget left inside the 12s
            # background total; followers waiting on this leader
            # see the same extended deadline.
            deadline_at = min(
                time.monotonic() + timeout,
                search_started + timeout + 2.0)
            if entry is not None:
                entry["deadline"] = deadline_at
        finally:
            if ticket in _background_identity_queue:
                _background_identity_queue.remove(ticket)
    try:
        return await _identity_keyword_search(
            req, searchers, deadline_at, background, one,
            is_exact, sort_key, counts, search_started,
            cache_key, platforms, benched_round,
            restored_keys=restored_keys,
            unsupported_keys=unsupported_keys, entry=entry)
    finally:
        if slot_counted:
            _background_identity_active -= 1


async def _identity_keyword_search(req, searchers, deadline_at,
                                   background, one, is_exact,
                                   sort_key, counts, search_started,
                                   cache_key, platforms,
                                   benched_round=None,
                                   restored_keys=(),
                                   unsupported_keys=(), entry=None):
    """Keyword rounds of one identity search (slot already held).

    Per keyword and platform only the healthiest searcher
    launches first. The second launches when the first
    errors/is busy, answers with no exact hit, or has not
    answered within the hedging window (foreground pace:
    FOREGROUND_SEARCHER_HEDGE_SECONDS, background:
    SEARCHER_HEDGE_SECONDS) -- and not at all
    once an ACCEPTABLE exact hit exists, so a confident pick
    never pays for the second call (an exact-title hit by the
    wrong singer used to suppress the hedge that held the
    right recording, then negative-cache the song). The
    keyword soft cap only cuts a
    keyword that already has an answer: with zero answers,
    cancelling and re-searching the next keyword on the same
    workers is strictly worse than waiting for the answer
    already in flight, so the wait extends to the deadline.
    Catalog absence is proven per keyword when every platform
    with a searcher answered at least once; only a search
    proving every keyword is negative-cached, so an abandoned
    hedge or a busy platform never masquerades as absence,
    and one abandoned straggler no longer blocks the cache
    when its platform already answered or was benched this
    search."""
    keywords = _identity_keywords(req)
    if benched_round is None:
        benched_round = set()

    def foreground_pace():
        # A tap, or a background leader a tap is waiting on
        # (promoted, re-read per check like call_background in
        # one()): the listener is waiting on this search, so it
        # hedges at the foreground window. Promotion is rented
        # by the waiters present, so a leader whose tap skipped
        # away falls back to the background pace.
        return not background or bool(
            entry and entry.get("promoted"))

    def hedge_seconds():
        return (FOREGROUND_SEARCHER_HEDGE_SECONDS
                if foreground_pace() else SEARCHER_HEDGE_SECONDS)

    search_platforms = {platform for _s, platform, _a, _e in searchers}
    platform_searchers = {}
    for source, platform, _a, _e in searchers:
        platform_searchers.setdefault(platform, set()).add(
            (source["id"], platform))
    # Platform-level slow clock: first launch per platform across
    # keyword rounds, and whether it EVER answered. A hedge
    # launched late and cut by the soft cap benches when its
    # platform has run a fair window without answering, even
    # though the hedge task itself only ran a sliver.
    platform_started_at = {}
    platform_answered_ever = set()
    # Searchers that errored or were abandoned under one keyword
    # are not relaunched under the next: an error is keyword-
    # independent (production error=2 per song was the same two
    # incapable searchers asked again per keyword), and a searcher
    # too slow to answer inside one keyword's cap is too slow for
    # the next one's identical cap -- relaunching only stacked
    # abandoned counts (abandoned=9 on one foreground miss) and
    # contended with the searcher that does answer. Busy is NOT
    # excluded: the worker reserve can clear between keywords.
    # Exclusion alone never proves absence: a platform leaves
    # the proof only when every searcher of it was benched this
    # search (benched_round, applied at the end).
    excluded = set()  # (source_id, platform)
    answered_by_keyword = []  # answered platforms per keyword round
    keyword_round_seconds = []  # wall time per keyword round
    skipped_keywords = 0  # trailing keywords never launched: less
    # than a search latency remained (KEYWORD_LAUNCH_FLOOR_SECONDS)
    duration_gated_exact = False  # exact hit rejected only by a
    # far-off duration: another duration of the same title/artist
    # (same cache key) could accept it, so absence is not proven
    # for the key and must not be negative-cached under it
    for keyword_index, keyword in enumerate(keywords):
        if time.monotonic() >= deadline_at:
            skipped_keywords = len(keywords) - keyword_index
            break
        if keyword_index and background \
                and not foreground_pace() \
                and len(searchers) <= SEARCH_MIN_SEARCHERS \
                and answered_by_keyword \
                and answered_by_keyword[-1] >= search_platforms \
                and keyword_round_seconds \
                and keyword_round_seconds[-1] \
                > BACKGROUND_IDENTITY_SLOW_ROUND_SECONDS:
            # Depleted pool, slow first round, every platform
            # already answered with no exact hit: the remaining
            # keyword variants re-ask the same 1-2 searchers
            # serially and held the prefetch slot for a 4.3s
            # miss (see BACKGROUND_IDENTITY_SLOW_ROUND_SECONDS).
            # Stop as an unproven miss (retry cooldown below,
            # never the negative cache: the unlaunched keywords
            # might have found it, and a tap searches them all).
            skipped_keywords = len(keywords) - keyword_index
            break
        if keyword_index and deadline_at - time.monotonic() \
                < KEYWORD_LAUNCH_FLOOR_SECONDS:
            # Launching this keyword cannot produce an answer in
            # time; it only counts abandoned, blocks the negative
            # cache, and holds the identity slot to the deadline.
            skipped_keywords = len(keywords) - keyword_index
            break
        keyword_started = time.monotonic()
        queues = {}
        for source, platform, action, effective in searchers:
            if (source["id"], platform) in excluded:
                continue
            queues.setdefault(platform, []).append(
                (source, action, effective))
        for platform, queue in queues.items():
            # Least-loaded healthy searcher first (health order
            # breaks ties; restored probes stay behind healthy
            # ones): concurrent searches all launching the same
            # healthiest kw searcher queued on one worker while
            # its hedge sat idle (see _search_active).
            queue.sort(key=lambda item: (
                (item[0]["id"], platform) in restored_keys,
                _search_active.get((item[0]["id"], platform), 0)))
        pending = {}      # task -> platform
        task_meta = {}    # task -> (source_id, platform)
        task_source = {}  # task -> source dict (slow bench)
        launched_at = {}  # task -> monotonic
        hits = []
        exact = []
        answered_platforms = set()
        keyword_answered = 0
        grace_end = None
        # The soft cap applies to the last keyword too once it
        # has an answer: it used to exempt the last keyword, so
        # a hedge/straggler of an already-answered platform held
        # the search to the full deadline (production foreground
        # miss ms=5966, abandoned=9). Zero-answer keywords still
        # extend to the deadline below -- the cap only cuts a
        # keyword that already has a verdict.
        soft_deadline = min(
            deadline_at, time.monotonic() + (
                BACKGROUND_KEYWORD_SOFT_CAP if background
                else IDENTITY_KEYWORD_SOFT_CAP))

        launched_keys = []

        def launch(platform):
            if not queues.get(platform):
                return False
            source, action, effective = queues[platform].pop(0)
            task = asyncio.create_task(
                one(source, platform, action, keyword, effective))
            pending[task] = platform
            task_meta[task] = (source["id"], platform)
            task_source[task] = source
            # Counted at launch, synchronously: counting inside
            # the task let every concurrent search build its
            # queue before any attempt ran, so all of them still
            # picked the same healthiest searcher. Released in
            # the keyword finally below.
            active_key = (source["id"], platform)
            _search_active[active_key] = \
                _search_active.get(active_key, 0) + 1
            launched_keys.append(active_key)
            launched_at[task] = time.monotonic()
            platform_started_at.setdefault(
                platform, launched_at[task])
            return True

        def has_acceptable_exact():
            return any(_identity_acceptable(req, h) for h in exact)

        def cap_end():
            end = deadline_at
            if keyword_answered:
                end = min(end, soft_deadline)
            if grace_end is not None:
                end = min(end, grace_end)
            return end

        def hedge_cap_end(now):
            # The window a hedge launched NOW would actually get:
            # the soft cap applies the moment ANY platform
            # answers, so before the soft deadline the hedge
            # must fit inside the PROSPECTIVE soft cap, not the
            # full deadline -- launching against the deadline
            # put hedges in flight that the first answer's soft
            # cap then cut unanswered. Past the soft deadline
            # with zero answers the keyword is exempt and the
            # deadline is the real cap.
            end = deadline_at
            if keyword_answered or now < soft_deadline:
                end = min(end, soft_deadline)
            if grace_end is not None:
                end = min(end, grace_end)
            return end

        def hedge_window_ok(at):
            # Would a hedge launched at `at` get its minimum
            # window? With an answer already in hand the armed
            # soft cap is the real cap (unchanged). With zero
            # answers the keyword is exempt from the soft cap,
            # but a BACKGROUND hedge still waits for the cap
            # itself: before it, the prospective cap would cut
            # the hedge the moment any platform answered, and a
            # prefetch batch must not pile hedges onto the same
            # workers early. A FOREGROUND-pace zero-answer hedge
            # instead extends the soft cap on launch (see
            # launch_hedges), so its window is measured against
            # the deadline -- without that, hedge 1.6 + min
            # window 1.6 > soft cap 2.5 held the timed hedge to
            # the 2.5s cap expiry exactly like the old 1.8s
            # window, and the first song waited out the hung
            # searcher plus a serial hedge answer.
            if not keyword_answered and (
                    foreground_pace() or at >= soft_deadline):
                return deadline_at - at \
                    >= HEDGE_MIN_WINDOW_SECONDS
            return hedge_cap_end(at) - at \
                >= HEDGE_MIN_WINDOW_SECONDS

        def hedge_due(now):
            """Platforms whose pending searcher has outwaited
            the hedging window with a second searcher queued."""
            if has_acceptable_exact():
                return []
            if not hedge_window_ok(now):
                # The hedge would be cancelled at the cap before
                # it could answer; launching it only burns a
                # worker slot and an abandoned count. (Zero
                # answers at the soft cap is the background
                # launch point: the keyword is exempt from the
                # cap and would otherwise wait out the first
                # searcher's whole 3.5s call timeout before the
                # hedge could launch.)
                return []
            return [platform for task, platform in pending.items()
                    if queues.get(platform)
                    and launched_at[task] + hedge_seconds() <= now]

        def launch_hedges(now):
            nonlocal soft_deadline
            launched = 0
            for platform in hedge_due(now):
                if launch(platform):
                    launched += 1
            if launched and not keyword_answered and (
                    now >= soft_deadline or foreground_pace()):
                # An answer landing after the hedge (the first
                # searcher finally answering empty) arms the
                # soft cap: already in the past for a cap-launched
                # hedge, and only a sliver past a foreground hedge
                # launched at 1.6s of the 2.5s cap. Either way the
                # keyword would break and abandon the hedge it
                # just launched before it could answer. Extend
                # the cap to give the hedge its minimum window.
                soft_deadline = min(
                    deadline_at,
                    max(soft_deadline,
                        now + HEDGE_MIN_WINDOW_SECONDS))
            return launched

        for platform in list(queues):
            launch(platform)
        try:
            while pending:
                now = time.monotonic()
                wait_end = cap_end()
                if not keyword_answered and now < soft_deadline \
                        and deadline_at - soft_deadline \
                        >= HEDGE_MIN_WINDOW_SECONDS \
                        and not has_acceptable_exact() \
                        and any(queues.get(platform)
                                and launched_at[task]
                                + hedge_seconds()
                                <= soft_deadline
                                for task, platform
                                in pending.items()):
                    # Wake at the soft cap to launch the
                    # zero-answer hedge (see hedge_due): the
                    # cap itself does not end a zero-answer
                    # keyword, so nothing else wakes there.
                    wait_end = min(wait_end, soft_deadline)
                if not has_acceptable_exact():
                    for task, platform in pending.items():
                        if queues.get(platform):
                            due = launched_at[task] \
                                + hedge_seconds()
                            # Wake for a hedge only if it would
                            # actually launch then (its real
                            # window, see hedge_window_ok): waking
                            # for a hedge that cannot launch used
                            # to break the keyword and abandon
                            # every searcher still in flight.
                            if hedge_window_ok(due):
                                wait_end = min(wait_end, due)
                remaining = wait_end - now
                if remaining <= 0:
                    # A hedge falling due at the same instant a
                    # cap expires does not launch past the cap;
                    # a hedge that does not launch does not end
                    # the keyword while searchers still run
                    # inside the cap.
                    if now < deadline_at and (
                            not keyword_answered
                            or now < soft_deadline) and (
                            grace_end is None or now < grace_end):
                        launch_hedges(now)
                        if now < cap_end():
                            continue
                    break
                # A tap promoting this background leader
                # mid-keyword wakes the loop to re-pace the
                # hedge at the foreground window; without the
                # event it only took effect at the next
                # completion or the soft cap.
                promote_event = entry.get("promote_event") \
                    if entry else None
                promote_task = None
                wait_set = set(pending)
                if background and promote_event is not None \
                        and not promote_event.is_set():
                    promote_task = asyncio.create_task(
                        promote_event.wait())
                    wait_set.add(promote_task)
                try:
                    done, _pending = await asyncio.wait(
                        wait_set, timeout=remaining,
                        return_when=asyncio.FIRST_COMPLETED)
                finally:
                    if promote_task is not None \
                            and not promote_task.done():
                        promote_task.cancel()
                if promote_task is not None and promote_task in done:
                    done.discard(promote_task)
                    if not done:
                        continue
                if not done:
                    now = time.monotonic()
                    if now < deadline_at and (
                            not keyword_answered
                            or now < soft_deadline) and (
                            grace_end is None or now < grace_end):
                        launch_hedges(now)
                        if now < cap_end():
                            continue
                    break
                confident_found = False
                for task in done:
                    platform = pending.pop(task)
                    if task.cancelled():
                        task_hits, status = [], "abandoned"
                    elif task.exception() is not None:
                        task_hits, status = [], "error"
                    else:
                        task_hits, status = task.result()
                    counts[status] += 1
                    if status in ("error", "abandoned"):
                        excluded.add(task_meta[task])
                    hits.extend(task_hits)
                    if status == "answered":
                        keyword_answered += 1
                        answered_platforms.add(platform)
                        platform_answered_ever.add(platform)
                    exact = [h for h in hits if is_exact(h)]
                    if any(_identity_confident(req, h) for h in exact):
                        # Do not break: the rest of this wait
                        # batch already answered, and its hits
                        # (possibly a better platform/duration)
                        # were dropped while its searchers were
                        # counted abandoned in the finally below.
                        confident_found = True
                        continue
                    # Second searcher for this platform: the
                    # first failed, or answered without an
                    # acceptable exact hit. An acceptable exact
                    # suppresses it (the grace below waits only
                    # on searchers already running); a wrong-
                    # singer exact must not. Nor does a hedge
                    # launch into a cap window too short for it to
                    # answer: the first searcher answering at
                    # ~1.4s left the hedge ~1.1s of the 2.5s soft
                    # cap, so it was abandoned every keyword
                    # without ever answering (production
                    # 2026-12-20). Skipping it loses nothing it
                    # was delivering and stops the contention.
                    if not confident_found \
                            and not has_acceptable_exact() \
                            and queues.get(platform) and (
                                hedge_cap_end(time.monotonic())
                                - time.monotonic()
                                >= HEDGE_MIN_WINDOW_SECONDS) and (
                                status != "answered"
                                or not any(
                                    is_exact(h)
                                    and _identity_acceptable(req, h)
                                    for h in task_hits)):
                        launch(platform)
                if confident_found:
                    break
                if pending and keyword_answered and all(
                        task_meta[task] in unsupported_keys
                        for task in pending) and not any(
                        (source["id"], platform)
                        not in unsupported_keys
                        for platform, queue in queues.items()
                        for source, _a, _e in queue):
                    # Every healthy (and every capable restored)
                    # searcher has given its verdict; only
                    # unsupported probes -- proven unable to
                    # search at all -- are still out. Waiting
                    # out the soft cap
                    # for them held each keyword ~1.1s past the
                    # healthy answer in production (kw answered
                    # ~1.4s, cap 2.5s, identity miss median
                    # ~5.5s over two keywords) and blocked the
                    # absence proof. The finally below counts
                    # them abandoned and drops their platforms
                    # from the proof -- they were benched before
                    # the search, an unanswered probe does not
                    # un-prove that.
                    break
                if has_acceptable_exact() and grace_end is None:
                    # Acceptable exact but unconfirmed: give
                    # stragglers a short grace, not the full
                    # timeout. (An unacceptable exact gets no
                    # grace: it would cut the hedge just
                    # launched for it.)
                    grace_end = time.monotonic() + HIGHER_TIER_GRACE
        finally:
            if pending:
                # Classify by what actually happened: a task
                # that already answered in the same wait batch
                # as the confident pick was counted abandoned.
                still_pending = []
                for task in pending:
                    if task.done() and not task.cancelled():
                        if task.exception() is not None:
                            counts["error"] += 1
                            excluded.add(task_meta[task])
                        else:
                            task_hits, status = task.result()
                            counts[status] += 1
                            # A task that completed after the wait
                            # batch was taken (its completion raced
                            # the confident break) already answered:
                            # its hits and its platform's answer
                            # count exactly like a batch member's,
                            # or a better-platform pick in hand was
                            # dropped for the first confident one
                            # and the absence proof lost a platform
                            # that did answer.
                            hits.extend(task_hits)
                            if status == "answered":
                                answered_platforms.add(pending[task])
                                platform_answered_ever.add(
                                    pending[task])
                            if status in ("error", "abandoned"):
                                excluded.add(task_meta[task])
                    else:
                        still_pending.append(task)
                now = time.monotonic()
                for task in still_pending:
                    counts["abandoned"] += 1
                    excluded.add(task_meta[task])
                    platform = pending[task]
                    # Two clocks, two verdicts. The PLATFORM
                    # clock decides the absence proof: a platform
                    # that ran a fair window without ever
                    # answering leaves this round's proof
                    # (benched_round), so a proven miss still
                    # negative-caches now. The TASK clock decides
                    # the bench: only a searcher that itself ran
                    # a fair window unanswered is slow-benched.
                    # A hedge launched late (first searcher
                    # errored/answered-empty) and cut by the soft
                    # cap after a sliver was set up to be cut by
                    # us -- benching it 600s for a window it
                    # never got depleted the pool to one
                    # searcher. And a cut because an acceptable
                    # exact hit already landed (grace/confident)
                    # benches nobody: we stopped waiting because
                    # we had the song, not because it was slow.
                    task_fair = now - launched_at[task] \
                        >= SEARCH_SLOW_FAIR_WINDOW_SECONDS
                    platform_fair = platform \
                        not in platform_answered_ever and \
                        now - platform_started_at.get(
                            platform, launched_at[task]) \
                        >= SEARCH_SLOW_FAIR_WINDOW_SECONDS
                    if task_meta[task] in unsupported_keys:
                        # An unsupported probe that never answered:
                        # its platform leaves the absence proof
                        # (it was benched before this search; the
                        # probe was a recovery chance, not a
                        # verdict the proof must wait for). No
                        # slow bench from this alone -- the
                        # fair-window rule below still decides.
                        benched_round.add(task_meta[task])
                    if background and (task_fair or platform_fair) \
                            and not has_acceptable_exact():
                        benched_round.add(task_meta[task])
                        if task_fair:
                            _note_search_slow(task_source[task],
                                              platform)
                _cancel_background(list(pending))
                pending.clear()
            for active_key in launched_keys:
                remaining_active = \
                    _search_active.get(active_key, 1) - 1
                if remaining_active > 0:
                    _search_active[active_key] = remaining_active
                else:
                    _search_active.pop(active_key, None)
        exact = [h for h in hits if is_exact(h)]
        answered_by_keyword.append(set(answered_platforms))
        keyword_round_seconds.append(
            time.monotonic() - keyword_started)
        for h in exact:
            if h["duration_ms"] and req.duration_ms and abs(
                    h["duration_ms"] - req.duration_ms) > 15000 \
                    and not (req.artists and h["singer"].strip()
                             and not _artist_matches(
                                 req.artists, h["singer"])):
                duration_gated_exact = True
        picks = [h for h in exact if _identity_acceptable(req, h)]
        if not picks:
            continue
        picks.sort(key=sort_key)
        pick = picks[0]
        _prune_identity_caches_locked()
        existing = _identity_cache.get(cache_key)
        if _identity_cacheable(req, pick):
            _identity_cache.pop(cache_key, None)
            while len(_identity_cache) >= CACHE_LIMIT:
                _identity_cache.pop(next(iter(_identity_cache)), None)
            _identity_cache[cache_key] = (
                time.monotonic() + 24 * 3600, pick)
            _schedule_identity_flush()
        elif existing is None or existing[1].get("_short"):
            # Acceptable for THIS request but not 24h-cacheable
            # (far-off duration / partial singer coverage): file
            # it briefly anyway. Prefetch paying the search and
            # the tap re-searching minutes later was the
            # production foreground miss; peek re-gates a short
            # pick against the filing duration and it is never
            # persisted, so it cannot poison a later take. A live
            # 24h pick under the key (usable for another
            # duration) is never displaced by a short one.
            _identity_cache.pop(cache_key, None)
            while len(_identity_cache) >= CACHE_LIMIT:
                _identity_cache.pop(next(iter(_identity_cache)), None)
            _identity_cache[cache_key] = (
                time.monotonic() + IDENTITY_SHORT_PICK_SECONDS,
                {**pick, "_short": True,
                 "_req_duration_ms": req.duration_ms})
        _identity_miss_cache.pop(cache_key, None)
        _clear_identity_retry(cache_key)
        # Singer/name in the line: a wrong-version pick was
        # invisible when only the platform was logged.
        log.info("identity pick title=%s platform=%s name=%s "
                 "singer=%s background=%s ms=%d answered=%d "
                 "busy=%d error=%d abandoned=%d",
                 req.title[:64], pick["platform"],
                 pick["name"][:64], pick["singer"][:64], background,
                 int((time.monotonic() - search_started) * 1000),
                 counts["answered"], counts["busy"],
                 counts["error"], counts["abandoned"])
        return pick
    # The alternate chain used to fail invisibly: search outcomes
    # produce no attempts and had no log line, so a cold switch
    # could not be told apart from "never searched".
    # Trailing keywords skipped for lack of launch window do not
    # block the cache when at least two keyword rounds were proven
    # (core+artist and core): the unlaunched full-title keyword
    # could not have answered anyway, and without this the same
    # miss re-paid a full search after every retry-cooldown. The
    # cache is background-only and short; a tap searches fresh.
    # A platform whose every searcher was benched THIS search
    # (slow/error/unsupported) leaves the absence proof in the
    # same search the bench lands -- retroactively for earlier
    # keywords too: a hedge benched under keyword 2 was never
    # going to answer keyword 1 for prefetch either, and
    # answered=1 abandoned=1 negative-caches now instead of
    # after a cooldown round re-proving it. Required must stay
    # non-empty: nobody answering at all proves nothing, that
    # search takes the retry-cooldown instead.
    required_platforms = {
        platform for platform in search_platforms
        if not platform_searchers[platform] <= benched_round}
    proven_keywords = sum(
        1 for answered in answered_by_keyword
        if required_platforms and answered >= required_platforms)
    negative_cached = bool(keywords) \
        and proven_keywords == len(keywords) - skipped_keywords \
        and (not skipped_keywords or proven_keywords >= 2) \
        and not duration_gated_exact
    cooldown = 0
    if negative_cached:
        _prune_identity_caches_locked()
        _identity_miss_cache.pop(cache_key, None)
        _clear_identity_retry(cache_key)
        while len(_identity_miss_cache) >= CACHE_LIMIT:
            _identity_miss_cache.pop(
                next(iter(_identity_miss_cache)), None)
        _identity_miss_cache[cache_key] = (
            time.monotonic() + IDENTITY_MISS_CACHE_SECONDS)
    elif not duration_gated_exact and (
            counts["busy"] or counts["error"]
            or counts["abandoned"] or skipped_keywords):
        # Absence not proven (busy/error/abandoned, or a
        # duration-gated exact another take could accept):
        # never the negative cache, but prefetch still backs
        # off briefly instead of storming the same searchers
        # on every batch. A tap ignores the cooldown.
        cooldown = _write_identity_retry_cooldown(cache_key)
    log.info("identity miss title=%s platforms=%s background=%s ms=%d "
             "answered=%d busy=%d error=%d abandoned=%d "
             "negative_cached=%s retry_cooldown=%ds",
             req.title[:64], ",".join(platforms), background,
             int((time.monotonic() - search_started) * 1000),
             counts["answered"], counts["busy"], counts["error"],
             counts["abandoned"], negative_cached, cooldown)
    return None

async def warm_sources():
    """Pre-spawn enabled source workers at startup (best effort)."""
    _load_health()
    _load_identity_cache()
    # Bench too: it loaded lazily on the first candidate /
    # identity check, so the first tap after a deploy paid
    # the file read+parse on the event loop (and raced with
    # the table already restored here).
    _load_bench()
    song_cache.warm_index()  # NAS listdir (~2s) off the first tap
    try:
        sources = await asyncio.get_running_loop().run_in_executor(
            EXECUTOR, _load_sources)
    except Exception:
        log.warning("warm sources: load failed", exc_info=True)
        return
    async def warm(source):
        try:
            await pool.worker_for(source)
            return True
        except Exception as exc:
            log.warning("warm source failed name=%s: %s",
                        source["name"], exc)
            return False
    results = await asyncio.gather(
        *(warm(s) for s in sources), return_exceptions=True)
    log.info("warm sources ready=%d of %d",
             sum(1 for r in results if r is True), len(sources))


# --- endpoint ------------------------------------------------------------------

_sources_cache = {"stamp": None, "rows": [], "seq": 0}
_sources_cache_lock = threading.Lock()
_sources_load_seq = 0


def _load_sources():
    """Enabled sources with full script text. Every cold resolve
    used to re-read every script (up to 5MB each) from SQLite and
    the race then re-hashed them on the event loop. A cheap stamp
    query (id/updated_at/script length, no script text) validates
    the cached rows; hashes are precomputed here, in the executor
    thread, once per actual change."""
    global _sources_load_seq
    with _sources_cache_lock:
        _sources_load_seq += 1
        seq = _sources_load_seq
    with SessionLocal() as db:
        # Name/version/capabilities ride the stamp too: a rename
        # or a re-probe that only rewrote capabilities (same
        # script, same updated_at second) used to validate the
        # stale rows, so races kept the old name and the old
        # declared tiers until some other edit moved the stamp.
        stamp = tuple(db.execute(
            select(AudioSource.id, AudioSource.updated_at,
                   func.length(AudioSource.script),
                   AudioSource.name, AudioSource.version,
                   func.length(AudioSource.capabilities))
            .where(AudioSource.enabled.is_(True))
            .order_by(AudioSource.id)).all())
        with _sources_cache_lock:
            if _sources_cache["stamp"] == stamp:
                return _sources_cache["rows"]
        rows = db.scalars(select(AudioSource)
                          .where(AudioSource.enabled.is_(True))
                          .order_by(AudioSource.id)).all()
        loaded = [{
            "id": row.id, "name": row.name, "version": row.version or "",
            "script": row.script,
            "script_hash": hashlib.sha256(
                row.script.encode("utf-8")).hexdigest(),
            "capabilities": audio_sources.decode_capabilities(row.capabilities),
        } for row in rows]
        with _sources_cache_lock:
            # A loader that started before an admin edit but
            # finished after a fresher loader must not overwrite
            # the fresher cache with its stale stamp+rows (the
            # next resolve would then race a disabled/replaced
            # script from cache). It still returns its own rows:
            # that resolve began before the edit.
            if seq >= _sources_cache["seq"]:
                _sources_cache["stamp"] = stamp
                _sources_cache["rows"] = loaded
                _sources_cache["seq"] = seq
        return loaded


def _record_logs(user_id, req, attempts, winner_attempt, resolve_ms):
    entries = []
    if winner_attempt is not None:
        entries.append(winner_attempt)
    # The batch cap is 20 rows. Taking the first 19 attempts let
    # one source's many tier/platform failures fill the batch and
    # silently drop another source's only failure, biasing its
    # health record upward. Keep one attempt per source first
    # (completion order), then the rest.
    room = 19 if winner_attempt else 20
    seen_sources = set()
    first_per_source, rest = [], []
    for attempt in attempts:
        key = (attempt.get("source_id"), attempt.get("source_name"))
        if key in seen_sources:
            rest.append(attempt)
        else:
            seen_sources.add(key)
            first_per_source.append(attempt)
    entries.extend((first_per_source + rest)[:room])
    if not entries:
        entries = [{
            "source_name": "全部音源", "source_id": None, "platform": "",
            "quality": "", "result": "fail", "reason": "无可用结果",
            "duration_ms": None,
        }]
    # Truncate/clamp every field to the log schema and validate
    # entries one by one: a joined artist list over 512 chars (or
    # any single malformed entry) used to fail the whole batch's
    # validation and silently drop every log row for the play.
    items = []
    for entry in entries:
        duration = entry["duration_ms"]
        item = {
            "title": (req.title or "未知歌曲")[:512],
            "artist": "、".join(req.artists)[:512],
            "platform": str(entry["platform"] or "")[:32],
            "source_name": (str(entry["source_name"] or "音源"))[:200],
            "source_managed_id": entry["source_id"]
            if isinstance(entry["source_id"], int)
            and entry["source_id"] >= 1 else None,
            "result": "success" if entry["result"] == "success" else "fail",
            "reason": _clean_reason(entry["reason"]) if entry["reason"] else "",
            "quality": str(entry["quality"] or "")[:32],
            "duration_ms": min(duration, 120000)
            if isinstance(duration, int) and duration >= 0 else None,
            "resolve_ms": min(max(resolve_ms, 0), 120000)
            if isinstance(resolve_ms, int) else None,
        }
        try:
            items.append(playback_logs.PlaybackLogEntry(**item))
        except ValidationError:
            continue  # one bad entry never drops the batch
    if len(items) < len(entries):
        _warn_persist("playback-log",
                      f"dropped {len(entries) - len(items)} of "
                      f"{len(entries)} log entries for "
                      f"{req.title[:64]}")
    if not items:
        return
    batch = playback_logs.PlaybackLogBatch(items=items)
    with SessionLocal() as db:
        playback_logs.record(db, user_id, batch)


@router.post("/v1/me/resolve")
async def resolve_track(req: ResolveRequest, user=Depends(current_user)):
    if not runtime.allowed(("resolve", user.id), 60):
        raise HTTPException(429, "操作频繁，请稍后再试", headers={
            "Retry-After": str(runtime.retry_after(
                ("resolve", user.id), 60))})
    # purpose=prefetch is the client's cache-fill download: it must
    # run background on the workers too. It used to only silence the
    # log, so client pre-downloads counted as foreground, held every
    # head source at _fg_calls == 4, and starved the server-side
    # prefetch identity search behind them.
    status, body = await _resolve_track(
        req, user.id, log=req.purpose != "prefetch",
        background=req.purpose == "prefetch")
    if status != 200:
        return JSONResponse(body, status_code=status)
    body.pop("hit_kind", None)
    return body


_lookup_slots = threading.BoundedSemaphore(8)
# Dedicated pool, not the shared EXECUTOR: a lookup abandoned at
# its 0.8s cap keeps its thread until the NAS stat returns, and
# those stuck threads used to occupy probe/unwrap/lx.request
# slots too. Waiters for a lookup slot also park here, not on
# the shared pool. 24 threads: 8 slot holders + queued waiters
# that drop themselves at their deadline (see _lookup_file_sync).
_lookup_executor = ThreadPoolExecutor(
    max_workers=24, thread_name_prefix="file-lookup")
_lookup_inflight = {}        # (digest, quality) -> (Task, deadline)


def _lookup_file_sync(digest, quality, deadline,
                      skip_nas_better=False):
    # A hung NAS mount leaves lookup threads stuck in stat;
    # cap how many may pile up inside song_cache.lookup. Waiting
    # for a slot is bounded by the caller's deadline: the old
    # non-blocking acquire turned every lookup into an instant
    # false miss once 8 abandoned lookups held the slots, even
    # when a slot freed 50ms later (production 2026-12-20
    # lookup-slots). A queued lookup whose deadline passes while
    # waiting drops without touching the NAS at all, so backlog
    # cannot cascade into fresh slow touches.
    wait = deadline - time.monotonic()
    if wait <= 0 or not _lookup_slots.acquire(timeout=wait):
        # A false miss, not a real one: say so, or a hung NAS
        # mount looks exactly like an empty cache.
        _warn_persist("lookup-slots",
                      f"file lookup slots exhausted digest={digest} "
                      f"quality={quality}, treating as miss")
        return None
    try:
        if time.monotonic() >= deadline:
            return None
        if skip_nas_better:
            return song_cache.lookup(
                digest, quality, skip_nas_better=True)
        return song_cache.lookup(digest, quality)
    finally:
        _lookup_slots.release()


async def _lookup_file(digest, quality, deadline=None,
                       _retried=False, skip_nas_better=False):
    """song_cache.lookup off the event loop, time-capped: it stats
    directories, and the NAS archive is a slow relay -- a hung
    mount used to stall every request on the loop. On timeout
    the caller races sources instead; the abandoned thread
    finishing late only touches LRU/pull-back bookkeeping.

    deadline bounds this call inside the caller's whole
    multi-digest budget (FILE_LOOKUP_BUDGET_SECONDS); without it
    each digest paid its own LOOKUP_TIMEOUT serially. Concurrent
    lookups of the same digest+quality (prefetch batch, the tap,
    _already_cached) single-flight onto one NAS touch instead of
    each taking a slot."""
    timeout = LOOKUP_TIMEOUT
    if deadline is not None:
        timeout = min(timeout, deadline - time.monotonic())
    if timeout <= 0.02:
        return None
    # skip_nas_better in the key: a proven-absent caller joining
    # a full lookup is fine, but a full caller joining a skipped
    # one would miss the archive's better tier.
    key = (digest, quality, skip_nas_better)
    existing = _lookup_inflight.get(key)
    task = existing[0] if existing else None
    leader_deadline = existing[1] if existing else None
    joined = task is not None and not task.done()
    if not joined:
        leader_deadline = time.monotonic() + timeout

        async def leader(deadline_at=leader_deadline):
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(
                _lookup_executor, _lookup_file_sync, digest, quality,
                deadline_at, skip_nas_better)

        task = asyncio.create_task(leader())
        _lookup_inflight[key] = (task, leader_deadline)

        def _forget(done, key=key, task=task):
            current = _lookup_inflight.get(key)
            if current is not None and current[0] is task:
                _lookup_inflight.pop(key, None)
            if not done.cancelled():
                done.exception()  # silence unretrieved if all left

        task.add_done_callback(_forget)
    started = time.monotonic()
    try:
        # Shield: one caller timing out (or being cancelled by a
        # skip) must not cancel the shared lookup for the others.
        result = await asyncio.wait_for(asyncio.shield(task), timeout)
        if result is None and joined and not _retried \
                and deadline is not None \
                and leader_deadline is not None \
                and deadline > leader_deadline + 0.05 \
                and time.monotonic() >= leader_deadline - 0.05 \
                and deadline - time.monotonic() > 0.05:
            # The leader's shorter deadline dropped this lookup
            # (slot wait / NAS stat) before ours: its false miss
            # is not ours. One fresh lookup inside our budget.
            # The drop returns at ~leader_deadline; a leader that
            # answered None well before its deadline made a genuine
            # miss, and retrying it only re-paid the local index +
            # NAS stat in front of the follower's race (a tap that
            # joined a prefetch lookup waited a whole second lookup
            # on every genuine miss).
            return await _lookup_file(
                digest, quality, deadline=deadline, _retried=True,
                skip_nas_better=skip_nas_better)
        return result
    except asyncio.TimeoutError:
        _warn_persist("lookup-timeout",
                      f"file lookup exceeded {timeout:.2f}s "
                      f"digest={digest} quality={quality} "
                      f"elapsed_ms={int((time.monotonic() - started) * 1000)}, "
                      "treating as miss")
        return None
    except Exception:
        log.warning("file lookup failed digest=%s", digest,
                    exc_info=True)
        return None


UPGRADE_SCHEDULE_DELAY_SECONDS = 10.0  # upgrade race starts this
                                # long after scheduling: it only
                                # benefits a future play, and firing
                                # at once contended with the next
                                # foreground resolves on the same
                                # workers (test_resolve SSRF sibling
                                # candidate starved past the win)
UPGRADE_CONCURRENCY = 2         # upgrade races in flight at once.
                                # They bypass the prefetch gate (no
                                # slot held), so without a cap a
                                # batch of low-tier wins spawned up
                                # to PREFETCH_QUEUE_LIMIT of them,
                                # each taking a background identity
                                # slot (cap 3, FIFO) ahead of the
                                # next-track prefetches and holding
                                # it through a 20s budget. Refused
                                # schedules stamp no spell, so the
                                # next play/hit re-asks.


def _below_desired(req, token):
    """Token settles below what the request wants upgraded:
    auto wants lossless (128k/320k are below), an explicit tier
    wants itself."""
    if token not in TOKEN_ORDER:
        return False
    if req.quality == "auto":
        return token in ("128k", "320k")
    return TOKEN_ORDER.index(token) < TOKEN_ORDER.index(req.quality)


# Attempt reasons that prove nothing about a higher tier existing.
# Probe timeout/network/unverified verdicts reach attempt rows
# under their message text (an unreachable higher-tier loser),
# not under 验活未确认 -- those rows read as definitive
# failures and burned the long spell on a candidate the
# server simply could not confirm.
_INCONCLUSIVE_REASONS = ("音源繁忙", "验活未确认", "高档等待超时",
                         "超时未响应", "音源请求超时",
                         "后端无响应（超时）", "网络错误",
                         "音源维护中", "认歌未确认",
                         "地址域名不存在",
                         "无法确认音频大小，疑似试听/占位音频")


def _upgrade_inconclusive(req, body):
    """An upgrade race landed below desired without proving the
    higher tier absent: no higher-tier attempt row at all (the
    raced platform declares no flac), or any higher-tier row is
    a non-verdict (cut/busy/unconfirmed/timeout)."""
    won = body.get("quality")
    if won not in TOKEN_ORDER:
        return True
    order = AUTO_ORDER if req.quality == "auto" else \
        list(reversed(TOKEN_ORDER))
    higher = [a for a in body.get("attempts") or []
              if a.get("quality") in order
              and order.index(a["quality"]) < order.index(won)
              and a.get("result") != "success"]
    if not higher:
        return True
    # 后端错误（HTTP 403/429/5xx）: the higher-tier address
    # existed but its CDN refused/throttled/errored this once;
    # that proves nothing about the tier existing, yet it read
    # as a definitive failure and burned the long spell.
    # (404/410 carry 播放地址已失效 instead and stay definitive.)
    return any(a.get("reason") in _INCONCLUSIVE_REASONS
               or str(a.get("reason") or "").startswith("后端错误")
               or "维护" in str(a.get("reason") or "")
               for a in higher)


def _upgrade_digest(req):
    """The one digest upgrade spells are keyed by (dig round 7).

    Callers used to pass the duration-bucketed _song_digest, so
    the same recording queued with duration metadata in another
    bucket (or none, or under a fallback identity) earned a
    fresh spell per spelling and re-raced inside the 6h window
    the first spelling had proven. The no-duration digest is
    the alias identity every variant shares."""
    return _song_digest(req, include_duration=False)


def _upgrade_spell_until(req):
    """Monotonic expiry of this song's upgrade spell, or 0.

    Restores persisted spells first (see the bench snapshot):
    a restart used to forget every proven-absent spell, so the
    first rewarm batch after a deploy re-raced every 320k-only
    song in the queue."""
    _load_bench()
    digest = _upgrade_digest(req)
    if digest in _upgrade_inflight:
        return time.monotonic() + UPGRADE_RETRY_SECONDS
    last = _upgrade_attempts.get(digest)
    if last is None:
        return 0.0
    attempt, spell = last if isinstance(last, tuple) \
        else (last, UPGRADE_RETRY_SECONDS)
    return attempt + spell


def _upgrade_spell_active(req):
    return _upgrade_spell_until(req) > time.monotonic()


def _note_upgrade_attempt(digest, spell):
    """Record an upgrade attempt as most-recently-used.

    Plain assignment keeps the ORIGINAL insertion position, so
    a digest re-attempted after its spell expired still sat at
    the eviction head: the next new digest at the cap evicted
    it and forgot the spell it had just earned, re-racing the
    same song at once. Persisted with the bench snapshot so a
    restart does not clear proven spells (dig round 7)."""
    _upgrade_attempts.pop(digest, None)
    while len(_upgrade_attempts) >= CACHE_LIMIT:
        _upgrade_attempts.pop(next(iter(_upgrade_attempts)), None)
    _upgrade_attempts[digest] = (time.monotonic(), spell)
    _schedule_bench_flush()


def _schedule_upgrade(req, user_id, digest,
                      retry_seconds=UPGRADE_RETRY_SECONDS,
                      delay_seconds=UPGRADE_SCHEDULE_DELAY_SECONDS):
    """Background re-race for an auto request whose only cached
    file is 128k (or 320k, on a longer spell): this play streams
    the file now, a better tier lands in the cache for the next
    play. Throttled per song so a song that only exists at the
    low tier is not re-raced every play, and bounded with the
    prefetch queue."""
    # One spell per recording, whatever digest spelling the
    # caller computed (see _upgrade_digest).
    digest = _upgrade_digest(req)
    _load_bench()
    now = time.monotonic()
    if digest in _upgrade_inflight:
        return False
    last = _upgrade_attempts.get(digest)
    if last is not None:
        last_attempt, last_spell = last if isinstance(last, tuple) \
            else (last, UPGRADE_RETRY_SECONDS)
        # The recorded spell is authoritative: it reflects what
        # the last upgrade race actually proved (a 320k attempt
        # records the long spell, an inconclusive one records
        # the short retry below). Taking max() with the caller's
        # spell let a later 320k file-hit caller re-impose 6h on
        # an inconclusive race that had earned a 15-minute retry.
        if now - last_attempt < last_spell:
            return False
    if len(_upgrade_inflight) >= UPGRADE_CONCURRENCY:
        return False
    if len(_upgrade_inflight) + len(_prefetch_inflight) \
            >= PREFETCH_QUEUE_LIMIT:
        return False
    _note_upgrade_attempt(digest, retry_seconds)
    _upgrade_inflight.add(digest)

    async def run():
        # Lowest background priority: an upgrade search/race
        # must never take an identity slot ahead of queued
        # next-track prefetch (see _background_priority_var).
        _background_priority_var.set(PREFETCH_PRIORITY_UPGRADE)
        try:
            if delay_seconds:
                await asyncio.sleep(delay_seconds)
            status, body = await _resolve_track(
                req, user_id, log=False, background=True,
                upgrade=True)
            if status != 200:
                # Attempted is not upgraded: a failed upgrade used
                # to burn the full 30-minute throttle, so every
                # re-prefetch in that spell reported the song warm
                # at 128k and never re-raced. Retry in 5 minutes.
                _note_upgrade_attempt(digest, 300)
                log.info("upgrade race failed title=%s status=%d",
                         req.title[:64], status)
            elif _below_desired(req, body.get("quality")):
                # Landed low again. That only earns the long spell
                # when every higher-tier candidate definitively
                # failed; grace-cut / busy / unconfirmed / timeout
                # rows -- or no higher-tier row at all (the identity
                # platform declares no flac) -- prove nothing about
                # flac existing, yet used to burn 6h at 320k.
                if _upgrade_inconclusive(req, body):
                    _note_upgrade_attempt(
                        digest, UPGRADE_INCONCLUSIVE_RETRY_SECONDS)
                    log.info("upgrade landed %s inconclusive, "
                             "retry in %ds title=%s",
                             body.get("quality"),
                             UPGRADE_INCONCLUSIVE_RETRY_SECONDS,
                             req.title[:64])
                else:
                    log.info("upgrade landed %s, higher tier "
                             "proven absent title=%s",
                             body.get("quality"), req.title[:64])
        except Exception:
            # Same as a failed status: an exception proved
            # nothing about the higher tier, so it must not burn
            # the caller's full spell (up to 6h at 320k).
            _note_upgrade_attempt(digest, 300)
            log.warning("upgrade race failed title=%s",
                        req.title[:64], exc_info=True)
        finally:
            _upgrade_inflight.discard(digest)

    _spawn(run())
    return True


def _dedupe_key(req, upgrade=False):
    # No duration bucket: the same recording queued with
    # duration metadata 1s apart across a 15s bucket boundary
    # used to run two full races side by side (prefetch and tap
    # contending on the same workers), exactly what dedupe
    # exists to prevent. Title core + version + artist already
    # identify the take for a concurrent merge; the caches
    # keep their duration checks on hits.
    #
    # Quality is bucketed, not literal: catalog warm runs auto
    # and the client's next-track prefetch runs explicit flac
    # for the same song, and the two keys ran the whole race
    # twice. Auto's desired tier IS flac, so they merge.
    # Explicit low tiers (320k/128k) and flac24bit keep their
    # own keys -- an auto race must not swallow a request that
    # asked for a different ceiling. A foreground explicit
    # flac follower that inherits an auto leader's flac24bit
    # body is guarded in _resolve_track (above-ceiling).
    #
    # A carried qs ID identifies the recording by itself: the
    # warm item's artist metadata may be empty (identity then
    # fell back to the carried ID) while the client's carries
    # the artist, and title version tags can differ between
    # the two spellings of one catalog entry -- both forked
    # the key for one recording. Non-qs requests keep the
    # title/artist identity, so same-title different-artist
    # takes still never merge.
    carried = _carried_ids(req)
    if carried.get("qs"):
        identity = f"qs:{carried['qs']}"
    else:
        identity = _identity_key(req, include_duration=False)
    quality = "flac" if req.quality in ("auto", "flac") \
        else req.quality
    return f"{identity}|{quality}|{'u' if upgrade else ''}"


async def _resolve_track(req, user_id, log=True, background=False,
                         upgrade=False):
    """Inflight dedupe around the resolve pipeline: concurrent
    resolves of the same song at the same tier (server prefetch,
    the client's cache-fill download, and the tap itself) merge
    into ONE race instead of each re-asking every source seconds
    apart -- production logs showed the same song resolved twice
    back to back, the second paying the full race again while
    contending with the first on the same workers. Followers wait
    for the leader's result; cancelling a follower (a skip) never
    cancels the shared race, which still fills the caches. Logging
    is per caller: a play that joined a prefetch leader still
    writes its playback log, the prefetch leader writes none."""
    started = time.monotonic()
    key = _dedupe_key(req, upgrade)
    entry = _inflight.get(key)
    leader = entry is None
    if entry is None:
        task = asyncio.create_task(
            _resolve_track_inner(req, user_id, background, upgrade))
        entry = (task, background, started, _carried_ids(req))
        _inflight[key] = entry
        _inflight_durations[key] = req.duration_ms

        def _forget(done, key=key, entry=entry):
            if _inflight.get(key) is entry:
                _inflight.pop(key, None)
                _inflight_durations.pop(key, None)
            if not done.cancelled():
                done.exception()  # silence unretrieved if all skipped
        task.add_done_callback(_forget)
    task, leader_background, leader_started = entry[:3]
    leader_duration = _inflight_durations.get(key, 0)
    own_task = None
    own_raced = False  # this caller already ran its own race
    leader_failed = False  # leader raised / was cancelled
    status, body = None, None

    async def await_leader(timeout):
        """Leader result, None on timeout, 404 on leader failure.

        A leader exception used to propagate into every follower
        (and the leader's own caller) as a 500, and a cancelled
        leader cancelled its followers through the shield even
        though they never asked to stop. The follower instead
        falls into the fresh-race path below; the leader caller
        gets a graceful 404. Caller cancellation still raises.
        """
        nonlocal leader_failed
        try:
            return await asyncio.wait_for(
                asyncio.shield(task), timeout)
        except asyncio.TimeoutError:
            return None
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            leader_failed = True
            return 404, {"detail": "全部音源都没有返回可播地址",
                         "attempts": []}
        except Exception:
            leader_failed = True
            logger.warning("resolve leader failed title=%s",
                           req.title[:64], exc_info=True)
            return 404, {"detail": "全部音源都没有返回可播地址",
                         "attempts": []}

    async def own_inner(**kwargs):
        try:
            return await _resolve_track_inner(
                req, user_id, background, upgrade, **kwargs)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("resolve own race failed title=%s",
                           req.title[:64], exc_info=True)
            return 404, {"detail": "全部音源都没有返回可播地址",
                         "attempts": []}
    def register_own_race(budget_seconds):
        """Spawn this follower's own race AND register it as
        the dedupe entry, or join the own race another
        follower already registered.

        Own races used to be invisible to dedupe: two taps
        joining one background leader each spawned their own
        full race after the grace (three races for one song
        on the same workers), and two followers of a losing
        leader each ran a fresh race. The first own race now
        replaces the entry (the old leader's forget callback
        identity-checks and cannot pop it); later followers
        join it instead of spawning another."""
        current = _inflight.get(key)
        if current is not None and current is not entry \
                and not current[0].done() \
                and not current[0].cancelling() \
                and not current[1]:
            _own_race_waiters[current[0]] = \
                _own_race_waiters.get(current[0], 0) + 1
            return current[0], False
        task = asyncio.create_task(own_inner(
            budget_seconds=budget_seconds))
        own_entry = (task, background, time.monotonic(),
                     _carried_ids(req))
        _inflight[key] = own_entry
        _inflight_durations[key] = req.duration_ms

        def _forget_own(done, key=key, own_entry=own_entry):
            if _inflight.get(key) is own_entry:
                _inflight.pop(key, None)
                _inflight_durations.pop(key, None)
            if not done.cancelled():
                done.exception()
        task.add_done_callback(_forget_own)
        _own_race_waiters[task] = 1
        return task, True

    def release_own_race(own):
        remaining_waiters = _own_race_waiters.get(own, 1) - 1
        if remaining_waiters > 0:
            _own_race_waiters[own] = remaining_waiters
        else:
            _own_race_waiters.pop(own, None)
        return remaining_waiters

    if not leader and leader_duration and req.duration_ms \
            and abs(leader_duration - req.duration_ms) > 15000:
        # Same title/artist/version, far-off duration: a
        # different take that happens to share the dedupe key
        # (which carries no duration, for bucket-boundary
        # jitter). Serving the leader's result unchecked played
        # the wrong take; race our own resolve instead. The
        # caches inside still gate on duration.
        leader_background = background
        own_raced = True
        status, body = await own_inner()
    elif leader_background and not background and not task.done():
        # A tap joining a prefetch leader: give the leader a
        # grace measured from ITS start, then race our own
        # resolve alongside instead of waiting out the leader's
        # whole (longer, background) losing budget and only then
        # racing -- production 我把思念托付给雪 resolve_ms=10456.
        # The follower's own deadline (started + TOTAL_BUDGET)
        # bounds the whole wait; the leader still fills caches.
        grace = leader_started + LEADER_GRACE_SECONDS \
            - time.monotonic()
        if grace > 0:
            result = await await_leader(grace)
            if result is not None:
                status, body = result
        if status is None and not task.done():
            remaining = started + TOTAL_BUDGET - time.monotonic()
            own_task, _own_registered = register_own_race(
                max(0.5, remaining))
            pending = {task, own_task}
            deadline = started + TOTAL_BUDGET
            try:
                while pending and status != 200:
                    wait = deadline - time.monotonic()
                    if wait <= 0:
                        break
                    done, pending = await asyncio.wait(
                        pending, timeout=wait,
                        return_when=asyncio.FIRST_COMPLETED)
                    if not done:
                        break
                    for finished in done:
                        if finished.cancelled() \
                                or finished.exception() is not None:
                            continue
                        result_status, result_body = finished.result()
                        if result_status == 200:
                            status, body = result_status, result_body
                            break
                        if status is None:
                            status, body = result_status, result_body
            finally:
                # Only the last waiter may cancel the shared
                # own race: cancelling it when the first
                # follower's deadline expired (or the leader
                # won for it) failed a later follower still
                # waiting on it inside its own budget, and
                # own_task being set then blocked its fresh
                # race too.
                _own_waiters_left = release_own_race(own_task)
            if own_task in pending and _own_waiters_left <= 0:
                _cancel_background([own_task])
            if status is None:
                status, body = 404, {
                    "detail": "全部音源都没有返回可播地址",
                    "attempts": []}
    else:
        # Bounded wait, aligned with the leader's own budget
        # plus bookkeeping slack: a hung leader (a phase that
        # never returns) used to hang every follower -- and the
        # leader's own caller -- forever, past any client
        # timeout. The leader itself is never cancelled; it may
        # still finish and fill the caches for the next tap.
        leader_budget = BACKGROUND_TOTAL_BUDGET \
            if leader_background else TOTAL_BUDGET
        wait = leader_started + leader_budget \
            + LEADER_WAIT_SLACK_SECONDS - time.monotonic()
        # Joining a registered own race directly (it replaced
        # the dedupe entry): count as a waiter, or the follower
        # that registered it cancels it out from under us at
        # ITS deadline (see release_own_race).
        _own_waiter = task in _own_race_waiters
        if _own_waiter:
            _own_race_waiters[task] += 1
        try:
            result = await await_leader(max(0.0, wait))
        finally:
            if _own_waiter:
                release_own_race(task)
        if result is None:
            status, body = 404, {
                "detail": "全部音源都没有返回可播地址",
                "attempts": []}
        else:
            status, body = result
    if status != 200 and not background and own_task is None \
            and not own_raced:
        # A tap that joined a losing leader (background leader
        # starved by foreground races, or a foreground leader
        # joined late in its budget) inherited that losing race
        # and used to fail with it instead of racing its own.
        # Foreground gets one fresh race of its own, capped to
        # the follower's remaining budget so the client timeout
        # is honoured; the caches the leader filled still count.
        remaining = started + TOTAL_BUDGET - time.monotonic()
        # Carried IDs the leader never raced (the dedupe key
        # carries none): a follower holding a tx ID joining a
        # qs leader inherited its failure even though its own
        # carried race was never run.
        leader_carried = entry[3] if len(entry) > 3 else {}
        carried_unraced = any(
            leader_carried.get(platform) != song_id
            for platform, song_id in _carried_ids(req).items())
        if remaining > 1.0 and ((leader_failed and not leader)
                                or leader_background
                                or started - leader_started > 1.0
                                or (not leader and not own_raced
                                    and carried_unraced)):
            own_task, _registered = register_own_race(remaining)
            try:
                status, body = await asyncio.wait_for(
                    asyncio.shield(own_task), remaining)
            except asyncio.TimeoutError:
                status, body = 404, {
                    "detail": "全部音源都没有返回可播地址",
                    "attempts": []}
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
                status, body = 404, {
                    "detail": "全部音源都没有返回可播地址",
                    "attempts": []}
            finally:
                release_own_race(own_task)
    if status is None:
        # Leader finished in the gap between the grace check and
        # the own-race branch without a result being collected.
        status, body = 404, {
            "detail": "全部音源都没有返回可播地址", "attempts": []}
    if status == 200 and not background and not leader \
            and not own_raced and req.quality != "auto" \
            and body.get("quality") in TOKEN_ORDER \
            and TOKEN_ORDER.index(body["quality"]) \
            > TOKEN_ORDER.index(req.quality):
        # Auto and explicit flac share a dedupe bucket now: an
        # auto leader can land flac24bit, above an explicit
        # flac follower's ceiling (its own race and the caches
        # never serve above the asked tier). Race our own
        # resolve inside the remaining budget; only if that
        # fails is the above-ceiling body served rather than
        # no playback at all.
        remaining = started + TOTAL_BUDGET - time.monotonic()
        if remaining > 0.5:
            own_task, _registered = register_own_race(remaining)
            try:
                own_status, own_body = await asyncio.wait_for(
                    asyncio.shield(own_task), remaining)
            except asyncio.TimeoutError:
                own_status, own_body = None, None
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
                own_status, own_body = None, None
            finally:
                release_own_race(own_task)
            if own_status == 200:
                status, body = own_status, own_body
    if not background and status == 200:
        # Closest proxy for "now playing": keep this song's
        # queued whole-song download alive when the next
        # prefetch batch cancels stale queued downloads.
        # Move-to-end on refresh: plain assignment kept the
        # first-play position, so the song playing NOW could be
        # the cap eviction victim and lose its stale-download
        # protection to the next prefetch batch.
        for digest in (_song_digest(req),
                       _song_digest(req, include_duration=False)):
            _foreground_digests.pop(digest, None)
            _foreground_digests[digest] = time.monotonic()
        while len(_foreground_digests) > CACHE_LIMIT:
            _foreground_digests.pop(
                next(iter(_foreground_digests)), None)
    body = {**body, "attempts": list(body.get("attempts") or []),
            "resolve_ms": int((time.monotonic() - started) * 1000)}
    if log:
        logger.info("resolve done title=%s status=%d ms=%d "
                 "hit_kind=%s leader_background=%s "
                 "winner_source=%s winner_platform=%s "
                 "winner_quality=%s",
                 req.title[:64], status,
                 body["resolve_ms"],
                 body.get("hit_kind") or "cold",
                 leader_background,
                 body.get("source_name") or "",
                 body.get("platform") or "",
                 body.get("quality") or "")
        attempts = body["attempts"]
        winner = attempts[-1] if status == 200 and attempts else None
        # Fire-and-forget: the playable address must not wait on a
        # SQLite write+prune (a locked DB waits out the busy
        # timeout) or on executor queueing behind dead forwards.
        async def _log_later():
            await asyncio.get_running_loop().run_in_executor(
                EXECUTOR, _record_logs, user_id, req,
                attempts[:-1] if winner else attempts, winner,
                body["resolve_ms"])

        log_task = asyncio.create_task(_log_later())
        _spawned.add(log_task)

        def _log_done(task, title=req.title):
            _spawned.discard(task)
            if not task.cancelled() and task.exception() is not None:
                # Logging never fails playback, but a dead log path
                # must not be silent either.
                logger.warning("playback log failed title=%s",
                               title[:64], exc_info=task.exception())

        log_task.add_done_callback(_log_done)
    return status, body


def _cache_task_result(task, label, req):
    """Result of a file/resolved cache task, or None on failure:
    a cache-side bug used to propagate out of .result() and 500
    the whole resolve instead of falling through to the race
    that exists exactly for a cache miss."""
    if task.cancelled():
        return None
    exc = task.exception()
    if exc is not None:
        log.warning("%s cache check failed title=%s: %s",
                    label, req.title[:64], type(exc).__name__)
        return None
    return task.result()


async def _await_cache_task(task, label, req):
    try:
        return await task
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.warning("%s cache check failed title=%s: %s",
                    label, req.title[:64], type(exc).__name__)
        return None


async def _resolve_track_inner(req, user_id, background=False,
                               upgrade=False, budget_seconds=None):
    """(status, body) resolve pipeline shared by playback and
    prefetch. Prefetch runs background=True (its source calls yield
    to foreground playback on busy workers) but still records
    source health and fills both caches. Playback logging lives in
    the dedupe wrapper, per caller."""
    _load_health()
    started = time.monotonic()
    budget = (UPGRADE_TOTAL_BUDGET if upgrade
              else BACKGROUND_TOTAL_BUDGET if background
              else TOTAL_BUDGET)
    if budget_seconds is not None:
        # Follower-capped race (joined a slow leader): never
        # exceed the caller's remaining budget.
        budget = min(budget, max(0.5, budget_seconds))
    budget_end = started + budget
    attempts = []

    def elapsed_ms():
        return int((time.monotonic() - started) * 1000)

    async def finish(outcome, cached=False, entry=None,
                     file_info=None):
        candidate, url, confirmed, ms = outcome

        def guard(label, fn, default=None):
            # Every side effect below (download queue, upgrade
            # schedule, winner boost, address store, confirm
            # spawn) is cache/bookkeeping work for a FUTURE play:
            # an exception in any of them used to propagate out
            # of finish and turn an address already in hand into
            # a 404 for this play. Log and serve the address;
            # the next hit re-ensures whatever was skipped.
            try:
                return fn()
            except Exception:
                log.warning("finish %s failed title=%s", label,
                            req.title[:64], exc_info=True)
                return default
        # Whole-song file cache in the background (local disk, then
        # NAS sync); this play keeps the upstream address. Also on a
        # resolved-address hit: that used to skip the download, so a
        # prefetch whose file download failed (or never ran) stayed
        # address-only forever -- every later prefetch reported it
        # cached and every tap streamed from the upstream CDN
        # (production 2026-12-19: 执子之手/天地龙鳞 prefetch done
        # 200, no file ever landed). schedule_download dedupes
        # in-flight downloads, refuses our own signed stream URL
        # (the file-hit case), and backs off after a failure, so
        # re-asking here is cheap.
        # A fresh race that only managed a low tier used to
        # download that file and wait for a LATER play to notice
        # the low file and schedule a tier-upgrade race (320k:
        # 6-hour spell) -- production 2026-12-19 风度 landed
        # 320k 7.1MB first, then the upgrade flac 45.9MB at
        # 2.0MB/s, the low bytes pure waste and its download
        # contending with the flac one. Schedule the upgrade
        # now, while the identity pick is warm, and skip the
        # low-tier download when it is accepted: if the upgrade
        # wins low again its finish downloads that tier, and if
        # it fails outright the resolved-address hit on the next
        # play re-ensures the low download. Throttled by the
        # same per-song spell as the low-file-hit path.
        # Fresh races skip the low download when the upgrade is
        # accepted (above). A cached low-tier ADDRESS hit also
        # schedules the upgrade -- it used not to, so when the
        # fresh-win schedule had been refused (spell/queue) or
        # the low download kept failing, every tap/prefetch hit
        # the warm 320k address, reported satisfied, and no
        # upgrade race ever ran again. The low-file-hit path
        # (source id None) already schedules its own. A cached
        # hit still re-ensures its download either way: the file
        # may be exactly what never landed.
        below_desired = (
            not upgrade
            and candidate.source["id"] is not None
            # An unconfirmed cached hit already has its confirm
            # re-probe running; scheduling an upgrade race beside
            # it duplicates the source calls. Once confirmed, the
            # next hit schedules the upgrade.
            and (not cached or confirmed)
            and _below_desired(req, candidate.token))
        upgrade_scheduled = below_desired and guard(
            "upgrade-schedule",
            lambda: _schedule_upgrade(
                req, user_id, _song_digest(req),
                retry_seconds=UPGRADE_RETRY_SECONDS
                if candidate.token == "128k"
                else UPGRADE_RETRY_SECONDS_320K),
            default=False)
        # Unconfirmed low-tier address hit while an upgrade
        # race for this song is already running: downloading
        # the low bytes duplicates work the upgrade will
        # supersede (and contends with its download). Skip;
        # if the upgrade fails, a later confirmed hit
        # re-ensures the low download.
        unconfirmed_low_upgrade_running = (
            cached and not confirmed and not upgrade
            and candidate.source["id"] is not None
            and _below_desired(req, candidate.token)
            and _upgrade_digest(req) in _upgrade_inflight)
        if upgrade_scheduled and not cached:
            log.info("low-tier win %s: upgrade race scheduled, "
                     "low download skipped title=%s",
                     candidate.token, req.title[:64])
        elif unconfirmed_low_upgrade_running:
            log.info("unconfirmed low-tier hit %s: upgrade "
                     "running, low download skipped title=%s",
                     candidate.token, req.title[:64])
        else:
            guard("schedule-download", lambda:
                  song_cache.schedule_download(
                url, _song_digest(req), candidate.platform,
                str(candidate.info.get("songmid") or
                    candidate.info.get("id") or "song"),
                candidate.token, req.title, "、".join(req.artists),
                req.duration_ms, candidate.source["name"],
                # A tier-upgrade file only benefits a future play
                # (a playable low-tier copy exists); it queues
                # behind tap/prefetch downloads for the next
                # switch.
                # Three download classes (dig round 5):
                # upgrade < head preheat < next window, and
                # inside the window queue order (position)
                # decides, not resolve-finish order. A
                # foreground tap is the playing song: next.
                priority=(
                    song_cache.DOWNLOAD_PRIORITY_UPGRADE
                    if upgrade
                    else song_cache.DOWNLOAD_PRIORITY_HEAD
                    + min(_prefetch_position_var.get(), 20) * 0.1
                    if background and _background_priority_var.get()
                    >= PREFETCH_PRIORITY_HEAD
                    else song_cache.DOWNLOAD_PRIORITY_NEXT
                    + (min(_prefetch_position_var.get(), 20) * 0.1
                       if background else 0)),
                # Every whole-song download is background
                # relative to playback -- the address in hand
                # already plays, the file serves a switch or
                # replay -- so tap, prefetch, head and upgrade
                # downloads alike are rate-limited in aggregate
                # (and segment-capped) to yield the pipe to the
                # foreground stream instead of stuttering it
                # with running flac24bit transfers
                # (song_cache.BACKGROUND_DOWNLOAD_RATE_BYTES).
                background=True))
        if confirmed and candidate.source["id"] is not None \
                and not candidate.undeclared \
                and candidate.claimed_token == candidate.token:
            # Winner boost only for a CONFIRMED winner, and only
            # on the platform it won on. An undeclared-tier win
            # is not health-accounted (see _tokens), and neither
            # is a demoted fake-tier win: the boost would jump
            # it back into the first wave of the tier it fakes.
            guard("last-winner", lambda: _set_last_winner(
                candidate.source["id"], candidate.platform))
        if not cached and confirmed \
                and candidate.source["id"] is not None:
            # Store ONLY under the won tier. The old dual-key store
            # also filed the entry under the requested quality, so
            # an auto (or explicit flac) resolve that only managed
            # 128k poisoned that key: later auto/flac requests were
            # served the cached 128k and never re-raced for better.
            # Auto still reuses a won flac/320k via _resolved_probe_keys,
            # and an explicit tier reuses a won tier at or below it.
            # _store_resolved also files the no-duration-bucket alias
            # key (same won tier), never the requested quality.
            guard("store-resolved", lambda: _store_resolved(
                req, candidate, url, confirmed=True))
        if not confirmed and not cached \
                and candidate.source["id"] is not None:
            # The probe timed out, so this address used to go
            # uncached and the next tap re-raced the whole field --
            # production prefetch winners often land here (slow
            # CDN probe, playable address). Cache it at once with
            # a short TTL so the tap is a hit, and re-probe in the
            # background with a longer budget: confirmation
            # upgrades it to the full TTL, failure evicts it.
            # Playback never waits for either.
            stored = guard("store-unconfirmed", lambda:
                           _store_resolved(req, candidate, url,
                                           confirmed=False))
            if stored is not None:
                guard("confirm-spawn", lambda: _spawn(
                    _confirm_unconfirmed(req, candidate, url,
                                         stored)))
        if not confirmed and cached and entry is not None \
                and candidate.source["id"] is not None:
            # Prefetch/tap hit on an unconfirmed entry: continue
            # the confirmation (deduped on the entry) instead of
            # treating the hit as settled. The download above is
            # likewise re-ensured on every such hit.
            guard("confirm-spawn", lambda: _spawn(
                _confirm_unconfirmed(req, candidate, url, entry)))
        winner_attempt = candidate.attempt(
            "success",
            "验活未确认" if not confirmed
            else "缓存命中" if cached else "", ms)
        resolve_ms = elapsed_ms()
        # Hit classification for the resolve/prefetch logs:
        # file (local/NAS bytes, source id None), address
        # (resolved-address cache), cold (raced sources).
        # Without it hit-rate questions needed ms archaeology.
        # Internal only: the route strips it from the reply.
        hit_kind = ("cold" if not cached
                    else "file" if candidate.source["id"] is None
                    else "address")
        return {
            "hit_kind": hit_kind,
            # Measured facts (dig rounds 4-5): file hit from
            # disk, cold/address hit from the probe verdict's
            # total + content_type. The client could not tell
            # a 7MB 320k file from a 40MB flac24bit one before
            # downloading/streaming. Unknown stays null/"".
            "size_bytes": (int(file_info["size"])
                           if file_info
                           and isinstance(file_info.get("size"), int)
                           and file_info["size"] > 0
                           else candidate.size_bytes),
            "ext": (str(file_info.get("ext") or "")
                    if file_info and file_info.get("ext")
                    else candidate.ext),
            "url": url,
            "source_name": candidate.source["name"],
            "source_id": candidate.source["id"],
            "platform": candidate.platform,
            "quality": candidate.token,
            "resolve_ms": resolve_ms,
            "attempts": attempts + [winner_attempt],
        }

    # File cache first: a heard song streams from local disk (or the
    # NAS archive, pulled back to local in the background) with no
    # source race at all. The file digests and the resolved-address
    # cache are checked concurrently with each other: serially, a
    # slow NAS lookup (capped, but still) plus a re-probe sat in
    # front of every tap that prefetch had already warmed.
    digest = _song_digest(req)
    no_duration = _song_digest(req, include_duration=False)
    legacy = _legacy_song_digest(req)

    async def file_hit():
        # Primary (duration-bucketed) identity first, then the
        # no-duration-bucket alias, then the legacy digest: the
        # same recording queued with duration metadata in another
        # 15s bucket (or none) used to miss a file already on
        # disk and re-race every source. A hit under any digest
        # is alias-migrated to the primary and no-duration
        # digests, so later variants hit directly.
        # Sequential, not gathered: _lookup_file slots are capped
        # (a hung NAS mount must not pile up threads), and three
        # parallel lookups per resolve would starve concurrent
        # taps/prefetches into false misses. A desired-tier
        # primary hit costs exactly one lookup; a below-desired
        # hit keeps checking fallback digests, because a low-tier
        # primary alias must not shadow a better file filed
        # under a fallback identity.
        def desired(quality):
            if req.quality == "auto":
                # flac24bit on disk is desired too (dig
                # round 8): hunting fallback digests for a
                # flac copy paid NAS stats per tap/rewarm
                # for a size preference, not a quality gain.
                return quality in ("flac", "flac24bit")
            return quality == req.quality

        def better(quality, incumbent):
            if req.quality == "auto":
                return AUTO_ORDER.index(quality) < \
                    AUTO_ORDER.index(incumbent)
            return TOKEN_ORDER.index(quality) > \
                TOKEN_ORDER.index(incumbent)

        best = None        # (hit, item)
        # One budget for every digest: a slow archive spends it
        # on the primary digest and the fallbacks miss fast into
        # the race, instead of each burning its own 0.8s cap.
        lookup_deadline = time.monotonic() + (
            BACKGROUND_FILE_LOOKUP_BUDGET_SECONDS if background
            else FILE_LOOKUP_BUDGET_SECONDS)
        # Proven-absent spell: skip the NAS better-pick stat
        # behind a local low-tier hit (see _already_cached).
        spell_active = _upgrade_spell_active(req)
        for item in dict.fromkeys(
                (digest, no_duration,
                 *_fallback_song_digests(req), legacy)):
            hit = await _lookup_file(
                item, req.quality, deadline=lookup_deadline,
                **({"skip_nas_better": True}
                   if spell_active else {}))
            if hit is None:
                continue
            if item != digest and not await asyncio.get_running_loop(
            ).run_in_executor(EXECUTOR, _file_duration_matches,
                              hit[0], req):
                # Fallback identity ignores the duration bucket, so
                # a genuinely different take (far-off duration in
                # the file's sidecar) must not be served for this
                # request; bucket-boundary jitter still hits.
                continue
            if best is None or better(hit[0]["quality"],
                                      best[0][0]["quality"]):
                best = (hit, item)
            if desired(best[0][0]["quality"]):
                break
        if best is None:
            return None
        hit, item = best
        for target in (digest, no_duration):
            if item != target:
                try:
                    song_cache.schedule_alias(hit[0], target)
                except Exception:
                    # Aliasing never fails playback, but a
                    # broken alias path means every variant
                    # identity re-misses forever: log it.
                    log.warning("alias schedule failed title=%s",
                                req.title[:64], exc_info=True)
        return hit

    file_task = asyncio.create_task(file_hit())
    # An upgrade race must reach the sources (and the file download
    # in finish); a resolved-cache hit would end it without
    # upgrading the cached file.
    resolved_task = None if upgrade else asyncio.create_task(
        _resolved_cache_hit(req, background=background))
    # Race the two caches instead of awaiting the file lookups
    # first: a warm resolved address must not wait out three capped
    # NAS lookups (production: 2401ms for a prefetched song). The
    # file still wins when it answers within FILE_HIT_GRACE of the
    # address; past that the address serves now and finish()
    # re-ensures the file download, while the abandoned lookup
    # finishes (and alias-migrates) in the background.
    hit = None
    cached_outcome = None
    if resolved_task is None:
        hit = await _await_cache_task(file_task, "file", req)
    else:
        done, _pending = await asyncio.wait(
            {file_task, resolved_task},
            return_when=asyncio.FIRST_COMPLETED)
        if file_task in done:
            hit = _cache_task_result(file_task, "file", req)
            if hit is None:
                cached_outcome = await _await_cache_task(
                    resolved_task, "resolved", req)
        else:
            cached_outcome = _cache_task_result(
                    resolved_task, "resolved", req)
            if cached_outcome is None:
                hit = await _await_cache_task(file_task, "file", req)
            else:
                # Confirmed desired-tier address: only a short
                # grace for the file to beat it (see
                # FILE_HIT_GRACE_DESIRED).
                token = cached_outcome[0].token
                desired = (token in ("flac", "flac24bit")
                           if req.quality == "auto"
                           else token == req.quality)
                grace = (FILE_HIT_GRACE_DESIRED
                         if not background and cached_outcome[2]
                         and desired else FILE_HIT_GRACE)
                done, _pending = await asyncio.wait(
                    {file_task}, timeout=grace)
                if file_task in done:
                    hit = _cache_task_result(file_task, "file", req)
                else:
                    file_task.add_done_callback(
                        lambda task: None if task.cancelled()
                        else task.exception())
    low_hit = None
    if hit is not None:
        info, _where = hit
        # A request whose only cached file is below the desired
        # tier used to be served that file forever, never
        # re-racing for a better tier. That was fixed for auto
        # (128k/320k file, lossless preferred) but an explicit
        # flac request stayed pinned to a 320k file the same
        # way: the explicit tier is a ceiling, not a promise to
        # settle below it. Serve the low file now (no playback
        # delay) but trigger a throttled background upgrade
        # race -- a longer spell for 320k/flac; the upgrade run
        # itself skips the low file and races fresh. A better
        # resolved address, when one is already warm, beats the
        # low file outright.
        below_desired = (
            info["quality"] in ("128k", "320k")
            if req.quality == "auto"
            else TOKEN_ORDER.index(info["quality"])
            < TOKEN_ORDER.index(req.quality))
        if below_desired:
            if upgrade:
                hit = None
            else:
                _schedule_upgrade(
                    req, user_id, digest,
                    retry_seconds=UPGRADE_RETRY_SECONDS
                    if info["quality"] == "128k"
                    else UPGRADE_RETRY_SECONDS_320K)
                low_hit, hit = hit, None
    if hit is not None:
        info, _where = hit
        if resolved_task is not None:
            resolved_task.cancel()
        candidate = _Candidate(
            {"id": None, "name": "缓存"}, info["platform"],
            info["quality"], {"songmid": info["song_id"]})
        return 200, await finish(
            (candidate, song_cache.stream_url(info["filename"]),
             True, elapsed_ms()), cached=True, file_info=info)

    # 30-minute resolved cache: an address verified within
    # RESOLVED_FRESH_SECONDS (the prefetch-to-tap window) is served
    # as-is -- re-probing it seconds later only added an upstream
    # RTT to every warmed switch; older entries are re-probed.
    if cached_outcome is None and resolved_task is not None:
        if low_hit is None:
            cached_outcome = await _await_cache_task(
                resolved_task, "resolved", req)
        elif low_hit[0]["quality"] == "320k" \
                and req.quality == "auto" \
                and not _resolved_peek_better(req, "320k"):
            # 320k in hand is good playback for auto: do not hold
            # it for a resolved-address re-probe grace on every
            # play. A warm address already in hand
            # (cached_outcome set above) still beats it; the
            # upgrade race handles the rest in the background.
            # An explicit flac request asked for better than
            # 320k, so it takes the grace below instead -- as
            # does a warm better-than-320k address (peek above):
            # serving it also re-ensures its file download.
            resolved_task.cancel()
        else:
            # A playable low file is in hand; a warm better address
            # may still beat it, but its re-probe must not delay
            # playback past the grace.
            done, _pending = await asyncio.wait(
                {resolved_task}, timeout=FILE_HIT_GRACE)
            if resolved_task in done:
                cached_outcome = _cache_task_result(
                    resolved_task, "resolved", req)
            else:
                resolved_task.cancel()
    if cached_outcome is not None and low_hit is not None:
        # A warm address beats the low file only when it is
        # actually better: any cached outcome used to win, so a
        # 128k address (explicit request) or a 320k address
        # beside a 320k file downgraded playback to an upstream
        # stream when a confirmed local file was in hand.
        order = AUTO_ORDER if req.quality == "auto" \
            else list(reversed(TOKEN_ORDER))
        cached_token = cached_outcome[0].token
        file_token = low_hit[0]["quality"]
        if cached_token not in order or file_token not in order \
                or order.index(cached_token) \
                >= order.index(file_token):
            cached_outcome = None
    if cached_outcome is not None:
        candidate, url, confirmed, entry = cached_outcome
        return 200, await finish(
            (candidate, url, confirmed, elapsed_ms()),
            cached=True, entry=entry)
    if low_hit is not None:
        info, _where = low_hit
        candidate = _Candidate(
            {"id": None, "name": "缓存"}, info["platform"],
            info["quality"], {"songmid": info["song_id"]})
        return 200, await finish(
            (candidate, song_cache.stream_url(info["filename"]),
             True, elapsed_ms()), cached=True, file_info=info)

    loop = asyncio.get_running_loop()
    sources = await loop.run_in_executor(EXECUTOR, _load_sources)
    if not sources:
        return 404, {"detail": "没有可用的音源", "attempts": attempts,
                     "resolve_ms": elapsed_ms()}

    # Warm every worker in parallel; race with the subset ready inside
    # the load deadline, stragglers keep loading for the next resolve.
    async def warm(source):
        try:
            await pool.worker_for(source)
        except Exception as exc:
            # Load failure surfaces as that source's attempt; the
            # throttled warning keeps a permanently broken worker
            # visible even when another source wins every race.
            _warn_throttled(f"worker-warm:{source['id']}",
                            "worker warm failed name=%s: %s",
                            source["name"], exc)

    warm_tasks = [asyncio.create_task(warm(s)) for s in sources]
    # Only sources with no declared capabilities need a loaded worker
    # before buckets can be built; the rest load on first call while
    # ready sources already race, so waiting would just add latency.
    unknown = [t for t, s_ in zip(warm_tasks, sources)
               if not s_["capabilities"] and pool.peek(s_["id"]) is None]
    if unknown:
        await asyncio.wait(unknown, timeout=min(
            LOAD_DEADLINE, max(0.0, budget_end - time.monotonic())))
    capabilities = {}
    for source in sources:
        worker = pool.peek(source["id"])
        if worker is not None and worker.script_hash == source.get(
                "script_hash"):
            capabilities[source["id"]] = worker.capabilities
        elif source["capabilities"]:
            # Declared at import; the worker loads on first call.
            capabilities[source["id"]] = source["capabilities"]
        else:
            capabilities[source["id"]] = {}

    carried = _carried_ids(req)
    if carried:
        search_platforms = [p for p in ("tx", "kg", "kw") if p not in carried]
        identity_timeout = IDENTITY_FALLBACK_TIMEOUT
    else:
        search_platforms = ["wy", "tx", "kg", "kw"]
        identity_timeout = IDENTITY_TIMEOUT
    if background:
        # No listener is waiting on a prefetch: give the identity
        # search the long budget. Sharing the tap budget (0.7s delay
        # + 3s search, first keyword capped at 2s) meant a busy or
        # slow search abandoned the alternate platforms while the
        # carried race dragged on alone for seconds.
        identity_timeout = max(identity_timeout,
                               BACKGROUND_IDENTITY_TIMEOUT)

    # Only background/upgrade races override launch defaults;
    # passing them unconditionally would break build/race test
    # doubles with the historical signature for no gain.
    build_kwargs = {}
    # Bench-skipped higher-tier candidates (dig round 8):
    # collected only for upgrade races, where they decide
    # whether a low landing proved the higher tier absent.
    bucket_skips = []
    if background:
        build_kwargs["wave_delay"] = BACKGROUND_WAVE_DELAY
    if upgrade:
        build_kwargs["tier_delays"] = UPGRADE_TIER_LAUNCH_DELAYS
        build_kwargs["skipped"] = bucket_skips
    carried_buckets = (_build_buckets(
        req, sources, capabilities, carried, **build_kwargs)
        if carried else {})
    race_kwargs = ({"tier_grace": UPGRADE_HIGHER_TIER_GRACE,
                    "prefer_tier_over_confirmed": True,
                    "min_higher_exposure":
                        UPGRADE_MIN_HIGHER_EXPOSURE}
                   if upgrade else {})

    async def carried_phase():
        if not carried_buckets:
            return None
        return await _race_buckets(
            carried_buckets, req, budget_end, attempts,
            background=background, **race_kwargs)

    async def identity_phase():
        # When the carried platform has capable sources, give its
        # race a head start: identity-search calls on the same
        # workers contend with the playback race, and most carried
        # races confirm inside the delay, so the search never fires.
        # qs direct races FIRST (owner decision 2026-12-27): a
        # qs carried race gets the head start too -- foreground
        # and background prefetch, and even when the identity
        # pick is already cached (a cached pick's race starting
        # at once was exactly how a cross-platform flac beat the
        # qs 320k). Non-qs carried keeps the old rule (cached
        # pick = no search cost = no delay). Upgrade is exempt:
        # it exists to hunt the tier qs cannot deliver. qs
        # failing only costs this 0.3s before identity starts.
        if carried_buckets and not upgrade \
                and ("qs" in carried
                     or (not background
                         and _identity_cache_peek(
                             req, search_platforms) is None)):
            await asyncio.sleep(IDENTITY_PHASE_DELAY)
            if time.monotonic() >= budget_end:
                return None
        pick = await _search_identity(
            req, sources, capabilities, search_platforms, identity_timeout,
            background=background)
        if pick is None and upgrade and _identity_miss_until(
                req, search_platforms) <= time.monotonic():
            # Identity miss without a proven-absence negative
            # cache (busy/error/abandoned/cooldown/no
            # searchers): the alternate platforms were never
            # judged, so a low carried landing must not burn
            # the long upgrade spell (dig round 8).
            bucket_skips.append({
                "source_name": "认歌", "source_id": None,
                "platform": search_platforms[0]
                if search_platforms else "",
                "quality": "flac" if req.quality == "auto"
                else req.quality,
                "result": "fail", "reason": "认歌未确认",
                "duration_ms": 0})
        if pick is None or time.monotonic() >= budget_end:
            return None
        buckets = _build_buckets(
            req, sources, capabilities, {pick["platform"]: pick["id"]},
            extra_by_platform={pick["platform"]: pick["extra"]},
            **build_kwargs)
        if not buckets and not any(
                "musicUrl" in ((capabilities.get(source["id"]) or {})
                               .get(pick["platform"]) or {})
                .get("actions", [])
                for source in sources):
            # The pick's platform has a searcher but no source
            # that can race musicUrl on it: the pick can never
            # play, yet it was filed for 24h and the variant peek
            # handed it back to every later search, so platforms
            # that CAN race were never searched again. Evict it
            # and cool prefetch off briefly (a tap searches fresh
            # and the raceable platform wins the sort then).
            # Buckets empty for other reasons (explicit tier below
            # every declared token, fake-tier bench) keep the
            # pick: its platform is raceable, just not right now
            # at this tier.
            _evict_identity_pick(req, search_platforms, pick)
            _write_identity_retry_cooldown(
                _identity_cache_key(req, search_platforms))
            log.info("identity pick platform %s unraceable, "
                     "evicted title=%s",
                     pick["platform"], req.title[:64])
            return None
        # Own attempts list: the shared one also collects the
        # carried phase's failures concurrently, which would
        # pollute the all-busy check below.
        identity_attempts = []
        try:
            outcome = await _race_buckets(
                buckets, req, budget_end, identity_attempts,
                background=background, **race_kwargs)
        finally:
            attempts.extend(identity_attempts)
        if outcome is None and buckets:
            # Every candidate for this pick failed: the ID is
            # dead/rotted. Evict the cached pick so the next
            # resolve re-searches instead of re-racing the same
            # dead ID for 24h. A race where every candidate was
            # merely busy (never asked) proves nothing about
            # the pick and keeps it. Cancellation (sibling won)
            # never reaches here.
            if _identity_pick_proven_dead(identity_attempts):
                _evict_identity_pick(req, search_platforms, pick)
        if not upgrade or outcome is None \
                or not _below_desired(req, outcome[0].token) \
                or any(rank < outcome[0].rank for rank in buckets) \
                or any(rank < outcome[0].rank
                       for rank in carried_buckets):
            return outcome
        # Upgrade landed low and NO higher-tier candidate ever
        # raced: the identity pick's platform declares no flac
        # (the pick is chosen by title/duration, never by tier
        # capability, and is cached 24h, so every upgrade replayed
        # the same platform and landed the same 320k). Search the
        # remaining platforms once for a pick that can race a
        # higher tier. Upgrade only: no listener, no slot held,
        # and the longer upgrade budget pays for the search.
        remaining_platforms = [p for p in search_platforms
                               if p != pick["platform"]]
        order = AUTO_ORDER if req.quality == "auto" else \
            list(reversed(TOKEN_ORDER))
        # Capable means a source that can actually RACE the
        # higher tier on a remaining platform: musicUrl declared
        # (a search-only source's qualitys list raced nothing,
        # yet counted and burned the second search), token
        # normalised like _tokens does.
        capable = any(
            "musicUrl" in declared.get("actions", [])
            and token in order
            and order.index(token) < order.index(outcome[0].token)
            for source in sources
            for platform in remaining_platforms
            for declared in [((capabilities.get(source["id"]) or {})
                              .get(platform) or {})]
            for token in (str(t).strip().lower()
                          for t in declared.get("qualitys", [])))
        search_left = budget_end - time.monotonic() - 1.0
        if not remaining_platforms or not capable \
                or search_left < 1.6:
            return outcome
        log.info("upgrade identity platform %s has no higher "
                 "tier than %s, searching %s title=%s",
                 pick["platform"], outcome[0].token,
                 ",".join(remaining_platforms), req.title[:64])
        pick2 = await _search_identity(
            req, sources, capabilities, remaining_platforms,
            min(identity_timeout, search_left), background=background)
        if pick2 is None and _identity_miss_until(
                req, remaining_platforms) <= time.monotonic():
            bucket_skips.append({
                "source_name": "认歌", "source_id": None,
                "platform": remaining_platforms[0],
                "quality": "flac" if req.quality == "auto"
                else req.quality,
                "result": "fail", "reason": "认歌未确认",
                "duration_ms": 0})
        if pick2 is None or time.monotonic() >= budget_end \
                or pick2["platform"] not in remaining_platforms:
            # The variant-key peek can hand back the SAME pick
            # (its platform is outside remaining_platforms by
            # construction): re-racing it repeats the low win
            # and burns the upgrade budget for nothing.
            return outcome
        buckets2 = _build_buckets(
            req, sources, capabilities,
            {pick2["platform"]: pick2["id"]},
            extra_by_platform={pick2["platform"]: pick2["extra"]},
            **build_kwargs)
        if not any(rank < outcome[0].rank for rank in buckets2):
            return outcome
        attempts2 = []
        try:
            outcome2 = await _race_buckets(
                buckets2, req, budget_end, attempts2,
                background=background, **race_kwargs)
        finally:
            attempts.extend(attempts2)
        if outcome2 is None:
            if _identity_pick_proven_dead(attempts2):
                _evict_identity_pick(req, remaining_platforms, pick2)
            return outcome
        if (outcome2[0].rank, not outcome2[2]) < \
                (outcome[0].rank, not outcome[2]):
            return outcome2
        return outcome

    # Both phases race concurrently (identity briefly delayed only
    # when a carried race exists, see identity_phase): a qs track
    # with no qs-capable source never waits out a carried phase
    # before the identity search starts, and a slow carried race
    # cannot block a fast alternate. Foreground: first confirmed
    # outcome cancels the sibling (latency). Background/upgrade:
    # a confirmed BELOW-desired outcome does not -- the tier
    # grace inside _race_buckets only judges candidates within
    # one phase, so a carried 320k confirming at 0.7s used to
    # cancel the identity phase whose flac would have landed at
    # 1.5s, and the upgrade landed 320k with its 4s grace never
    # consulted across phases. The sibling gets the same tier
    # grace the race itself would have given a higher tier.
    # Upgrade waits the sibling out entirely (bounded by the
    # upgrade budget): its race already carries the exposure
    # floor, and a phase deadline measured from the carried
    # low win cut the identity phase mid-search/mid-race --
    # the search alone runs 1.3-6s before its flac24bit
    # candidate is even called, so no grace from the low win
    # can be fair to it. Background keeps a deadline (a
    # prefetch slot is held), but at the exposure floor, not
    # the 1.2s grace that expired before the identity search
    # typically returned.
    phase_tasks = {asyncio.create_task(carried_phase()): "carried",
                   asyncio.create_task(identity_phase()): "identity"}
    outcomes = {}
    pending = set(phase_tasks)
    fallback_deadline = None
    fallback_since = None  # when the playable outcome anchoring
                           # fallback_deadline landed (pressure
                           # shrink anchors here, see below)
    # Explicit tier, foreground: the listener asked for this
    # tier, so a below-tier confirmed win gets the same short
    # higher-tier grace across phases that _race_buckets gives
    # inside one phase -- a carried 320k confirming at 0.2s used
    # to cancel an identity phase whose flac pick was already
    # cached and racing. Auto keeps first-confirmed latency.
    phase_grace = (BACKGROUND_MIN_HIGHER_EXPOSURE
                   if background and not upgrade
                   else HIGHER_TIER_GRACE
                   if not background and not upgrade
                   and req.quality != "auto" else None)
    try:
        while pending:
            # Once one phase holds an unconfirmed (probe-timeout)
            # fallback, the sibling gets only PHASE_FALLBACK_GRACE to
            # confirm something better -- it used to hold playback
            # for the full 9s budget even though a playable address
            # was in hand. Background/upgrade below-desired fallbacks
            # get the tier grace instead, for the same reason as
            # confirmed outcomes above.
            # Queue pressure (next tracks queued on the gate)
            # shrinks the sibling tier hunt the same way it
            # shrinks the in-race exposure: a playable outcome
            # is in hand, queued songs have nothing, and the
            # slotless upgrade race recovers the tier.
            if background and not upgrade \
                    and fallback_deadline is not None \
                    and fallback_since is not None \
                    and _prefetch_queue_pressure():
                fallback_deadline = min(
                    fallback_deadline,
                    fallback_since
                    + BACKGROUND_PRESSURE_PHASE_GRACE)
            wait_end = budget_end if fallback_deadline is None \
                else min(budget_end, fallback_deadline)
            remaining = wait_end - time.monotonic()
            if remaining <= 0:
                break
            poll = (background and not upgrade
                    and fallback_deadline is not None
                    and not _prefetch_queue_pressure())
            done, pending = await asyncio.wait(
                pending,
                timeout=min(remaining, 0.25) if poll else remaining,
                return_when=asyncio.FIRST_COMPLETED)
            if not done:
                if poll and time.monotonic() < wait_end:
                    continue
                break
            for task in done:
                if task.cancelled():
                    outcomes[phase_tasks[task]] = None
                elif task.exception() is not None:
                    # A phase bug was indistinguishable from "every
                    # source failed": log it, keep racing the sibling.
                    log.warning("resolve phase %s failed title=%s",
                                phase_tasks[task], req.title[:64],
                                exc_info=task.exception())
                    outcomes[phase_tasks[task]] = None
                else:
                    outcomes[phase_tasks[task]] = task.result()
            confirmed = [o for o in outcomes.values()
                         if o is not None and o[2]]
            if confirmed:
                best = min(confirmed,
                           key=lambda o: (o[0].rank, o[3]))
                # qs direct first (owner decision 2026-12-27),
                # but a below-desired qs win no longer cancels
                # the sibling phase outright: the identity
                # phase may already be racing a genuine flac.
                # It gets the same short grace as inside a
                # race -- not the background exposure floor,
                # and not zero. A desired-tier qs win still
                # breaks at once via _below_desired. Upgrade
                # still waits the sibling out entirely.
                qs_below = (not upgrade
                            and best[0].platform == "qs"
                            and _below_desired(req, best[0].token))
                if not pending \
                        or not _below_desired(req, best[0].token) \
                        or (phase_grace is None and not upgrade
                            and not qs_below):
                    break
                grace = phase_grace
                if qs_below:
                    grace = (QS_BACKGROUND_HIGHER_TIER_GRACE
                             if background
                             else QS_HIGHER_TIER_GRACE)
                    if background and _prefetch_queue_pressure():
                        grace = QS_HIGHER_TIER_GRACE
                if grace is not None:
                    now = time.monotonic()
                    if fallback_deadline is None:
                        fallback_since = now
                        if background and not upgrade \
                                and not qs_below \
                                and _prefetch_queue_pressure():
                            grace = min(
                                grace,
                                BACKGROUND_PRESSURE_PHASE_GRACE)
                        fallback_deadline = fallback_since + grace
                    elif qs_below:
                        # Shrink an earlier, longer sibling
                        # deadline to the qs grace; never
                        # extend one already running.
                        fallback_deadline = min(
                            fallback_deadline, now + grace)
                        if now >= fallback_deadline:
                            break
                    elif now >= fallback_deadline:
                        break
                continue
            if fallback_deadline is None and any(
                    o is not None and not o[2]
                    for o in outcomes.values()):
                fallback = min(
                    (o for o in outcomes.values()
                     if o is not None and not o[2]),
                    key=lambda o: (o[0].rank, o[3]))
                if upgrade and _below_desired(req, fallback[0].token):
                    continue  # wait the sibling out, as above
                wait = PHASE_FALLBACK_GRACE
                if phase_grace is not None and _below_desired(
                        req, fallback[0].token):
                    wait = max(wait, phase_grace)
                    if background and not upgrade \
                            and _prefetch_queue_pressure():
                        wait = min(
                            wait,
                            BACKGROUND_PRESSURE_PHASE_GRACE)
                fallback_since = time.monotonic()
                fallback_deadline = fallback_since + wait
    except asyncio.CancelledError:
        # This resolve was cancelled (a joined leader won, or
        # the caller went away): the phase tasks are not
        # children of this task, so without this they kept
        # racing/searching as orphans -- the identity search
        # even STARTED after the cancellation -- holding LX
        # workers against the playback that replaced us, with
        # nobody left to receive (or health-account) the
        # outcome.
        _cancel_background(pending)
        raise
    _cancel_background(pending)
    # First confirmed phase wins (latency); when both confirm
    # in the same wait batch, the better tier wins instead of
    # whichever phase happens to be listed first.
    confirmed_outcomes = [o for o in outcomes.values()
                          if o is not None and o[2]]
    outcome = min(confirmed_outcomes,
                  key=lambda o: (o[0].rank, o[3])) \
        if confirmed_outcomes else None
    fallbacks = [o for o in outcomes.values()
                 if o is not None and not o[2]]
    if outcome is not None and upgrade and fallbacks:
        # Same rule as inside an upgrade race, across phases: an
        # unconfirmed higher tier beats a confirmed low one (the
        # playable low copy exists; the download verifies).
        best_fallback = min(fallbacks,
                            key=lambda o: (o[0].rank, o[3]))
        if best_fallback[0].rank < outcome[0].rank:
            log.info("upgrade prefers unconfirmed %s over "
                     "confirmed %s across phases title=%s",
                     best_fallback[0].token, outcome[0].token,
                     req.title[:64])
            outcome = best_fallback
    if outcome is None:
        # Unconfirmed fallbacks from both phases: best tier
        # wins, not whichever phase is listed first (a carried
        # 128k used to beat an identity flac, both unconfirmed).
        outcome = min(fallbacks, key=lambda o: (o[0].rank, o[3])) \
            if fallbacks else None
    if outcome is not None:
        if bucket_skips and _below_desired(req, outcome[0].token):
            # One synthetic non-verdict row for the best
            # bench-skipped / identity-unjudged higher tier
            # (dig round 8): without it the definitive rows
            # beside it read as "higher tier proven absent".
            order = AUTO_ORDER if req.quality == "auto" \
                else list(reversed(TOKEN_ORDER))
            higher_skips = [
                row for row in bucket_skips
                if row.get("quality") in order
                and outcome[0].token in order
                and order.index(row["quality"])
                < order.index(outcome[0].token)]
            if higher_skips:
                attempts.append(min(
                    higher_skips,
                    key=lambda row: order.index(row["quality"])))
        if pending and _below_desired(req, outcome[0].token):
            # A sibling phase was cancelled with the winner
            # below desired: its higher-tier candidates left
            # no attempt rows (cancellation records none), so
            # _upgrade_inconclusive could read the other
            # phase's definitive failures as "higher tier
            # proven absent" and burn the long spell on a race
            # that never judged the sibling's field. One
            # non-verdict row keeps the spell honest.
            attempts.append({
                "source_name": "跨阶段等待",
                "source_id": None,
                "platform": outcome[0].platform,
                "quality": "flac" if req.quality == "auto"
                           else req.quality,
                "result": "fail",
                "reason": "高档等待超时",
                "duration_ms": elapsed_ms(),
            })
        return 200, await finish(outcome)

    return 404, {"detail": "全部音源都没有返回可播地址",
                 "attempts": attempts, "resolve_ms": elapsed_ms()}


def _cache_key(req, quality=None, include_duration=True):
    return (f"{_identity_key(req, include_duration=include_duration)}"
            f"|{quality or req.quality}")


def _song_digest(req, include_duration=True):
    """File-cache identity: same song regardless of requested tier
    or of which platform's ID the queue item happens to carry.
    include_duration=False is the alias identity used for fallback
    lookup when duration metadata lands in another bucket."""
    return song_cache.request_digest(
        _identity_key(req, include_duration=include_duration))


def _store_resolved(req, candidate, url, confirmed):
    """File a resolved address under the won tier, primary
    (duration-bucketed) key plus the no-duration-bucket alias key
    pointing at the same entry, so a later request whose duration
    metadata buckets differently still hits. Unconfirmed entries
    get the short TTL until _confirm_unconfirmed settles them."""
    now = time.monotonic()
    # A race that was in flight when the admin disabled/replaced/
    # deleted this exact script must not re-file its address for a
    # fresh 30-minute TTL after the eviction already ran.
    retired_until = _retired_sources.get(
        (candidate.source.get("id"),
         candidate.source.get("script_hash")), 0.0)
    if retired_until > now:
        return None
    entry = {
        # Only the identity of the winning source, never the
        # whole source dict: it carries the full script text
        # (up to 5MB) and capabilities, and 500 cache entries
        # pinned every winning script in memory for the TTL
        # (and kept disabled scripts alive past eviction of
        # the sources cache). id/name/hash is all the hit path,
        # health recording and admin eviction ever read.
        "url": url,
        "source": {"id": candidate.source.get("id"),
                   "name": candidate.source.get("name") or "",
                   "script_hash": candidate.source.get("script_hash")},
        "undeclared": candidate.undeclared,
        "platform": candidate.platform, "quality": candidate.token,
        "expires": now + (CACHE_TTL if confirmed
                          else UNCONFIRMED_CACHE_TTL),
        "verified_at": now if confirmed else 0.0,
        "confirmed": confirmed,
        "duration_ms": req.duration_ms,
        # So a later address hit can still name the file it
        # re-ensures the download for (finish()).
        "songmid": str(candidate.info.get("songmid") or
                       candidate.info.get("id") or ""),
        # Measured address facts so an address hit can answer
        # size_bytes/ext without re-probing (dig round 5).
        "size_bytes": candidate.size_bytes,
        "ext": candidate.ext,
    }
    keys = list(dict.fromkeys((
        _cache_key(req, quality=candidate.token),
        _cache_key(req, quality=candidate.token,
                   include_duration=False))))
    if not confirmed and any(
            (_resolved_cache.get(key) or {}).get("confirmed")
            and _resolved_cache[key]["expires"] > now
            for key in keys):
        # A concurrent race (tap vs prefetch own-task, upgrade)
        # already filed a verified address under this tier; an
        # unconfirmed winner must not downgrade it to the short
        # TTL. Caller skips the confirm spawn on None.
        return None
    _prune_resolved()
    for key in keys:
        # Move-to-end on re-store (LRU): eviction pops the
        # least recently used entry, whole (primary + alias),
        # never half of one.
        _resolved_cache.pop(key, None)
    while len(_resolved_cache) + len(keys) > CACHE_LIMIT \
            and _resolved_cache:
        _evict_resolved(next(iter(_resolved_cache.values())))
    for key in keys:
        _resolved_cache[key] = entry
    return entry


def _prune_resolved(now=None):
    """Drop every expired resolved entry (both keys). Expired
    entries used to linger until a probe happened to land on
    their key, occupying the bounded cache and evicting live
    entries at store time."""
    now = time.monotonic() if now is None else now
    expired = {id(entry) for entry in _resolved_cache.values()
               if entry["expires"] <= now}
    if not expired:
        return
    for key, entry in list(_resolved_cache.items()):
        if id(entry) in expired:
            _resolved_cache.pop(key, None)


def _touch_resolved(entry):
    """LRU touch on a hit: move every key of this entry to the
    most-recent end together."""
    keys = [key for key, cached in _resolved_cache.items()
            if cached is entry]
    for key in keys:
        _resolved_cache[key] = _resolved_cache.pop(key)


def _evict_resolved(entry):
    """Drop every key (primary + alias) pointing at this entry."""
    for key, cached in list(_resolved_cache.items()):
        if cached is entry:
            _resolved_cache.pop(key, None)


def evict_resolved_for_source(source_id, script_hash=None):
    """Drop every resolved address won by this source; returns the
    number of cache keys dropped. Called by admin when a source is
    disabled, its script is replaced, or it is deleted: without
    this its addresses kept serving for the rest of CACHE_TTL
    (30 min) after the admin action. Other sources' entries (and
    the file cache) are untouched, and the hit path stays DB-free.
    With ``script_hash`` (the retired script), that exact script is
    tombstoned briefly so a race already in flight cannot re-file
    a fresh entry after the eviction; a replacement script (new
    hash) or a later re-enable caches normally again."""
    doomed = [key for key, entry in list(_resolved_cache.items())
              if (entry.get("source") or {}).get("id") == source_id]
    for key in doomed:
        _resolved_cache.pop(key, None)
    if script_hash:
        now = time.monotonic()
        for key in [k for k, until in _retired_sources.items()
                    if until <= now]:
            del _retired_sources[key]
        # Longer than any race budget (12s background), far
        # shorter than the address TTL it guards.
        _retired_sources[(source_id, script_hash)] = now + 60
    return len(doomed)


async def _confirm_unconfirmed(req, candidate, url, entry,
                               _attempt=0):
    """Background re-probe of an unconfirmed winner already cached
    with the short TTL: success upgrades it in place to the full
    TTL (and only then does its source become the last winner),
    definitive failure evicts it so the next tap re-races instead
    of being served a dead address for the rest of the short
    TTL. A timeout/network verdict schedules ONE delayed
    re-probe; a second inconclusive verdict leaves the entry to
    its short TTL. Concurrent confirm spawns (race finish,
    prefetch hit, tap hit) dedupe on the entry flag."""
    if entry.get("confirmed"):
        return
    if _attempt == 0 and entry.get("confirming"):
        return
    entry["confirming"] = True
    try:
        verdict = await _probe(url, req.duration_ms, 4.0)
    except asyncio.CancelledError:
        # A cancelled confirm left the flag set, so no later hit
        # ever re-spawned confirmation for this entry.
        entry.pop("confirming", None)
        raise
    except Exception:
        verdict = {"ok": False, "kind": "network"}
    if not verdict.get("ok"):
        # Only a definitive verdict evicts. A probe timeout is
        # still just the server's network: evicting on it threw
        # away an address the phone could play and forced a full
        # re-race at the tap. The short TTL bounds the risk.
        if verdict.get("kind") in ("dead", "not_audio",
                                   "placeholder", "invalid"):
            entry.pop("confirming", None)
            _evict_resolved(entry)
            # The fallback winner earned no health verdict in its
            # race (probe timeout is not the source's failure);
            # a definitive confirm failure IS the verdict, and
            # without recording it a source whose addresses are
            # always dead-but-slow was never demoted. Once per
            # entry: a duplicate confirm spawn that runs after
            # the eviction (confirming flag already popped) must
            # not double-count, mirroring the success record.
            if not candidate.undeclared \
                    and candidate.source.get("id") is not None \
                    and not entry.get("health_recorded"):
                entry["health_recorded"] = True
                _record_health(
                    candidate.source["id"], False,
                    script_hash=candidate.source.get("script_hash"))
            log.info("unconfirmed address evicted title=%s kind=%s",
                     req.title[:64], verdict.get("kind"))
        elif _attempt == 0:
            # Keep the confirming flag through the delay so hit
            # paths do not spawn parallel confirms.
            _spawn(_confirm_retry_later(req, candidate, url, entry))
        else:
            entry.pop("confirming", None)
        return
    entry.pop("confirming", None)
    # Demote BEFORE health/winner accounting: a fake-tier
    # address confirms playable but must not earn the success
    # or the winner boost (see _race_buckets / finish).
    _stamp_probe_facts(candidate, verdict, url)
    if candidate.size_bytes:
        entry["size_bytes"] = candidate.size_bytes
    if candidate.ext:
        entry["ext"] = candidate.ext
    demoted = _demote_to_actual(candidate, verdict, req)
    # The unconfirmed winner earned no health success in its
    # race (the probe had not verified it); confirmation is
    # that verification, so record it now -- sources winning
    # slow-CDN songs stayed at streak risk forever despite
    # every address later confirming. Once only: the
    # confirming flag dedupes spawns and a confirmed entry
    # returns at the top.
    if not candidate.undeclared \
            and candidate.claimed_token == candidate.token \
            and candidate.source.get("id") is not None \
            and not entry.get("health_recorded"):
        entry["health_recorded"] = True
        _record_health(candidate.source["id"], True,
                       script_hash=candidate.source.get("script_hash"))
    if demoted:
        # The address confirms playable but at a lower tier
        # than claimed (fake flac): the entry is filed under
        # the claimed tier, so evict it and let the fresh
        # store below file it at the true tier -- confirming
        # in place would extend the poisoned flac entry to
        # the full TTL and keep blocking the upgrade. The
        # next hit on the true-tier entry schedules it.
        _evict_resolved(entry)
    keys = (_cache_key(req, quality=candidate.token),
            _cache_key(req, quality=candidate.token,
                       include_duration=False))
    current = [_resolved_cache.get(key) for key in keys]
    if any(item is entry for item in current):
        now = time.monotonic()
        entry["confirmed"] = True
        entry["expires"] = now + CACHE_TTL
        entry["verified_at"] = now
        _touch_resolved(entry)
        if not candidate.undeclared \
                and candidate.claimed_token == candidate.token:
            _set_last_winner(candidate.source["id"],
                             candidate.platform)
    elif all(item is None for item in current):
        # Evicted meanwhile (e.g. expired) but the address is
        # verified now; file it fresh. A different entry in place
        # is newer and is never clobbered. The winner boost
        # only lands when the store did: an admin-retired
        # script's confirm used to boost the retired source
        # back into the first wave while its address was
        # (correctly) refused re-filing.
        stored = _store_resolved(req, candidate, url,
                                 confirmed=True)
        if stored is not None and not candidate.undeclared \
                and candidate.claimed_token == candidate.token:
            _set_last_winner(candidate.source["id"],
                             candidate.platform)


async def _confirm_retry_later(req, candidate, url, entry):
    try:
        await asyncio.sleep(CONFIRM_RETRY_DELAY)
    except asyncio.CancelledError:
        entry.pop("confirming", None)
        raise
    if entry.get("confirmed") or entry["expires"] <= time.monotonic() \
            or not any(item is entry
                       for item in _resolved_cache.values()):
        entry.pop("confirming", None)
        return
    await _confirm_unconfirmed(req, candidate, url, entry, _attempt=1)


def _file_duration_matches(info, req):
    """Sidecar duration vs request, for fallback-digest file hits.
    Unknown on either side matches (nothing to check against);
    a far-off duration is a different take, not bucket jitter."""
    if not req.duration_ms:
        return True
    try:
        sidecar = Path(info["path"]).with_suffix(".json")
        duration = int(json.loads(
            sidecar.read_text(encoding="utf-8")).get("duration_ms") or 0)
    except Exception:
        return True
    return not duration or abs(duration - req.duration_ms) <= 15000


def _legacy_song_digest(req):
    """Pre-normalization digest, for serving/migrating old files."""
    carried = _carried_ids(req)
    identity = ",".join(f"{p}:{i}" for p, i in sorted(carried.items()))
    return song_cache.request_digest(
        f"{_normalized(req.title)}‖"
        f"{_normalized(req.artists[0]) if req.artists else ''}|{identity}")


def _fallback_song_digests(req):
    """Pre-round-6 identity digests that may still serve this
    request, so the round-6 identity fixes do not orphan files
    already on disk. Only when the old identity was EQUALLY
    specific: traditional-spelling unification (張學友 filed
    under its old spelling) and the live-prefix form (现场版 晴天
    filed under its prefixed core) named exactly this recording.
    When the new identity is MORE specific than the old -- a
    title feat guest, an English version marker, a remaster
    year -- the old digest was shared with the studio cut / the
    other master, and serving whatever file sits there could
    play the wrong take; those files are orphaned on purpose
    and the song simply re-races / re-downloads (the studio
    cut's own key never moved, so it keeps hitting)."""
    _core, tags, artists, _identity = _identity_parts(req)
    _lcore, legacy_tags, legacy_artists, _lidentity = \
        _identity_parts(req, legacy=True)
    # Compare artist sets folded through the new t2s table, so a
    # traditional-spelled billing still reads as a subset when a
    # feat guest was added on top of it.
    folded_legacy = {a.translate(_T2S) for a in legacy_artists}
    # Any tag difference orphans the old digest: when the new
    # identity DROPS a marker the old one carried (a bare title
    # word like "Clean" no longer tags), the old digest was
    # shared with the actual version take, so serving whatever
    # file sits there could play that take for this song.
    if tags != legacy_tags or artists > folded_legacy:
        return ()
    digests = []
    for include_duration in (True, False):
        legacy_key = _identity_key(
            req, include_duration=include_duration, legacy=True)
        if legacy_key != _identity_key(
                req, include_duration=include_duration):
            digests.append(song_cache.request_digest(legacy_key))
    return tuple(dict.fromkeys(digests))


def _cancel_stale_queued_downloads(requests):
    """A new prefetch batch is the current next-track window:
    queued whole-song downloads outside it are warming skipped
    songs ahead of the new window, so cancel them (running
    downloads are never touched; cancelled digests carry no
    backoff and re-ensure immediately). Keep every digest
    variant of the batch -- a download may have been scheduled
    under the duration-bucketed, no-duration, fallback or legacy
    identity of the same recording -- plus recently-played
    foreground digests: the batch is the NEXT tracks, never the
    currently playing one, whose queued download must survive."""
    keep = set()
    for req in requests:
        keep.add(_song_digest(req))
        keep.add(_song_digest(req, include_duration=False))
        keep.update(_fallback_song_digests(req))
        keep.add(_legacy_song_digest(req))
    now = time.monotonic()
    for digest, at in list(_foreground_digests.items()):
        if now - at > _FOREGROUND_DIGEST_TTL:
            _foreground_digests.pop(digest, None)
        else:
            keep.add(digest)
    try:
        return song_cache.cancel_queued_downloads(keep)
    except Exception:
        # Cancelling stale downloads is queue hygiene; it must
        # never fail the prefetch batch itself.
        log.warning("cancel queued downloads failed", exc_info=True)
        return 0


# --- prefetch ------------------------------------------------------------------

def _resolved_entry_acceptable(req, entry):
    """May this cached entry serve the request? Auto never takes a
    cached 128k (a fresh race may do better); an explicit tier
    takes its own tier or below (client parity: the race itself
    falls downward), never a higher tier than the user asked for.
    The entry's own quality decides, so a low tier filed under a
    higher key by an older dual-key store is served truthfully at
    its real tier, not as the key's tier."""
    if req.quality == "auto":
        return entry.get("quality") in ("flac", "flac24bit", "320k")
    quality = entry.get("quality")
    return (quality in TOKEN_ORDER
            and TOKEN_ORDER.index(quality)
            <= TOKEN_ORDER.index(req.quality))


def _resolved_probe_keys(req):
    """Resolved-cache keys that may serve this request, best first.
    Entries are stored only under the won tier; the legacy "auto"
    key is still probed but _resolved_entry_acceptable refuses a
    low tier filed there. An explicit tier probes at-or-below
    (client parity): a prefetch that only managed 320k still
    serves a flac tap instead of re-racing, and a cached flac is
    never served to a 320k request. Each tier probes the primary
    (duration-bucketed) key then the no-duration-bucket alias."""
    if req.quality == "auto":
        # Legacy "auto" key LAST: it may hold a 320k filed by the
        # old dual-key store, and probing it first served that
        # 320k ahead of a real flac entry under the flac key.
        tiers = ["flac", "flac24bit", "320k", "auto"]
    else:
        tiers = list(reversed(
            TOKEN_ORDER[:TOKEN_ORDER.index(req.quality) + 1]))
    keys = []
    for tier in tiers:
        keys.append(_cache_key(req, quality=tier))
        keys.append(_cache_key(req, quality=tier,
                               include_duration=False))
    return list(dict.fromkeys(keys))


async def _probe_resolved_entry(cached, req, timeout, _retried=False):
    """Re-probe one stale resolved entry, deduped across
    concurrent callers. The per-call probed set only deduped
    within one _resolved_cache_hit: a tap and a prefetch (or an
    auto and an explicit-tier resolve, which do not share a
    dedupe slot) probing the same stale entry at once each paid
    a CDN probe of the same URL. The shared probe updates /
    evicts the entry itself; a waiter whose own budget runs out
    gets a timeout verdict while the probe finishes in the
    background and still refreshes the entry for the next tap."""
    key = id(cached)
    existing = _resolved_probe_inflight.get(key)
    task = existing[0] if existing else None
    leader_timeout = existing[1] if existing else None
    if task is None or task.done():
        async def run():
            try:
                try:
                    verdict = await _probe(
                        cached["url"], req.duration_ms, timeout)
                except Exception:
                    # A probe bug/transport surprise must read as
                    # inconclusive, not propagate into every
                    # waiter and 500 a resolve that could race.
                    log.warning("resolved re-probe failed title=%s",
                                req.title[:64], exc_info=True)
                    return {"ok": False, "kind": "network",
                            "message": "网络错误"}
                if verdict.get("ok"):
                    # A stale entry filed under a claimed tier
                    # its bytes do not meet (fake flac stored
                    # before probe classification, or an
                    # unconfirmed winner): re-tier the entry
                    # itself. Acceptability, peeks and the hit
                    # candidate all read entry quality, so the
                    # address keeps serving at its true tier
                    # and finish() schedules the upgrade it
                    # used to block. Keys stay where they are;
                    # a true-tier store would need the song
                    # identity this probe does not carry.
                    actual = verdict.get("actual_quality")
                    if actual in TOKEN_ORDER \
                            and cached.get("quality") in TOKEN_ORDER \
                            and TOKEN_ORDER.index(actual) < \
                            TOKEN_ORDER.index(cached["quality"]):
                        log.info("resolved entry re-tiered "
                                 "title=%s claimed=%s actual=%s",
                                 req.title[:64],
                                 cached["quality"], actual)
                        if not cached.get("undeclared"):
                            _note_fake_tier(
                                cached.get("source") or {},
                                cached.get("platform"),
                                cached["quality"], actual,
                                _identity_key(
                                    req, include_duration=False))
                        cached["quality"] = actual
                        # File under the true tier's keys too:
                        # keys stayed at the claimed tier, so
                        # an explicit request for the ACTUAL
                        # tier (320k) never probed the flac
                        # keys and re-raced while a verified
                        # 320k address sat in cache. Never
                        # clobber a different entry already
                        # filed at the true tier.
                        for alias_key in (
                                _cache_key(req, quality=actual),
                                _cache_key(req, quality=actual,
                                           include_duration=False)):
                            if _resolved_cache.get(
                                    alias_key) is None:
                                _resolved_cache[alias_key] = cached
                    _total = verdict.get("total")
                    if isinstance(_total, int) \
                            and not isinstance(_total, bool) \
                            and 0 < _total <= 256 * 1024 * 1024:
                        cached["size_bytes"] = _total
                    _ctype = str(verdict.get("content_type")
                                 or "").split(";")[0].strip().lower()
                    _ext = song_cache.CTYPE_EXT.get(_ctype, "")
                    if _ext:
                        cached["ext"] = _ext
                    now = time.monotonic()
                    cached["verified_at"] = now
                    # Just verified: the TTL restarts from
                    # verification, not from the original store
                    # (an entry verified at minute 29 used to
                    # expire at minute 30 anyway).
                    cached["expires"] = max(cached["expires"],
                                            now + CACHE_TTL)
                elif verdict.get("kind") in (
                        "dead", "not_audio", "placeholder", "invalid"):
                    _evict_resolved(cached)
                return verdict
            finally:
                current = _resolved_probe_inflight.get(key)
                if current is not None and current[0] is task:
                    _resolved_probe_inflight.pop(key, None)
        task = asyncio.create_task(run())
        leader_timeout = timeout
        _resolved_probe_inflight[key] = (task, timeout)
    started = time.monotonic()
    try:
        verdict = await asyncio.wait_for(
            asyncio.shield(task), timeout)
    except asyncio.TimeoutError:
        return {"ok": False, "kind": "timeout",
                "message": "后端无响应（超时）"}
    if verdict.get("kind") == "timeout" and not _retried \
            and leader_timeout is not None \
            and leader_timeout < timeout - 0.05:
        # The shared probe was capped by a short-budget leader
        # (a tap's 1s beside a prefetch's 2s): its timeout is
        # the leader's cap, not this waiter's verdict. One fresh
        # probe inside the waiter's remaining budget, mirroring
        # _lookup_file's leader-deadline retry.
        remaining = timeout - (time.monotonic() - started)
        if remaining > 0.05:
            return await _probe_resolved_entry(
                cached, req, remaining, _retried=True)
    return verdict


async def _resolved_cache_hit(req, background=False):
    """(candidate, url, confirmed, entry) from the resolved-address
    cache, or None. The confirmed flag travels with the hit: an
    unconfirmed entry must not be treated as confirmed by the
    caller (winner boost, attempt reason). Freshly verified
    entries serve without a re-probe; older ones are probed and
    dropped when dead. Stale re-probes share ONE total budget
    (foreground <= RESOLVED_PROBE_BUDGET) and each entry is
    probed at most once however many keys point at it: serial
    per-key probes of the same entry (primary + alias, tier
    after tier) used to stack several timeouts in front of the
    race. On budget exhaustion the caller races sources. An
    unconfirmed entry (short TTL, background re-probe in
    flight) serves as-is: the phone may well play what the
    server probe could not confirm, and the re-probe evicts it
    if it is actually dead. An auto request may reuse a cached
    flac/320k address; a cached 128k is not served for auto, a
    fresh race may do better."""
    _prune_resolved()
    primary_prefix = _identity_key(req) + "|"
    probe_deadline = time.monotonic() + (
        BACKGROUND_RESOLVED_PROBE_BUDGET if background
        else RESOLVED_PROBE_BUDGET)
    probed = set()  # entry ids already probed this call
    for key in _resolved_probe_keys(req):
        cached = _resolved_cache.get(key)
        if not cached:
            continue
        if cached["expires"] <= time.monotonic():
            _evict_resolved(cached)
            continue
        if not key.startswith(primary_prefix):
            # No-duration alias hit: bucket-boundary jitter is
            # fine, a far-off duration is a different take that
            # happens to share title/artist -- skip it (without
            # evicting; its own bucket may still ask for it).
            cached_duration = cached.get("duration_ms") or 0
            if cached_duration and req.duration_ms and abs(
                    cached_duration - req.duration_ms) > 15000:
                continue
        if not _resolved_entry_acceptable(req, cached):
            # Not acceptable FOR THIS request (auto refusing a
            # cached 128k, a legacy higher tier under an explicit
            # key): skip it, never evict -- an explicit 128k tap
            # a second later may still be served by that entry.
            continue
        candidate = _Candidate(cached["source"], cached["platform"],
                               cached["quality"],
                               {"songmid": cached.get("songmid", "")})
        candidate.undeclared = bool(cached.get("undeclared"))
        _size = cached.get("size_bytes")
        candidate.size_bytes = _size if isinstance(_size, int) \
            and not isinstance(_size, bool) and _size > 0 else None
        candidate.ext = str(cached.get("ext") or "")
        if not cached.get("confirmed", True):
            _touch_resolved(cached)
            return candidate, cached["url"], False, cached
        fresh = (time.monotonic() - cached.get("verified_at", -1e18)
                 < RESOLVED_FRESH_SECONDS)
        if not fresh:
            if id(cached) in probed:
                continue  # same entry via its other key: probed
            probed.add(id(cached))
            remaining = probe_deadline - time.monotonic()
            if remaining <= 0:
                # Budget spent on stale higher tiers: keep
                # scanning -- a fresh or unconfirmed lower tier
                # needs no probe and must not be skipped into a
                # full race by the stale entries above it.
                continue
            verdict = await _probe_resolved_entry(
                cached, req,
                min(BACKGROUND_PROBE_TIMEOUT if background
                    else PROBE_TIMEOUT, remaining))
            if not verdict.get("ok"):
                # Definitive death evicts (in the shared probe);
                # a probe timeout only skips this hit (the race
                # decides now, the entry may verify next time).
                # Evicting on timeout threw away playable
                # addresses on slow CDNs.
                continue
            # The re-probe may have re-tiered the entry (fake
            # flac): the candidate built before it must not
            # keep serving the claimed tier -- and acceptability
            # must be re-judged at the true tier: an auto
            # request refuses a cached 128k, but a fake-flac
            # entry re-tiered to 128k by this very probe was
            # served anyway, skipping the race that could do
            # better. The entry stays for explicit-tier taps.
            if not _resolved_entry_acceptable(req, cached):
                continue
            if cached.get("quality") in TOKEN_ORDER:
                candidate.token = cached["quality"]
                candidate.rank = _rank(req.quality,
                                       candidate.token,
                                       [candidate.token])
        _touch_resolved(cached)
        return candidate, cached["url"], True, cached
    return None


def _resolved_peek_warm(req):
    """Synchronous peek: an acceptable resolved-address entry that
    a tap would serve without re-probing (freshly verified, or
    unconfirmed with its background re-probe running). No probe, no
    file lookup -- prefetch queueing decisions only."""
    now = time.monotonic()
    primary_prefix = _identity_key(req) + "|"
    for key in _resolved_probe_keys(req):
        cached = _resolved_cache.get(key)
        if not cached or cached["expires"] <= now:
            continue
        if not key.startswith(primary_prefix):
            cached_duration = cached.get("duration_ms") or 0
            if cached_duration and req.duration_ms and abs(
                    cached_duration - req.duration_ms) > 15000:
                continue
        if not _resolved_entry_acceptable(req, cached):
            continue
        if not cached.get("confirmed", True):
            return True
        if now - cached.get("verified_at", -1e18) \
                < RESOLVED_FRESH_SECONDS:
            return True
    return False


def _resolved_peek_better(req, token):
    """Synchronous peek: a warm (no re-probe needed) resolved
    entry strictly better than token. A 320k file hit used to
    cancel the resolved task unread, so a flac address an
    upgrade race had just won -- whose download was then
    cancelled/evicted in the queue -- was never served or
    re-downloaded, and the spell blocked re-racing it."""
    order = AUTO_ORDER if req.quality == "auto" else \
        list(reversed(TOKEN_ORDER))
    if token not in order:
        return False
    now = time.monotonic()
    primary_prefix = _identity_key(req) + "|"
    for key in _resolved_probe_keys(req):
        cached = _resolved_cache.get(key)
        if not cached or cached["expires"] <= now:
            continue
        quality = cached.get("quality")
        if quality not in order or \
                order.index(quality) >= order.index(token):
            continue
        if not key.startswith(primary_prefix):
            cached_duration = cached.get("duration_ms") or 0
            if cached_duration and req.duration_ms and abs(
                    cached_duration - req.duration_ms) > 15000:
                continue
        if not _resolved_entry_acceptable(req, cached):
            continue
        if not cached.get("confirmed", True):
            return True
        if now - cached.get("verified_at", -1e18) \
                < RESOLVED_FRESH_SECONDS:
            return True
    return False


def _prefetch_satisfied_key(req):
    # Global (no user): the address/file caches it guards are
    # global, and the server warm-up (user 0) satisfying a song
    # must also satisfy the client's rewarm of the same song.
    # The dedupe key carries the quality bucket (auto/flac
    # merge) and qs-ID identity; _prefetch_satisfied_warm
    # still re-checks the warm address against THIS request's
    # quality, so a low auto win cannot satisfy explicit flac
    # beyond what its own peek accepts.
    return _dedupe_key(req)


def _prefetch_satisfied_warm(req):
    """This song's prefetch resolved 200 recently AND re-queueing
    it would do no new work: either its address is still warm,
    or it was served from the file cache and the upgrade spell
    that file hit earned is still running (dig round 7: a
    320k-only song has no warm address -- the file hit is the
    whole answer -- so the address-only check re-queued it on
    every rewarm batch, each paying the multi-digest lookup
    plus the NAS better-pick stat, forever). The spell is
    re-checked at read time: an inconclusive race shortens it,
    and expiry must let the next rewarm re-race."""
    key = _prefetch_satisfied_key(req)
    now = time.monotonic()
    if _prefetch_satisfied.get(key, 0) <= now:
        _prefetch_satisfied.pop(key, None)
        _prefetch_satisfied_file.pop(key, None)
        _prefetch_satisfied_desired.pop(key, None)
        return False
    if _resolved_peek_warm(req):
        return True
    if _prefetch_satisfied_desired.get(key, 0) > now:
        # Desired-tier file already on disk: nothing a
        # re-queue could improve, spell or no spell.
        return True
    return (_prefetch_satisfied_file.get(key, 0) > now
            and _upgrade_spell_active(req))


def _note_prefetch_satisfied(req, file_hit=False,
                             desired_file=False):
    now = time.monotonic()
    for table in (_prefetch_satisfied, _prefetch_satisfied_file,
                  _prefetch_satisfied_desired):
        for key in [k for k, until in table.items()
                    if until <= now]:
            del table[key]
    key = _prefetch_satisfied_key(req)
    # Refreshing an existing key must not evict another song
    # (the cap check ran before the assignment either way) and
    # moves it to the recent end.
    _prefetch_satisfied.pop(key, None)
    while len(_prefetch_satisfied) >= CACHE_LIMIT:
        evicted = next(iter(_prefetch_satisfied))
        _prefetch_satisfied.pop(evicted, None)
        _prefetch_satisfied_file.pop(evicted, None)
        _prefetch_satisfied_desired.pop(evicted, None)
    until = now + PREFETCH_SATISFIED_SECONDS
    if desired_file:
        _prefetch_satisfied_desired[key] = until
    else:
        _prefetch_satisfied_desired.pop(key, None)
    if file_hit:
        # Ride the upgrade spell (up to 6h at 320k), not just
        # the 600s address window; the read-time spell check
        # above still cuts it short when the spell does.
        until = max(until, _upgrade_spell_until(req))
        _prefetch_satisfied_file[key] = until
    else:
        _prefetch_satisfied_file.pop(key, None)
    _prefetch_satisfied[key] = until


async def _already_cached(req):
    # File on disk only. A resolved address alone used to count as
    # cached, so prefetch reported the song warm while no file had
    # ever landed (download failed or never ran) and the tap
    # streamed from the upstream CDN. Address-only now queues a
    # prefetch resolve, which hits the address cache in ~1ms and
    # re-ensures the file download in finish() -- no re-race.
    # Same digests the playback file lookup tries (primary,
    # no-duration alias, legacy), so prefetch does not re-race a
    # song whose file is already on disk under a variant identity.
    # Sequential for the same lookup-slot reason as file_hit.
    primary = _song_digest(req)
    below_desired = False
    # Inside the upgrade spell the higher tier is proven absent
    # (or a race is already running): the NAS better-pick stat
    # (~0.5s on the relay) cannot change the answer, and a
    # below-desired file is as cached as this song gets until
    # the spell expires (dig round 7 rewarm loop).
    spell_active = _upgrade_spell_active(req)
    lookup_deadline = time.monotonic() \
        + BACKGROUND_FILE_LOOKUP_BUDGET_SECONDS
    for digest in dict.fromkeys((
            primary,
            _song_digest(req, include_duration=False),
            *_fallback_song_digests(req),
            _legacy_song_digest(req))):
        hit = await _lookup_file(
            digest, req.quality, deadline=lookup_deadline,
            **({"skip_nas_better": True}
                   if spell_active else {}))
        if hit is None:
            continue
        if digest != primary and not await asyncio.get_running_loop(
        ).run_in_executor(EXECUTOR, _file_duration_matches, hit[0], req):
            continue  # different take under a fallback identity
        quality = hit[0]["quality"]
        if req.quality == "auto":
            if quality in ("flac", "flac24bit"):
                _note_prefetch_satisfied(
                    req, file_hit=True, desired_file=True)
                return True
            # Auto with only a 128k/320k file still wants an
            # upgrade race -- but keep checking fallback digests:
            # a low-tier primary alias must not shadow a flac
            # file filed under a fallback identity.
            below_desired = True
            continue
        if quality == req.quality:
            _note_prefetch_satisfied(
                req, file_hit=True, desired_file=True)
            return True
        below_desired = True  # explicit below-tier: fallback may
        # hold the exact tier; if none does, the low file is
        # playable but not the requested tier, so prefetch must
        # still queue (the resolve serves the low file and
        # schedules the upgrade race) instead of reporting the
        # song cached at a tier it is not.
    # Below desired everywhere, but the upgrade spell is
    # running: queueing only re-serves the same low file and
    # re-checks the same spell (the rewarm loop). Cached until
    # the spell expires and a re-race can prove something new.
    if below_desired and spell_active:
        _note_prefetch_satisfied(req, file_hit=True)
        return True
    return False


def _prefetch_key(req, user_id=None):
    # User in the key: one user's queued prefetch reported
    # another user's identical request inflight even though
    # generation/stale-drop are per user. The song part is the
    # dedupe key itself -- quality bucketed (auto/flac merge,
    # explicit low tiers separate, so a 128k prefetch still
    # cannot block an auto one), qs-ID identity, no duration
    # bucket -- so the queue key and the race key can never
    # fork apart again.
    return f"{user_id}|{_dedupe_key(req)}"


def _body_desired_file(req, body):
    """Resolve body served a desired-tier file hit."""
    if not isinstance(body, dict) \
            or body.get("hit_kind") != "file":
        return False
    quality = body.get("quality")
    if req.quality == "auto":
        return quality in ("flac", "flac24bit")
    return quality == req.quality


async def _prefetch_one(req, user_id, generation=0,
                        priority=PREFETCH_PRIORITY_NEXT):
    key = _prefetch_key(req, user_id)
    _owner = _prefetch_owner_var.get()
    started = time.monotonic()
    if priority == PREFETCH_PRIORITY_HEAD:
        generations = _prefetch_head_generation
        latest_keys = _prefetch_head_latest_keys
    else:
        generations = _prefetch_generation
        latest_keys = _prefetch_latest_keys

    def stale():
        # Superseded AND no longer wanted: a rewarm of the same
        # window bumps the generation too (see prefetch_tracks),
        # but its queued items are in the latest key set and
        # must not stale-drop themselves. Head items check the
        # head table, which a next-track batch also bumps (with
        # its own keys), so preheat outside the playing window
        # drops while preheat inside it survives to be promoted.
        if not (generation
                and generations.get(user_id, 0) > generation
                and key not in latest_keys.get(user_id, ())):
            return False
        # Merged into a listener's next window (see
        # _prefetch_merge_inflight): while the song stays in
        # that window, a superseding batch of THIS item's own
        # class (a feed refill bumping user 0's head table)
        # must not drop it. Once the window moves on, the
        # protection lapses and the normal stale rule applies.
        entry = _prefetch_song_inflight.get(_dedupe_key(req))
        if entry is not None and entry["key"] == key \
                and entry["protect_key"] in _prefetch_latest_keys.get(
                    entry["protect_user"], ()):
            return False
        return True

    try:
        status = None
        queue_ms = 0
        attempts_used = 0
        hit_kind = "cold"
        for attempt in range(2):
            attempts_used = attempt + 1
            if attempt:
                # One delayed retry: the first attempt may have
                # lost to a foreground race hogging every head
                # source; by now that race has crowned a winner.
                # Without this, a failed prefetch was silently
                # final and the tap paid the whole race again.
                # The sleep is OUTSIDE the semaphore: holding one
                # of three slots while sleeping starved the actual
                # next tracks behind a retry wait.
                await asyncio.sleep(3.0)
                if stale():
                    log.info("prefetch stale-drop title=%s",
                             req.title[:64])
                    return
            if attempt == 0 and not stale() \
                    and _resolved_peek_warm(req):
                # Address already warm (tap or an earlier batch
                # resolved it; the file is below desired tier or
                # still landing, which is why this queued at all):
                # the resolve is a ~60ms cache hit whose only job
                # is re-ensuring the download in finish(). It must
                # not hold a prefetch slot ahead of cold songs --
                # production batches were mostly these repeats.
                status, _body = await _resolve_track(
                    req, user_id, log=False, background=True)
                if status == 200:
                    _note_prefetch_satisfied(
                        req, file_hit=isinstance(_body, dict)
                        and _body.get("hit_kind") == "file",
                        desired_file=_body_desired_file(req, _body))
                    break
                # Address died between peek and resolve: fall
                # through to the normal slotted race below.
            # A duplicate of this song may already be racing as
            # the dedupe leader (catalog warm under user 0 vs the
            # client's next-track item under the real user: the
            # prefetch keys differ, so both queue). Joining that
            # leader inside a gate slot held one of three slots
            # for the leader's whole race doing no work of its
            # own, starving cold songs behind it. Join OUTSIDE
            # the slot; only a leader that lost earns this item
            # its own slotted race. The same check repeats after
            # a grant, for a leader that appeared while this
            # item queued.
            joined_won = False
            # Three join/hand-back rounds, then a final round
            # that races in its slot no matter what appeared:
            # leaders kept materialising during the queue wait
            # and losing, each round handed the slot back, and
            # after three rounds the item gave up without ever
            # racing itself (status stayed None and the done
            # log's %d raised). _resolve_track dedupes against
            # a live leader itself, so the final round is safe.
            for _slot_round in range(4):
                final_round = _slot_round == 3
                leader = _inflight.get(_dedupe_key(req))
                if not final_round and leader is not None \
                        and not leader[0].done():
                    leader_duration = _inflight_durations.get(
                        _dedupe_key(req), 0)
                    if not (leader_duration and req.duration_ms
                            and abs(leader_duration
                                    - req.duration_ms) > 15000):
                        leader_budget = (
                            BACKGROUND_TOTAL_BUDGET if leader[1]
                            else TOTAL_BUDGET)
                        wait = (leader[2] + leader_budget
                                + LEADER_WAIT_SLACK_SECONDS
                                - time.monotonic())
                        try:
                            leader_status, _lb = await asyncio.wait_for(
                                asyncio.shield(leader[0]),
                                max(0.0, wait))
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            leader_status = None
                        if leader_status == 200:
                            status = 200
                            joined_won = True
                            break
                        if stale():
                            log.info("prefetch stale-drop title=%s",
                                     req.title[:64])
                            return
                slot_wait_started = time.monotonic()
                # Priority gate, not FIFO: next-track items take
                # the next freed slot ahead of queued head
                # preheat (and one slot is reserved for them --
                # see _PrefetchGate._eligible), and an item
                # superseded while queued drops without holding
                # a slot. queue_ms therefore measures only races
                # actually running ahead of this song.
                # A merge may have promoted this item before it
                # reached the gate (promote() then had no waiter
                # to move): queue at the merged priority, and
                # let its identity search queue there too.
                entry = _prefetch_song_inflight.get(
                    _dedupe_key(req))
                if entry is not None and entry["key"] == key \
                        and entry["priority"] < priority:
                    priority = entry["priority"]
                    _background_priority_var.set(priority)
                gate = _get_prefetch_gate()
                granted = await gate.acquire(priority, stale, key)
                if attempt == 0 and _slot_round == 0:
                    queue_ms = int(
                        (time.monotonic() - slot_wait_started) * 1000)
                if not granted:
                    log.info("prefetch stale-drop title=%s",
                             req.title[:64])
                    return
                # Promoted while queued: the gate granted it as
                # next-track; the done log and the identity
                # queue priority must say so too.
                entry = _prefetch_song_inflight.get(
                    _dedupe_key(req))
                if entry is not None and entry["key"] == key \
                        and entry["priority"] < priority:
                    priority = entry["priority"]
                    _background_priority_var.set(priority)
                # A leader (or a warm address) appeared while
                # queued: hand the slot back and join / fast-path
                # outside it instead of waiting inside.
                leader = _inflight.get(_dedupe_key(req))
                if not final_round and (
                        (leader is not None
                         and not leader[0].done())
                        or _resolved_peek_warm(req)):
                    gate.release(priority, key)
                    if _resolved_peek_warm(req):
                        status, _body = await _resolve_track(
                            req, user_id, log=False, background=True)
                        if status == 200:
                            joined_won = True
                            break
                    continue
                try:
                    # No _already_cached re-check inside the slot:
                    # the batch check already ran it before
                    # queueing, and the resolve's own file_hit
                    # repeats the same multi-digest lookup and
                    # serves a landed desired-tier file without
                    # racing. The duplicate scan sat serially
                    # inside one of three prefetch slots in front
                    # of every cold race.
                    status, _body = await _resolve_track(
                        req, user_id, log=False, background=True)
                finally:
                    gate.release(priority, key)
                break
            if status == 200:
                _note_prefetch_satisfied(
                    req, file_hit=any(
                        isinstance(b, dict)
                        and b.get("hit_kind") == "file"
                        for b in (locals().get("_body"),
                                  locals().get("_lb"))),
                    desired_file=any(
                        _body_desired_file(req, b)
                        for b in (locals().get("_body"),
                                  locals().get("_lb"))))
                break
        # status=200 means the address is warm and the file
        # download is scheduled; song_cache logs the landing (or
        # failure) separately, so the two lines together show
        # whether a switch will be a file hit. queue_ms/attempts
        # split the cold tail: ms alone could not distinguish a
        # song that queued behind two waves of a 10-item batch
        # (3 slots) or paid the 3s retry sleep + a second race
        # from one whose own identity+race was slow
        # (production 2026-12-20 cold prefetch 3.4-15.8s).
        winner_source = winner_platform = winner_quality = ""
        if status == 200:
            for _done_body in (locals().get("_body"),
                               locals().get("_lb")):
                if isinstance(_done_body, dict) \
                        and _done_body.get("hit_kind"):
                    hit_kind = _done_body["hit_kind"]
                    # Winner identity on the done line (dig
                    # round 7): which source/platform/tier
                    # actually warmed the song used to need a
                    # second log's archaeology.
                    winner_source = str(
                        _done_body.get("source_name") or "")
                    winner_platform = str(
                        _done_body.get("platform") or "")
                    winner_quality = str(
                        _done_body.get("quality") or "")
                    break
        log.info("prefetch done title=%s status=%d ms=%d "
                 "hit_kind=%s queue_ms=%d attempts=%d priority=%d "
                 "winner_source=%s winner_platform=%s "
                 "winner_quality=%s",
                 req.title[:64], status or 0,
                 int((time.monotonic() - started) * 1000),
                 hit_kind, queue_ms, attempts_used, priority,
                 winner_source, winner_platform, winner_quality)
    except Exception:
        # Best-effort, but not silent: a prefetch that died here
        # used to leave no trace at all (production 天地龙鳞:
        # queued, identity pick, then nothing).
        log.warning("prefetch failed title=%s", req.title[:64],
                    exc_info=True)
    finally:
        # Only the owner frees the marker: after a stale-drop the
        # same key may already belong to a re-queued item.
        # Direct callers (no owner) keep the historical discard
        # when no queued owner is registered.
        if _prefetch_inflight_owners.get(key) is _owner:
            _prefetch_inflight_owners.pop(key, None)
            _prefetch_inflight.discard(key)
            song_key = _dedupe_key(req)
            entry = _prefetch_song_inflight.get(song_key)
            if entry is not None and entry["owner"] is _owner:
                _prefetch_song_inflight.pop(song_key, None)


def warm_catalog_songs(items, limit=6):
    """Server-side warm-up for a just-drawn mode-feed batch.

    The tap path used to serialize feed assembly (~1.4s/page)
    and only then start the first song's identity search + race
    (2-7s cold), so 熟悉模式 took 5-10s to first sound. The
    client shuffles the batch, so any of its songs can be first:
    queue background resolves for the whole first page the
    moment the feed answers. The client's own resolve joins the
    same dedupe slot (or hits the address/file cache), and its
    next-track prefetch then only has to top up. Best-effort:
    bounded by the same queue limit, already-queued songs are
    skipped, failures only log inside _prefetch_one."""
    requests = []
    for item in list(items)[:limit]:
        credits = (item.metadata.get("artists")
                   or item.metadata.get("artist")
                   or item.subtitle or "")
        artists = [part.strip() for part in
                   re.split(r"\s*/\s*", credits) if part.strip()]
        try:
            requests.append(ResolveRequest(
                title=item.title, artists=artists,
                album=item.metadata.get("album", ""),
                duration_ms=item.duration_ms or 0,
                platform="qs", platform_id=item.id))
        except ValidationError:
            continue
    # Register this draw as user 0's head batch: queued warm
    # items from the previous draw (a refill the listener has
    # already skipped past, or a mode switch) stale-drop instead
    # of holding slots. Generation 0 never went stale, so every
    # draw's six items piled up behind the last draw's. Items in
    # this draw survive via the latest-keys set, inflight or not.
    generation = _prefetch_register_batch(
        0, {_prefetch_key(req, 0) for req in requests},
        priority=PREFETCH_PRIORITY_HEAD)
    _get_prefetch_gate().drop_stale()
    queued = 0
    for position, req in enumerate(requests):
        if len(_prefetch_inflight) + len(_upgrade_inflight) \
                >= PREFETCH_QUEUE_LIMIT:
            break
        key = _prefetch_key(req, 0)
        if key in _prefetch_inflight:
            continue
        if _prefetch_merge_inflight(
                req, 0, PREFETCH_PRIORITY_HEAD):
            continue  # already warming (e.g. next window)
        if _prefetch_satisfied_warm(req):
            continue  # just warmed and still warm; see registry
        # Head priority: nobody pressed play on these yet, so a
        # real next-track window always takes slots ahead of them.
        _queue_prefetch(req, 0, generation,
                        PREFETCH_PRIORITY_HEAD,
                        position=position)
        queued += 1
    if queued:
        log.info("mode feed warm queued=%d titles=%s", queued,
                 "、".join(item.title[:64]
                           for item in list(items)[:queued]))
    return queued


@router.post("/v1/me/prefetch", status_code=202)
async def prefetch_tracks(payload=Body(...), user=Depends(current_user)):
    """Queue background resolves (next-track warm-up): each item runs
    the full resolve pipeline off the request path, filling the
    resolved-address cache and the whole-song file cache, so the
    eventual play is a cache hit. Accepts {"items": [track, ...]},
    a bare list, or a single track object; each track has the
    /v1/me/resolve shape. Already-cached and already-queued items
    are reported, not re-raced. Never blocks on a source.
    A payload priority of "head" marks playlist-open preheat: it
    queues behind the next-track window and never supersedes it."""
    priority = (PREFETCH_PRIORITY_HEAD
                if isinstance(payload, dict)
                and payload.get("priority") in ("head", "preheat")
                else PREFETCH_PRIORITY_NEXT)
    if isinstance(payload, dict) and "items" in payload:
        items = payload["items"]
    elif isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict):
        items = [payload]
    else:
        items = None
    if not isinstance(items, list) or not items \
            or len(items) > PREFETCH_LIMIT:
        raise HTTPException(422, "预取列表无效")
    # Parse per item: one malformed track used to 422 the whole
    # batch, so the other next-tracks never warmed and the client
    # retried the same poisoned batch every cooldown. Invalid
    # items are dropped and reported; only a batch with nothing
    # usable at all is a 422.
    requests = []
    invalid = 0
    for item in items:
        try:
            requests.append(ResolveRequest(**item)
                            if isinstance(item, dict)
                            else ResolveRequest.model_validate(item))
        except ValidationError:
            invalid += 1
    if not requests:
        raise HTTPException(422, "预取列表无效")
    if not runtime.allowed(("prefetch", user.id), 30):
        raise HTTPException(429, "操作频繁，请稍后再试", headers={
            "Retry-After": str(runtime.retry_after(
                ("prefetch", user.id), 30))})
    # Register the generation BEFORE the cache checks below:
    # registration used to happen after them, so two rapid-skip
    # batches inverted -- the first batch's slow NAS checks
    # finished after the second batch had queued, then the
    # first (stale) batch registered last, stale-dropped the
    # current next tracks, and cancelled their queued downloads.
    # Every batch supersedes its own priority class (a next
    # batch also supersedes head preheat; a head batch never
    # touches the next window): queued items outside it are
    # stale whatever this batch's own outcome. Same-window
    # rewarms are safe via _prefetch_latest_keys.
    generation = _prefetch_register_batch(
        user.id, {_prefetch_key(req, user.id) for req in requests},
        priority=priority)
    _get_prefetch_gate().drop_stale()
    if priority == PREFETCH_PRIORITY_NEXT:
        _cancel_stale_queued_downloads(requests)
    # Cache checks run concurrently off the event loop (file
    # lookup may touch the NAS relay); queueing itself is bounded:
    # repeated prefetch calls used to pile up unbounded tasks
    # behind the 2-wide semaphore, each eventually racing a stale
    # song. Beyond PREFETCH_QUEUE_LIMIT, items are dropped and
    # reported -- playback re-resolves on demand anyway.
    # Bounded concurrency: gathering all items at once let one
    # prefetch batch occupy every file-lookup slot, so concurrent
    # taps (and the batch's own later items) got slot-exhaustion
    # false misses and re-raced songs already on disk.
    # Satisfied-and-warm items (just prefetched 200, address still
    # fresh) count as cached without even the file lookup: every
    # rewarm batch used to re-queue them (cached=0 on every batch,
    # the file being below desired tier or still landing) and
    # they held prefetch + lookup slots ahead of cold songs.
    satisfied_flags = [_prefetch_satisfied_warm(req)
                       for req in requests]
    check_slots = asyncio.Semaphore(PREFETCH_CONCURRENCY)

    async def check(req, satisfied):
        if satisfied:
            return True
        try:
            async with check_slots:
                return await _already_cached(req)
        except Exception:
            # One item's cache-check failure must not 500 the
            # batch and lose every other next track's warm-up;
            # treat it as not cached and let it queue.
            log.warning("prefetch cache check failed title=%s",
                        req.title[:64], exc_info=True)
            return False

    cached_flags = await asyncio.gather(
        *(check(req, satisfied)
          for req, satisfied in zip(requests, satisfied_flags)))
    queued = cached = inflight = dropped = 0
    for position, (req, is_cached) in enumerate(
            zip(requests, cached_flags)):
        key = _prefetch_key(req, user.id)
        leader = _inflight.get(_dedupe_key(req))
        # A background leader (prefetch/upgrade) already warming
        # this song makes queueing redundant. A FOREGROUND leader
        # does not: it is one tap's race, and if it fails nothing
        # ever re-queued the prefetch -- the song stayed cold
        # until the client's next rewarm minutes later. Queue
        # behind it; _prefetch_one re-checks the cache and joins
        # the dedupe slot if the leader is still running, or
        # races fresh (with its retry) if the leader lost.
        if _prefetch_merge_inflight(req, user.id, priority) or (
                leader is not None and leader[1]
                and not leader[0].done()):
            # Already queued/running for this song -- as this
            # user's head preheat, or as catalog warm under
            # user 0: merged (and promoted to next-track when
            # wanted there) instead of queueing a second race
            # of the same song in another gate slot.
            inflight += 1
        elif is_cached:
            cached += 1
        elif len(_prefetch_inflight) + len(_upgrade_inflight) \
                >= PREFETCH_QUEUE_LIMIT:
            dropped += 1
        else:
            _queue_prefetch(req, user.id, generation, priority,
                            position=position)
            queued += 1
    # One line per warm request: whether the client's prefetch
    # reached the server at all, and why items were not queued,
    # used to be invisible when a switch landed cold.
    log.info("prefetch accepted=%d queued=%d cached=%d inflight=%d "
             "dropped=%d invalid=%d priority=%d titles=%s",
             len(items), queued,
             cached, inflight, dropped, invalid, priority,
             "、".join(req.title[:64] for req in requests))
    # invalid rides separately from dropped: dropped means the
    # queue was full (the client retries sooner on it), while an
    # invalid item will never become valid on retry.
    return {"accepted": len(items), "queued": queued,
            "cached": cached, "inflight": inflight, "dropped": dropped,
            "invalid": invalid}
