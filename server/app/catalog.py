import asyncio
from collections import OrderedDict
from itertools import zip_longest
import time
from fastapi import APIRouter, HTTPException, Query, Response

from .config import settings
from .providers import PROVIDERS
from .schemas import CatalogItem, CatalogDetail
from .transport import UpstreamProviderError
from .licensed import backend, mode_info
from .ops import runtime

router = APIRouter(prefix='/v1/catalog')
_cache = OrderedDict()
_pending = {}
_permits = asyncio.Semaphore(8)


def _adapter(name):
    if name not in PROVIDERS:
        raise HTTPException(404, '不支持的目录平台')
    runtime.available(name)
    return backend(name)


async def _cached(key, seconds, fetch):
    epoch = runtime.version
    key = (epoch, *key)
    hit = _cache.get(key)
    if hit and hit[0] > time.monotonic():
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
            _cache[key] = time.monotonic() + seconds, result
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


@router.get('/playlists', response_model=list[CatalogItem])
async def playlists(provider: str, limit: int = Query(30, ge=1, le=100)):
    adapter = _adapter(provider)
    count = min(limit, settings.catalog_max_limit)
    return await _cached((provider, 'list', count), runtime.controls.shelf_seconds, lambda: adapter.playlists(count))


@router.get('/playlists/{provider}/{remote_id}', response_model=CatalogDetail)
async def playlist(provider: str, remote_id: str):
    adapter = _adapter(provider)
    if not remote_id.isascii() or not remote_id.isdigit() or not 1 <= len(remote_id) <= 20 or remote_id.startswith('0'):
        raise HTTPException(422, '歌单编号格式无效')
    return await _cached((provider, 'detail', remote_id), runtime.controls.detail_seconds, lambda: adapter.playlist(remote_id))


@router.get('/search/songs', response_model=list[CatalogItem])
async def search(response: Response, q: str = Query(min_length=1, max_length=200),
                 provider: str | None = None, limit: int = Query(30, ge=1, le=100),
                 offset: int = Query(0, ge=0, le=100000)):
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
        key = adapter.name, 'songs', text, count, offset
        return await _cached(key, 30, lambda: adapter.search_songs(text, count, offset))

    results = await asyncio.gather(*(page(a) for a in adapters), return_exceptions=True)
    failed = [a.name for a, p in zip(adapters, results) if isinstance(p, Exception)]
    if len(failed) == len(adapters):
        raise HTTPException(502, '搜索暂不可用，请稍后重试')
    if failed or disabled:
        response.headers['X-Imun-Unavailable'] = ','.join(failed + disabled)
    pages = [p for p in results if isinstance(p, list)]
    response.headers['X-Imun-More'] = '1' if any(len(p) >= count for p in pages) else '0'
    # Offset and limit are per source. Interleave ranks and preserve the original provider ID.
    return [s for pair in zip_longest(*pages) for s in pair if s is not None]


def public_feeds():
    runtime.available('qishui')
    return PROVIDERS['qishui']


@router.get('/radios', response_model=list[CatalogItem])
async def radios():
    return await _cached(('qishui', 'radios'), 600, public_feeds().radios)


@router.get('/radios/{remote_id}', response_model=CatalogDetail)
async def radio(remote_id: str):
    if not remote_id.isascii() or not remote_id.isdigit() or not 1 <= len(remote_id) <= 20:
        raise HTTPException(422, '电台编号无效')
    results = await _cached(('qishui', 'radio', remote_id), 20,
                            lambda: public_feeds().feed(radio=remote_id))
    return CatalogDetail(id=remote_id, provider='qishui', kind='radio',
                         items=results, track_count=len(results))


@router.get('/modes')
async def modes():
    return await _cached(('qishui', 'modes'), 1800, public_feeds().modes)


@router.get('/modes/{mode_id}', response_model=list[CatalogItem])
async def mode_feed(mode_id: str):
    mode = next((m for m in await modes() if m['id'] == mode_id), None)
    if not mode:
        raise HTTPException(404, '此模式已下线')
    return await _cached(('qishui', 'mode', mode_id), 10, lambda: public_feeds().feed(mode=mode))
