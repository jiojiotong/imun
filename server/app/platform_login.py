"""Admin-only platform operations. No raw upstream exceptions in responses."""
import asyncio
import logging
import math
import re
import time
from importlib import import_module
import httpx
from fastapi import HTTPException

log = logging.getLogger('imun.platform_login')
locks = {p: asyncio.Lock() for p in ('netease', 'qishui')}
cleanup = {}
deadlines = {}
retries = {}
# Last known account identity per provider, so a transition
# (login completed, session expired, logout, A->B switch) can drop
# catalog answers personalized for the previous account. Identity,
# not a connected bool: A->B stays connected throughout, and the
# bool version kept serving A's shelf/search for the whole TTL.
# Without this the caches also survived a plain logout (measured:
# cache untouched by logout).
_last_connected: dict[str, object] = {}
# Last settled (non-pending) check result per provider. The console
# re-mounts both account cards on every settings re-render -- each
# source disable in the playback-log card refreshes the whole tab --
# so an uncached check re-ran the upstream profile/restore round
# trip (and its log line) every few seconds while the admin worked
# through the source list (production 2026-12-20: a connected pair
# every ~5-8s). QR polling is unaffected: pending statuses are
# never cached, and start/logout drop the entry via _forget.
_CHECK_CACHE_TTL = 30.0
_check_cache: dict[str, tuple[float, dict]] = {}


def _account_identity(p, module=None):
    try:
        module = module or import_module('.account_' + p, __package__)
        identity = module.account_identity()
        return str(identity) if identity else None
    except Exception:
        # Identity unknown reads as plain connected, so an A->B
        # account switch would keep serving A's personalized
        # caches; that must at least be visible in the log.
        log.warning('account identity read failed provider=%s', p,
                    exc_info=True)
        return None


async def _observe_connected(p, connected, module=None):
    identity = _account_identity(p, module) if connected else None
    # Connected but identity not yet known (restore race): fall
    # back to a connected marker so login still drops anon caches.
    state = identity if identity else bool(connected)
    if _last_connected.get(p) != state:
        _last_connected[p] = state
        await asyncio.to_thread(_drop_personalized, p)


def _drop_personalized(p):
    try:
        from . import catalog, music_index
        from .ops import runtime
        runtime.version += 1
        catalog._cache.clear()
        catalog.reset_search_state(p)
        music_index.delete_snapshot(p, 'shelf')
    except Exception:
        log.warning('platform_login provider=%s catalog cache drop failed', p,
                    exc_info=True)
PENDING = {'waiting', 'scanned', 'processing', 'verification_required'}
STAGES = {'poll_begin', 'poll_request', 'poll_response', 'profile_request', 'profile_response',
          'qrcode_request', 'qrcode_response', 'browser_launch', 'browser_context', 'browser_page',
          'passport_homepage', 'sdk_init', 'verify_ways_request', 'verify_ways_response',
          'verify_component', 'verify_completed',
          'initialize', 'ready', 'persist', 'status_route', 'cleanup', 'unknown'}


def _forget(p):
    task = cleanup.pop(p, None)
    if task and task is not asyncio.current_task():
        task.cancel()
    retries.pop(p, None)
    deadlines.pop(p, None)
    _check_cache.pop(p, None)


async def _close(p, module):
    try:
        async with asyncio.timeout(2):
            if p == 'qishui':
                await module.close_account()
            else:
                await module.cancel_pending()
    except Exception:
        log.warning('platform_login provider=%s stage=cleanup status=failed', p)


async def expire(p, module, ttl):
    await asyncio.sleep(ttl + 2)
    async with locks[p]:
        if cleanup.get(p) is asyncio.current_task():
            _forget(p)
            await _close(p, module)
            log.warning('platform_login provider=%s stage=cleanup status=expired', p)


def _diagnose(p, action, module, status, started, exc=None):
    owner = getattr(module, '_default', None) or module
    stage = getattr(owner, 'last_stage', None)
    stage = stage if stage in STAGES else 'unknown'
    code = getattr(owner, 'last_error_code', None)
    if type(code) is not int or abs(code) > 999999999:
        code = None
    http = getattr(owner, 'last_http', None)
    if isinstance(exc, httpx.HTTPStatusError):
        http = exc.response.status_code
    if type(http) is not int or not 100 <= http <= 599:
        http = None
    kind = type(exc).__name__ if exc else '-'
    message = ''
    if exc:
        # First line only, with anything credential-shaped scrubbed: the
        # exception class alone (e.g. playwright 'Error') is undiagnosable.
        message = str(exc).splitlines()[0][:300] if str(exc) else ''
        # "cookie: <value>" / "token <value>": the old pattern
        # stopped at the separator and left the value in the log.
        message = re.sub(r'(?i)(cookie|token|sessionid|authorization)(\s*[:=]\s*|\s+)[^\s,;]+', r'\1=<redacted>', message)
        message = re.sub(r'(?i)(cookie|token|sessionid|authorization)[^\s]*', r'\1=<redacted>', message)
        message = re.sub(r'[A-Za-z0-9_\-]{32,}', '<redacted>', message)
        message = re.sub(r'\?[^\s]*', '', message)
    if status not in PENDING | {'connected','idle','unverified','verification_required','expired','failed'}:
        status = 'unknown'
    if not message:
        # Upstream business message (e.g. NetEase 8821 wording), scrubbed.
        message = str(getattr(owner, 'last_message', '') or '')[:200]
        message = re.sub(r'(?i)(cookie|token|sessionid|authorization)(\s*[:=]\s*|\s+)[^\s,;]+', r'\1=<redacted>', message)
        message = re.sub(r'[A-Za-z0-9_\-]{32,}', '<redacted>', message)
    # Level by outcome, not by action alone: a routine check that
    # finds the account connected (the console re-checks on every
    # settings re-render) used to log WARNING each time, burying
    # real failures under a connected pair every few seconds.
    # Failures and unverifiable states stay WARNING; one-shot
    # operator actions (start/logout) are INFO; routine polling
    # states (connected/idle/waiting/scanned/processing/
    # verification_required) are DEBUG.
    if exc or status in ('failed', 'expired', 'unverified', 'unknown'):
        level = logging.WARNING
    elif action in ('start', 'logout'):
        level = logging.INFO
    else:
        level = logging.DEBUG
    log.log(level, 'platform_login provider=%s action=%s stage=%s status=%s type=%s code=%s http=%s session=%s duration_ms=%d msg=%r',
            p, action, stage, status, kind, code, http,
            getattr(owner, 'has_session_cookie', '-'),
            int((time.monotonic()-started)*1000), message)
    return stage, code, http


async def account(p, action, payload=None):
    if action in ('verify_shot', 'verify_input', 'verify_cancel'):
        # Remote view of the official verification component running in
        # the server browser. Deliberately outside the platform lock so
        # slider drags never queue behind a poll; qishui only.
        if p != 'qishui':
            raise HTTPException(404, '不支持的平台操作')
        module = import_module('.account_qishui', __package__)
        try:
            async with asyncio.timeout(10):
                if action == 'verify_shot':
                    return await module.verify_screenshot()
                if action == 'verify_input':
                    events = (payload or {}).get('events')
                    return await module.verify_input(
                        events if isinstance(events, list) else [])
                return await module.verify_cancel()
        except Exception:
            raise HTTPException(502, '安全验证画面暂时不可用，请稍后重试。') from None
    if p not in locks or action not in ('start', 'check', 'logout', 'recommendations', 'test'):
        raise HTTPException(404, '不支持的平台操作')
    module = import_module('.account_' + p, __package__)
    started = time.monotonic()
    try:
        await asyncio.wait_for(locks[p].acquire(), timeout=1.5)
    except TimeoutError:
        if action == 'check':
            return dict(connected=False, status='processing', retry_after=3,
                        expires_in=max(1, math.ceil(deadlines.get(p, started+25)-time.monotonic())))
        raise HTTPException(409, '该平台仍在处理上一个操作，请稍后重试。') from None
    try:
        if action == 'check' and p not in cleanup:
            # Settled-state cache (see _check_cache): still under
            # the platform lock, so a logout/start in flight is
            # never raced by a stale connected answer.
            hit = _check_cache.get(p)
            if hit and time.monotonic() - hit[0] < _CHECK_CACHE_TTL:
                return dict(hit[1])
        if action in ('start', 'logout'):
            _forget(p)
            # A new QR flow / a logout ends whatever account state
            # the catalog caches were personalized for.
            _last_connected[p] = False
            await asyncio.to_thread(_drop_personalized, p)
        try:
            async with asyncio.timeout(20):
                if action == 'test':
                    # Real verification: profile check + one recommendations pull.
                    if p in cleanup:
                        return {'connected': False, 'ok': False, 'status': 'processing',
                                'message': '扫码登录进行中，确认后再测试。',
                                'ms': int((time.monotonic()-started)*1000)}
                    info = await module.check()
                    await _observe_connected(p, info.get('connected'), module)
                    if not info.get('connected'):
                        return {'connected': False, 'ok': False,
                                'status': info.get('status', 'idle'),
                                'message': info.get('message') or '账号未登录或校验未通过。',
                                'ms': int((time.monotonic()-started)*1000)}
                    rows = await module.recommendations(30)
                    return {'connected': True, 'ok': True, 'status': 'connected',
                            'nickname': info.get('nickname', ''),
                            'recommendations': len(rows or []),
                            'ms': int((time.monotonic()-started)*1000)}
                if action == 'recommendations':
                    if p in cleanup:
                        return {'connected': False, 'items': []}
                    info = await module.check()
                    await _observe_connected(p, info.get('connected'), module)
                    if not info.get('connected'):
                        return {'connected': False, 'items': []}
                    rows = await module.recommendations(30)
                    return {'connected': True, 'items': rows or []}
                result = await getattr(module, action)()
        except Exception as exc:
            stage, code, http = _diagnose(p, action, module, 'failed', started, exc)
            transient = (isinstance(exc, (TimeoutError, httpx.TransportError)) or
                         type(exc).__name__ == 'TimeoutError' or http in (408, 502, 503, 504))
            remaining = deadlines.get(p, 0) - time.monotonic()
            if (action == 'check' and transient and remaining > 0 and
                    retries.get(p, 0) < 3 and stage != 'persist'):
                retries[p] = retries.get(p, 0) + 1
                return dict(connected=False, status='processing', retry_after=4,
                            expires_in=math.ceil(remaining),
                            message=f'平台响应较慢，正在重试（{retries[p]}/3）。')
            if action in ('start', 'check'):
                _forget(p)
                await _close(p, module)
            reason = '平台响应超时' if transient else '未能完成平台操作'
            detail = '，'.join(x for x in (stage, f'HTTP {http}' if http else '',
                                     f'平台码 {code}' if code is not None else '') if x)
            raise HTTPException(504 if transient else 502, f'{reason}（{detail}）') from None
        status = result.get('status', 'idle')
        _diagnose(p, action, module, status, started)
        if status not in PENDING:
            # Login completed / session found expired / logged out:
            # catalog answers personalized for the previous state
            # (including an anonymous shelf cached during the QR
            # wait) must not outlive the transition.
            await _observe_connected(p, result.get('connected'), module)
        if status in PENDING and result.get('expires_in'):
            # Start sets the QR deadline; verification extends it, so
            # reschedule cleanup whenever the flow reports more time.
            ttl = max(1, min(600, int(result['expires_in'])))
            if deadlines.get(p, 0) < time.monotonic() + ttl - 5:
                _forget(p)
                deadlines[p] = time.monotonic() + ttl
                cleanup[p] = asyncio.create_task(expire(p, module, ttl))
        if status not in PENDING or result.get('connected'):
            _forget(p)
        elif p in deadlines:
            result['expires_in'] = max(1, math.ceil(deadlines[p] - time.monotonic()))
            retries.pop(p, None)
        if action == 'check' and status not in PENDING:
            # After the _forget calls above (they drop any older
            # entry): cache this settled answer for the console's
            # re-render checks. Pending QR states never cache.
            _check_cache[p] = (time.monotonic(), dict(result))
        return result
    finally:
        locks[p].release()
