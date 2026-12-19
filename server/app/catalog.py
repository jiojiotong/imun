import asyncio
import logging
from collections import OrderedDict
from itertools import zip_longest
import time
import unicodedata
from fastapi import APIRouter, HTTPException, Query, Response

from .config import settings
from .providers import PROVIDERS
from .schemas import CatalogItem, CatalogDetail
from .transport import UpstreamProviderError
from .licensed import backend, mode_info
from .ops import runtime
from . import music_index as library

router = APIRouter(prefix='/v1/catalog')
log = logging.getLogger('imun.catalog')
_cache = OrderedDict()
_pending = {}
_permits = asyncio.Semaphore(8)
_qishui_search_failed_at = -3600.0


def _adapter(name):
    if name not in PROVIDERS:
        raise HTTPException(404, '不支持的目录平台')
    runtime.available(name)
    return backend(name)


async def _cached(key, seconds, fetch, refresh=False):
    epoch = runtime.version
    key = (epoch, *key)
    hit = _cache.get(key)
    if hit and hit[0] > time.monotonic():
        # An explicit client refresh bypasses the TTL, but with a
        # 30s per-key cooldown: tapping refresh repeatedly (or many
        # clients at once) must not turn into an upstream hammer.
        # Without this the refresh button only bypassed the phone's
        # own cache and the server handed back the same shelf/detail
        # for the whole shelf_seconds/detail_seconds window.
        age = time.monotonic() - hit[2]
        if not refresh or age < 30:
            _cache.move_to_end(key)
            return hit[1]
    # Playlist details are immutable enough for a stale-if-error fallback:
    # one transient Qishui 502 must not blank an already loaded shelf.
    stale = hit[1] if hit and len(key) >= 3 and key[1:3] == ('qishui', 'detail') else None
    if key in _pending:
        return await asyncio.shield(_pending[key])
    if len(_pending) >= 32:
        raise HTTPException(503, '目录繁忙，请稍后再试')

    async def perform():
        try:
            async with asyncio.timeout(18):
                async with _permits:
                    result = await fetch()
            if epoch != runtime.version:
                raise HTTPException(503, '目录配置已更新，请重试')
            # seconds may be a callable of the result: a degraded
            # answer (anonymous shelf, corpus search) is cached only
            # briefly, so one account hiccup does not pin generic
            # content for the full TTL.
            ttl = seconds(result) if callable(seconds) else seconds
            _cache[key] = time.monotonic() + ttl, result, time.monotonic()
            _cache.move_to_end(key)
            while len(_cache) > 128:
                _cache.popitem(last=False)
            return result
        except (TimeoutError, UpstreamProviderError) as exc:
            if (stale is not None and epoch == runtime.version and _cache.get(key) is hit
                    and time.monotonic() < hit[0] + 3600
                    and (isinstance(exc, TimeoutError) or exc.status_code is None or exc.status_code >= 500)):
                # Keep the original expiry; errors must not renew stale entries.
                return stale
            raise HTTPException(502, '该平台的公开目录暂时无法访问') from exc
        except (ValueError, TypeError) as exc:
            raise HTTPException(422, '目录数据无效') from exc
        finally:
            _pending.pop(key, None)

    task = asyncio.create_task(perform())
    _pending[key] = task
    return await asyncio.shield(task)


_store_tasks: set = set()


def _store_later(*args):
    """Index persistence is a fallback cache, not part of the answer:
    the in-memory _cached layer already serves repeats. Awaiting the
    SQLite store put a contended write (busy timeout up to 5s) in
    front of every shelf/detail/search response."""
    task = asyncio.create_task(library.run(library.store, *args))
    _store_tasks.add(task)
    task.add_done_callback(_store_tasks.discard)


async def indexed(adapter,kind,fetch,remote='shelf',limit=0,fresh_local=True):
    name=adapter.name
    if adapter is not PROVIDERS[name]:
        return await fetch()
    if fresh_local:
        local=await library.run(library.read,name,remote,limit)
        if local:
            return local
    try:
        async with asyncio.timeout(16):
            value=await fetch()
    except (TimeoutError,UpstreamProviderError) as exc:
        if isinstance(exc,UpstreamProviderError) and exc.status_code and exc.status_code<500:
            raise
        previous=await library.run(library.read,name,remote,limit,True)
        if previous:
            return previous
        raise
    if not (value if kind=='list' else value.items):
        # A playlist the upstream now reports as empty (track_count
        # 0) is really empty; serving the previous snapshot forever
        # hid every song removal. Empty-with-a-count is the degraded
        # shape that still falls back.
        if kind=='detail' and not value.track_count:
            return value
        previous=await library.run(library.read,name,remote,limit,True)
        if previous:
            return previous
    if value if kind=='list' else value.items:
        _store_later(name,kind,value,limit)
    return value


@router.get('/playlists', response_model=list[CatalogItem])
async def playlists(provider: str, limit: int = Query(30, ge=1, le=100),
                    refresh: bool = False):
    adapter = _adapter(provider)
    count = min(limit, settings.catalog_max_limit)
    # No fresh-local shelf snapshot: it is valid for 24h in the index,
    # which hid the refresh button and would keep serving the old
    # anonymous shelf after the account shelf landed. The snapshot
    # remains the stale-if-error fallback inside indexed().
    return await _cached((provider, 'list', count),
                         lambda rows: 60 if getattr(adapter, 'degraded_shelf', False) else runtime.controls.shelf_seconds,
                         lambda: indexed(adapter,'list',lambda: adapter.playlists(count),limit=count,fresh_local=False), refresh=refresh)


@router.get('/playlists/{provider}/{remote_id}', response_model=CatalogDetail)
async def playlist(provider: str, remote_id: str, refresh: bool = False):
    adapter = _adapter(provider)
    if not remote_id.isascii() or not remote_id.isdigit() or not 1 <= len(remote_id) <= 20 or remote_id.startswith('0'):
        raise HTTPException(422, '歌单编号格式无效')
    # No fresh-local detail snapshot either: it is valid for 7 days
    # in the index, so songs added to / removed from a platform
    # playlist stayed invisible for a week even after the
    # detail_seconds response cache expired (measured: upstream
    # never re-asked). The snapshot remains the stale-if-error /
    # empty-result fallback inside indexed().
    return await _cached((provider, 'detail', remote_id), runtime.controls.detail_seconds, lambda: indexed(adapter,'detail',lambda: adapter.playlist(remote_id),remote_id,fresh_local=False), refresh=refresh)


@router.get('/search/songs', response_model=list[CatalogItem])
async def search(response: Response, q: str = Query(min_length=1, max_length=200),
                 provider: str | None = None, limit: int = Query(30, ge=1, le=100),
                 offset: int = Query(0, ge=0, le=100000),
                 refresh: bool = False):
    text = q.strip()
    if not text:
        raise HTTPException(422, '请输入关键词')
    count = min(limit, settings.catalog_max_limit)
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
        key = (adapter.name, 'songs',
               ' '.join(unicodedata.normalize('NFKC', text).casefold().split()),
               count, offset)

        async def lookup():
            # Returns (rows, upstream_full, degraded). upstream_full
            # drives X-Imun-More: local fill topping a short upstream
            # page up to `count` used to report hasMore forever, and
            # the next page then repeated fill rows the client had
            # already deduped away.
            if adapter.name == 'qishui' and (
                    time.monotonic() - _qishui_search_failed_at >= 60):
                # Logged-in account search (official /luna/pc/search/track
                # through the server browser signer). The public fallback
                # only searches songs inside public playlists, which is
                # why 晴天 found no Qishui results at all.
                try:
                    from . import account_qishui
                    async with asyncio.timeout(12):
                        rows = await account_qishui.search_songs(text, count, offset)
                except Exception:
                    globals()['_qishui_search_failed_at'] = time.monotonic()
                    log.warning('qishui account search failed; corpus fallback',
                                exc_info=True)
                    rows = None
                if rows is not None:
                    # [] is a legitimate zero-result / past-the-end
                    # page, not a failure: corpus substring matches
                    # must not resurrect songs upstream ruled out.
                    if rows:
                        _store_later('qishui', 'songs', rows)
                    return rows, len(rows) >= count, False
                log.warning('qishui account search unavailable; corpus fallback')
            if adapter is not PROVIDERS[adapter.name]:
                rows = await adapter.search_songs(text, count, offset)
                return rows, len(rows) >= count, False
            local = await library.run(
                library.matches, adapter.name, 'song', text, count, offset) or []
            # Upstream first, local index only as fallback/fill: a full
            # local page used to short-circuit search forever, so rows
            # stored by the degraded anonymous NetEase search (10
            # generic songs) or without covers kept being served after
            # the upstream path was fixed.
            try:
                async with asyncio.timeout(16):
                    result = await adapter.search_songs(text, count, offset)
            except (TimeoutError, UpstreamProviderError):
                if local:
                    log.warning('%s search upstream failed; local index '
                                'fallback songs=%d', adapter.name, len(local),
                                exc_info=True)
                    return local, len(local) >= count, True
                raise
            _store_later(adapter.name, 'songs', result)
            deduped = list({x.id: x for x in result}.values())
            degraded = bool(getattr(adapter, 'degraded_search', False)
                            or adapter.name == 'qishui')
            # Fill only the first page, and only top up a nonempty
            # healthy page (or any degraded page): fill rows repeat
            # across offsets, and a healthy empty page is a real
            # zero-result that stale index rows must not override.
            if offset == 0 and len(deduped) < count and (deduped or degraded):
                seen = {x.id for x in deduped}
                deduped = (deduped
                           + [x for x in local if x.id not in seen])[:count]
            return deduped, len(result) >= count, degraded

        rows, full, _degraded = await _cached(
            key, lambda r: 60 if r[2] else 300, lookup, refresh=refresh)
        return rows, full

    results = await asyncio.gather(*(page(a) for a in adapters), return_exceptions=True)
    failed = [a.name for a, p in zip(adapters, results) if isinstance(p, Exception)]
    if len(failed) == len(adapters):
        raise HTTPException(502, '搜索暂不可用，请稍后重试')
    if failed or disabled:
        response.headers['X-Imun-Unavailable'] = ','.join(failed + disabled)
    pages = [p[0] for p in results if isinstance(p, tuple)]
    response.headers['X-Imun-More'] = (
        '1' if any(p[1] for p in results if isinstance(p, tuple)) else '0')
    # Offset and limit are per source. Interleave ranks and preserve the original provider ID.
    return [s for pair in zip_longest(*pages) for s in pair if s is not None]


def public_feeds():
    runtime.available('qishui')
    return PROVIDERS['qishui']


@router.get('/radios', response_model=list[CatalogItem])
async def radios(refresh: bool = False):
    feeds = public_feeds()
    return await _cached(
        ('qishui', 'radios'),
        lambda rows: 60 if feeds.degraded_radios else runtime.controls.shelf_seconds,
        feeds.radios, refresh=refresh)


@router.get('/radios/{remote_id}', response_model=CatalogDetail)
async def radio(remote_id: str):
    if not remote_id.isascii() or not remote_id.isdigit() or not 1 <= len(remote_id) <= 20:
        raise HTTPException(422, '电台编号无效')
    # No shared cache: the 120s cache handed the identical radio batch
    # to the first tap, the refresh button and every refill inside the
    # window. Each request draws a fresh page (account-signed first).
    try:
        async with asyncio.timeout(25):
            async with _permits:
                results = await public_feeds().feed(radio=remote_id)
    except (TimeoutError, UpstreamProviderError) as exc:
        raise HTTPException(502, '该平台的公开目录暂时无法访问') from exc
    return CatalogDetail(id=remote_id, provider='qishui', kind='radio',
                         items=results, track_count=len(results))


@router.get('/modes')
async def modes(refresh: bool = False):
    feeds = public_feeds()
    return await _cached(
        ('qishui', 'modes'),
        # A degraded mode list (no scene modes parsed) must not pin
        # the scene modes away for the full 30 minutes.
        lambda rows: 120 if feeds.degraded_modes else 1800,
        feeds.modes, refresh=refresh)


@router.get('/modes/{mode_id}', response_model=list[CatalogItem])
async def mode_feed(mode_id: str):
    mode = next((m for m in await modes() if m['id'] == mode_id), None)
    if not mode:
        raise HTTPException(404, '此模式已下线')
    # No shared cache here: a mode feed is a stateful session (request
    # count + seen ring in the provider), so every request must draw the
    # next fresh batch. The old 120s cache handed the identical batch to
    # the first tap and every queue refill inside the window, which the
    # client then replayed shuffled (熟悉模式重复, 2026-12-18).
    try:
        async with asyncio.timeout(25):
            async with _permits:
                return await public_feeds().feed(mode=mode)
    except (TimeoutError, UpstreamProviderError) as exc:
        raise HTTPException(502, '该平台的公开目录暂时无法访问') from exc
    except (ValueError, TypeError) as exc:
        raise HTTPException(422, '目录数据无效') from exc
