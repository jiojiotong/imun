import asyncio
import logging
import re
from collections import OrderedDict
from itertools import zip_longest
import time
import types
import unicodedata
from fastapi import APIRouter, Depends, HTTPException, Query, Response

from .config import settings
from .providers import PROVIDERS
from .schemas import CatalogItem, CatalogDetail, clean_text
from .transport import UpstreamProviderError
from .licensed import backend, mode_info
from .ops import runtime
from .security import current_user, optional_user
from . import music_index as library

router = APIRouter(prefix='/v1/catalog')
log = logging.getLogger('imun.catalog')
_cache = OrderedDict()
_pending = {}
_pending_refresh = set()
_refresh_failed = {}
_permits = asyncio.Semaphore(8)
_qishui_search_failed_at = -3600.0
# Search legs run serially for qishui (account, then corpus
# fallback) inside the _cached budget: the legs must sum to less
# than the budget or the fallback is truncated mid-flight. The
# budget also stays under the client's search timeout (32s) with
# margin for the response trip: at 28s == the old client cap the
# phone gave up at the same instant the server answered, losing
# even the partial page the other platform had ready.
_SEARCH_ACCOUNT_TIMEOUT = 12
_SEARCH_UPSTREAM_TIMEOUT = 12
_SEARCH_BUDGET = 26
# Pages a provider failed to serve in an aggregate search, keyed
# (provider, normalized query, count) -> {offset: failed_at}.
# Load-more advances one shared offset for every provider, so a
# provider that failed page 0 was next asked for page 1: its first
# page was skipped forever, and each later page shifted against
# the other provider's ranks. The next load-more now re-asks the
# smallest missing offset first (deferring the requested offset
# behind it), walking the gap closed one page per tap.
_search_missing = OrderedDict()
_SEARCH_MISSING_TTL = 600.0


def _prune_search_missing(now):
    for key in list(_search_missing):
        offsets = _search_missing[key]
        for off in list(offsets):
            if now - offsets[off] > _SEARCH_MISSING_TTL:
                offsets.pop(off, None)
        if not offsets:
            _search_missing.pop(key, None)


def _note_search_missing(provider, query, count, offset):
    now = time.monotonic()
    _prune_search_missing(now)
    offsets = _search_missing.setdefault((provider, query, count), {})
    # Re-noting an offset refreshes its eviction position too:
    # plain assignment kept the original insertion slot, so the
    # most recently failed page was the first evicted at the cap.
    offsets.pop(offset, None)
    offsets[offset] = now
    while len(offsets) > 64:
        offsets.pop(next(iter(offsets)))
    _search_missing.move_to_end((provider, query, count))
    while len(_search_missing) > 128:
        _search_missing.popitem(last=False)


def _search_missing_offset(provider, query, count, requested):
    _prune_search_missing(time.monotonic())
    offsets = _search_missing.get((provider, query, count)) or {}
    missing = [off for off in offsets if off < requested]
    return min(missing) if missing else None


def _clear_search_missing(provider, query, count, offset=None):
    key = (provider, query, count)
    if offset is None:
        _search_missing.pop(key, None)
        return
    offsets = _search_missing.get(key)
    if offsets is not None:
        offsets.pop(offset, None)
        if not offsets:
            _search_missing.pop(key, None)


def reset_search_state(provider=None):
    """Drop paging/cooldown state keyed to the previous account
    or provider mode. The catalog cache is cleared (and the
    runtime version bumped) on an account switch / settings
    save / cache clear, but the missing-offset walk and the
    qishui account-search cooldown survived: a fresh login
    stayed on the corpus fallback for up to 60s, and its first
    load-more re-asked a missing offset from the previous
    account's ranking, deferring the page actually requested
    (measured dig500-i)."""
    global _qishui_search_failed_at
    if provider is None:
        _search_missing.clear()
    else:
        for key in [k for k in _search_missing if k[0] == provider]:
            _search_missing.pop(key, None)
    if provider is None or provider == 'qishui':
        _qishui_search_failed_at = -3600.0


async def _acquire_permit(deadline):
    """Permit within a deadline, or 503 busy (not 502 upstream)."""
    try:
        await asyncio.wait_for(
            _permits.acquire(),
            max(0.01, deadline - time.monotonic()))
    except TimeoutError:
        raise HTTPException(503, '目录繁忙，请稍后再试',
                            headers={'Retry-After': '2'})


async def _acquire_feed_permit():
    """Permit for a tapped feed (mode/radio), or proceed without.

    The permit bounds shelf/detail/search upstream concurrency,
    but a feed tap queued behind eight in-flight shelf/search
    draws -- or behind its own mode's background prefetch, which
    holds the mode lock but no permit -- paid that queue in front
    of the first song, and a prefetch-hit batch (no upstream at
    all) waited for a permit it never needed. Feeds are already
    single-flight per mode/radio in the provider, so proceeding
    permit-less adds at most one upstream page per tapped feed.
    Returns True when a permit is held (caller releases)."""
    if _permits.locked():
        return False
    await _permits.acquire()
    return True


def _adapter(name):
    # Search already lowercases the provider; the shelf/detail
    # routes 404'd "NetEase" / " netease " for the same name.
    name = name.strip().lower() if isinstance(name, str) else name
    if name not in PROVIDERS:
        raise HTTPException(404, '不支持的目录平台')
    runtime.available(name)
    return backend(name)


def _effective_refresh(refresh, user):
    """refresh bypasses the cache onto the upstream: logged-in
    users only. Anonymous clients keep browsing the cached
    catalog exactly as before (the App's unlogged-in shelf
    must not break); their refresh is ignored, not 401ed.
    Direct test callers pass no user (the Depends default
    object has no id) and read as anonymous."""
    return bool(refresh) and getattr(user, 'id', None) is not None


_LEGACY_DEGRADED = {'playlists': 'degraded_shelf',
                    'radios': 'degraded_radios',
                    'modes': 'degraded_modes',
                    'search_songs': 'degraded_search'}


async def _fetch_status(adapter, base, *args, **kwargs):
    """(rows, degraded) from one fetch.

    The degraded verdict travels with the result instead of via a
    shared provider flag: two concurrent draws (account shelf +
    anonymous shelf) used to stamp each other's cache TTL/header
    depending on which finished last. Licensed adapters and
    test doubles only implement the plain method; their legacy
    flag (if any) is read immediately after their own call."""
    method = getattr(adapter, base + '_with_status', None)
    if method is None or base in vars(adapter):
        rows = await getattr(adapter, base)(*args, **kwargs)
        flag = _LEGACY_DEGRADED.get(base)
        return rows, bool(getattr(adapter, flag, False)) if flag else False
    return await method(*args, **kwargs)


async def _fetch_search(adapter, text, count, offset):
    """(rows, degraded, has_more|None) for one search page.

    Page length alone cannot say whether another page exists:
    a full upstream page whose rows partly filter/dedupe away
    (deleted NetEase songs, duplicate ids) reads short and
    paging ended with results still upstream, while an exact-
    fill final page claimed a next page that only repeated.
    Providers that know (songCount / corpus size / exhausted)
    expose search_page; legacy doubles fall back to length."""
    method = getattr(adapter, 'search_page', None)
    if method is not None and 'search_page' not in vars(adapter) \
            and 'search_songs' not in vars(adapter):
        rows, degraded, has_more = await method(text, count, offset)
        return rows, degraded, bool(has_more)
    rows, degraded = await _fetch_status(
        adapter, 'search_songs', text, count, offset)
    return rows, degraded, None


def _degraded_header(response, names):
    names = list(dict.fromkeys(n for n in names if n))
    if names:
        # Same style as X-Imun-Unavailable/X-Imun-More: lets the
        # client prompt re-login instead of silently showing the
        # generic/anonymous draw as personalized.
        response.headers['X-Imun-Platform-Degraded'] = ','.join(names)


class _StaleResult(tuple):
    """A _cached result served stale, marked as such.

    Stale is not degraded: an SWR answer is the last healthy
    draw served while a background revalidation runs, but it
    used to be stamped degraded=True, so every shelf past its
    300s TTL carried X-Imun-Platform-Degraded and the client
    reported the platform unavailable / prompted re-login on
    perfectly good data. The degraded flag now keeps its
    original meaning (anonymous/generic draw, or stale-if-
    error where the upstream actually failed); staleness
    travels separately as stale_kind ('swr' | 'error') and
    routes surface it as X-Imun-Stale, never as degraded."""

    def __new__(cls, items, stale_kind):
        self = super().__new__(cls, items)
        self.stale_kind = stale_kind
        return self


def _stale_header(response, result):
    kind = getattr(result, 'stale_kind', None)
    if kind and response is not None:
        response.headers['X-Imun-Stale'] = kind


def _clean_catalog_rows(rows, provider, kind, cap=None,
                        dedupe=True):
    """Rows the client can actually render, first sighting wins.

    A wrong-kind/wrong-provider/blank-title/blank-id row counted
    toward a full page/shelf, then the client dropped it and
    paging/shelf ended short; a duplicate id's poorer later copy
    overwrote the richer first one in the old dict dedupe; an
    adapter returning more rows than the page size overflowed
    the client's offset arithmetic; and a leading-zero numeric
    id ("0123") sat beside its normalized twin ("123") as a
    second copy of one song (all measured dig500-i). Numeric
    ids normalize like favorites do; "0" is a placeholder, not
    a song/playlist/radio."""
    if not isinstance(rows, (list, tuple)):
        return []
    seen = set()
    clean = []
    for row in rows:
        if getattr(row, 'kind', None) != kind \
                or getattr(row, 'provider', None) != provider \
                or not str(getattr(row, 'title', '') or '').strip():
            continue
        remote_id = str(getattr(row, 'id', '') or '').strip()
        if not remote_id:
            continue
        if remote_id.isascii() and remote_id.isdigit():
            remote_id = remote_id.lstrip('0')
            if not remote_id:
                continue
        if dedupe and remote_id in seen:
            continue
        seen.add(remote_id)
        if remote_id != row.id:
            row = row.model_copy(update={'id': remote_id})
        clean.append(row)
        if cap is not None and len(clean) >= cap:
            break
    return clean


def _upstream_http_error(exc):
    """HTTPException for an upstream failure with no stale copy.

    A 429 passes through as 429 with the clamped Retry-After so
    the client can show a real wait; a 503 carrying a real
    Retry-After hint (transport only sets one for a >5s wait)
    passes through as 503 with the same hint instead of a bare
    502 the client retries straight back into the maintenance
    window. Everything else stays the generic 502."""
    if isinstance(exc, UpstreamProviderError) \
            and exc.status_code == 429:
        return HTTPException(
            429, '该平台请求过于频繁，请稍后再试',
            headers={'Retry-After': str(exc.retry_after or 60)})
    if isinstance(exc, UpstreamProviderError) \
            and exc.status_code == 503 and exc.retry_after:
        return HTTPException(
            503, '该平台暂时不可用，请稍后再试',
            headers={'Retry-After': str(exc.retry_after)})
    if isinstance(exc, UpstreamProviderError) and exc.retry_after \
            and exc.status_code in (403, 408, 425):
        # A 403/408/425 carrying a real Retry-After is a
        # temporary limiter/maintenance answer, not a plain
        # failure: flattening it to a bare 502 dropped the wait
        # and the client retried straight back into the window
        # (measured 403+Retry-After:120 -> 502, no header).
        return HTTPException(
            503, '该平台暂时不可用，请稍后再试',
            headers={'Retry-After': str(exc.retry_after)})
    return HTTPException(502, '该平台的公开目录暂时无法访问')


async def _cached(key, seconds, fetch, refresh=False, timeout=18):
    epoch = runtime.version
    key = (epoch, *key)
    hit = _cache.get(key)
    if refresh and not (hit and hit[0] > time.monotonic()) \
            and time.monotonic() - _refresh_failed.get(key, -3600.0) < 30:
        # No usable entry and the last refresh just failed: fail
        # fast instead of re-hammering the upstream per tap.
        # Ordinary (non-refresh) requests still retry.
        raise HTTPException(502, '该平台的公开目录暂时无法访问')
    if hit and hit[0] > time.monotonic():
        # An explicit client refresh bypasses the TTL, but with a
        # 30s per-key cooldown: tapping refresh repeatedly (or many
        # clients at once) must not turn into an upstream hammer.
        # Without this the refresh button only bypassed the phone's
        # own cache and the server handed back the same shelf/detail
        # for the whole shelf_seconds/detail_seconds window.
        age = time.monotonic() - hit[2] if len(hit) > 2 else 999
        if not refresh or age < 30 or (
                time.monotonic() - _refresh_failed.get(key, -3600.0)
                < 30):
            # The last clause is the negative side of the refresh
            # cooldown: a refresh that just failed upstream must
            # not re-hammer it on every tap while a usable entry
            # is still in hand.
            # platform_login drops the cache from a worker thread
            # on an account transition: the key can vanish between
            # the get above and this touch (KeyError 500ed the
            # shelf the transition was meant to refresh).
            if key in _cache:
                _cache.move_to_end(key)
            return hit[1]
    # Stale-if-error fallback: playlist details are immutable
    # enough, and the radio/mode shelves are lists the client
    # already rendered -- one transient upstream 502 must not
    # blank them. A still-valid entry whose explicit refresh
    # fails is stale for every kind (the refresh used to 502 away
    # a shelf that was inside its TTL). Stale-if-error is
    # degraded (the upstream failed); SWR stale is not (see
    # _StaleResult) -- the two used to share one forced flag.
    # Stale-while-revalidate for the shelves: an expired
    # playlist shelf / radios entry (TTL shelf_seconds, 300s)
    # used to revalidate synchronously in front of the tap --
    # 1.2-1.4s cold every TTL expiry for a list the client
    # already rendered. Serve the expired copy at once and
    # refresh in the background (single-flight via _pending);
    # the next tap gets the fresh draw. Explicit refresh still
    # revalidates synchronously, no-cache still fetches
    # synchronously, and an entry expired over an hour is too
    # old to serve stale (same bound as stale-if-error below).
    # A degraded (anonymous/generic) shelf/radios/modes entry does
    # NOT ride SWR (dig round 4): its short TTL exists so recovery
    # is noticed fast, and serving it stale while revalidating in
    # the background pinned the generic draw for another tap cycle
    # past every expiry. Expired degraded entries revalidate
    # synchronously (stale-if-error below still covers a failure).
    # Modes join SWR like radios: the mode list is a shelf the
    # client already rendered, and its expiry used to revalidate
    # synchronously in front of the tap.
    _cached_degraded = bool(
        hit and isinstance(hit[1], tuple) and len(hit[1]) == 2
        and hit[1][1] is True)
    swr = bool(hit and not refresh and not _cached_degraded
               and hit[0] <= time.monotonic() < hit[0] + 3600
               and len(key) >= 3
               and (key[2] == 'list'
                    or key[1:3] in (('qishui', 'radios'),
                                    ('qishui', 'modes'))))
    stale = None
    stale_swr = None
    if hit and (hit[0] > time.monotonic()
                or (len(key) >= 3 and (key[2] in ('detail', 'list')
                                       or key[1:3] in (('qishui', 'radios'),
                                                       ('qishui', 'modes'))))
                # Search pages: stale-if-error only (no SWR --
                # the client caches what it is served, and a
                # stale search page must not be re-stored as
                # fresh). Expired search used to revalidate
                # synchronously 2.0-3.5s and 502 on upstream
                # failure despite holding a usable page.
                or (len(key) >= 3 and key[2] == 'songs'
                    and hit[0] > time.monotonic() - 3600)):
        raw = hit[1]
        if isinstance(raw, tuple) and len(raw) >= 2 \
                and isinstance(raw[-1], bool):
            # Stale-if-error: the upstream failed, so the
            # answer IS degraded. SWR: no failure yet, the
            # original degraded verdict stands as drawn.
            stale = _StaleResult((*raw[:-1], True), 'error')
            stale_swr = _StaleResult(raw, 'swr')
        elif not isinstance(raw, tuple):
            # Pre-(rows,degraded) cache shape.
            stale = _StaleResult((raw, True), 'error')
            stale_swr = _StaleResult((raw, False), 'swr')
        else:
            stale = _StaleResult(raw, 'error')
            stale_swr = _StaleResult(raw, 'swr')
    if key in _pending:
        if swr and stale_swr is not None:
            # A revalidation is already in flight; the stale
            # copy answers now instead of queueing behind it.
            return stale_swr
        if refresh:
            # A refresh joining a draw an ordinary request
            # started still observed its failure: without this
            # mark the failure stamped no cooldown (the stamp
            # keyed off the creator's refresh flag) and the
            # next refresh tap re-hammered the upstream.
            _pending_refresh.add(key)
        return await asyncio.shield(_pending[key])
    if len(_pending) >= 32 and not swr:
        raise HTTPException(503, '目录繁忙，请稍后再试',
                            headers={'Retry-After': '2'})

    async def perform():
        # Permit queue and fetch share one deadline: queueing
        # behind 8 in-flight draws used to burn the whole budget
        # and surface as a 502 upstream failure (client retries
        # immediately, search notes a missing page) instead of
        # the 503 + Retry-After a busy catalog should answer.
        deadline = time.monotonic() + timeout
        try:
            await _acquire_permit(deadline)
        except HTTPException:
            _pending.pop(key, None)
            _pending_refresh.discard(key)
            raise
        try:
            async with asyncio.timeout(
                    max(0.01, deadline - time.monotonic())):
                result = await fetch()
            if epoch != runtime.version:
                raise HTTPException(503, '目录配置已更新，请重试',
                                    headers={'Retry-After': '1'})
            # seconds may be a callable of the result: a degraded
            # answer (anonymous shelf, corpus search) is cached only
            # briefly, so one account hiccup does not pin generic
            # content for the full TTL.
            ttl = seconds(result) if callable(seconds) else seconds
            _refresh_failed.pop(key, None)
            # A degraded draw (anonymous/corpus fallback) must
            # not overwrite an unexpired healthy entry: a
            # refresh during an account hiccup replaced the
            # healthy search page with the degraded one for
            # its whole short TTL, and every later tap served
            # the fallback instead of the good page still in
            # hand. Serve the healthy entry; the degraded
            # result is dropped, not cached.
            def _is_degraded(value):
                return isinstance(value, tuple) and len(value) >= 2 \
                    and value[-1] is True
            current = _cache.get(key)
            if _is_degraded(result) and current is not None \
                    and current[0] > time.monotonic() \
                    and not _is_degraded(current[1]):
                log.info('catalog degraded draw kept healthy '
                         'cache key=%s', key[1:])
                return current[1]
            _cache[key] = time.monotonic() + ttl, result, time.monotonic()
            if key in _cache:
                _cache.move_to_end(key)
            while len(_cache) > 128:
                try:
                    _cache.popitem(last=False)
                except KeyError:
                    break  # account-transition clear raced us
            return result
        except (TimeoutError, UpstreamProviderError) as exc:
            if (stale is not None and epoch == runtime.version and _cache.get(key) is hit
                    and time.monotonic() < hit[0] + 3600
                    and (hit[0] > time.monotonic()
                         or isinstance(exc, TimeoutError)
                         or exc.status_code is None
                         # 401/403: an expired account session /
                         # limiter refusal on search blanked a
                         # usable cached page (dig round 4); the
                         # stale copy is served degraded, exactly
                         # like a 429/5xx, and the refresh stamp
                         # stops a retry hammer.
                         or exc.status_code == 429
                         or (exc.status_code in (401, 403)
                             and len(key) >= 3
                             and key[2] == 'songs')
                         or exc.status_code >= 500)):
                # Keep the original expiry; errors must not renew
                # stale entries. Stamp the failed refresh so the
                # next tap inside 30s serves this entry instead of
                # re-hammering the upstream.
                _refresh_failed[key] = time.monotonic()
                while len(_refresh_failed) > 128:
                    _refresh_failed.pop(next(iter(_refresh_failed)))
                return stale
            if refresh or key in _pending_refresh:
                _refresh_failed[key] = time.monotonic()
                while len(_refresh_failed) > 128:
                    _refresh_failed.pop(next(iter(_refresh_failed)))
            raise _upstream_http_error(exc) from exc
        except HTTPException:
            # Licensed 404 / config-changed 503 keep their shape;
            # stale must not resurrect a removed playlist. With
            # no usable entry, stamp the refresh cooldown like
            # the upstream-error path: every refresh tap re-ran
            # the failing fetch (measured 3 taps = 3 fetches).
            # With a usable entry the next tap must re-check
            # (a removed playlist must not serve stale), so no
            # stamp there.
            if (refresh or key in _pending_refresh) \
                    and not (hit and hit[0] > time.monotonic()):
                _refresh_failed[key] = time.monotonic()
                while len(_refresh_failed) > 128:
                    _refresh_failed.pop(next(iter(_refresh_failed)))
            raise
        except (ValueError, TypeError) as exc:
            if stale is not None and epoch == runtime.version \
                    and _cache.get(key) is hit \
                    and time.monotonic() < hit[0] + 3600:
                _refresh_failed[key] = time.monotonic()
                while len(_refresh_failed) > 128:
                    _refresh_failed.pop(next(iter(_refresh_failed)))
                return stale
            raise HTTPException(422, '目录数据无效') from exc
        except Exception as exc:
            # A provider bug / transport shape the typed handlers
            # missed used to 500 away a shelf still inside its
            # TTL and stamp no refresh cooldown, so every tap
            # re-hammered it. Stale-if-error applies like the
            # upstream-error path; without stale it is a 502.
            log.warning('catalog fetch failed key=%s', key[1:],
                        exc_info=True)
            if stale is not None and epoch == runtime.version \
                    and _cache.get(key) is hit \
                    and time.monotonic() < hit[0] + 3600:
                _refresh_failed[key] = time.monotonic()
                while len(_refresh_failed) > 128:
                    _refresh_failed.pop(next(iter(_refresh_failed)))
                return stale
            if refresh or key in _pending_refresh:
                _refresh_failed[key] = time.monotonic()
                while len(_refresh_failed) > 128:
                    _refresh_failed.pop(next(iter(_refresh_failed)))
            raise HTTPException(
                502, '该平台的公开目录暂时无法访问') from exc
        finally:
            _permits.release()
            _pending.pop(key, None)
            _pending_refresh.discard(key)

    if swr and stale is not None:
        if len(_pending) < 32 and time.monotonic() \
                - _refresh_failed.get(key, -3600.0) >= 30:
            async def revalidate():
                try:
                    await perform()
                except Exception as exc:
                    # Nobody is waiting on this draw: stamp the
                    # cooldown so the next tap serves stale
                    # without respawning, and keep it to one
                    # line (perform's stale-if-error paths
                    # already returned quietly where they could).
                    _refresh_failed[key] = time.monotonic()
                    while len(_refresh_failed) > 128:
                        _refresh_failed.pop(
                            next(iter(_refresh_failed)))
                    log.info('catalog background revalidate '
                             'failed key=%s error=%s',
                             key[1:], type(exc).__name__)

            _pending[key] = asyncio.create_task(revalidate())
        return stale_swr
    task = asyncio.create_task(perform())
    _pending[key] = task
    return await asyncio.shield(task)


_store_tasks: set = set()
_STORE_TASK_LIMIT = 32


def _store_done(task):
    _store_tasks.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        # library.run already swallows SQL errors; anything else
        # used to vanish into an unretrieved task exception.
        log.warning('music index store task failed', exc_info=exc)


def _store_later(*args):
    """Index persistence is a fallback cache, not part of the answer:
    the in-memory _cached layer already serves repeats. Awaiting the
    SQLite store put a contended write (busy timeout up to 5s) in
    front of every shelf/detail/search response. Bounded: a store
    backlog (contended DB) must not accumulate unbounded tasks
    holding whole shelves in memory; dropping a fallback-cache
    write is always safe."""
    if len(_store_tasks) >= _STORE_TASK_LIMIT:
        log.warning('music index store backlog full (%d); dropping '
                    'store for %s/%s', len(_store_tasks),
                    args[0] if args else '?',
                    args[1] if len(args) > 1 else '?')
        return False
    task = asyncio.create_task(library.run(library.store, *args))
    _store_tasks.add(task)
    task.add_done_callback(_store_done)
    return True


async def indexed(adapter,kind,fetch,remote='shelf',limit=0,fresh_local=True):
    """fetch() -> (value, degraded); returns the same pair.

    The local snapshot is only the stale-if-error / empty-result
    fallback (fresh_local=False at both call sites), and serving
    it is a degraded answer: short TTL + degraded header, never
    pinned as the healthy shelf/detail."""
    name=adapter.name
    if adapter is not PROVIDERS[name]:
        return await fetch()
    if fresh_local:
        local=await library.run(library.read,name,remote,limit)
        if local:
            return local, True
    try:
        async with asyncio.timeout(16):
            value, degraded = await fetch()
    except (TimeoutError,UpstreamProviderError) as exc:
        # 429 is transient like 5xx: serve the snapshot instead of
        # blanking the shelf. Other 4xx are real rejections.
        if isinstance(exc,UpstreamProviderError) and exc.status_code and exc.status_code<500 and exc.status_code!=429:
            raise
        previous=await library.run(library.read,name,remote,limit,True)
        if previous:
            return previous, True
        raise
    if not (value if kind=='list' else value.items):
        # A playlist the upstream now reports as empty (track_count
        # 0) is really empty; serving the previous snapshot forever
        # hid every song removal. Empty-with-a-count is the degraded
        # shape that still falls back. A DEGRADED empty shell
        # (anonymous/generic answer, count 0) is not a healthy
        # empty verdict either (dig round 8): it bypassed the
        # snapshot and blanked the detail. Only a healthy
        # empty returns as-is.
        if kind=='detail' and not value.track_count and not degraded:
            return value, degraded
        previous=await library.run(library.read,name,remote,limit,True)
        if previous:
            return previous, True
    if value if kind=='list' else value.items:
        # A degraded (anonymous/generic) answer must not overwrite
        # the account snapshot: it is the stale-if-error fallback,
        # and one account hiccup would pin generic playlists there
        # for the snapshot's whole life. Details too: an anonymous
        # shell detail (fewer tracks) used to replace the complete
        # account detail snapshot, so the fallback itself degraded.
        if not degraded:
            _store_later(name,kind,value,limit)
    return value, degraded


@router.get('/playlists', response_model=list[CatalogItem])
async def playlists(response: Response, provider: str,
                    limit: int = Query(30, ge=1, le=100),
                    refresh: bool = False,
                    user=Depends(optional_user)):
    refresh = _effective_refresh(refresh, user)
    # Same normalization search already did: " Qishui " 404'd
    # here while search accepted it.
    provider = provider.strip().lower()
    adapter = _adapter(provider)
    provider = adapter.name
    # Clamp like search/radios: a direct caller's bool/negative
    # limit rode into the cache key and the adapter verbatim.
    count = min(limit, settings.catalog_max_limit) \
        if isinstance(limit, int) and not isinstance(limit, bool) \
        else 30
    count = max(1, min(count, 100))

    async def fetch_shelf():
        rows, degraded = await _fetch_status(
            adapter, 'playlists', count)
        # Clean before indexed() judges emptiness/stores the
        # snapshot: a shelf of only wrong-kind/blank rows is an
        # empty draw, not a healthy shelf to pin for the TTL.
        return _clean_catalog_rows(
            rows, provider, 'playlist', cap=count), degraded

    # No fresh-local shelf snapshot: it is valid for 24h in the index,
    # which hid the refresh button and would keep serving the old
    # anonymous shelf after the account shelf landed. The snapshot
    # remains the stale-if-error fallback inside indexed().
    started = time.monotonic()
    _result = await _cached(
        (provider, 'list', count),
        lambda pair: 60 if pair[1] else runtime.controls.shelf_seconds,
        lambda: indexed(adapter, 'list', fetch_shelf,
                        limit=count, fresh_local=False),
        refresh=refresh)
    rows, degraded = _result
    _stale_header(response, _result)
    # Shelf had no timing line (search/feed/detail do): a slow
    # 歌单架 could not be attributed to provider/cache/upstream
    # from production logs (measured: no record at all).
    log.info('catalog shelf timing provider=%s rows=%d '
             'degraded=%s refresh=%s ms=%d', provider, len(rows),
             degraded, refresh,
             int((time.monotonic() - started) * 1000))
    if degraded:
        _degraded_header(response, [provider])
    return rows


def _catalog_remote_id(remote_id, detail):
    # Leading-zero spellings ("0123") are the same playlist/radio
    # as "123" everywhere else (shelf rows, favorites and playlist
    # songs all normalize them); 422ing here made a legacy
    # favorite/snapshot row unopenable and its retry replayed the
    # same 422 forever. All-zero is a placeholder, not an id.
    if not remote_id.isascii() or not remote_id.isdigit() \
            or not 1 <= len(remote_id) <= 20:
        raise HTTPException(422, detail)
    normalized = remote_id.lstrip('0')
    if not normalized:
        raise HTTPException(422, detail)
    return normalized


@router.get('/playlists/{provider}/{remote_id}', response_model=CatalogDetail)
async def playlist(response: Response, provider: str, remote_id: str,
                   refresh: bool = False,
                   user=Depends(optional_user)):
    refresh = _effective_refresh(refresh, user)
    provider = provider.strip().lower()
    adapter = _adapter(provider)
    provider = adapter.name
    remote_id = _catalog_remote_id(remote_id, '歌单编号格式无效')
    async def fetch_detail():
        detail, degraded = await _fetch_status(
            adapter, 'playlist', remote_id)
        # A detail naming another playlist/provider/kind must
        # not be cached or snapshotted under this route's key;
        # wrong-kind/blank items are dropped before indexed()
        # judges emptiness (a shell of garbage rows is empty).
        # Duplicate tracks stay: a playlist may list one song
        # twice, and the client queue dedupes for playback.
        if detail.provider != provider or detail.id != remote_id \
                or detail.kind != 'playlist' \
                or not detail.title.strip():
            # A blank-title detail is a shell like a mismatched
            # one: shelf rows filter blank titles, but the
            # opened playlist rendered an unidentifiable header
            # and pinned it for the detail TTL (measured).
            raise UpstreamProviderError(
                provider, 'Playlist detail identity mismatch')
        items = _clean_catalog_rows(
            detail.items, provider, 'song', cap=10000,
            dedupe=False)
        if len(items) != len(detail.items):
            # Keep a nonzero track_count on an all-garbage shell
            # so indexed() still treats it as empty-with-a-count
            # and serves the previous snapshot instead.
            detail = detail.model_copy(update={
                'items': items,
                'track_count': len(items) or detail.track_count})
        return detail, degraded

    # No fresh-local detail snapshot either: it is valid for 7 days
    # in the index, so songs added to / removed from a platform
    # playlist stayed invisible for a week even after the
    # detail_seconds response cache expired (measured: upstream
    # never re-asked). The snapshot remains the stale-if-error /
    # empty-result fallback inside indexed().
    started = time.monotonic()
    _result = await _cached(
        (provider, 'detail', remote_id),
        lambda pair: 60 if pair[1] or not pair[0].items
        else runtime.controls.detail_seconds,
        lambda: indexed(adapter, 'detail', fetch_detail,
                        remote_id, fresh_local=False),
        refresh=refresh)
    detail, degraded = _result
    _stale_header(response, _result)
    log.info('catalog detail timing provider=%s playlist=%s '
             'songs=%d degraded=%s refresh=%s ms=%d', provider,
             remote_id, len(detail.items), degraded, refresh,
             int((time.monotonic() - started) * 1000))
    if degraded:
        _degraded_header(response, [provider])
    return detail


_CONTROL_CHARS = re.compile(r'[\x00-\x1f\x7f-\u009f\u2028\u2029]+')
_FORMAT_CHARS = re.compile(
    r'[\u00ad\u061c\u180e\u200b-\u200f'
    r'\u202a-\u202e\u2060-\u2064\u2066-\u206f'
    r'\ufe00-\ufe0f\ufeff\ufff9-\ufffb'
    r'\U000e0001\U000e0020-\U000e007f'
    r'\U000e0100-\U000e01ef]+')
_SPACE_CHARS = re.compile(
    r'[\u00a0\u1680\u2000-\u200a\u202f\u205f\u3000]+')


def _clean_search_text(q: str) -> str:
    # Control characters (a pasted NUL/newline) used to ride into
    # the upstream query and the local-index token match verbatim;
    # an overlong paste 422'd instead of searching its head. Clean
    # and truncate like every other client-supplied text field.
    # Invisible format/bidi characters too: a zero-width-only
    # query searched upstream instead of 422ing as blank, an
    # embedded U+200B ("晴\u200b天" pasted from a web page) never
    # matched the local index, and the format chars split the
    # cache key from the clean spelling (measured). ZWNJ/ZWJ
    # (U+200C/U+200D, inside the range above) likewise: the
    # corpus term stripper drops them, so a pasted "晴‍天"
    # matched the corpus but never the local index or cache.
    # NBSP/ideographic space fold to a plain space for the
    # upstream query instead of riding in as a distinct token;
    # the other Zs spaces, NEL/LS/PS and C1 controls likewise
    # rode in verbatim (measured dig500-i), splitting the cache
    # key from the plain-space spelling. Tag characters,
    # variation selectors, deprecated format controls and
    # interlinear annotation marks are invisible too: a query
    # made only of them searched upstream instead of 422ing.
    text = _CONTROL_CHARS.sub(
        ' ', _SPACE_CHARS.sub(
            ' ', _FORMAT_CHARS.sub('', q))).strip()[:200].strip()
    # The 200-char cut can land inside a flag emoji, leaving a
    # lone regional indicator that renders as a boxed letter
    # and tokenizes as a distinct term.
    trailing = 0
    for ch in reversed(text):
        if not '\U0001f1e6' <= ch <= '\U0001f1ff':
            break
        trailing += 1
    if trailing % 2:
        text = text[:-1].strip()
    return text


@router.get('/search/songs', response_model=list[CatalogItem])
async def search(response: Response, q: str = Query(min_length=1),
                 provider: str | None = None, limit: int = Query(30, ge=1, le=100),
                 offset: int = Query(0, ge=0, le=100000),
                 refresh: bool = False,
                 # Search drives the platform account chain
                 # (account search, corpus fallback, identity
                 # warm): imun login required (dig round 7).
                 # The shelf/detail/radios/modes lists stay
                 # anonymous read-only.
                 user=Depends(current_user)):
    refresh = _effective_refresh(refresh, user)
    text = _clean_search_text(q)
    if not text:
        raise HTTPException(422, '请输入关键词')
    if provider is not None:
        provider = provider.strip().lower() or None
    # No catalog_max_limit cap here: the client advances its
    # offset by the limit it asked for, so serving a smaller
    # page than asked silently skips the difference on every
    # load-more (measured with cap=10, limit=24: rows 10-23
    # never served). Query already bounds limit to 100; the
    # shelf keeps the operator cap, it has no offset arithmetic.
    count = limit if isinstance(limit, int) \
        and not isinstance(limit, bool) else 30
    count = max(1, min(count, 100))
    adapters = []
    disabled = []
    for name in ([provider] if provider is not None else list(PROVIDERS)):
        try:
            adapters.append(_adapter(name))
        except HTTPException:
            if provider is not None: raise
            disabled.append(name)
    if not adapters:
        raise HTTPException(503, '暂无可用目录')

    async def page(adapter):
        normalized = ' '.join(
            unicodedata.normalize('NFKC', text).casefold().split())
        # Re-ask a missing earlier page before the requested one
        # (see _search_missing): the requested offset is deferred
        # behind it so the following load-more walks it next
        # instead of skipping it too.
        # Direct callers (tests) may pass the Query default object
        # for offset; the route always resolves it to an int.
        requested_offset = offset if isinstance(offset, int) \
            and not isinstance(offset, bool) else 0
        # Clamp like limit: a direct caller's negative/huge
        # offset rode into the adapter and the missing-offset
        # walk verbatim (the route's Query bounds it, tests and
        # internal callers may not).
        requested_offset = max(0, min(requested_offset, 100000))
        page_offset = requested_offset
        if requested_offset > 0 and not refresh:
            missing = _search_missing_offset(
                adapter.name, normalized, count, requested_offset)
            if missing is not None:
                page_offset = missing
                _note_search_missing(
                    adapter.name, normalized, count, requested_offset)
                log.info('%s search serving missing offset=%d '
                         'before requested offset=%d',
                         adapter.name, missing, requested_offset)
        key = (adapter.name, 'songs', normalized, count, page_offset)

        async def lookup():
            # Returns (rows, upstream_full, degraded). upstream_full
            # drives X-Imun-More: local fill topping a short upstream
            # page up to `count` used to report hasMore forever, and
            # the next page then repeated fill rows the client had
            # already deduped away.
            def songs_only(rows, cap=None):
                # A wrong-kind/wrong-provider row (malformed
                # upstream group, licensed export drift) counted
                # toward a full page, then the client dropped it
                # and paging ended on a short page. Blank/zero
                # ids, duplicate-poorer overwrites, leading-zero
                # twins and page overflow likewise (dig500-i).
                return _clean_catalog_rows(
                    rows, adapter.name, 'song', cap=cap)
            if adapter.name == 'qishui' and (
                    time.monotonic() - _qishui_search_failed_at >= 60):
                # Logged-in account search (official /luna/pc/search/track
                # through the server browser signer). The public fallback
                # only searches songs inside public playlists, which is
                # why 晴天 found no Qishui results at all.
                exhausted = True
                try:
                    from . import account_qishui
                    async with asyncio.timeout(_SEARCH_ACCOUNT_TIMEOUT):
                        if not isinstance(
                                account_qishui.search_songs,
                                types.FunctionType) or \
                                account_qishui.search_songs.__module__ \
                                != account_qishui.__name__:
                            # Legacy test double: infer
                            # exhausted from page length.
                            rows = await account_qishui.search_songs(
                                text, count, page_offset)
                            exhausted = rows is None \
                                or len(rows) < count
                        else:
                            page = await account_qishui.search_page(
                                text, count, page_offset)
                            rows = page[0] \
                                if page is not None else None
                            exhausted = page[1] \
                                if page is not None else True
                except Exception as exc:
                    # Limiter hint longer than the flat 60s
                    # cooldown: re-hitting account search at
                    # 60s inside a 300s window wasted the draw
                    # and could extend the limiter.
                    hint = getattr(exc, 'retry_after', None)
                    globals()['_qishui_search_failed_at'] = \
                        time.monotonic() + (
                            max(0, hint - 60) if hint else 0)
                    log.warning('qishui account search failed; corpus fallback',
                                exc_info=True)
                    rows = None
                if rows:
                    # Rows arrived but every one filtered out
                    # (zero/wrong-provider/wrong-kind ids): a
                    # shell page, not a legitimate zero result.
                    # Serving it as healthy-empty (More=0, no
                    # degraded header) hid the corpus fallback
                    # and pinned the empty page; netease's
                    # parse_search already raises for this shape.
                    cleaned = songs_only(rows, cap=count)
                    if not cleaned:
                        log.warning('qishui account search rows '
                                    'unusable; corpus fallback')
                        rows = None
                    else:
                        rows = cleaned
                if rows is not None:
                    # [] is a legitimate zero-result / past-the-end
                    # page, not a failure: corpus substring matches
                    # must not resurrect songs upstream ruled out.
                    if rows:
                        _store_later('qishui', 'songs', rows)
                    # More from the upstream cursor, not page
                    # length: a deep offset after snapshot
                    # eviction draws only 10 cursor pages (200
                    # rows) and slices short/empty while more
                    # results exist -- length said "end" and
                    # paging stopped for good (measured
                    # offset=240 -> 0 rows, not exhausted).
                    # An exact-fill final page likewise claimed
                    # a next page that only came back empty.
                    return rows, not exhausted, False
                # None (not logged in / signer down / session stale)
                # cools down exactly like an exception: without this
                # every search re-paid the restore+signer failure
                # before reaching the corpus fallback.
                globals()['_qishui_search_failed_at'] = time.monotonic()
                from . import account_qishui
                account_qishui.note_degraded()
                log.warning('qishui account search unavailable; corpus fallback')
            if adapter is not PROVIDERS[adapter.name]:
                rows, _deg, has_more = await _fetch_search(
                    adapter, text, count, page_offset)
                rows = songs_only(rows)
                # Overflow past the page size is itself a
                # has-more witness: capping it away while
                # reporting the adapter's "no more" would drop
                # those rows with no next page to reach them.
                overflow = len(rows) > count
                rows = rows[:count]
                return rows, (overflow or len(rows) >= count
                              if has_more is None
                              else has_more or overflow), False

            async def local_rows(want):
                return songs_only(await library.run(
                    library.matches, adapter.name, 'song',
                    text, want, page_offset) or [])

            # Upstream first, local index only as fallback/fill: a full
            # local page used to short-circuit search forever, so rows
            # stored by the degraded anonymous NetEase search (10
            # generic songs) or without covers kept being served after
            # the upstream path was fixed. The local page is also
            # fetched lazily now: prefetching it in front of every
            # search put a DB query (and any index corruption)
            # ahead of a healthy upstream page that never used it.
            try:
                # Budget: account search (12s) + this upstream leg
                # (12s) run serially for qishui inside _cached's
                # 26s search budget, so the corpus/local fallback
                # is actually reachable. The old 12+16 inside an
                # 18s outer timeout truncated the fallback leg
                # mid-flight and 502'd the whole search.
                async with asyncio.timeout(_SEARCH_UPSTREAM_TIMEOUT):
                    result, degraded, has_more = await _fetch_search(
                        adapter, text, count, page_offset)
            except (TimeoutError, UpstreamProviderError):
                # count+1: a local page that exactly fills may
                # still be the last one; the extra row is the
                # has-more witness length alone cannot give.
                local = await local_rows(count + 1)
                if local:
                    log.warning('%s search upstream failed; local index '
                                'fallback songs=%d', adapter.name, len(local),
                                exc_info=True)
                    return (local[:count], len(local) > count, True)
                raise
            result = songs_only(result)
            _store_later(adapter.name, 'songs', result)
            deduped = result[:count]
            # More from the provider's own witness (songCount /
            # corpus size) when it has one: deduped length
            # ended paging on a full page with deleted/
            # duplicate rows filtered out (measured 20 of 24
            # served, songCount=100, More=0). Overflow past
            # the page size is a witness too (see above).
            upstream_full = (len(result) >= count
                             if has_more is None
                             else has_more or len(result) > count)
            degraded = bool(degraded or adapter.name == 'qishui')
            # Fill only the first page, and only top up a nonempty
            # healthy page (or any degraded page): fill rows repeat
            # across offsets, and a healthy empty page is a real
            # zero-result that stale index rows must not override.
            if page_offset == 0 and len(deduped) < count and (deduped or degraded):
                local = await local_rows(count)
                seen = {x.id for x in deduped}
                deduped = (deduped
                           + [x for x in local if x.id not in seen])[:count]
            return deduped, upstream_full, degraded

        try:
            _result = await _cached(
                key, lambda r: 60 if r[2] else 300, lookup,
                refresh=refresh, timeout=_SEARCH_BUDGET)
            rows, full, degraded = _result
            stale_kind = getattr(_result, 'stale_kind', None)
        except Exception:
            _note_search_missing(
                adapter.name, normalized, count, page_offset)
            raise
        if requested_offset == 0:
            # A fresh first page restarts this provider's paging;
            # deferred offsets from an earlier run are stale.
            _clear_search_missing(adapter.name, normalized, count)
        else:
            _clear_search_missing(
                adapter.name, normalized, count, page_offset)
        return rows, full, degraded, stale_kind

    search_started = time.monotonic()
    results = await asyncio.gather(*(page(a) for a in adapters), return_exceptions=True)
    # Search had no timing line at all (detail/feed do): a slow
    # search could not be attributed to a provider/leg from
    # production logs. One line per request, counts only.
    log.info('catalog search timing providers=%s offset=%d '
             'rows=%d failed=%d degraded=%d ms=%d',
             ','.join(a.name for a in adapters), offset
             if isinstance(offset, int) else 0,
             sum(len(p[0]) for p in results
                 if isinstance(p, tuple)),
             sum(isinstance(p, Exception) for p in results),
             sum(1 for p in results
                 if isinstance(p, tuple) and p[2]),
             int((time.monotonic() - search_started) * 1000))
    failed = [a.name for a, p in zip(adapters, results) if isinstance(p, Exception)]
    if len(failed) == len(adapters):
        # Preserve a typed 429/503 + Retry-After: flattening every
        # all-failed search to a bare 502 made the client retry
        # straight back into a rate-limit/maintenance window it
        # was explicitly told to wait out (single-provider search
        # included). Longest wait wins.
        typed = [p for p in results
                 if isinstance(p, HTTPException)
                 and p.status_code in (429, 503) and p.headers
                 and p.headers.get('Retry-After')]
        if typed:
            def _wait(exc):
                try:
                    return int(exc.headers['Retry-After'])
                except (TypeError, ValueError):
                    return 0
            raise max(typed, key=_wait)
        raise HTTPException(502, '搜索暂不可用，请稍后重试')
    if failed:
        response.headers['X-Imun-Unavailable'] = ','.join(failed)
    if disabled:
        # An admin-paused (or licensed-unavailable) provider is
        # not a partial failure to retry: reporting it in
        # X-Imun-Unavailable made the client hold its offset
        # and retry the same page forever, so load-more could
        # never advance the healthy provider's results while
        # the pause lasted (measured dig500-i). The remaining
        # providers are the complete answer; the console still
        # shows the pause/misconfiguration.
        log.info('search skipping unavailable providers=%s',
                 ','.join(disabled))
    _degraded_header(response, [
        a.name for a, p in zip(adapters, results)
        if isinstance(p, tuple) and p[2]])
    _stale_kinds = [p[3] for p in results
                    if isinstance(p, tuple) and len(p) > 3 and p[3]]
    if _stale_kinds:
        response.headers['X-Imun-Stale'] = _stale_kinds[0]
    pages = [p[0] for p in results if isinstance(p, tuple)]
    # A failed provider is itself a reason to load more while the
    # healthy side is still producing rows: its missing page is
    # re-asked first (see _search_missing). But once every
    # healthy provider is exhausted and a page came back empty,
    # More=1 forever offered an endless load-more that only
    # re-failed the down provider (measured: offsets 24/48 both
    # 0 rows, More=1). The partial banner's re-search is the
    # recovery entry from there.
    healthy_rows = any(p[0] for p in results if isinstance(p, tuple))
    response.headers['X-Imun-More'] = (
        '1' if any(p[1] for p in results if isinstance(p, tuple))
        or (failed and healthy_rows) else '0')
    # Offset and limit are per source. Interleave ranks and preserve the original provider ID.
    return [s for pair in zip_longest(*pages) for s in pair if s is not None]


def public_feeds():
    runtime.available('qishui')
    return PROVIDERS['qishui']


@router.get('/radios', response_model=list[CatalogItem])
async def radios(response: Response,
                 limit: int = Query(100, ge=1, le=100),
                 refresh: bool = False,
                 user=Depends(optional_user)):
    refresh = _effective_refresh(refresh, user)
    feeds = public_feeds()
    # Same operator cap as the playlist shelf (no offset
    # arithmetic here, so capping cannot skip rows).
    count = min(limit, settings.catalog_max_limit) \
        if isinstance(limit, int) and not isinstance(limit, bool) \
        else 100
    count = max(1, min(count, 100))

    async def fetch_radios():
        rows, degraded = await _fetch_status(feeds, 'radios', count)
        return _clean_catalog_rows(
            rows, 'qishui', 'radio', cap=count), degraded

    started = time.monotonic()
    _result = await _cached(
        ('qishui', 'radios', count),
        lambda pair: 60 if pair[1] else runtime.controls.shelf_seconds,
        fetch_radios,
        refresh=refresh)
    rows, degraded = _result
    _stale_header(response, _result)
    log.info('catalog radios timing rows=%d degraded=%s '
             'refresh=%s ms=%d', len(rows), degraded, refresh,
             int((time.monotonic() - started) * 1000))
    if degraded:
        _degraded_header(response, ['qishui'])
    return rows


@router.get('/radios/{remote_id}', response_model=CatalogDetail)
async def radio(response: Response, remote_id: str,
                # A feed draw is stateful account work (seen
                # ring, warm resolves), not catalog browsing:
                # imun login required (dig round 7).
                user=Depends(current_user)):
    remote_id = _catalog_remote_id(remote_id, '电台编号无效')
    # No shared cache: the 120s cache handed the identical radio batch
    # to the first tap, the refresh button and every refill inside the
    # window. Each request draws a fresh page (account-signed first).
    deadline = time.monotonic() + 25
    permit_held = await _acquire_feed_permit()
    try:
        async with asyncio.timeout(
                max(0.01, deadline - time.monotonic())):
            results, degraded = await _fetch_status(
                public_feeds(), 'feed', radio=remote_id)
    except (TimeoutError, UpstreamProviderError) as exc:
        raise _upstream_http_error(exc) from exc
    except (ValueError, TypeError) as exc:
        raise HTTPException(422, '目录数据无效') from exc
    except HTTPException:
        raise
    except Exception as exc:
        # A provider bug / transport shape the typed handlers
        # missed 500ed the radio page (the mode feed and the
        # cached routes already map this to a retryable 502);
        # the client only retries 502/503/504, so a bare 500
        # also skipped its one transient retry.
        log.warning('radio feed failed id=%s', remote_id,
                    exc_info=True)
        raise HTTPException(
            502, '该平台的公开目录暂时无法访问') from exc
    finally:
        if permit_held:
            _permits.release()
    if degraded:
        _degraded_header(response, ['qishui'])
    results = _clean_catalog_rows(results, 'qishui', 'song',
                                  cap=100)
    log.info('catalog radio feed timing radio=%s songs=%d '
             'degraded=%s ms=%d', remote_id, len(results),
             degraded, int((time.monotonic() - (deadline - 25))
                           * 1000))
    # Warm resolves like the mode feed: a radio tap serialized
    # the feed page and only then the first song's cold resolve.
    try:
        from .resolve import warm_catalog_songs
        warm_catalog_songs(results)
    except Exception:
        log.warning('radio feed warm failed', exc_info=True)
    return CatalogDetail(id=remote_id, provider='qishui', kind='radio',
                         items=results, track_count=len(results))


_BUILTIN_MODES = [{'id': 'default', 'title': '默认推荐', 'scene': ''},
                  {'id': 'familiar', 'title': '熟悉模式', 'scene': ''},
                  {'id': 'fresh', 'title': '新鲜模式', 'scene': ''}]


@router.get('/modes')
async def modes(response: Response = None, refresh: bool = False,
                user=Depends(optional_user)):
    refresh = _effective_refresh(refresh, user)
    modes_started = time.monotonic()
    feeds = public_feeds()
    try:
        _result = await _cached(
            ('qishui', 'modes'),
            # A degraded mode list (no scene modes parsed) must not pin
            # the scene modes away for the full 30 minutes.
            lambda pair: 120 if pair[1] else 1800,
            lambda: _fetch_status(feeds, 'modes'), refresh=refresh)
        rows, degraded = _result
        _stale_header(response, _result)
    except HTTPException as exc:
        if exc.status_code not in (502, 429, 503):
            raise
        # The three built-in modes need no upstream list: a
        # feed/mode outage used to blank the whole mode row (and
        # 502 every mode feed, which validates against this list)
        # even though 熟悉/新鲜/默认推荐 are hardcoded. Scene modes
        # return when the list endpoint recovers; stale scene
        # lists are already served by _cached before this point.
        log.warning('qishui modes list unavailable; builtin modes only')
        rows, degraded = [dict(m) for m in _BUILTIN_MODES], True
    if degraded and response is not None:
        _degraded_header(response, ['qishui'])
    # The client renders modes by id (ForEach identity): a
    # duplicate id or a blank title from a malformed upstream
    # list glitched the tile row. First sighting wins, like
    # every other catalog list; an all-invalid list falls back
    # to the built-ins instead of blanking the row.
    seen = set()
    seen_scenes = set()
    clean = []
    # A non-list answer (None/dict/str from a malformed draw)
    # is an all-invalid list, not a TypeError 500: it falls
    # back to the built-ins below like every other bad shape.
    builtin_ids = {m['id'] for m in _BUILTIN_MODES}
    for row in (rows[:4096] if isinstance(rows, (list, tuple))
                else []):
        if not isinstance(row, dict):
            continue
        mode_id = str(row.get('id') or '')
        # clean_text, not strip: a bidi-override/zero-width
        # mode title reversed the tile row's rendering.
        title = clean_text(str(row.get('title') or ''), 64)
        if not re.fullmatch('[a-zA-Z0-9_]{1,64}', mode_id) \
                or not title or mode_id in seen:
            continue
        # Scene must be a bare numeric id: str(dict) rode to
        # the client as "{'x': 1}" and a padded " 678 " failed
        # the feed preference regex, silently drawing the
        # default stream under a scene tile (measured). A
        # non-builtin mode without a usable scene is dropped
        # rather than rendered as a duplicate default tile.
        scene_raw = row.get('scene')
        scene = str(scene_raw).strip() if isinstance(
            scene_raw, (str, int)) \
            and not isinstance(scene_raw, bool) else ''
        if not re.fullmatch('[1-9][0-9]{0,19}', scene):
            scene = ''
            if mode_id not in builtin_ids:
                continue
        if scene and scene in seen_scenes:
            # Same scene under two keys draws the same stream
            # twice with separate seen rings (the provider
            # dedupes this; the catalog surface did not).
            continue
        if len(clean) >= 64 and mode_id not in builtin_ids:
            # Cap scene tiles at 64, but keep scanning: a
            # scene-heavy list ahead of the built-ins pushed
            # 熟悉/新鲜 out of the tile row entirely (their
            # feeds still worked by id, no tile reached them).
            # Built-ins the upstream did not list are not
            # invented here.
            continue
        seen.add(mode_id)
        if scene:
            seen_scenes.add(scene)
        clean.append({'id': mode_id, 'title': title,
                      'scene': scene})
    if not clean:
        clean = [dict(m) for m in _BUILTIN_MODES]
        if response is not None:
            _degraded_header(response, ['qishui'])
    log.info('catalog modes timing rows=%d degraded=%s '
             'refresh=%s ms=%d', len(clean), degraded, refresh,
             int((time.monotonic() - modes_started) * 1000))
    return clean


@router.get('/modes/{mode_id}', response_model=list[CatalogItem])
async def mode_feed(response: Response, mode_id: str,
                    # Stateful account feed draw: imun login
                    # required (dig round 7); the modes list
                    # itself stays anonymous read-only.
                    user=Depends(current_user)):
    # One 25s budget for list + feed together: the list fetch alone
    # may take _cached's 18s, and stacking the feed's own 25s after
    # it put the answer past the client's timeout, so the phone
    # gave up and the drawn batch was wasted. Built-in modes skip
    # the list entirely (they need no upstream validation).
    deadline = time.monotonic() + 25
    # Mode ids are [a-zA-Z0-9_]{1,64} by construction (the
    # modes list cleaning enforces it): an id outside that
    # shape can 404 here instead of drawing the upstream
    # mode list first to discover it is absent (measured).
    if not re.fullmatch('[a-zA-Z0-9_]{1,64}', mode_id or ''):
        raise HTTPException(404, '此模式已下线')
    mode = next((dict(m) for m in _BUILTIN_MODES
                 if m['id'] == mode_id), None)
    if mode is None:
        try:
            async with asyncio.timeout(
                    max(0.1, deadline - time.monotonic())):
                mode_rows = await modes()
        except TimeoutError as exc:
            raise HTTPException(
                502, '该平台的公开目录暂时无法访问') from exc
        if isinstance(mode_rows, tuple):
            mode_rows = mode_rows[0]
        mode = next((m for m in mode_rows if m['id'] == mode_id), None)
    if not mode:
        raise HTTPException(404, '此模式已下线')
    # No shared cache here: a mode feed is a stateful session (request
    # count + seen ring in the provider), so every request must draw the
    # next fresh batch. The old 120s cache handed the identical batch to
    # the first tap and every queue refill inside the window, which the
    # client then replayed shuffled (熟悉模式重复, 2026-12-18).
    permit_held = await _acquire_feed_permit()
    try:
        async with asyncio.timeout(
                max(0.1, deadline - time.monotonic())):
            rows, degraded = await _fetch_status(
                public_feeds(), 'feed', mode=mode)
    except (TimeoutError, UpstreamProviderError) as exc:
        raise _upstream_http_error(exc) from exc
    except (ValueError, TypeError) as exc:
        raise HTTPException(422, '目录数据无效') from exc
    except HTTPException:
        raise
    except Exception as exc:
        # Mirror the radio feed: a provider bug 500ed the mode
        # page and skipped the client's transient retry (502/
        # 503/504 only), while radio already mapped it to 502.
        log.warning('mode feed failed mode=%s', mode_id,
                    exc_info=True)
        raise HTTPException(
            502, '该平台的公开目录暂时无法访问') from exc
    finally:
        if permit_held:
            _permits.release()
    if degraded:
        _degraded_header(response, ['qishui'])
    rows = _clean_catalog_rows(rows, 'qishui', 'song', cap=100)
    # Catalog-level line incl. mode-list validation + permit
    # queue: the provider line only covers live assembly, so a
    # prefetch hit / list wait was invisible in the total the
    # user felt (熟悉模式 6-7s reports).
    log.info('catalog mode feed timing mode=%s songs=%d '
             'degraded=%s ms=%d', mode_id, len(rows), degraded,
             int((time.monotonic() - (deadline - 25)) * 1000))
    # Warm the batch's resolves server-side in parallel with the
    # response trip + client queue setup: the first song's race
    # used to start only after the feed landed, serializing
    # ~1.4s of feed and 2-7s of cold resolve before first sound.
    try:
        from .resolve import warm_catalog_songs
        warm_catalog_songs(rows)
    except Exception:
        log.warning('mode feed warm failed', exc_info=True)
    return rows
