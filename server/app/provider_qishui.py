"""Qishui catalog: recommended playlists, radios and mode feeds
(熟悉/新鲜/默认推荐/场景) through the server's logged-in account when
one is connected, anonymous public pages as fallback — upstream only
personalizes a request it can attribute to the account (see
account_qishui). No audio links."""
import asyncio
from collections import OrderedDict
import contextvars
import json
import logging
import os
from pathlib import Path
import re
import threading
import time
import unicodedata


from .config import settings
from .provider_base import CatalogProvider, as_dict, as_list, clamp_int, first_text, is_true, search_tokens, string
from .provider_qishui_data import cursor_text as _cursor_text, id_text, discover_playlists, qishui_playlist, qishui_song, status_failed, track_entity, unwrap
from .schemas import CatalogDetail, CatalogItem
from .transport import UpstreamProviderError, request_json

log = logging.getLogger('imun.qishui_feed')

# True inside a background prefetch draw: its account failures
# must not start the live failure/empty cooldowns (a speculative
# draw poisoning the next live refill into anonymous fill), and
# its degraded answer must not count toward the reverify streak
# until a request actually takes the batch.
_background_draw = contextvars.ContextVar(
    'imun_qishui_background_draw', default=False)


def _is_limiter(exc) -> bool:
    return isinstance(exc, UpstreamProviderError) and (
        exc.status_code == 429
        or (bool(exc.retry_after)
            and exc.status_code in (403, 408, 425, 503)))


def _term(s: str) -> str:
    # Punctuation-insensitive: "周杰伦-晴天" / "周杰伦·晴天"
    # missed every corpus song whose index is title+artist
    # concatenated without the separator the user typed.
    # NFC after NFKC: decomposed "e\u0301" and composed "é"
    # are the same title but NFKC alone left them different
    # needles/indexes.
    text = unicodedata.normalize(
        'NFC', unicodedata.normalize('NFKC', s)).casefold()
    return ''.join(
        ch for ch in text
        if not unicodedata.category(ch).startswith(('P', 'Z', 'C')))


class QishuiCatalog(CatalogProvider):
    name = 'qishui'
    _referer = 'https://api.qishui.com/'

    # Mode feeds are stateful upstream sessions, not anonymous one-shot
    # requests: every page must carry the session's request count and the
    # media already served, or the upstream hands back the same opening
    # batch forever (熟悉模式重复, 2026-12-18). One session per mode id,
    # kept for the process lifetime; `seen` is a ring of served song ids
    # (id -> duration_ms) so repeats are filtered even when the upstream
    # ignores played_media.
    _FEED_TARGET = 30        # fresh songs to assemble per client request
    _FEED_MAX_PAGES = 4      # upstream pages per request while topping up
    # Production 2026-12-20: an upstream page is 6 songs and takes
    # ~1.3-1.7s, so the 30 target is arithmetically unreachable
    # (4 pages x 6 = 24) and EVERY request paid all 4 serial pages
    # (5.8s) before the first song could even resolve. Pages are
    # a stateful session (request count + played_media advance),
    # so they cannot be parallelized without duplicate draws.
    # Assembly therefore returns the first usable page: at >=6
    # fresh songs stop topping up and let the client's tail
    # refill (remaining<=3, i.e. half the batch still queued)
    # draw the next batch in the background while music plays.
    # The 12-song/2s soft stop still made every tap pay two
    # serial pages (~2.8s) before the first song could even
    # resolve (user report 2026-12-20, 熟悉模式点击慢); one page
    # is ~1.4s and the refill has minutes of playback to land.
    # Repeat-heavy draws below the soft target keep paging --
    # finding fresh songs is the whole point of the extra pages.
    _FEED_SOFT_TARGET = 6
    _FEED_SOFT_DEADLINE = 0.0
    _FEED_SEEN_LIMIT = 300   # seen-ring capacity per mode
    _FEED_PLAYED_LIMIT = 20  # played_media entries sent per page

    # Familiar refill prefetch: one signed page is ~1.58s serial
    # (signer + upstream), and the client only asks for the next
    # batch when <=3 songs remain, so every refill paid that page
    # in front of the queue. After serving a familiar batch the
    # next batch is drawn in the background instead. The draw
    # assembles against a copy of the session state (seen /
    # fill_seen / request_count / started_at) and commits NOTHING:
    # marking seen (or advancing the count) at draw time would
    # burn songs the listener may never be served -- a discarded
    # prefetch (TTL, account switch, session restart) must leave
    # the session exactly as the last served batch left it, so
    # the next live draw re-issues the same count/played_media
    # and those songs stay eligible. Commit happens only when a
    # request actually takes the prefetched batch, in the same
    # order a live assembly would have marked it. The three
    # built-in modes are the continuous-listening modes; scene
    # browsing would waste a draw per tap-through. Radio feeds
    # prefetch the same way (work-copy assembly, commit on
    # delivery) -- a radio refill paid the same serial page.
    _PREFETCH_MODES = frozenset({'familiar', 'fresh', 'default'})
    # A prefetch holds the mode/radio lock while drawing; the
    # live 20s budget there would park an early refill (fast
    # skips) behind a speculative draw for most of catalog.py's
    # 25s request budget. One page is ~1.5s; 8s covers the
    # repeat-paging case, and a draw that cannot finish in 8s
    # is discarded for the live refill to redraw.
    _PREFETCH_DEADLINE = 8.0
    # Account page answering empty (stale-session shell) will do
    # so again seconds later: the live draw that observed it
    # negative-caches it briefly so the immediate prefetch (and
    # fast refills) go straight to anonymous fill instead of
    # re-paying the account page per draw. Background draws read
    # the cache but never write it.
    _ACCOUNT_EMPTY_TTL = 60.0
    # A 6-song batch refills after ~3 songs (roughly 9-12 min of
    # playback, pauses included). Past this the batch's
    # played_media/personalization snapshot is stale enough to
    # redraw live instead of serving it.
    _PREFETCH_TTL = 900.0
    # A degraded (anonymous-fill) batch is only worth serving
    # while the account path is still in its 60s failure
    # cooldown; after that a live draw may get the real familiar
    # stream back instead of minutes-old generic fill.
    _PREFETCH_DEGRADED_TTL = 90.0

    # A feed assembly must finish inside catalog.py's 25s request
    # budget with room to spare: songs are marked seen as they are
    # collected, so an outer timeout cancelling mid-assembly burns
    # them unheard and 502s away the fresh batch already gathered.
    _FEED_DEADLINE = 20.0
    # Playlist detail / shelf / radio-list assemblies run inside
    # catalog.py's 16s indexed / 18s cached caps. At the measured
    # ~2s upstream page, a >8-page playlist detail (50/page) was
    # cancelled by that cap mid-pagination and 502'd away every
    # song already collected; the client then retried the 502
    # inside its 28s budget and spun the full 28s. Assemblies
    # therefore budget themselves below the cap and serve what
    # they have (degraded) instead of being cancelled empty.
    _DETAIL_DEADLINE = 12.0
    # Playlist-detail page size. Cursor pages are serial (each
    # cursor comes from the previous page) and one upstream page
    # is ~1-2s, so at count=50 a 175-entry playlist paid 4 serial
    # pages (~4.4s measured live 2026-12-21). Upstream honors
    # count=200 on this endpoint (same media set, cursor still
    # advances by the entries consumed): the same playlist is one
    # ~1.1s page, a 106-entry one 3 pages -> 1 (4.05s -> 2.0s).
    _DETAIL_PAGE = 200
    _SHELF_DEADLINE = 13.0
    # Sessions idle longer than this restart: played_media/seen from
    # a previous listening day (or a previous account) must not keep
    # filtering today's familiar stream.
    _SESSION_IDLE = 7200.0
    # Hard age cap even for an active session: a mode/radio kept
    # warm all day otherwise filters against a seen ring (and a
    # did_first_use_time) from a previous listening context forever.
    _SESSION_MAX_AGE = 4 * 3600.0
    # Session/lock tables are keyed by client-supplied radio/mode
    # ids; without a cap every distinct id leaked a session + lock
    # for the process lifetime.
    _SESSION_LIMIT = 64
    _RADIO_META_LIMIT = 256
    # Seen archives are keyed by (id, account, scene): a logout /
    # A->B->A switch must restore each account's own ring, which
    # a single slot per mode overwrote. Rings are <=300 short
    # ids, so the archive cap can be far above the session cap
    # without real memory cost; at 64 the archive LRU itself was
    # a seen-loss path for radio-heavy listening.
    _ARCHIVE_LIMIT = 512
    # Seen rings persist across process restarts (deploy = restart
    # several times a day; in-memory-only rings replayed the
    # opening familiar batch after every deploy, 2026-12-21).
    # Load-once per process, like resolve's health/identity
    # tables: the production catalog is a singleton, and a
    # restart is exactly a new process. Rings older than this
    # are not restored -- a month-old ring filters today's
    # stream against a previous listening context.
    _SEEN_PERSIST_MAX_AGE = 30 * 86400.0
    _seen_persist_loaded = False
    _seen_persist_cache = None  # (feed_rows, radio_rows) or None
    _seen_snapshot_seq = 0
    _seen_last_write_key = (0, 0.0)
    _seen_seq_lock = threading.Lock()
    # Radio meta refill backoff: a shelf redraw that did not
    # yield this radio (not in the random draw, or refill
    # failed) must not repeat on every refill -- at the old 60s
    # cooldown every refill minutes later paid another shelf
    # draw (up to 5s in front of the batch) forever. Missing
    # meta retries in 5 minutes; stale-but-usable meta (flow /
    # trigger are near-static) only re-checks every 30.
    _RADIO_META_MISSING_COOLDOWN = 300.0
    _RADIO_META_STALE_COOLDOWN = 1800.0

    def __init__(self):
        self._songs: OrderedDict[str, tuple[float, CatalogItem, str]] = OrderedDict()
        self._seeded = 0.0
        self._lock = asyncio.Lock()
        self._feed_sessions: OrderedDict[str, dict] = OrderedDict()
        self._feed_locks: OrderedDict[str, asyncio.Lock] = OrderedDict()
        # mode id -> prefetch slot {'task', 'ready', 'state',
        # 'account_flag', 'scene'}; 'ready' is None while the
        # background draw runs, then (songs, degraded, work,
        # ready_at) with the uncommitted session-state copy.
        self._feed_prefetch: dict[str, dict] = {}
        self._radio_prefetch: dict[str, dict] = {}
        # Seen rings survive session expiry (idle 2h / max age):
        # expiring reset request_count, but wiping seen made the
        # upstream hand back the same opening familiar batch every
        # listening session (2026-12-21). Archive keyed by
        # (mode, account, scene) / (radio, account), restored
        # only for that same account -- logout and A->B->A keep
        # each account's ring instead of overwriting one slot.
        self._feed_seen_archive: OrderedDict[tuple, dict] = OrderedDict()
        self._radio_seen_archive: OrderedDict[tuple, dict] = OrderedDict()
        self._radio_sessions: OrderedDict[str, dict] = OrderedDict()
        self._radio_locks: OrderedDict[str, asyncio.Lock] = OrderedDict()
        self._radio_meta: OrderedDict[str, dict] = OrderedDict()
        self._radio_meta_at: OrderedDict[str, float] = OrderedDict()
        self._radio_meta_refill_at: OrderedDict[str, float] = OrderedDict()
        # Single-flight shelf redraw for radio meta: concurrent
        # radios each drew the whole shelf in parallel.
        self._radio_meta_refill_lock = asyncio.Lock()
        # Account-empty negative caches: (mode, scene) / radio
        # -> monotonic expiry. Cleared on account switch.
        self._account_empty_until: OrderedDict[tuple, float] = OrderedDict()
        self._radio_account_empty_until: OrderedDict[str, float] = OrderedDict()
        self._seed_task: asyncio.Task | None = None
        self._seed_failed_at = -3600.0
        self._account_page_failed_at = -3600.0
        self._radio_failed_at = -3600.0
        self._feed_account_flag = None
        # Set by the shelf/radios/modes draws so catalog.py can cache
        # a degraded (anonymous/generic) answer only briefly instead
        # of pinning it for the full TTL after one account hiccup.
        self._seen_loaded = False
        self._seen_timer = None
        self._seen_pending = None
        self._seen_lock = threading.Lock()
        self._seen_dirty = False
        self._seen_task = None
        self._seen_write_lock = threading.Lock()
        self.degraded_shelf = False
        self._last_shelf_ids: set[str] = set()
        self.degraded_radios = False
        self.degraded_modes = False

    async def _read(self, url: str, **options) -> dict:
        retry = options.pop('_retry', True)
        # Explicit empty Cookie header: the shared pool is
        # account-free by design, but clear-on-acquire does not
        # stop a concurrent response from dropping a cookie
        # into the jar between acquire and send, and httpx then
        # merges it into this anonymous request (measured on
        # the netease pool; same shared_client shape here).
        headers = dict(options.get('headers') or {})
        headers.setdefault('Cookie', '')
        options['headers'] = headers
        root = await request_json(
            self.shared_client(settings.request_timeout_seconds),
            self.name, 'POST' if 'json' in options else 'GET', url,
            retry=retry, **options)
        data = unwrap(root)
        if status_failed(root) or status_failed(data):
            raise UpstreamProviderError(self.name, 'Catalogue unavailable')
        return data

    async def playlists(self, limit: int = 30) -> list[CatalogItem]:
        rows, _degraded = await self.playlists_with_status(limit)
        return rows

    async def playlists_with_status(
            self, limit: int = 30) -> tuple[list[CatalogItem], bool]:
        limit = clamp_int(limit, 1, 100, 30)
        self._check_account_flag()
        shelf_deadline = time.monotonic() + self._SHELF_DEADLINE
        # 推荐歌单 shelf: logged-in account first. The anonymous
        # beta-luna page cannot attribute the request to anyone, and
        # sending the account cookie to that host is worse — upstream
        # answers status_code 1000006 with zero playlists (measured
        # 2026-12-19). account_qishui.recommendations uses the
        # api.qishui.com shape that carries the session.
        try:
            from . import account_qishui
            # Reserve time for the anonymous fallback: an account
            # draw eating its full 10s left the anon rerolls to be
            # cancelled by catalog's 16s cap, 502ing the shelf.
            async with asyncio.timeout(max(
                    1.0, min(10.0, shelf_deadline
                             - time.monotonic() - 4.0))):
                # Draw a wider pool on repeat shelves so the refresh
                # can prefer playlists the last shelf did not show:
                # the upstream draw is random with heavy overlap
                # (5 rounds -> 41 unique), so a plain redraw mostly
                # reshuffles the same shelf.
                want = min(100, limit * 2) if self._last_shelf_ids else limit
                rows = await account_qishui.recommendations(want)
        except Exception:
            log.warning('qishui recommended playlists account page failed',
                        exc_info=True)
            rows = None
        if rows:
            # Duplicate ids counted toward a "full" shelf:
            # [1,1,2,2,3] at limit=5 read healthy (long TTL)
            # while showing three playlists twice. Wrong-kind /
            # wrong-provider / blank-title rows likewise: the
            # client filters them out, so they must not count
            # toward a full healthy shelf either.
            deduped = {}
            for row in rows:
                # Normalized identity, like catalog cleaning:
                # "0123" beside "123" (and a "0" placeholder)
                # counted toward a full healthy shelf, then
                # catalog deduped/dropped them and the short
                # shelf pinned for the long TTL.
                rid = row.id.strip()
                if rid.isascii() and rid.isdigit():
                    rid = rid.lstrip('0')
                if row.kind == 'playlist' and rid \
                        and row.provider == self.name \
                        and row.title.strip():
                    deduped.setdefault(
                        rid, row if rid == row.id else
                        row.model_copy(update={'id': rid}))
            rows = sorted(deduped.values(),
                          key=lambda r: r.id in self._last_shelf_ids)
            rows = rows[:limit]
            if rows:
                self._last_shelf_ids = {r.id for r in rows}
                # A short account page (shell draw that still
                # yielded a few playlists) is not a healthy full
                # shelf: marking it healthy pinned the short list
                # for the whole shelf_seconds TTL. Degraded gets
                # the short TTL and the next draw can top it up.
                short = len(rows) < limit
                self.degraded_shelf = short
                if short:
                    from . import account_qishui as _acct
                    _acct.note_degraded()
                    log.warning('qishui shelf short account page '
                                'playlists=%d limit=%d',
                                len(rows), limit)
                log.info('qishui shelf via account playlists=%d',
                         len(rows))
                return rows, short
            # Every account row was unusable: that is a shell
            # draw, not an empty shelf -- fall through to the
            # anonymous shelf instead of blanking the row.
            log.warning('qishui shelf account rows unusable; '
                        'anonymous fallback')
        self.degraded_shelf = True
        from . import account_qishui
        account_qishui.note_degraded()
        log.warning('qishui shelf anonymous fallback')
        # One discover/mix call returns only ~8-10 playlists no matter the
        # count; reroll (each call is a fresh random page) and dedupe until
        # the shelf is full. Measured 2026-12-18: 5 rounds -> 41 unique.
        found: dict[str, CatalogItem] = {}
        saw_page = False
        # Rerolls are independent draws. One wide parallel round,
        # not 3+3 serial rounds: live 2026-12-21, 3 draws yielded
        # 22-26 unique (< the 30 shelf) in every trial, so the
        # second round's RTT (~1.2s) was paid on essentially every
        # shelf draw; 5 draws yielded 35-41 in the same one RTT.
        # The second round now only retries draws that errored
        # (failed draws do not spend the draw budget).
        for round_no, width in enumerate(
                (5 if limit > 16 else 3, 3)):
            remaining = shelf_deadline - time.monotonic()
            if found and remaining <= 1.0:
                break
            try:
                async with asyncio.timeout(max(0.5, remaining)):
                    pages = await asyncio.gather(*(
                        self._read(
                            'https://beta-luna.douyin.com/luna/discover/mix',
                            json={'count': min(50, max(1, limit))})
                        for _ in range(width)), return_exceptions=True)
            except TimeoutError:
                if found:
                    break
                raise
            before = len(found)
            errors = []
            for page in pages:
                if isinstance(page, Exception):
                    errors.append(page)
                    continue
                saw_page = True
                for item in discover_playlists(page):
                    found.setdefault(item.id, item)
            # One empty-but-successful page beside two errors
            # raised immediately, skipping the second reroll
            # round that exists exactly for empty draws.
            if not found and errors and not saw_page:
                raise errors[0]
            # No growth breaks only on a clean round: an
            # errored round may succeed on the reroll. A clean
            # wide first round that still came up short has spent
            # the draw budget; a second round
            # would only add upstream hits for overlap.
            if len(found) >= limit or (
                    len(found) == before and not errors) or (
                    round_no == 0 and not errors and found):
                break
        if not found:
            raise UpstreamProviderError(self.name, 'Public playlists unavailable')
        rows = sorted(found.values(),
                      key=lambda r: r.id in self._last_shelf_ids)[:limit]
        self._last_shelf_ids = {r.id for r in rows}
        return rows, True

    async def playlist(self, remote_id: str) -> CatalogDetail:
        detail, _degraded = await self.playlist_with_status(remote_id)
        return detail

    async def playlist_with_status(
            self, remote_id: str) -> tuple[CatalogDetail, bool]:
        self._check_account_flag()
        if not re.fullmatch('[1-9][0-9]{0,19}', remote_id):
            raise ValueError('Invalid playlist ID')
        cursor = ''
        visited, songs = set(), {}
        # Ordered membership incl. duplicates: a playlist may
        # list one song twice (catalog keeps duplicate tracks,
        # netease preserves them); the id-keyed dict silently
        # dropped the second copy and track_count then
        # disagreed with the upstream count, marking a complete
        # detail degraded (measured 3 tracks -> 2, degraded).
        ordered = []
        summary = None
        degraded = False
        account_expected = None
        detail_started = time.monotonic()
        detail_deadline = detail_started + self._DETAIL_DEADLINE
        detail_pages = 0

        async def anon_page():
            # Cap the anonymous page (transport retries it twice,
            # each attempt budgeted 18s) at the detail deadline:
            # uncapped, one slow page held the request until
            # catalog's 16s cap cancelled the whole detail.
            async with asyncio.timeout(max(
                    0.5, detail_deadline - time.monotonic())):
                return await self._read(
                'https://api.qishui.com/luna/pc/playlist/detail',
                params={'aid': '386088', 'playlist_id': remote_id,
                        'cursor': cursor, 'count': self._DETAIL_PAGE,
                        'app_name': 'luna_pc',
                        'device_platform': 'windows',
                        'version_code': '30030000'})

        for _ in range(40):
            detail_pages += 1
            if summary is not None and not songs \
                    and time.monotonic() >= detail_deadline:
                # Empty/unparseable pages with advancing cursors
                # never checked the deadline (only the songs
                # branch did): 40 pages ran ~16s at a 1s scaled
                # deadline, so catalog's cap cancelled the whole
                # detail instead of this raising promptly.
                raise UpstreamProviderError(
                    self.name, 'Playlist detail deadline')
            if songs and time.monotonic() >= detail_deadline:
                # Partial detail beats a cancelled one: serve the
                # pages collected, marked degraded (short TTL, so
                # a later open re-draws the full list).
                log.warning('qishui playlist detail deadline '
                            'playlist=%s songs=%d',
                            remote_id, len(songs))
                degraded = True
                break
            # Account-cookie page first: anonymous detail cannot
            # see account-only tracks and shells some playlists.
            # Once the account path fails, stay anonymous for the
            # remaining pages instead of re-paying it per page.
            # A shell account page (no/mismatched summary, or a
            # summary with a track count but no tracks at all) is
            # a failure too: it used to raise and blank the whole
            # detail instead of falling back to the anonymous page
            # for the same cursor.
            data = None
            from_account = False
            if not degraded:
                try:
                    from . import account_qishui
                    if account_expected is None:
                        account_expected = bool(
                            account_qishui.account_identity()
                            or account_qishui.STATE.exists())
                    async with asyncio.timeout(max(
                            0.5, min(8.0, detail_deadline
                                     - time.monotonic()))):
                        data = await account_qishui.playlist_detail(
                            remote_id, cursor, self._DETAIL_PAGE)
                    from_account = data is not None
                except Exception as exc:
                    if _is_limiter(exc):
                        if songs:
                            log.warning('qishui playlist detail '
                                        'limited playlist=%s '
                                        'songs=%d; serving partial',
                                        remote_id, len(songs))
                            degraded = True
                            break
                        raise
                    log.warning('qishui playlist detail account page '
                                'failed playlist=%s', remote_id,
                                exc_info=True)
                    data = None
                if data is None and account_expected:
                    degraded = True
                    from . import account_qishui
                    account_qishui.note_degraded()
                    log.warning('qishui playlist detail anonymous '
                                'fallback playlist=%s', remote_id)
            if data is None:
                try:
                    data = await anon_page()
                except Exception:
                    if not songs:
                        raise
                    # Later page failed/timed out: serve the
                    # partial detail instead of discarding it.
                    log.warning('qishui playlist later page failed '
                                'playlist=%s songs=%d',
                                remote_id, len(songs), exc_info=True)
                    degraded = True
                    break
                from_account = False
            for attempt in range(2):
                item = (qishui_playlist(as_dict(data['playlist']))
                        if data.get('playlist') else None)
                if item and item.id != remote_id:
                    if summary is not None:
                        # A later page naming a different playlist
                        # must not discard the pages already
                        # collected (and its songs must not merge
                        # into this playlist either): serve the
                        # partial detail, marked degraded.
                        log.warning('qishui playlist later-page '
                                    'summary mismatch playlist=%s '
                                    'songs=%d', remote_id, len(songs))
                        degraded = True
                        data = None
                        break
                    item = None
                media = data.get('media_resources')
                if isinstance(media, dict):
                    media = list(media.values())
                page_songs = []
                if isinstance(media, list):
                    for resource in media[:500]:
                        # Pass the whole resource: an entity dict
                        # with unrelated keys used to shadow a
                        # resource.track beside it, and the
                        # track-key pre-check skipped the song
                        # before track_entity could fall back.
                        song = qishui_song(
                            track_entity(as_dict(resource)))
                        if song:
                            page_songs.append(song)
                effective = item or summary
                # First page with zero songs is a shell whatever
                # the summary claims: track_count=0 shells used
                # to read as a healthy empty playlist and pin
                # for the full 600s detail TTL (sampled 2 of 5
                # details empty-but-healthy, dig round 5). A
                # genuinely empty playlist pays the same path --
                # anonymous fallback, then degraded short TTL --
                # which is the safe side to err on.
                shell = (
                    effective is None
                    or (not songs and not page_songs
                        and summary is None))
                if shell and from_account and attempt == 0:
                    log.warning('qishui playlist detail account '
                                'shell page; anonymous fallback '
                                'playlist=%s', remote_id)
                    degraded = True
                    from . import account_qishui
                    account_qishui.note_degraded()
                    try:
                        data = await anon_page()
                    except Exception:
                        if not songs:
                            raise
                        log.warning('qishui playlist shell fallback '
                                    'failed playlist=%s songs=%d',
                                    remote_id, len(songs),
                                    exc_info=True)
                        data = None
                        break
                    from_account = False
                    continue
                break
            if data is None:
                break
            if shell:
                # Anonymous page is a shell too (or the account
                # shell had no fallback): the empty detail must
                # not enter the healthy cache.
                degraded = True
            if item:
                if summary is None:
                    summary = item
                else:
                    # Later pages repeat the summary, sometimes
                    # poorer (no cover/subtitle/counts): merge
                    # field-wise instead of overwriting the
                    # richer first page wholesale.
                    summary = summary.model_copy(update={
                        'title': item.title or summary.title,
                        'subtitle': (item.subtitle
                                     or summary.subtitle),
                        'cover_url': (item.cover_url
                                      or summary.cover_url),
                        'play_count': max(item.play_count,
                                          summary.play_count),
                        'track_count': max(item.track_count,
                                           summary.track_count)})
            if not summary:
                raise UpstreamProviderError(self.name, 'Incomplete playlist')
            if not isinstance(data.get('media_resources'),
                              (list, dict)):
                # Upstream answers later pages with media_resources=null
                # (measured 2026-12-18: page 1 has 3 tracks + has_more,
                # page 2 null). The Swift client returns what it has;
                # raising here turned every such playlist into a 502.
                # Truncated is degraded (short TTL): it used to pin
                # the partial list for the full detail TTL.
                if songs or not summary.track_count:
                    if songs and summary.track_count > len(ordered):
                        degraded = True
                    break
                raise UpstreamProviderError(self.name, 'Incomplete playlist')
            for song in page_songs:
                ordered.append(song)
                songs.setdefault(song.id, song)
            if len(ordered) >= 10000:
                # Same ceiling as a personal playlist; more pages
                # only grow the response/index without bound.
                log.warning('qishui playlist song cap playlist=%s '
                            'songs=%d', remote_id, len(songs))
                degraded = True
                break
            if not is_true(data.get('has_more')):
                break
            cursor = _cursor_text(data.get('next_cursor'))
            if not cursor or cursor in visited:
                # A repeating/missing cursor with songs already in
                # hand is a truncated playlist, not a failed one:
                # raising here blanked the whole detail (same class
                # as the media_resources=null page above). Marked
                # degraded so the partial list is not pinned for
                # the full detail TTL.
                if songs:
                    log.warning('qishui playlist cursor stalled '
                                'playlist=%s songs=%d', remote_id,
                                len(songs))
                    degraded = True
                    break
                raise UpstreamProviderError(self.name, 'Invalid playlist cursor')
            visited.add(cursor)
        else:
            # Page budget spent with songs collected: serve the
            # partial playlist instead of discarding 40 pages.
            if not songs:
                raise UpstreamProviderError(self.name, 'Playlist exceeds page limit')
            log.warning('qishui playlist page limit playlist=%s songs=%d',
                        remote_id, len(songs))
            degraded = True
        if summary is None or (summary.track_count and not songs):
            raise UpstreamProviderError(self.name, 'No available public tracks')
        if not songs:
            degraded = True
        if summary.track_count > len(ordered):
            # Truncated/unavailable remainder (garbage final
            # page, stalled cursor, null page): the partial
            # list must not pin for the full detail TTL, like
            # the media_resources=null branch already ensured.
            degraded = True
        elif summary.track_count and len(ordered) > summary.track_count:
            # More rows than the playlist holds: cursor pages
            # overlapped (page 2 repeats page 1's last track),
            # so the excess copies are page overlap, not the
            # legit duplicate tracks ordered[] preserves when
            # the total agrees (count=2, pages [1]/[1,2] served
            # [1,1,2] with track_count=3). Drop later duplicate
            # copies down to the upstream total; a list still
            # over total with no duplicates left is upstream
            # count drift and serves as-is.
            seen_ids = set()
            trimmed = []
            excess = len(ordered) - summary.track_count
            for song in ordered:
                if excess and song.id in seen_ids:
                    excess -= 1
                    continue
                seen_ids.add(song.id)
                trimmed.append(song)
            if len(trimmed) != len(ordered):
                log.warning('qishui playlist page overlap trimmed '
                            'playlist=%s songs=%d->%d',
                            remote_id, len(ordered), len(trimmed))
                ordered = trimmed
        now = time.monotonic()
        for song in songs.values():
            key = _term(' '.join((song.title, song.subtitle, song.metadata.get('album', ''))))
            self._songs[song.id] = now, song, key
            self._songs.move_to_end(song.id)
        while len(self._songs) > 12000:
            self._songs.popitem(last=False)
        ordered = ordered[:10000]
        log.info('qishui playlist detail timing playlist=%s '
                 'songs=%d pages=%d degraded=%s ms=%d',
                 remote_id, len(ordered), detail_pages, degraded,
                 int((time.monotonic() - detail_started) * 1000))
        return CatalogDetail(id=remote_id, provider=self.name, title=summary.title,
                             subtitle=summary.subtitle, cover_url=summary.cover_url,
                             play_count=summary.play_count,
                             # Items are deduped and may be truncated by
                             # a null/stalled page; the header count
                             # must describe the list actually served,
                             # not the upstream total incl. unavailable.
                             track_count=len(ordered) or summary.track_count,
                             # Copies: the same objects live in the
                             # search corpus, and a caller mutating
                             # a detail item rewrote the corpus
                             # entry search later served.
                             items=[s.model_copy(deep=True)
                                    for s in ordered]), degraded

    async def _seed_corpus(self) -> None:
        seed_flag = self._feed_account_flag
        async with self._lock:
            if self._songs and time.monotonic() - self._seeded <= 1800:
                return
            if not self._songs and self._seeded \
                    and time.monotonic() - self._seeded <= 60:
                # Concurrent searches queued on this lock each
                # re-ran the whole seed when it produced nothing
                # (5 searches = 5 serial seeds, measured): the
                # 60s cooldown in search only guarded callers
                # that arrived after the failure was recorded.
                return
            if not self._songs \
                    and time.monotonic() - self._seed_failed_at < 60:
                raise UpstreamProviderError(
                    self.name, 'Playlist index not ready')
            try:
                # Seed wide: 3 playlists held only a handful of songs,
                # so almost every query missed Qishui entirely. The
                # official search endpoint needs a signature the
                # server cannot produce (empty body, measured
                # 2026-12-18); account search is tried first in
                # catalog.py and this corpus is the fallback.
                lists = await self.playlists(30)
                semaphore = asyncio.Semaphore(6)

                async def detail(pid):
                    async with semaphore:
                        return await self.playlist(pid)

                seeded = await asyncio.gather(
                    *(detail(p.id) for p in lists),
                    return_exceptions=True)
                failed = sum(isinstance(x, Exception) for x in seeded)
                if failed:
                    log.warning('qishui corpus seeding playlist detail '
                                'failed=%d/%d', failed, len(seeded))
                feeds = await asyncio.gather(
                    # Corpus seeding must not advance (or mark seen in)
                    # the listener's default-mode session.
                    self.feed(mode={'id': 'default', 'scene': ''}, session=False),
                    self.radios(), return_exceptions=True)
                for feed in feeds:
                    if isinstance(feed, Exception):
                        log.warning('qishui corpus seeding feed failed',
                                    exc_info=feed)
                now = time.monotonic()
                for feed in feeds:
                    if isinstance(feed, list):
                        for song in feed:
                            if song.kind == 'song':
                                key = _term(' '.join((song.title, song.subtitle,
                                                      song.metadata.get('album', ''))))
                                self._songs[song.id] = now, song, key
                                # Refresh position too: a renewed
                                # song left at the head blocked the
                                # expiry sweep in search (it stops
                                # at the first fresh entry, so the
                                # stale entries behind it never
                                # expired).
                                self._songs.move_to_end(song.id)
                if self._feed_account_flag != seed_flag:
                    # Account switched while seeding: the corpus
                    # just gathered is the old account's
                    # selection (detail draws wrote it as they
                    # landed, after the switch clear).
                    self._songs.clear()
                    self._seeded = 0.0
                elif self._songs:
                    self._seeded = time.monotonic()
                else:
                    # Every detail/feed failed: stamping _seeded
                    # made the empty corpus look freshly seeded
                    # and the 60s empty-seed guard then blocked
                    # the retry that could fill it.
                    self._seed_failed_at = time.monotonic()
            except UpstreamProviderError:
                self._seed_failed_at = time.monotonic()
                if not self._songs:
                    raise
                log.warning('qishui corpus reseed failed; serving '
                            'stale corpus songs=%d', len(self._songs),
                            exc_info=True)
    async def search_songs(self, query: str, limit: int = 50, offset: int = 0) -> list[CatalogItem]:
        rows, _degraded = await self.search_songs_with_status(
            query, limit, offset)
        return rows

    async def search_songs_with_status(
            self, query: str, limit: int = 50,
            offset: int = 0) -> tuple[list[CatalogItem], bool]:
        rows, degraded, _more = await self.search_page(
            query, limit, offset)
        return rows, degraded

    async def search_page(
            self, query: str, limit: int = 50,
            offset: int = 0) -> tuple[list[CatalogItem], bool, bool]:
        """(rows, degraded, has_more) from the corpus size:
        an exact-fill final page claimed a next page by length
        alone, and a short page is only the end because the
        corpus slice says so."""
        # Clamp/blank-guard before slicing: limit=-1 returned
        # almost the whole corpus, a blank query's empty needle
        # matched every song, and negative offset sliced from
        # the wrong end.
        limit = clamp_int(limit, 1, 100, 50)
        offset = clamp_int(offset, 0, 100000, 0)
        # Cap before _term/split: a 100k-char query built a
        # 100k needle scanned against every corpus index.
        query = string(query)[:512]
        if not _term(query):
            return [], True, False
        self._check_account_flag()
        # Only the public playlist corpus. Never return user favorites as search results.
        if not self._songs:
            if time.monotonic() - self._seed_failed_at < 60:
                # Seed just failed (or produced nothing): every
                # search re-ran playlists+30 details back to
                # back with no cooldown.
                raise UpstreamProviderError(
                    self.name, 'Playlist index not ready')
            await self._seed_corpus()
            if not self._songs:
                self._seed_failed_at = time.monotonic()
        elif time.monotonic() - self._seeded > 1800:
            # Stale corpus still answers: seeding is playlists() plus
            # up to 30 playlist details, and holding every search
            # behind the seed lock for that (the old behaviour) made
            # the first search after each half hour eat seconds --
            # or the catalog timeout -- for a fallback index.
            if (self._seed_task is None or self._seed_task.done()) \
                    and time.monotonic() - self._seed_failed_at >= 60:
                self._seed_task = asyncio.create_task(self._seed_corpus())
                self._seed_task.add_done_callback(
                    lambda task: task.exception()
                    if not task.cancelled() else None)
        cutoff = time.monotonic() - 21600
        # Evict every expired entry, not just from the head: a
        # refreshed song at the head used to shield all the stale
        # entries behind it from expiry forever.
        for key in [k for k, v in self._songs.items() if v[0] < cutoff]:
            del self._songs[key]
        if not self._songs:
            raise UpstreamProviderError(self.name, 'Playlist index not ready')
        needle = _term(query)
        # Order-free token AND: "周杰伦-晴天" concatenates to a
        # string the title+artist index never contains, and the
        # despaced whole query only matched in title order, so
        # "周杰伦 晴天" missed a corpus song indexed
        # "晴天周杰伦..." (measured).
        # Shared tokenization: CJK punctuation separators
        # ("周杰伦、晴天") and >16-token queries behaved
        # differently here than on the other search legs
        # (measured dig500-i).
        terms = search_tokens(query)
        hits = [s for _, s, index in self._songs.values()
                if needle in index
                or (terms and all(t in index for t in terms))]
        # Exact title, then exact artist, then title prefix; the old
        # exact-title-or-id order buried the artist's own songs under
        # every substring hit with a smaller id.
        def artist_exact(song):
            # Subtitle is "A / B": exact-artist must match a
            # segment, not the whole joined string, or a
            # featured singer's own songs buried under
            # substring hits. Token-wise too: "周杰伦 晴天"
            # needle is the joined string, which no title or
            # artist segment ever equals, so the exact song
            # ranked by id among substring hits (measured).
            segments = {_term(part) for part in
                        song.subtitle.split('/')}
            return needle in segments or bool(
                segments & set(terms))
        hits.sort(key=lambda song: (
            _term(song.title) != needle
            and _term(song.title) not in terms,
            not artist_exact(song),
            not _term(song.title).startswith(needle)
            and not any(_term(song.title).startswith(t)
                        for t in terms),
            _term(song.metadata.get('album', '')) != needle
            and _term(song.metadata.get('album', '')) not in terms,
            song.id))
        # Corpus search is the degraded fallback by construction
        # (account search is tried first in catalog.py). Copies,
        # not the corpus objects themselves: a caller mutating a
        # search row (cover fill does) rewrote the corpus entry
        # every later search/detail served.
        return [s.model_copy(deep=True)
                for s in hits[offset:offset + limit]], True, \
            offset + limit < len(hits)

    _params = {'aid': 386088, 'app_name': 'luna_pc', 'region': 'cn'}

    def _parse_radios(self, result, *, preserve_meta=False,
                      expected_flag=None) -> dict:
        from .provider_qishui_data import _cover
        from urllib.parse import parse_qs, urlsplit
        stations = {}
        blocks = result.get('inner_block')
        if isinstance(blocks, dict):
            blocks = list(blocks.values())
        for block in as_list(blocks)[:64]:
            resources = as_dict(block).get('resources')
            if isinstance(resources, dict):
                resources = list(resources.values())
            for res in as_list(resources)[:256]:
                res = as_dict(res)
                if string(res.get('type')).lower() != 'radio':
                    continue
                # id/title spelling variants; float id via
                # cursor_text's integral-float rule.
                # id_text canonicalizes leading zeros like every
                # other qishui id: "0123" is radio 123, but the
                # cursor-text read kept the zeros and the [1-9]
                # pattern below dropped the station whole
                # (measured). First *valid* spelling wins, so a
                # zero resource_id cannot shadow a real id.
                rid = ''
                for key in ('resource_id', 'id', 'radio_id'):
                    value = id_text(res.get(key))
                    if re.fullmatch('[1-9][0-9]{0,19}', value):
                        rid = value
                        break
                style = as_dict(res.get('style'))
                title = (string(style.get('title'))
                         or string(style.get('name'))
                         or string(res.get('title'))
                         or string(res.get('name')))
                if not re.fullmatch('[1-9][0-9]{0,19}', rid) or not title:
                    continue
                covers = style.get('cover_url_list')
                if isinstance(covers, (str, dict)):
                    covers = [covers]
                # Try every cover candidate: a plain-http first
                # entry blanked the station while a usable https
                # second entry sat beside it. First sighting
                # wins for identity/title (later bare repeats
                # must not overwrite or duplicate), but the cover
                # merges field-wise: a coverless first sighting
                # is filled by a later covered repeat.
                cover = next((c for c in (_cover(x)
                                          for x in as_list(covers))
                              if c), '') or next(
                    (c for c in (_cover(res.get(key)) for key in
                                 ('cover_url', 'cover', 'pic_url',
                                  'coverImgUrl')) if c), '')
                existing_station = stations.get(rid)
                if existing_station is None:
                    stations[rid] = CatalogItem(
                        id=rid, provider=self.name, kind='radio',
                        title=title, cover_url=cover)
                elif cover and not existing_station.cover_url:
                    existing_station.cover_url = cover
                # flow_type/trigger_info ride in style.link (the Swift
                # client reads them there); discarding them and
                # hardcoding flow_type=2/'' drew the wrong stream for
                # radios that carry their own.
                query = parse_qs(urlsplit(string(style.get('link'))).query)
                flow = string((query.get('flow_type') or [''])[0])
                trigger = string((query.get('trigger_info') or [''])[0])
                # Merge field-wise, like the station above: a later
                # bare repeat (no link) used to clobber a rich first
                # sighting's flow_type/trigger_info back to 2/'' and
                # draw the wrong stream. flow_type may be negative
                # (the Swift client parses a signed Int).
                # An account switch mid-draw cleared the meta
                # table; this draw belongs to the old account and
                # must not repopulate it for the new one.
                if expected_flag is not None and \
                        self._feed_account_flag != expected_flag:
                    continue
                existing = self._radio_meta.get(rid) or {}
                flow_ok = re.fullmatch(
                    '[+-]?[0-9]{1,9}([.]0+)?', flow)
                if preserve_meta and existing:
                    # Anonymous shelf redraw: its generic
                    # flow_type/trigger_info must not overwrite
                    # the account shelf's meta for this radio;
                    # only fill a radio with no meta at all.
                    continue
                self._radio_meta[rid] = {
                    'flow_type': (int(flow.split('.')[0])
                                  if flow_ok
                                  else existing.get('flow_type', 2)),
                    # A 4k trigger_info rode into every radio
                    # feed payload verbatim.
                    'trigger_info': (trigger[:512]
                                     or existing.get(
                                         'trigger_info', '')),
                }
                self._radio_meta.move_to_end(rid)
                # Only a sighting that actually carried link
                # meta refreshes the timestamp: a bare repeat
                # merging the old values stamped them fresh, so
                # the stale check never fired and truly old meta
                # rode forever.
                if flow_ok or trigger or rid not in self._radio_meta_at:
                    self._radio_meta_at[rid] = time.monotonic()
                    self._radio_meta_at.move_to_end(rid)
                while len(self._radio_meta) > self._RADIO_META_LIMIT:
                    evicted, _ = self._radio_meta.popitem(last=False)
                    self._radio_meta_at.pop(evicted, None)
        return stations

    async def radios(self, limit: int = 100) -> list[CatalogItem]:
        rows, _degraded = await self.radios_with_status(limit)
        return rows

    async def radios_with_status(
            self, limit: int = 100) -> tuple[list[CatalogItem], bool]:
        self._check_account_flag()
        account_flag = self._feed_account_flag
        limit = clamp_int(limit, 1, 100, 100)
        # Logged-in discover/mix first: the anonymous radio shelf is a
        # generic draw (anon-vs-anon overlap 19/30 vs anon-vs-cookie
        # 9/30, 2026-12-19).
        result = None
        radios_deadline = time.monotonic() + self._SHELF_DEADLINE
        try:
            from . import account_qishui
            async with asyncio.timeout(max(
                    1.0, min(8.0, radios_deadline
                             - time.monotonic() - 4.0))):
                result = await account_qishui.discover_mix(-2)
        except Exception as exc:
            if _is_limiter(exc):
                raise
            log.warning('qishui radios account page failed', exc_info=True)
        stations = self._parse_radios(
            result, expected_flag=account_flag) if result else {}
        # Partial-shell floor (dig round 7): an account page
        # answering a handful of stations is a shell, not the
        # ~30-station shelf; accepting it as healthy pinned the
        # short list for the full shelf TTL and never tried the
        # anonymous draw. Below the floor, fall through and
        # keep whichever draw is fuller, marked degraded.
        floor = min(8, limit)
        if len(stations) >= floor:
            self.degraded_radios = False
            log.info('qishui radios via account')
            return list(stations.values())[:limit], False
        partial = stations
        # An account page with no radio resources (stale session
        # answering a shell body) used to raise here instead of
        # falling back: `if result` was truthy for the shell, so the
        # anonymous draw below never ran.
        self.degraded_radios = True
        from . import account_qishui
        account_qishui.note_degraded()
        log.warning('qishui radios anonymous fallback')
        try:
            async with asyncio.timeout(max(
                    0.5, radios_deadline - time.monotonic())):
                result = await self._read(
                    'https://api.qishui.com/luna/pc/discover/mix',
                    params=self._params,
                    json={'block_type': 'discover_playlist_mix',
                          'sub_channel_id': -2,
                          'exposure_radio_list': []})
        except Exception:
            # Bare TimeoutError escaped the provider contract
            # (every other path raises UpstreamProviderError).
            # A partial account shell in hand still beats an
            # error page (round 7: any anonymous failure, not
            # just timeout, keeps the partial shelf).
            if partial:
                log.warning('qishui radios anonymous draw failed; '
                            'serving partial account shelf',
                            exc_info=True)
                return list(partial.values())[:limit], True
            raise UpstreamProviderError(
                self.name, 'Radio metadata unavailable') from None
        stations = self._parse_radios(
            result, preserve_meta=True, expected_flag=account_flag)
        if len(stations) < len(partial):
            stations = partial
        if not stations:
            raise UpstreamProviderError(self.name, 'Radio metadata unavailable')
        return list(stations.values())[:limit], True

    async def modes(self) -> list[dict[str, str]]:
        rows, _degraded = await self.modes_with_status()
        return rows

    async def modes_with_status(
            self) -> tuple[list[dict[str, str]], bool]:
        self._check_account_flag()
        data = await self._read('https://api.qishui.com/luna/pc/feed/mode', params=self._params, json={})
        result = {'default':{'id':'default','title':'默认推荐','scene':''},
                  'familiar':{'id':'familiar','title':'熟悉模式','scene':''},
                  'fresh':{'id':'fresh','title':'新鲜模式','scene':''}}
        scenes = 0
        seen_scenes = set()
        blocks = data.get('feed_mode_block')
        if isinstance(blocks, dict):
            blocks = list(blocks.values())
        for block in as_list(blocks)[:64]:
            entries = as_dict(block).get('feed_mode')
            if isinstance(entries, dict):
                entries = list(entries.values())
            for raw in as_list(entries)[:128]:
                entry = as_dict(raw)
                obj = (as_dict(as_dict(entry.get('entity'))
                               .get('feed_scene_mode'))
                       or as_dict(entry.get('feed_scene_mode'))
                       or entry)
                key = string(obj.get('sub_queue_type'))
                title = (string(entry.get('text'))
                         or string(entry.get('title'))
                         or string(obj.get('text'))
                         or string(obj.get('title')))[:64]
                sid = _cursor_text(obj.get('scene_mode_id'))
                # A scene entry keyed like a built-in mode must not
                # overwrite it (熟悉模式 silently becoming a scene).
                if key in result:
                    continue
                # Cap the scene id like every other upstream id: an
                # unbounded decimal string rode into the feed payload
                # as a giant int (measured: 500-digit sid accepted).
                if re.fullmatch('[a-zA-Z0-9_]{1,64}',key) and title \
                        and re.fullmatch('[1-9][0-9]{0,19}', sid) \
                        and sid not in seen_scenes:
                    # Same scene under two keys drew the same
                    # stream twice with separate seen rings.
                    seen_scenes.add(sid)
                    result[key] = {'id':key,'title':title,'scene':sid}
                    scenes += 1
        # No scene modes parsed (degraded upstream answer) is not the
        # same as "no scene modes exist": flag it so catalog.py
        # caches the short list only briefly. Partial-shell
        # floor (dig round 7): one or two scenes is the same
        # shell answer with a garnish, not the full scene row;
        # it used to pin for the full 1800s modes TTL.
        self.degraded_modes = scenes < 3
        if self.degraded_modes:
            log.warning('qishui modes returned %d scene modes',
                        scenes)
        return list(result.values()), self.degraded_modes

    async def _feed_page_full(self, path: str, payload: dict):
        # No transport retry: a feed page is stateful upstream
        # (request_count/played_media/cursor advance per draw),
        # so re-sending the identical payload after a timeout
        # draws a second, different page and burns it unseen.
        data = await self._read('https://api.qishui.com/luna/pc/feed/' + path,
                                params=self._params, json=payload,
                                _retry=False)
        songs = {}
        items = data.get('items')
        if isinstance(items, dict):
            items = list(items.values())
        for row in as_list(items)[:500]:
            song = qishui_song(track_entity(as_dict(row)))
            if song:
                songs.setdefault(song.id, song)
        cursor = (_cursor_text(data.get('next_cursor'))
                  or _cursor_text(data.get('cursor')))
        has_more = is_true(data.get('has_more'))
        return list(songs.values()), cursor, has_more

    async def _feed_page(self, path: str, payload: dict) -> list[CatalogItem]:
        page = await self._feed_page_full(path, payload)
        return page[0]

    @staticmethod
    def _mode_preference(mode) -> dict:
        mode = mode if isinstance(mode, dict) else {}
        scene = str(mode.get('scene') or '')
        if re.fullmatch('[1-9][0-9]{0,19}', scene):
            return {'feed_preference': {'scene_mode_id': int(scene)}}
        if mode.get('id') in ('familiar', 'fresh'):
            return {'feed_preference': {
                'preference_mode': mode['id']}}
        return {}

    @staticmethod
    def _account_changed_since(flag) -> bool:
        """True when a known account identity is no longer the
        logged-in one. An orphaned old-account draw finishing
        after a switch must not write cooldowns / negative
        caches / meta for the new account. flag=None (logged
        out / not yet restored) is not a switch away."""
        if flag is None:
            return False
        try:
            from . import account_qishui
            return account_qishui.account_identity() != flag
        except Exception:
            return True

    @staticmethod
    def _cancel_prefetch_slots(slots) -> None:
        """Cancel pending/ready prefetch draws and clear the
        table. Merely clearing left orphan tasks holding the
        mode/radio lock for up to the assembly deadline -- the
        new account's refill queued behind a draw that could
        only discard itself, and its failure could still write
        the old account's cooldown over the reset one. The
        current task is never cancelled (a prefetch checking
        the account flag at draw start is itself)."""
        current = None
        try:
            current = asyncio.current_task()
        except RuntimeError:
            pass
        for slot in list(slots.values()):
            task = slot.get('task') if isinstance(slot, dict) else None
            if task is not None and task is not current \
                    and not task.done():
                task.cancel()
        slots.clear()

    def _empty_cache_hit(self, cache, key) -> bool:
        until = cache.get(key)
        if until is None:
            return False
        if until <= time.monotonic():
            cache.pop(key, None)
            return False
        cache.move_to_end(key)
        return True

    def _empty_cache_note(self, cache, key) -> None:
        cache[key] = time.monotonic() + self._ACCOUNT_EMPTY_TTL
        cache.move_to_end(key)
        while len(cache) > self._ARCHIVE_LIMIT:
            cache.popitem(last=False)

    def _check_account_flag(self):
        self._ensure_seen_loaded()
        """Feed/shelf state belongs to whoever is logged in: a
        logout or an A->B switch (connected throughout, so a bool
        flag never flips) must not keep filtering with the previous
        account's seen ring / played_media / shelf ids. The flag
        stores the account identity itself."""
        try:
            from . import account_qishui
            flag = account_qishui.account_identity()
        except Exception:
            flag = None
        if self._feed_account_flag != flag:
            self._feed_account_flag = flag
            # Sessions assembling right now (another mode/radio
            # holds their lock) must not be cleared under their
            # owner: the owner kept marking seen in an orphaned
            # state, the next request started a fresh session,
            # and the batch just served repeated verbatim
            # (measured with a mid-flight A->B switch). Locked
            # sessions stay, stamped with the old account_flag;
            # their next request sees the stamp mismatch and
            # resets then.
            for sessions, locks in (
                    (self._feed_sessions, self._feed_locks),
                    (self._radio_sessions, self._radio_locks)):
                for key in list(sessions):
                    lock = locks.get(key)
                    if lock is None or not lock.locked():
                        # Archive before clearing: logout /
                        # A->B->A used to wipe the seen ring, so
                        # the returning account replayed its
                        # opening batch. The archive is keyed by
                        # the outgoing account, so it can only
                        # restore for that same account.
                        self._archive_session_seen(sessions, key,
                                                   sessions[key])
                        sessions.pop(key, None)
            self._last_shelf_ids = set()
            # Search corpus was seeded from the previous
            # account's shelf/details: it kept answering B's
            # (or anonymous) corpus search with A's selection,
            # and _seeded blocked a reseed for 30 minutes
            # (measured A->B: corpus + fresh seed stamp both
            # survived). Public songs, personal selection.
            self._songs.clear()
            self._seeded = 0.0
            self._radio_meta.clear()
            self._radio_meta_at.clear()
            # Prefetch slots belong to the old account's session:
            # cancel the draws, not just the slots -- an orphan
            # task held the lock and could poison the reset
            # cooldowns with the old account's failure.
            self._cancel_prefetch_slots(self._feed_prefetch)
            self._cancel_prefetch_slots(self._radio_prefetch)
            self._account_empty_until.clear()
            self._radio_account_empty_until.clear()
            self.degraded_shelf = False
            self.degraded_radios = False
            self.degraded_modes = False
            self._seed_failed_at = -3600.0
            # Failure cooldowns belong to the previous account's
            # signer/session too: a fresh login used to stay on the
            # anonymous path for up to 60s because the old account's
            # last page had failed.
            self._account_page_failed_at = -3600.0
            self._radio_failed_at = -3600.0
            self._radio_meta_refill_at.clear()
            log.info('qishui feed sessions reset '
                     '(account identity changed)')

    def _sweep_sessions(self, sessions, locks, now):
        """Idle sweep + LRU cap for session/lock tables keyed by
        client-supplied ids. Locked entries are in use; never evict
        those (their owner re-sweeps on the next request)."""
        for key in list(sessions):
            state = sessions[key]
            lock = locks.get(key)
            if lock is not None and lock.locked():
                continue
            if now - state.get('last_used', now) > self._SESSION_IDLE \
                    or now - state.get('created_at', now) \
                    > self._SESSION_MAX_AGE:
                self._archive_session_seen(sessions, key, state)
                sessions.pop(key, None)
                locks.pop(key, None)
        while len(sessions) > self._SESSION_LIMIT:
            for key in list(sessions):
                lock = locks.get(key)
                if lock is None or not lock.locked():
                    # LRU eviction archived nothing: the evicted
                    # mode/radio replayed its opening batch on
                    # the next tap, exactly like expiry did
                    # before archiving.
                    self._archive_session_seen(sessions, key,
                                               sessions[key])
                    sessions.pop(key, None)
                    locks.pop(key, None)
                    break
            else:
                break
        while len(locks) > self._SESSION_LIMIT:
            for key in list(locks):
                if not locks[key].locked() and key not in sessions:
                    locks.pop(key, None)
                    break
            else:
                break

    def _lock_for(self, locks, key):
        lock = locks.get(key)
        if lock is None:
            lock = locks[key] = asyncio.Lock()
        else:
            locks.move_to_end(key)
        return lock

    @staticmethod
    def _evict_oldest_half(seen):
        """Seen-ring exhaustion recycle: drop the oldest half so
        those songs become eligible again instead of the feed
        returning [] forever once upstream's pool is all seen.
        At least one: a one-song pool recycled zero entries and
        returned [] on every refill forever."""
        for _ in range(max(1, len(seen) // 2) if seen else 0):
            seen.popitem(last=False)

    def _archive_seen(self, archive, key, state):
        seen = state.get('seen') or OrderedDict()
        fill = state.get('fill_seen') or OrderedDict()
        if not seen and not fill:
            return
        archive[key] = {'seen': OrderedDict(seen),
                        'fill_seen': OrderedDict(fill)}
        archive.move_to_end(key)
        while len(archive) > self._ARCHIVE_LIMIT:
            archive.popitem(last=False)
        self._schedule_seen_persist()

    def _archive_feed_seen(self, mode_id, state):
        self._archive_seen(
            self._feed_seen_archive,
            (mode_id, state.get('account_flag'),
             state.get('scene', '')), state)

    def _archive_radio_seen(self, radio, state):
        self._archive_seen(
            self._radio_seen_archive,
            (radio, state.get('account_flag')), state)

    def _archive_session_seen(self, sessions, key, state):
        if sessions is self._feed_sessions:
            self._archive_feed_seen(key, state)
        elif sessions is self._radio_sessions:
            self._archive_radio_seen(key, state)

    @staticmethod
    def _archived_rings(archive, key):
        archived = archive.get(key)
        if archived is None:
            return OrderedDict(), OrderedDict()
        archive.move_to_end(key)
        return (OrderedDict(archived['seen']),
                OrderedDict(archived['fill_seen']))

    # -- seen-ring persistence -------------------------------------
    @staticmethod
    def _seen_path():
        return Path(settings.song_cache_dir) / 'feed-seen.json'

    @staticmethod
    def _seen_persist_ready():
        # The default cache path is the production mount; on a
        # dev/test box that same path exists empty (or holding
        # only these persist files from a previous test run),
        # and loading a test run's rings into the next run
        # filters its songs. Production's dir always carries
        # real cache content. A fresh production install
        # starts persisting once the first song/health file
        # lands -- self-healing, never wrong.
        path = QishuiCatalog._seen_path()
        if str(path.parent) != '/opt/imun/cache':
            return True
        try:
            return any(entry.name not in (
                'feed-seen.json', 'feed-seen.json.tmp',
                'resolve-bench.json', 'resolve-bench.json.tmp')
                for entry in path.parent.iterdir())
        except OSError:
            return False

    @staticmethod
    def _clean_ring(rows):
        ring = OrderedDict()
        if isinstance(rows, list):
            for row in rows[-QishuiCatalog._FEED_SEEN_LIMIT:]:
                if isinstance(row, (list, tuple)) and len(row) == 2:
                    if not isinstance(row[0], str) \
                            or not row[0].strip() \
                            or isinstance(row[1], bool):
                        # str(True)/str({...}) minted junk sids
                        # that occupied ring slots forever.
                        continue
                    sid = row[0].strip()[:64]
                    try:
                        ms = int(row[1])
                    except (TypeError, ValueError, OverflowError):
                        # int(inf) raises OverflowError, which
                        # escaped the old guard; with _seen_loaded
                        # already set, seen recovery died for the
                        # process lifetime (measured).
                        continue
                    if sid:
                        # Duplicate id: newest sighting wins
                        # position too, else eviction dropped
                        # the freshest entry as 'oldest'.
                        ring.pop(sid, None)
                        ring[sid] = max(0, min(ms, 86_400_000))
        return ring

    def _ensure_seen_loaded(self):
        """Merge persisted rings into the archives, once.

        Live sessions of the previous process come back as
        archives: the next feed restores the ring with a fresh
        request_count, exactly the session-expiry path. A ring
        already in memory (this process served first) wins."""
        if self._seen_loaded:
            return
        self._seen_loaded = True
        cls = type(self)
        if not cls._seen_persist_loaded:
            cls._seen_persist_loaded = True
            if not self._seen_persist_ready():
                return
            try:
                raw = self._seen_path().read_bytes()[:4_194_304]
                data = json.loads(raw)
                saved = float(data.get('saved_at') or 0)
                now = time.time()
                if data.get('version') == 1 and \
                        now - cls._SEEN_PERSIST_MAX_AGE <= saved \
                        <= now + 3600:
                    cls._seen_persist_cache = (
                        data.get('feed') or [],
                        data.get('radio') or [])
            except FileNotFoundError:
                pass
            except Exception:
                log.warning('qishui seen load failed; starting '
                            'with empty rings', exc_info=True)
        cache = cls._seen_persist_cache
        if not cache:
            return
        feed_rows, radio_rows = cache
        # A dict/str here (hand-edited or torn persist file)
        # sliced into a TypeError outside the load try, after
        # _seen_loaded was set: every ring stayed unrestored.
        if not isinstance(feed_rows, list):
            feed_rows = []
        if not isinstance(radio_rows, list):
            radio_rows = []
        restored = 0
        for row in feed_rows[-self._ARCHIVE_LIMIT:]:
            if not isinstance(row, list) or len(row) != 5:
                continue
            mode_id, account, scene = row[0], row[1], row[2]
            if not isinstance(mode_id, str) or not mode_id \
                    or not (account is None
                            or isinstance(account, str)) \
                    or not isinstance(scene, str):
                continue
            key = (mode_id, account, scene)
            if key in self._feed_seen_archive:
                continue
            seen = self._clean_ring(row[3])
            fill = self._clean_ring(row[4])
            if seen or fill:
                self._feed_seen_archive[key] = {
                    'seen': seen, 'fill_seen': fill}
                restored += len(seen) + len(fill)
        for row in radio_rows[-self._ARCHIVE_LIMIT:]:
            if not isinstance(row, list) or len(row) != 4:
                continue
            radio, account = row[0], row[1]
            if not isinstance(radio, str) or not radio \
                    or not (account is None
                            or isinstance(account, str)):
                continue
            key = (radio, account)
            if key in self._radio_seen_archive:
                continue
            seen = self._clean_ring(row[2])
            fill = self._clean_ring(row[3])
            if seen or fill:
                self._radio_seen_archive[key] = {
                    'seen': seen, 'fill_seen': fill}
                restored += len(seen) + len(fill)
        if restored:
            log.info('qishui seen rings restored entries=%d',
                     restored)

    def _seen_snapshot(self):
        def rows(ring):
            return [[sid, ms] for sid, ms in
                    list((ring or {}).items())
                    [-self._FEED_SEEN_LIMIT:]]
        def usable(account):
            # obj:<id> is a per-process fallback identity; it
            # can never match after a restart.
            return account is None or (
                isinstance(account, str)
                and not account.startswith('obj:'))
        feed = OrderedDict()
        for (mode_id, account, scene), entry in \
                self._feed_seen_archive.items():
            if usable(account):
                feed[(mode_id, account, scene)] = [
                    mode_id, account, scene,
                    rows(entry.get('seen')),
                    rows(entry.get('fill_seen'))]
        for mode_id, state in self._feed_sessions.items():
            account = state.get('account_flag')
            if usable(account):
                scene = state.get('scene', '')
                key = (mode_id, account, scene)
                feed[key] = [
                    mode_id, account, scene,
                    rows(state.get('seen')),
                    rows(state.get('fill_seen'))]
                # Live ring overwriting its old archive slot
                # kept the archive's position: at the archive
                # cap the [-LIMIT:] truncation dropped the LIVE
                # session's ring and kept stale archives
                # (measured m0 live ring lost). Live = newest.
                feed.move_to_end(key)
        radio = OrderedDict()
        for (radio_id, account), entry in \
                self._radio_seen_archive.items():
            if usable(account):
                radio[(radio_id, account)] = [
                    radio_id, account, rows(entry.get('seen')),
                    rows(entry.get('fill_seen'))]
        for radio_id, state in self._radio_sessions.items():
            account = state.get('account_flag')
            if usable(account):
                key = (radio_id, account)
                radio[key] = [
                    radio_id, account, rows(state.get('seen')),
                    rows(state.get('fill_seen'))]
                radio.move_to_end(key)  # live = newest (above)
        cls = type(self)
        with cls._seen_seq_lock:
            cls._seen_snapshot_seq += 1
            seq = cls._seen_snapshot_seq
        return {'version': 1, 'saved_at': time.time(), '_seq': seq,
                'feed': [r for r in feed.values()
                         if r[3] or r[4]][-self._ARCHIVE_LIMIT:],
                'radio': [r for r in radio.values()
                          if r[2] or r[3]][-self._ARCHIVE_LIMIT:]}

    def _schedule_seen_persist(self):
        """Mark dirty; snapshot+write debounced off the response
        path. The snapshot itself is O(archive): at the 512-entry
        archive cap with full rings it measured ~272ms of
        synchronous list building in front of the feed response
        (3 live modes: 0.2ms), and a session sweep archiving many
        rings paid it per archive. On the event loop a worker
        task snapshots after the debounce window (the loop owns
        the rings, so the snapshot is still race-free) and writes
        off-thread; a burst of commits coalesces into one write
        of the latest. Without a running loop (sync callers) the
        old snapshot-now + timer write applies."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            try:
                payload = self._seen_snapshot()
            except Exception:
                log.warning('qishui seen snapshot failed',
                            exc_info=True)
                return
            with self._seen_lock:
                self._seen_pending = payload
                if self._seen_timer is not None and \
                        self._seen_timer.is_alive():
                    return
                self._seen_timer = threading.Timer(
                    2.0, self._flush_seen_persist)
                self._seen_timer.daemon = True
                self._seen_timer.start()
            return
        self._seen_dirty = True
        task = self._seen_task
        if task is None or task.done():
            self._seen_task = asyncio.create_task(
                self._seen_persist_worker())
            self._seen_task.add_done_callback(
                lambda t: t.exception()
                if not t.cancelled() else None)

    async def _seen_persist_worker(self):
        await asyncio.sleep(2.0)
        while self._seen_dirty:
            self._seen_dirty = False
            try:
                payload = self._seen_snapshot()
            except Exception:
                log.warning('qishui seen snapshot failed',
                            exc_info=True)
                return
            await asyncio.to_thread(
                self._write_seen_payload, payload)

    def _write_seen_payload(self, payload):
        if payload is None or not self._seen_persist_ready():
            return
        with self._seen_write_lock:
            # Writes can land out of order (a cancelled worker's
            # to_thread write vs the shutdown flush): an older
            # snapshot overwriting a newer one replayed the
            # last batch after restart (measured new-then-old
            # write left the old ring on disk).
            key = (payload.get('_seq') or 0,
                   payload.get('saved_at') or 0)
            cls = type(self)
            if key < cls._seen_last_write_key:
                return
            cls._seen_last_write_key = key
            payload = {k: v for k, v in payload.items()
                       if k != '_seq'}
            try:
                path = self._seen_path()
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_name(
                    path.name + '.' + str(threading.get_ident())
                    + '.tmp')
                tmp.write_text(json.dumps(payload),
                               encoding='utf-8')
                os.replace(tmp, path)
            except OSError:
                log.warning('qishui seen persist failed',
                            exc_info=True)

    def _flush_seen_persist(self, force=False):
        with self._seen_lock:
            payload, self._seen_pending = self._seen_pending, None
            self._seen_timer = None
        if payload is None and self._seen_dirty:
            task = self._seen_task
            if task is not None and not task.done() and not force:
                # The loop worker owns the snapshot; it writes
                # within its debounce window.
                return
            if task is not None and not task.done():
                # Shutdown flush: the worker is still inside
                # its 2s debounce and the process is leaving --
                # deferring to it lost the last batch's seen
                # ring, replaying it after restart (and this
                # flush was never wired into lifespan at all).
                # Cancel it; snapshot+write now. A worker
                # already writing an older payload holds the
                # write lock first, so this newer write lands
                # last.
                task.cancel()
            self._seen_dirty = False
            try:
                payload = self._seen_snapshot()
            except Exception:
                log.warning('qishui seen snapshot failed',
                            exc_info=True)
                return
        self._write_seen_payload(payload)

    def _session_expired(self, state, now):
        return (now - state.get('last_used', now) > self._SESSION_IDLE
                or now - state.get('created_at', now)
                > self._SESSION_MAX_AGE)

    def _feed_soft_stop(self, collected_count, started) -> bool:
        """Usable batch in hand and the soft assembly budget spent:
        another serial page (~1.5s for 6 songs) delays the first
        song more than the extra queue depth is worth.

        Widened single draw (dig round 5): a repeat-heavy first
        page yielding 3-5 fresh songs used to pay a second
        serial draw in front of the tap to reach 6. Three-plus
        fresh songs is a playable batch; the background
        prefetch/refill tops the queue up while they play. Only
        after a real page's worth of time, so a fast page still
        tops up in the same assembly."""
        if collected_count >= self._FEED_SOFT_TARGET:
            return time.monotonic() - started \
                >= self._FEED_SOFT_DEADLINE
        return collected_count >= 3 \
            and time.monotonic() - started >= 1.2

    @staticmethod
    def _played(seen) -> list[dict]:
        # Cap at 24h: a malformed duration_ms (bounded only at
        # 1e15 by the schema) rode into played_media verbatim
        # and could draw an error page for the whole session.
        return [{'media_id': sid, 'type': 'track',
                 'duration': max(1, min(mills, 86_400_000) // 1000),
                 'played_mills': max(0, min(mills, 86_400_000))}
                for sid, mills in list(seen.items())[-QishuiCatalog._FEED_PLAYED_LIMIT:][::-1]]

    async def feed(self, *, radio=None, mode=None, session: bool = True) -> list[CatalogItem]:
        rows, _degraded = await self.feed_with_status(
            radio=radio, mode=mode, session=session)
        return rows

    async def feed_with_status(self, *, radio=None, mode=None,
                               session: bool = True
                               ) -> tuple[list[CatalogItem], bool]:
        if radio:
            return await self._radio_feed(radio)
        if not session:
            # Anonymous one-shot page (search-corpus seeding only): never
            # touches the listener session below.
            songs = await self._feed_page('song-tab', {
                'is_first_request': True, 'played_media': [],
                **self._mode_preference(mode)})
            if not songs:
                raise UpstreamProviderError(self.name, 'Public feed unavailable')
            return songs, True
        return await self._mode_feed(
            mode if isinstance(mode, dict) and mode.get('id')
            else {'id': 'default', 'scene': ''})

    def _radio_meta_fresh(self, radio, now) -> bool:
        if radio in self._radio_meta and now \
                - self._radio_meta_at.get(radio, now) \
                <= self._SESSION_IDLE:
            self._radio_meta.move_to_end(radio)
            return True
        return False

    async def _refill_radio_meta(self, radio, deadline):
        """radio_meta lives only in memory: after a restart a feed
        request arriving before any radios() draw sent the default
        flow_type=2/trigger_info='' and drew the wrong stream.
        Refill from the radio shelf, bounded by the feed deadline.

        Backoff is the point: a redraw that fails or does not
        contain this radio (the shelf draw is random) used to
        retry after 60s, so every refill minutes later paid
        another whole-shelf draw in front of the batch, forever.
        Missing meta retries after 5 minutes, stale-but-usable
        meta after 30. Concurrent radios share one redraw."""
        now = time.monotonic()
        if self._radio_meta_fresh(radio, now):
            return
        cooldown = (self._RADIO_META_STALE_COOLDOWN
                    if radio in self._radio_meta
                    else self._RADIO_META_MISSING_COOLDOWN)
        if now - self._radio_meta_refill_at.get(radio, -3600.0) \
                < cooldown:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 1:
            return
        try:
            async with asyncio.timeout(min(5.0, remaining - 0.5)):
                async with self._radio_meta_refill_lock:
                    # Another radio's redraw may have filled (or
                    # just attempted) this meta while we queued.
                    now = time.monotonic()
                    if self._radio_meta_fresh(radio, now):
                        return
                    cooldown = (
                        self._RADIO_META_STALE_COOLDOWN
                        if radio in self._radio_meta
                        else self._RADIO_META_MISSING_COOLDOWN)
                    if now - self._radio_meta_refill_at.get(
                            radio, -3600.0) < cooldown:
                        return
                    self._radio_meta_refill_at[radio] = now
                    self._radio_meta_refill_at.move_to_end(radio)
                    while len(self._radio_meta_refill_at) \
                            > self._ARCHIVE_LIMIT:
                        self._radio_meta_refill_at.popitem(
                            last=False)
                    await self.radios()
        except Exception:
            log.warning('qishui radio meta refill failed radio=%s',
                        radio, exc_info=True)

    @staticmethod
    def _radio_work(state) -> dict:
        return {'cursor': state.get('cursor', ''),
                'cursor_source': state.get('cursor_source'),
                'seen': OrderedDict(state.get('seen') or ()),
                'fill_seen': OrderedDict(
                    state.get('fill_seen') or ()),
                'account_flag': state.get('account_flag')}

    @staticmethod
    def _commit_radio_work(state, work) -> None:
        state['cursor'] = work['cursor']
        state['cursor_source'] = work['cursor_source']
        for key in ('seen', 'fill_seen'):
            ring = state.setdefault(key, OrderedDict())
            ring.clear()
            ring.update(work[key])

    def _schedule_radio_prefetch(self, radio, state) -> None:
        if radio in self._radio_prefetch:
            return
        slot = {'task': None, 'ready': None, 'state': state,
                'account_flag': state.get('account_flag')}
        self._radio_prefetch[radio] = slot
        try:
            task = asyncio.create_task(
                self._prefetch_radio_feed(radio, slot))
        except Exception:
            self._radio_prefetch.pop(radio, None)
            log.warning('qishui radio prefetch schedule failed '
                        'radio=%s', radio, exc_info=True)
            return
        slot['task'] = task
        task.add_done_callback(
            lambda t: t.exception() if not t.cancelled() else None)

    async def _prefetch_radio_feed(self, radio, slot) -> None:
        token = _background_draw.set(True)
        lock = self._lock_for(self._radio_locks, radio)
        try:
            async with lock:
                if self._radio_prefetch.get(radio) is not slot:
                    return
                self._check_account_flag()
                state = self._radio_sessions.get(radio)
                now = time.monotonic()
                if state is None or state is not slot['state'] \
                        or self._session_expired(state, now) \
                        or state.get('account_flag',
                                     self._feed_account_flag) \
                        != self._feed_account_flag \
                        or slot['account_flag'] \
                        != self._feed_account_flag:
                    self._radio_prefetch.pop(radio, None)
                    return
                work = self._radio_work(state)
                try:
                    collected, degraded, anon = \
                        await self._assemble_radio_feed(
                            radio, work, now,
                            report_degraded=False,
                            deadline_seconds=self._PREFETCH_DEADLINE)
                except asyncio.CancelledError:
                    self._radio_prefetch.pop(radio, None)
                    raise
                except Exception:
                    log.warning('qishui radio prefetch failed '
                                'radio=%s; next refill draws live',
                                radio, exc_info=True)
                    self._radio_prefetch.pop(radio, None)
                    return
                if not collected:
                    log.info('qishui radio prefetch empty '
                             'radio=%s degraded=%s', radio, degraded)
                    self._radio_prefetch.pop(radio, None)
                    return
                slot['ready'] = (collected, degraded, anon, work,
                                 time.monotonic())
                log.info('qishui radio prefetch ready radio=%s '
                         'songs=%d degraded=%s ms=%d', radio,
                         len(collected), degraded,
                         int((time.monotonic() - now) * 1000))
        except asyncio.CancelledError:
            if self._radio_prefetch.get(radio) is slot:
                self._radio_prefetch.pop(radio, None)
            raise
        finally:
            _background_draw.reset(token)

    async def _radio_feed(self, radio: str) -> tuple[list[CatalogItem], bool]:
        """Radio refills are a session, like mode feeds: the Swift
        client threads next_cursor + played_media through every page
        and sends the radio's own flow_type/trigger_info. The server
        used to send cursor='' / played_media=[] / flow_type=2 every
        time, so the refresh button and every refill redrew the same
        opening batch."""
        lock = self._lock_for(self._radio_locks, radio)
        async with lock:
            self._check_account_flag()
            now = time.monotonic()
            self._sweep_sessions(self._radio_sessions,
                                 self._radio_locks, now)
            state = self._radio_sessions.get(radio)
            if state is None or self._session_expired(state, now) \
                    or state.get('account_flag',
                                 self._feed_account_flag) \
                    != self._feed_account_flag:
                # Carry seen across expiry (same account): a
                # fresh cursor with an empty ring replayed the
                # opening batch. Archive the outgoing ring
                # first so a later return to that account
                # restores it; restore from the archive when
                # this session is new to this account.
                carry_seen, carry_fill = OrderedDict(), OrderedDict()
                if state is not None:
                    self._archive_radio_seen(radio, state)
                    if state.get('account_flag',
                                 self._feed_account_flag) \
                            == self._feed_account_flag:
                        carry_seen = OrderedDict(
                            state.get('seen') or ())
                        carry_fill = OrderedDict(
                            state.get('fill_seen') or ())
                if not carry_seen and not carry_fill:
                    carry_seen, carry_fill = self._archived_rings(
                        self._radio_seen_archive,
                        (radio, self._feed_account_flag))
                state = {'cursor': '', 'cursor_source': None,
                         'seen': carry_seen, 'fill_seen': carry_fill,
                         'account_flag': self._feed_account_flag,
                         'created_at': now, 'last_used': now}
                self._radio_sessions[radio] = state
            else:
                self._radio_sessions.move_to_end(radio)
            state['last_used'] = now
            slot = self._radio_prefetch.get(radio)
            if slot is not None and slot['ready'] is not None:
                collected, degraded, anon, work, ready_at = \
                    slot['ready']
                ttl = (self._PREFETCH_DEGRADED_TTL if degraded
                       else self._PREFETCH_TTL)
                self._radio_prefetch.pop(radio, None)
                if slot['state'] is state \
                        and slot['account_flag'] \
                        == self._feed_account_flag \
                        and now - ready_at <= ttl:
                    self._commit_radio_work(state, work)
                    self._schedule_seen_persist()
                    if anon:
                        from . import account_qishui
                        account_qishui.note_degraded()
                    log.info('qishui radio prefetch hit radio=%s '
                             'songs=%d degraded=%s age_ms=%d',
                             radio, len(collected), degraded,
                             int((now - ready_at) * 1000))
                    self._schedule_radio_prefetch(radio, state)
                    return collected, degraded
                log.info('qishui radio prefetch discarded '
                         'radio=%s age_ms=%d degraded=%s', radio,
                         int((now - ready_at) * 1000), degraded)
            elif slot is not None and slot['state'] is not state:
                # Pending draw for a replaced session: cancel
                # the orphan instead of letting it queue on the
                # lock ahead of this session's own prefetch.
                self._radio_prefetch.pop(radio, None)
                task = slot.get('task')
                if task is not None and not task.done():
                    task.cancel()
            work = self._radio_work(state)
            try:
                collected, degraded, _anon = \
                    await self._assemble_radio_feed(
                        radio, work, now)
            finally:
                self._commit_radio_work(state, work)
                self._schedule_seen_persist()
            log.info('qishui radio feed timing radio=%s songs=%d '
                     'degraded=%s ms=%d', radio, len(collected),
                     degraded,
                     int((time.monotonic() - now) * 1000))
            if collected:
                self._schedule_radio_prefetch(radio, state)
            return collected, degraded

    async def _assemble_radio_feed(self, radio, work, now, *,
                                   report_degraded=True,
                                   deadline_seconds=None):
        """One radio assembly against the work copy; returns
        (collected, degraded, anon_fallback). Caller holds the
        radio lock and decides when the copy commits (live:
        always; prefetch: only on delivery)."""
        seen: OrderedDict[str, int] = work['seen']
        # Anonymous-fill songs get their own ring while an
        # account is logged in: they must not pollute the
        # account seen ring, but unmarked they were re-served
        # verbatim on every refill. fill_seen filters later
        # pages from any source. With no account logged in the
        # anonymous stream IS the stream, so its songs belong
        # in seen (played_media continuity).
        fill_seen: OrderedDict[str, int] = work.setdefault(
            'fill_seen', OrderedDict())
        had_seen = bool(seen or fill_seen)
        collected: list[CatalogItem] = []
        collected_ids: set[str] = set()
        degraded = False
        anon_fallback = False
        background = not report_degraded
        deadline = now + (deadline_seconds
                          if deadline_seconds is not None
                          else self._FEED_DEADLINE)
        await self._refill_radio_meta(radio, deadline)
        meta = self._radio_meta.get(radio) or {}
        # Two rounds: the second only when the first came back
        # empty on pure repeats (pool exhausted). An empty page
        # is not exhaustion -- a shell/outage empty used to
        # halve the seen ring and discard the cursor, then
        # return [] anyway. Deadline expiry is not exhaustion
        # either.
        deadline_hit = False
        account_empty_seen = False
        cursor_snapshot = (work['cursor'], work.get('cursor_source'))
        try:
            for recycle_round in range(2):
                wrapped = False
                saw_repeat = False
                saw_empty = False
                for _ in range(self._FEED_MAX_PAGES):
                    remaining = deadline - time.monotonic()
                    if len(collected) >= self._FEED_TARGET:
                        break
                    if remaining <= 0.5:
                        deadline_hit = True
                        break
                    if self._feed_soft_stop(len(collected), now):
                        log.info('qishui radio feed soft stop '
                                 'radio=%s collected=%d ms=%d',
                                 radio, len(collected),
                                 int((time.monotonic() - now)
                                     * 1000))
                        break
                    # A cursor belongs to the stream that issued
                    # it: each source resumes only its own
                    # cursor, else starts at the top and the
                    # seen rings filter what was served.
                    def payload_for(source):
                        return {'radio_id': radio,
                                'cursor': (work['cursor']
                                           if work.get('cursor_source')
                                           == source else ''),
                                'flow_type': meta.get('flow_type', 2),
                                'trigger_info': meta.get(
                                    'trigger_info', ''),
                                'played_media': self._played(seen)}
                    page = None
                    page_source = None
                    account_empty = account_empty_seen
                    account_cursor = ''
                    if not account_empty_seen and \
                            self._empty_cache_hit(
                                self._radio_account_empty_until,
                                radio):
                        # Negative-cached empty: skip the
                        # account page entirely this draw.
                        account_empty = True
                        account_empty_seen = True
                    elif not account_empty_seen and \
                            time.monotonic() \
                            - self._radio_failed_at >= 60:
                        try:
                            from . import account_qishui
                            async with asyncio.timeout(
                                    min(8, remaining)):
                                page = await account_qishui.radio_feed_page_full(
                                    payload_for('account'))
                        except Exception as exc:
                            if _is_limiter(exc):
                                if collected:
                                    return collected, True, anon_fallback
                                if not background:
                                    # Cool down until the hint
                                    # expires, not a flat 60s.
                                    self._radio_failed_at = \
                                        time.monotonic() + max(
                                            0, (exc.retry_after or 60)
                                            - 60)
                                raise
                            if not background and not \
                                    self._account_changed_since(
                                        work.get('account_flag')):
                                self._radio_failed_at = \
                                    time.monotonic()
                            log.warning('qishui radio account page failed '
                                        'radio=%s', radio,
                                        exc_info=True)
                            page = None
                        if page is None and not background and not \
                                self._account_changed_since(
                                    work.get('account_flag')):
                            # Not logged in / signer down: cool
                            # down so every refill does not
                            # re-pay the failure. A background
                            # draw never writes the cooldown --
                            # it would poison the live refill.
                            self._radio_failed_at = time.monotonic()
                    if page is not None and page[0]:
                        page_source = 'account'
                        self._radio_account_empty_until.pop(
                            radio, None)
                        log.info('qishui radio via account radio=%s '
                                 'songs=%d', radio, len(page[0]))
                    else:
                        if page is not None:
                            # Account page succeeded but empty:
                            # anonymous fill keeps the radio
                            # playable; generic songs go to
                            # fill_seen, never the account ring.
                            account_empty = True
                            account_empty_seen = True
                            account_cursor = _cursor_text(page[1])
                            page = None
                            if not background and not \
                                    self._account_changed_since(
                                        work.get('account_flag')):
                                self._empty_cache_note(
                                    self._radio_account_empty_until,
                                    radio)
                        if not anon_fallback and report_degraded:
                            from . import account_qishui
                            account_qishui.note_degraded()
                        anon_fallback = True
                        degraded = True
                        log.warning('qishui radio anonymous fallback '
                                    'radio=%s', radio)
                        try:
                            async with asyncio.timeout(
                                    max(0.5,
                                        deadline - time.monotonic())):
                                page = await self._feed_page_full(
                                    'radio/tracks',
                                    payload_for('anon'))
                            page_source = 'anon'
                        except Exception:
                            if collected:
                                log.warning(
                                    'qishui radio page failed after '
                                    'collecting radio=%s songs=%d',
                                    radio, len(collected),
                                    exc_info=True)
                                break
                            if had_seen and deadline \
                                    - time.monotonic() <= 0.5:
                                deadline_hit = True
                                break
                            raise
                        if account_empty and not page[0] \
                                and account_cursor:
                            page = (page[0], account_cursor, page[2])
                            page_source = 'account'
                    songs, cursor, has_more = page
                    cursor = _cursor_text(cursor)
                    if not songs:
                        # Empty page: not exhaustion. Keep the
                        # seen rings; advance only a cursor
                        # that demonstrably moves (or adopt the
                        # account cursor), never wrap/clear it.
                        saw_empty = True
                        if account_cursor:
                            work['cursor'] = account_cursor
                            work['cursor_source'] = 'account'
                        elif has_more and cursor \
                                and cursor != work['cursor']:
                            work['cursor'] = cursor
                            work['cursor_source'] = page_source
                        break
                    consumed = True
                    for song in songs:
                        if len(collected) >= self._FEED_TARGET:
                            # Surplus stays unseen and the
                            # cursor stays put, so the next
                            # request redraws this page.
                            consumed = False
                            break
                        if song.kind != 'song' \
                                or song.provider != self.name \
                                or not song.id.strip() \
                                or not song.title:
                            continue
                        if song.id in seen \
                                or song.id in fill_seen:
                            saw_repeat = True
                            continue
                        if song.id in collected_ids:
                            continue
                        collected.append(song)
                        collected_ids.add(song.id)
                        # P1: anonymous fill while logged in
                        # (account empty, failed, cooled down,
                        # or negative-cached) goes to
                        # fill_seen. Only the account stream --
                        # or the anonymous stream when nobody
                        # is logged in -- marks seen.
                        ring = fill_seen if (
                            account_empty
                            or (page_source == 'anon'
                                and work.get('account_flag')
                                is not None)) else seen
                        ring[song.id] = song.duration_ms or 30000
                        while len(ring) > self._FEED_SEEN_LIMIT:
                            ring.popitem(last=False)
                    if not consumed:
                        break
                    if has_more and cursor \
                            and cursor != work['cursor']:
                        work['cursor'] = cursor
                        work['cursor_source'] = page_source
                    elif not wrapped \
                            and len(collected) < self._FEED_TARGET:
                        wrapped = True
                        work['cursor'] = ''
                        work['cursor_source'] = None
                    else:
                        work['cursor'] = ''
                        work['cursor_source'] = None
                        break
                if collected or not had_seen or recycle_round \
                        or deadline_hit or saw_empty \
                        or not saw_repeat:
                    break
                if deadline - time.monotonic() <= 0.5:
                    deadline_hit = True
                    break
                log.info('qishui radio seen exhausted radio=%s '
                         'seen=%d; recycling oldest half',
                         radio, len(seen))
                self._evict_oldest_half(seen)
                self._evict_oldest_half(fill_seen)
                work['cursor'] = ''
                work['cursor_source'] = None
        except asyncio.CancelledError:
            # Unserved collected songs leave the rings and the
            # cursor does not advance past an unheard batch.
            for song_id in collected_ids:
                seen.pop(song_id, None)
                fill_seen.pop(song_id, None)
            work['cursor'], work['cursor_source'] = cursor_snapshot
            raise
        if deadline_hit and len(collected) < self._FEED_TARGET:
            degraded = True
            log.warning('qishui radio feed deadline radio=%s '
                        'collected=%d', radio, len(collected))
        if not collected:
            if not had_seen:
                raise UpstreamProviderError(
                    self.name, 'Public feed unavailable')
            # An empty batch is never a healthy draw, even when
            # the account pages answered cleanly (pure repeats
            # after recycle, empty shell, invalid rows).
            degraded = True
        return collected, degraded, anon_fallback

    async def account_feed_page(self, mode, payload, timeout=8) -> list[CatalogItem] | None:
        """Logged-in page for a mode feed, or None to fall back to the
        anonymous public page. 熟悉模式 used to go out anonymous with
        only aid/app_name/region: upstream cannot attribute
        preference_mode=familiar to anyone, so it served generic
        mainstream songs (0/29 by recently-played artists, measured
        2026-12-19) instead of the account's familiar stream (9/29,
        3 exact recent tracks, signed+cookie). Bounded so a slow
        signer/restore cannot eat the whole catalog timeout."""
        background = _background_draw.get()
        empty_key = (mode.get('id'), mode.get('scene', ''))
        if self._empty_cache_hit(self._account_empty_until,
                                 empty_key):
            # Negative-cached empty (live draw observed it):
            # answer [] so the assembly takes the account-empty
            # fill path without re-paying the account page.
            return []
        if time.monotonic() - self._account_page_failed_at < 60:
            # The signer/restore just failed; _mode_feed pages up to
            # four times per request and every request retried the
            # same 8s-bounded failure before falling back. Cool down
            # and go anonymous immediately instead.
            return None
        try:
            from . import account_qishui
            identity = account_qishui.account_identity()
        except Exception:
            identity = None
        try:
            from . import account_qishui
            async with asyncio.timeout(timeout):
                page = await account_qishui.mode_feed_page(payload)
        except Exception as exc:
            # A background draw never writes the cooldown, and
            # an orphaned old-account draw must not poison the
            # new account's reset cooldown.
            if not background and not \
                    self._account_changed_since(identity):
                self._account_page_failed_at = time.monotonic() + (
                    max(0, (exc.retry_after or 60) - 60)
                    if _is_limiter(exc) else 0)
            log.warning('qishui mode feed account page failed mode=%s',
                        mode['id'], exc_info=True)
            if _is_limiter(exc):
                # Anonymous fill is the same host: a second hit
                # inside the window, masking the typed wait.
                # The assembly serves collected songs or raises.
                raise
            return None
        if page is None:
            if not background and not \
                    self._account_changed_since(identity):
                self._account_page_failed_at = time.monotonic()
        elif not page:
            # Empty-but-successful is not a signer failure (no
            # failure cooldown), but it is negative-cached per
            # mode: the immediate prefetch and fast refills go
            # straight to fill instead of re-asking a shell
            # account page every draw. Background draws read
            # the cache, never write it.
            if not background and not \
                    self._account_changed_since(identity):
                self._empty_cache_note(self._account_empty_until,
                                       empty_key)
        else:
            self._account_empty_until.pop(empty_key, None)
            log.info('qishui mode feed via account mode=%s songs=%d',
                     mode['id'], len(page))
        return page

    @staticmethod
    def _mode_work(state) -> dict:
        """Mutable copy of the session fields a feed assembly
        advances. Assembly marks seen / bumps request_count in
        the copy; _commit_mode_work is the only way back into
        the session, so a discarded assembly (prefetch TTL /
        account switch / failure) leaves no trace."""
        return {'request_count': state['request_count'],
                'started_at': state['started_at'],
                'seen': OrderedDict(state['seen']),
                'fill_seen': OrderedDict(
                    state.get('fill_seen') or ()),
                'account_flag': state.get('account_flag')}

    @staticmethod
    def _commit_mode_work(state, work) -> None:
        state['request_count'] = work['request_count']
        state['started_at'] = work['started_at']
        # In place: ring object identity is part of the session
        # other code may already hold.
        for key in ('seen', 'fill_seen'):
            ring = state.setdefault(key, OrderedDict())
            ring.clear()
            ring.update(work[key])

    def _schedule_mode_prefetch(self, mode, state) -> None:
        """Draw the next familiar batch in the background.
        Single-flight per mode: a pending/ready slot is the next
        batch already, scheduling another would draw (and waste)
        a second one. The task queues on the mode lock, so a
        refill arriving mid-draw simply waits out the remainder
        of the same page it would have drawn live."""
        if mode['id'] not in self._PREFETCH_MODES:
            return
        if mode['id'] in self._feed_prefetch:
            return
        slot = {'task': None, 'ready': None, 'state': state,
                'account_flag': state.get('account_flag'),
                'scene': mode.get('scene', '')}
        self._feed_prefetch[mode['id']] = slot
        try:
            task = asyncio.create_task(
                self._prefetch_mode_feed(dict(mode), slot))
        except Exception:
            # A slot with no task blocked scheduling forever.
            self._feed_prefetch.pop(mode['id'], None)
            log.warning('qishui mode feed prefetch schedule '
                        'failed mode=%s', mode['id'],
                        exc_info=True)
            return
        slot['task'] = task
        # _prefetch_mode_feed logs and swallows its own failures;
        # retrieve anything unexpected so it is not lost.
        task.add_done_callback(
            lambda t: t.exception() if not t.cancelled() else None)

    async def _prefetch_mode_feed(self, mode, slot) -> None:
        token = _background_draw.set(True)
        lock = self._lock_for(self._feed_locks, mode['id'])
        try:
            async with lock:
                if self._feed_prefetch.get(mode['id']) is not slot:
                    return
                self._check_account_flag()
                state = self._feed_sessions.get(mode['id'])
                now = time.monotonic()
                if state is None or state is not slot['state'] \
                        or self._session_expired(state, now) \
                        or state.get('account_flag',
                                     self._feed_account_flag) \
                        != self._feed_account_flag \
                        or slot['account_flag'] \
                        != self._feed_account_flag \
                        or state.get('scene', '') \
                        != mode.get('scene', ''):
                    # Session restarted / account switched since
                    # scheduling: drawing now would prefetch a
                    # batch for a session nobody is listening to.
                    self._feed_prefetch.pop(mode['id'], None)
                    return
                work = self._mode_work(state)
                try:
                    # report_degraded=False: a degraded prefetch
                    # must not advance the account reverify streak
                    # for a batch nobody was served (live serve +
                    # its prefetch would double-count one outage).
                    # Delivery of a degraded batch notes it then.
                    collected, degraded, anon = \
                        await self._assemble_mode_feed(
                            mode, work, now, report_degraded=False,
                            deadline_seconds=self._PREFETCH_DEADLINE)
                except asyncio.CancelledError:
                    self._feed_prefetch.pop(mode['id'], None)
                    raise
                except Exception:
                    # A failed prefetch is not a failed request:
                    # nothing was committed, the next refill
                    # draws live with the same count/played_media
                    # this draw used.
                    log.warning('qishui mode feed prefetch failed '
                                'mode=%s; next refill draws live',
                                mode['id'], exc_info=True)
                    self._feed_prefetch.pop(mode['id'], None)
                    return
                if not collected:
                    # Empty/deadline/exhausted: do not pin the
                    # empty answer (or its recycle eviction, held
                    # only in the discarded work copy); the next
                    # refill re-attempts live.
                    log.info('qishui mode feed prefetch empty '
                             'mode=%s degraded=%s',
                             mode['id'], degraded)
                    self._feed_prefetch.pop(mode['id'], None)
                    return
                slot['ready'] = (collected, degraded, anon, work,
                                 time.monotonic())
                log.info('qishui mode feed prefetch ready mode=%s '
                         'songs=%d degraded=%s ms=%d',
                         mode['id'], len(collected), degraded,
                         int((time.monotonic() - now) * 1000))
        except asyncio.CancelledError:
            if self._feed_prefetch.get(mode['id']) is slot:
                self._feed_prefetch.pop(mode['id'], None)
            raise
        finally:
            _background_draw.reset(token)

    async def _mode_feed(self, mode) -> tuple[list[CatalogItem], bool]:
        # Serialize per mode: two overlapping requests filtering against
        # the same seen ring would both serve the same fresh batch.
        # A prefetch draw holds the same lock, so a refill arriving
        # mid-prefetch waits for that draw and then takes it ready
        # instead of starting a duplicate page.
        lock = self._lock_for(self._feed_locks, mode['id'])
        async with lock:
            self._check_account_flag()
            now = time.monotonic()
            self._sweep_sessions(self._feed_sessions,
                                 self._feed_locks, now)
            state = self._feed_sessions.get(mode['id'])
            # The session belongs to (mode id, scene id): upstream
            # remapping a scene key to a new scene_mode_id used to
            # inherit the old scene's seen ring/request_count, so
            # the new scene opened with repeat-filtering and a
            # mid-session count (measured: 4 repeat pages, then a
            # recycle of the old scene's songs).
            if state is None or self._session_expired(state, now) \
                    or state.get('scene', '') != mode.get('scene', '') \
                    or state.get('account_flag',
                                 self._feed_account_flag) \
                    != self._feed_account_flag:
                # Carry the seen rings across expiry (same
                # account+scene only): a fresh upstream session
                # with an empty ring replays the opening batch.
                carry_seen, carry_fill = OrderedDict(), OrderedDict()
                if state is not None:
                    # Archive the outgoing ring under its own
                    # (account, scene) key first: a locked
                    # session kept across an account switch was
                    # replaced here without archiving, losing
                    # that account's seen on its return.
                    self._archive_feed_seen(mode['id'], state)
                    if state.get('scene', '') \
                            == mode.get('scene', '') \
                            and state.get('account_flag',
                                          self._feed_account_flag) \
                            == self._feed_account_flag:
                        carry_seen = OrderedDict(
                            state.get('seen') or ())
                        carry_fill = OrderedDict(
                            state.get('fill_seen') or ())
                if not carry_seen and not carry_fill:
                    carry_seen, carry_fill = self._archived_rings(
                        self._feed_seen_archive,
                        (mode['id'], self._feed_account_flag,
                         mode.get('scene', '')))
                state = {'request_count': 0,
                         'started_at': int(time.time()),
                         'seen': carry_seen, 'fill_seen': carry_fill,
                         'scene': mode.get('scene', ''),
                         'account_flag': self._feed_account_flag,
                         'created_at': now, 'last_used': now}
                self._feed_sessions[mode['id']] = state
            else:
                self._feed_sessions.move_to_end(mode['id'])
            state['last_used'] = now
            slot = self._feed_prefetch.get(mode['id'])
            if slot is not None and slot['ready'] is not None:
                collected, degraded, anon, work, ready_at = \
                    slot['ready']
                ttl = (self._PREFETCH_DEGRADED_TTL if degraded
                       else self._PREFETCH_TTL)
                # Take the slot either way: a stale/foreign batch
                # is discarded uncommitted (its songs were never
                # marked seen, its count never landed), and the
                # live draw below re-issues the same session
                # position it was drawn from.
                self._feed_prefetch.pop(mode['id'], None)
                if slot['state'] is state \
                        and slot['account_flag'] \
                        == self._feed_account_flag \
                        and slot['scene'] == mode.get('scene', '') \
                        and now - ready_at <= ttl:
                    self._commit_mode_work(state, work)
                    self._schedule_seen_persist()
                    if anon:
                        # Deferred from the prefetch draw: the
                        # reverify streak counts served
                        # anonymous-fallback batches, once
                        # each, as a live draw did. (Deadline /
                        # empty degraded is not an account
                        # outage and must not count.)
                        from . import account_qishui
                        account_qishui.note_degraded()
                    log.info('qishui mode feed prefetch hit '
                             'mode=%s songs=%d degraded=%s '
                             'age_ms=%d', mode['id'],
                             len(collected), degraded,
                             int((now - ready_at) * 1000))
                    self._schedule_mode_prefetch(mode, state)
                    return collected, degraded
                log.info('qishui mode feed prefetch discarded '
                         'mode=%s age_ms=%d degraded=%s',
                         mode['id'],
                         int((now - ready_at) * 1000), degraded)
            elif slot is not None and slot['state'] is not state:
                # Pending draw for a replaced session: cancel
                # the orphan instead of letting it queue on
                # the lock ahead of this session's prefetch.
                self._feed_prefetch.pop(mode['id'], None)
                task = slot.get('task')
                if task is not None and not task.done():
                    task.cancel()
            work = self._mode_work(state)
            try:
                collected, degraded, _anon = \
                    await self._assemble_mode_feed(mode, work, now)
            finally:
                # Live assembly commits on every exit, exactly as
                # the in-place version mutated the session: marks
                # and count on serve, count rolled back (and any
                # recycle eviction kept) on raise/cancel -- the
                # assembly's own handlers already shaped `work`
                # for each of those paths.
                self._commit_mode_work(state, work)
                self._schedule_seen_persist()
            log.info('qishui mode feed timing mode=%s songs=%d '
                     'degraded=%s ms=%d', mode['id'],
                     len(collected), degraded,
                     int((time.monotonic() - now) * 1000))
            if collected:
                self._schedule_mode_prefetch(mode, state)
            return collected, degraded

    async def _assemble_mode_feed(self, mode, work, now, *,
                                  report_degraded=True,
                                  deadline_seconds=None):
        """One mode-feed assembly against the work copy;
        returns (collected, degraded, anon_fallback). Caller
        holds the mode lock and decides when (live: always;
        prefetch: only on delivery) the copy commits."""
        seen: OrderedDict[str, int] = work['seen']
        # Anonymous-fill ring, as in _radio_feed: fill songs do
        # not filter the account stream, but must not repeat
        # verbatim on every refill while the account is empty.
        fill_seen: OrderedDict[str, int] = work.setdefault(
            'fill_seen', OrderedDict())
        had_seen = bool(seen or fill_seen)
        collected: list[CatalogItem] = []
        collected_ids: set[str] = set()
        degraded = False
        anon_fallback = False
        deadline = now + (deadline_seconds
                          if deadline_seconds is not None
                          else self._FEED_DEADLINE)
        # request_count/is_first_request are session state the
        # upstream keys personalization off: a request where
        # both the account and anonymous pages fail must not
        # burn them, or the retry presents as a later request
        # in a session that never served anything.
        base_count = work['request_count']
        # Two rounds: the second only when the first assembled
        # nothing against a non-empty seen ring (pool exhausted
        # / all repeats). Evict the oldest half and restart the
        # session count so those songs are eligible again
        # instead of [] on every refill forever. Deadline
        # expiry is not exhaustion: slow repeat pages used to
        # halve the seen ring and zero the request count for
        # a recycle round with no time left, then return the
        # empty page as healthy (degraded=False).
        deadline_hit = False
        account_empty_seen = False
        try:
            for recycle_round in range(2):
                saw_repeat = False
                saw_empty = False
                for _ in range(self._FEED_MAX_PAGES):
                    remaining = deadline - time.monotonic()
                    if len(collected) >= self._FEED_TARGET:
                        break
                    if remaining <= 0.5:
                        deadline_hit = True
                        break
                    if self._feed_soft_stop(len(collected), now):
                        log.info('qishui mode feed soft stop '
                                 'mode=%s collected=%d ms=%d',
                                 mode['id'], len(collected),
                                 int((time.monotonic() - now)
                                     * 1000))
                        break
                    first = work['request_count'] == 0
                    work['request_count'] += 1
                    # Most recently served first, like the client's
                    # own feed history; served songs are reported
                    # fully played so the upstream moves past them.
                    payload = {'is_first_request': first,
                               'is_did_first_request': first,
                               'did_first_use_time': work['started_at'],
                               'feed_counts': {
                                   'mix_session_count':
                                       work['request_count']},
                               'played_media': self._played(seen),
                               **self._mode_preference(mode)}
                    account_empty = account_empty_seen
                    page_source = 'account'
                    try:
                        # Empty account page: skip it for the rest
                        # of this assembly (see _radio_feed); the
                        # next request still re-tries the account.
                        page = None if account_empty_seen else \
                            await self.account_feed_page(
                                mode, payload,
                                timeout=min(8, remaining))
                        if page is not None and not page:
                            account_empty_seen = True
                            # Account page succeeded but empty: the
                            # anonymous fill below keeps the mode
                            # playable, but its generic songs are not
                            # marked seen -- they must not filter the
                            # account stream once it recovers.
                            account_empty = True
                        if not page:
                            if not anon_fallback \
                                    and report_degraded:
                                from . import account_qishui
                                account_qishui.note_degraded()
                            anon_fallback = True
                            degraded = True
                            log.warning('qishui mode feed anonymous '
                                        'fallback mode=%s', mode['id'])
                            async with asyncio.timeout(
                                    max(0.5,
                                        deadline - time.monotonic())):
                                page = await self._feed_page(
                                    'song-tab', payload)
                            page_source = 'anon'
                    except Exception:
                        # A later page failing (any failure, not
                        # just timeout/upstream) must not 502
                        # away fresh songs already assembled
                        # (and already marked seen); the failed
                        # page's count is rolled back either way.
                        work['request_count'] -= 1
                        if collected:
                            return collected, True, anon_fallback
                        if had_seen and deadline \
                                - time.monotonic() <= 0.5:
                            log.warning('qishui mode feed deadline '
                                        'mode=%s; seen/count kept',
                                        mode['id'])
                            return collected, True, anon_fallback
                        work['request_count'] = base_count
                        raise
                    if not page:
                        # Both pages empty: an empty page is
                        # not pool exhaustion. Roll back only
                        # this page's count (repeat pages
                        # before it were real draws) and stop;
                        # the recycle gate below must not
                        # halve the seen ring for a shell /
                        # outage empty.
                        saw_empty = True
                        work['request_count'] -= 1
                        break
                    for song in page:
                        if len(collected) >= self._FEED_TARGET:
                            # Surplus fresh songs stay unseen on
                            # purpose: the next request can still
                            # serve them instead of burning them into
                            # the ring unheard.
                            break
                        # fill_seen filters every source: the
                        # recovered account re-served the fill
                        # batch verbatim (30/30 repeat measured)
                        # when only later fill pages were
                        # filtered. Fill songs still stay out of
                        # the account seen ring.
                        # Only playable songs count toward the
                        # batch: a wrong-kind row satisfied the
                        # soft target, then the client queue
                        # dropped it and the batch came up short.
                        if song.kind != 'song' \
                                or song.provider != self.name \
                                or not song.id.strip() \
                                or not song.title:
                            continue
                        if song.id in seen \
                                or song.id in fill_seen:
                            saw_repeat = True
                            continue
                        if song.id in collected_ids:
                            continue
                        collected.append(song)
                        collected_ids.add(song.id)
                        # P1: anonymous fill while logged in
                        # (account empty, failed, cooled down,
                        # or negative-cached) goes to
                        # fill_seen; only the account stream
                        # -- or anonymous when nobody is
                        # logged in -- marks seen.
                        ring = fill_seen if (
                            account_empty
                            or (page_source == 'anon'
                                and work.get('account_flag')
                                is not None)) else seen
                        ring[song.id] = song.duration_ms or 30000
                        while len(ring) > self._FEED_SEEN_LIMIT:
                            ring.popitem(last=False)
                    # A page of pure repeats is not the end: the
                    # session count and played_media just advanced,
                    # so the next page is a different draw. Keep
                    # paging until the target is met or the page
                    # budget runs out.
                if collected:
                    if deadline_hit and \
                            len(collected) < self._FEED_TARGET:
                        degraded = True
                    return collected, degraded, anon_fallback
                if deadline_hit:
                    log.warning('qishui mode feed deadline mode=%s; '
                                'seen/count kept', mode['id'])
                    return collected, True, anon_fallback
                if not had_seen:
                    work['request_count'] = base_count
                    raise UpstreamProviderError(
                        self.name, 'Public feed unavailable')
                if saw_empty or not saw_repeat:
                    # Empty page, or pages of invalid rows
                    # only: no exhaustion evidence, so no
                    # recycle. Empty batch, degraded.
                    return collected, True, anon_fallback
                if recycle_round:
                    break
                if deadline - time.monotonic() <= 0.5:
                    # Slow repeat pages finished inside the
                    # deadline but left no time to recycle:
                    # evicting anyway halved the ring and
                    # zeroed the count for a round that never
                    # ran (measured seen 30->15, count 1->0).
                    log.warning('qishui mode feed deadline '
                                'mode=%s; seen/count kept',
                                mode['id'])
                    return collected, True, anon_fallback
                log.info('qishui mode seen exhausted mode=%s seen=%d; '
                         'recycling oldest half',
                         mode['id'], len(seen))
                self._evict_oldest_half(seen)
                self._evict_oldest_half(fill_seen)
                work['request_count'] = 0
                work['started_at'] = int(time.time())
                base_count = 0
        except asyncio.CancelledError:
            # As in _radio_feed: unserved collected songs
            # leave the rings and the request count rolls
            # back, so the retry is not a later request in
            # a session that served nothing.
            for song_id in collected_ids:
                seen.pop(song_id, None)
                fill_seen.pop(song_id, None)
            work['request_count'] = base_count
            raise
        # Recycle round also assembled nothing (pure repeats):
        # an empty batch is never a healthy draw.
        return collected, True, anon_fallback
