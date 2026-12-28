"""Qishui QR account bridge. Uses official api.qishui.com and Passport's real browser signer."""
from __future__ import annotations
import asyncio, base64, hashlib, json, logging, math, os, re, secrets, time, unicodedata, uuid
from urllib.parse import urlencode, quote
from pathlib import Path
from typing import Any
from .schemas import CatalogItem
from .provider_base import as_list, clamp_int, is_true, string
from .provider_qishui_data import cursor_text, discover_playlists, qishui_song, status_failed, track_entity, unwrap
from .transport import UpstreamProviderError, parse_retry_after
try:
    from playwright.async_api import async_playwright
except ImportError:  # dependency is optional until this provider is used
    async_playwright = None

ORIGIN = "https://api.qishui.com"
log = logging.getLogger("imun.platform_login")
EXE = os.getenv("QISHUI_CHROMIUM", "/usr/bin/chromium")
ARGS = os.getenv("QISHUI_CHROMIUM_ARGS",
    "--no-sandbox --disable-gpu --disable-dev-shm-usage --disable-software-rasterizer").split()
STATE_DIR = Path(os.getenv("IMUN_PLATFORM_STATE_DIR", "/data/platforms"))
STATE = STATE_DIR / "qishui" / "state.json"
QR_TTL = 180
POLL_MIN = 1.5

try:
    from .qishui_passport import BOOTSTRAP, SEND_SCRIPT
except Exception:
    # qishui_passport.js is the reviewable source artifact; load its exact
    # literals without executing JavaScript in the server process.
    import ast, re
    _js = Path(__file__).with_name("qishui_passport.js").read_text()
    def _literal(name):
        marker = "const " + name + " = "
        start = _js.index(marker) + len(marker)
        end = _js.index(";\n", start)
        return ast.literal_eval(_js[start:end])
    BOOTSTRAP, SEND_SCRIPT = _literal("BOOTSTRAP"), _literal("SEND_SCRIPT")

# Official verification component runner, ported from the Swift client's
# verificationScript (QishuiPassportSession). Runs on the api.qishui.com
# origin inside the QR flow's browser context; resolves {status:true}
# only when the user completes the official challenge and the component
# fires verifyFinishCallback. Nothing here solves the challenge.
VERIFY_SCRIPT = r"""
async ({decision, general}) => {
    window.codaVerificationCancelled = false;
    const setMeta = (selector, create) => { document.head.querySelectorAll(selector).forEach(n=>n.remove()); document.head.prepend(create()); };
    setMeta('meta[name="viewport"]', () => Object.assign(document.createElement('meta'), {name:'viewport', content:'width=device-width,initial-scale=1,viewport-fit=cover'}));
    setMeta('meta[charset]', () => { const m = document.createElement('meta'); m.setAttribute('charset','utf-8'); return m; });
    if (!document.getElementById('coda-verify-style')) {
        const style = document.createElement('style');
        style.id = 'coda-verify-style';
        style.textContent = 'html,body{margin:0;padding:0;width:100%;height:100%;background:#fff;}';
        document.head.appendChild(style);
    }
    const resource = new URL(decision.url);
    const allowed = ['qishui.com','zijieapi.com','yhgfb-cn-static.com','bytetos.com','bytegoofy.com','bytegecko.com'];
    if (resource.protocol !== 'https:' || !allowed.some(h=>resource.hostname===h || resource.hostname.endsWith('.'+h))) throw new Error('verification origin');
    const load = address => new Promise((resolve,reject)=>{
        const script = document.createElement('script');
        script.charset='utf-8';
        script.crossOrigin='anonymous';
        script.src=address;
        const timeout=setTimeout(()=>reject(new Error('component timeout')),15000);
        script.onload=()=>{clearTimeout(timeout);resolve();};
        script.onerror=()=>{clearTimeout(timeout);reject(new Error('component unavailable'));};
        document.head.appendChild(script);
    });
    if (!window.React || !window.ReactDOM) throw new Error('react unavailable');
    window.ucSecondVerifyReact=window.React;
    window.ucSecondVerifyReactDom=window.ReactDOM;
    let event={};
    if (typeof decision.event_params==='string') {try{event=JSON.parse(decision.event_params);}catch(_){}}
    else if (decision.event_params && typeof decision.event_params==='object') event=decision.event_params;
    resource.searchParams.set('aid','386088');
    resource.searchParams.set('verify_reason',String(event.verify_reason||''));
    resource.searchParams.set('verify_scene',String(event.verify_scene||''));
    window.$$account_verify_portrait_id=String(decision.verify_portrait_id||'');
    if (typeof window.ucWebSecondVerify!=='function') await load(resource.href);
    if (typeof window.ucWebSecondVerify!=='function') throw new Error('verification unavailable');
    if (window.codaVerificationCancelled) return {status:false};
    document.body.replaceChildren();
    return await new Promise(resolve=>{
        let finished=false;
        const timer=setTimeout(()=>finish({status:false}),600000);
        const finish=result=>{
            if(finished)return;
            finished=true;clearTimeout(timer);window.codaCancelVerification=null;
            resolve({status:result?.status===true});
        };
        window.codaCancelVerification=()=>finish({status:false});
        window.ucWebSecondVerify({
            ...decision,aid:386088,isNewVerifyUI:true,event_params:event,generalParams:general,
            verifyFinishCallback:finish,
            newSecondVerifyWebOptions:{host:'https://api.qishui.com',verifyAppName:'汽水音乐移动端'},
            newSecondVerificationCall:{reportAppLog:()=>{}},
            fun:decision.verify_from==='verify_center'?'verify_center':'verify',uc_account_verify_version:'1.0.29',
            monitorTime:{startTime:Date.now(),fetchEndTime:Date.now(),scriptLoadStartTime:0,scriptLoadEndTime:Date.now(),renderStartTime:Date.now()}
        });
    });
}
"""

def _expiry(raw, now):
    if isinstance(raw, bool):
        raw = None
    try:
        ttl = float(raw)
    except (ValueError, TypeError):
        ttl = 0
    if not math.isfinite(ttl) or ttl <= 0:
        ttl = QR_TTL
    if ttl > 1_000_000_000:
        # Epoch-seconds expiry: already-past epochs (stale
        # field, wrong unit) expired the QR instantly instead
        # of falling back to the default TTL.
        return min(ttl, now + 600) if ttl > now else now + QR_TTL
    return now + min(ttl, 600)


def _result(status, **extra):
    return dict(configured=True, connected=status == 'connected', status=status, **extra)


def _limiter_error(status, headers):
    """UpstreamProviderError for a limiter answer, else None.

    Account pages returning None on 429 (or 403/408/425/503 +
    Retry-After) sent the provider to the anonymous page on
    the SAME host: a second hit inside the window, masking
    the typed wait catalog passes to the client."""
    try:
        hint = parse_retry_after(
            headers.get('retry-after') or headers.get('Retry-After'))
    except Exception:
        hint = None
    if status == 200:
        return None
    if status == 429 or (hint and status in (403, 408, 425, 503)):
        return UpstreamProviderError(
            'qishui', f'qishui upstream returned HTTP {status}',
            status, retry_after=hint or 60)
    return None


def _business_code(obj, data):
    for raw in (data.get('error_code'), obj.get('error_code'), obj.get('status_code')):
        if raw is None or raw == '':
            continue
        # 0.0 / " 7 " / "7.0" are the same code re-serialized;
        # raising failed the whole login on a healthy answer.
        # Bool stays invalid (True is not a status).
        if isinstance(raw, bool):
            raise ValueError('invalid platform code')
        text = str(raw).strip()
        if not re.fullmatch(
                r'[+-]?[0-9]{1,9}([.]0+)?([eE][+-]?[0-9]{1,3})?',
                text):
            raise ValueError('invalid platform code')
        number = float(text)
        if not number.is_integer() or abs(number) >= 10 ** 10:
            raise ValueError('invalid platform code')
        if int(number):
            return int(number)
    return 0


class QishuiAccount:
    def __init__(self, playwright=None, executable=EXE):
        self._pw = playwright; self._owned = False; self.browser = self.context = self.page = None
        self.executable = executable
        self.token = None; self.expires = 0.0; self.last_poll = 0.0; self.scanned = False
        self._logged_in = False
        self._account_id = None
        self._last_persist_at = -3600.0
        # Serializes storage_state dumps + replace (and logout's
        # unlink): concurrent _save calls shared one .tmp name
        # and truncated/replaced each other's state, and a save
        # in flight during logout could replace STATE back after
        # the unlink, resurrecting the logged-out session.
        # _state_revoked is set by logout before it waits on the
        # lock, so a save queued behind logout refuses to write.
        self._save_lock = asyncio.Lock()
        self._state_revoked = False
        self._sign_failed_at = -3600.0
        self._sign_last_ok_at = None  # wall time, healthz
        # Shared httpx clients (signer + signed feed): a fresh
        # AsyncClient per page paid a new TLS handshake to
        # api.qishui.com on every familiar/fresh draw, serially
        # in front of the first song (feed page ~1.3-1.7s
        # upstream, 1788ms end to end in production). Reused
        # clients keep the connection warm between draws.
        self._signer_client = None
        self._feed_client = None
        self._persist_tasks = set()
        self._persist_worker_task = None
        self._persist_again = False
        # Cached Cookie header (name -> value) for the signed
        # feed/search pages: context.cookies() is a Playwright
        # driver IPC round trip paid serially before the signer
        # on every page. The cache is tied to the browser
        # context object and invalidated wherever the jar can
        # rotate outside _absorb_response_cookies (verify,
        # context.request account pages via _persist_throttled,
        # inject, logout, context replacement).
        self._cookie_pairs = None
        self._cookie_cache_context = None
        # query -> (expires, rows, exhausted): one upstream ranking
        # snapshot per query, so page 2 slices the same list page 1
        # came from instead of re-drawing (and possibly reordering)
        # the whole search per offset.
        self._search_cache: dict = {}
        self.last_stage = 'initialize'
        self.last_error_code = self.last_http = None
        self.next_poll = self.transients = self.profile_attempts = 0
        self.confirmed = False
        self.has_session_cookie = False
        # Official risk-control verification (2046): the component is a JS
        # bundle (decision.url) that must run in this browser context with
        # the decision object and finish via verifyFinishCallback; it is
        # not a page the admin's phone can open standalone. The admin
        # operates it through a screenshot + input relay (see
        # verify_screenshot/verify_input); only the user solves it.
        self.verify_state = None  # None | running | done | failed | cancelled
        self.verify_task = None
        self.verify_page = None
        self.verify_biz = {}
        self.verify_message = ''
        # Client/device identifiers (not account credentials), persisted
        # like the Swift client's passport identity so every QR flow
        # presents the same device. Without the full passport request
        # shape below, confirmation polls answer 2156 (risk control)
        # and no session is ever issued.
        self.device_id, self.install_id, self.portrait_id = self._identity()

    @staticmethod
    def _identity():
        path = STATE_DIR / 'qishui-device.json'
        try:
            saved = json.loads(path.read_text())
            device, install, portrait = (str(saved['device_id']),
                                         str(saved['install_id']),
                                         str(saved['portrait_id']))
            if (len(device) == 16 and device.isdigit()
                    and len(install) == 15 and install.isdigit()
                    and portrait.endswith('.login')):
                return device, install, portrait
        except FileNotFoundError:
            pass
        except Exception:
            # A corrupt identity file silently minting a fresh
            # device every restart is exactly what passport risk
            # control flags; leave a trace.
            log.warning('qishui device identity unreadable; '
                        'minting a new device', exc_info=True)
        device = str(secrets.randbelow(9_000_000_000_000_000) + 1_000_000_000_000_000)
        install = str(secrets.randbelow(900_000_000_000_000) + 100_000_000_000_000)
        portrait = str(uuid.uuid4()) + '.login'
        try:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            path.write_text(json.dumps({'device_id': device,
                                        'install_id': install,
                                        'portrait_id': portrait}))
            os.chmod(path, 0o600)
        except Exception:
            log.warning('qishui device identity not persisted; '
                        'next restart mints a new device',
                        exc_info=True)
        return device, install, portrait

    def _unpack(self, response):
        if not isinstance(response, dict):
            raise ValueError('invalid platform response')
        status = response.get('status')
        # "200" (string) crashed the range comparison with
        # TypeError out of the login check.
        self.last_http = (status if isinstance(status, int)
                          and not isinstance(status, bool)
                          else clamp_int(status, 0, 999, 0)
                          if status is not None else None)
        if self.last_http is not None and not 200 <= self.last_http < 300:
            if self.last_http in (408, 502, 503, 504):
                raise TimeoutError('upstream temporarily unavailable')
            raise RuntimeError('upstream HTTP error')
        text = response.get('text')
        if not isinstance(text, str) or len(text) > 64 * 1024 * 1024:
            raise ValueError('invalid platform response')
        obj = json.loads(text)
        if not isinstance(obj, dict):
            raise ValueError('invalid JSON object')
        data = obj.get('data') if isinstance(obj.get('data'), dict) else obj
        code = _business_code(obj, data)
        self.last_error_code = code or None
        return data, code, str(data.get('status') or data.get('qr_status') or obj.get('status') or '').lower()

    async def _dispose_browser(self):
        # A crashed launch leaves a half-open browser/driver behind; always
        # tear it down so the next attempt starts from a clean process tree.
        browser, pw, owned = self.browser, self._pw, self._owned
        self._invalidate_cookie_cache()
        self.browser = self.context = self.page = None
        self._pw = None; self._owned = False
        if browser:
            try: await browser.close()
            except Exception: pass
        if owned and pw:
            try: await pw.stop()
            except Exception: pass

    async def _open(self):
        if self.context: return
        last_exc = None
        for _attempt in range(2):
            try:
                await self._open_once()
                return
            except Exception as exc:
                last_exc = exc
                await self._dispose_browser()
                if 'Target crashed' not in str(exc) and 'has been closed' not in str(exc):
                    raise
                await asyncio.sleep(1)
        raise last_exc

    async def _open_once(self):
        if async_playwright is None and self._pw is None: raise RuntimeError("playwright is required")
        if self._pw is None:
            self._pw = await async_playwright().start(); self._owned = True
        self.last_stage = 'browser_launch'
        self.browser = await self._pw.chromium.launch(headless=True, executable_path=self.executable, args=ARGS)
        kwargs = {"base_url": ORIGIN, "service_workers": "block"}
        if getattr(self,"restoring",False) and STATE.exists(): kwargs["storage_state"] = str(STATE)
        self.last_stage = 'browser_context'
        self.context = await self.browser.new_context(**kwargs)
        self._invalidate_cookie_cache()
        if getattr(self, 'restoring', False):
            # Profile requests only require the API context, not the QR SDK.
            return
        self.last_stage = 'browser_page'
        self.page = await self.context.new_page()
        self.last_stage = 'passport_homepage'
        await self.page.goto(ORIGIN + "/", wait_until="domcontentloaded", timeout=12000)
        self.last_stage = 'sdk_init'
        seed = base64.urlsafe_b64encode(secrets.token_bytes(88)).decode().rstrip("=") + "=="
        if await self.page.evaluate("async (securitySeed) => {" + BOOTSTRAP + "}", seed) is not True:
            raise RuntimeError('汽水登录组件未就绪')
        self.last_stage = 'ready'

    # Cookies the confirmed poll may hand back in data.session_cookie
    # instead of Set-Cookie. Without injecting them the browser context
    # never holds a session and /luna/pc/me answers 1000016 forever
    # (the 02:50 stuck-at-verifying loop). Same allowlist as the Swift
    # client's accountCookies.
    SESSION_COOKIES = {'sessionid', 'sessionid_ss', 'sid_guard', 'sid_tt',
                       'uid_tt', 'uid_tt_ss', 'ssid_ucp_v1', 'session_tlb_tag',
                       'passport_csrf_token', 'passport_csrf_token_default'}

    async def _inject_session_cookie(self, data):
        raw = data.get('session_cookie') if isinstance(data, dict) else None
        pairs = {}
        if isinstance(raw, str):
            for part in raw.split(';'):
                name, sep, value = part.partition('=')
                if sep:
                    pairs[name.strip()] = value.strip()
        elif isinstance(raw, dict):
            pairs = {str(k): v for k, v in raw.items()
                     if isinstance(v, str)}
        cookies = [{'name': name, 'value': value, 'domain': '.qishui.com',
                    'path': '/', 'secure': True}
                   for name, value in pairs.items()
                   if name in self.SESSION_COOKIES and value
                   and len(value) <= 4096
                   # ';' would inject a second cookie when the
                   # jar is later joined into one Cookie header.
                   and not any(c == ';' or c.isspace()
                               or ord(c) < 32 or ord(c) == 127
                               for c in value)]
        self.has_session_cookie = any(
            c['name'] in ('sessionid', 'sessionid_ss') for c in cookies)
        if cookies and self.context:
            await self.context.add_cookies(cookies)
            self._invalidate_cookie_cache()
        return self.has_session_cookie

    async def _save(self):
        async with self._save_lock:
            await self._save_locked()

    async def _save_locked(self):
        # Caller holds _save_lock.
        if self._state_revoked:
            raise RuntimeError('qishui session logged out; '
                               'refusing to persist state')
        STATE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Unique tmp per save: the shared state.tmp let
        # concurrent saves overwrite each other's dump, and the
        # loser's replace could land the older snapshot last.
        tmp = STATE.with_name(
            STATE.name + '.' + uuid.uuid4().hex + '.tmp')
        try:
            tmp.touch(mode=0o600)
            await self.context.storage_state(path=str(tmp))
            if self._state_revoked:
                # Logout began while the dump was in flight; it
                # is waiting on _save_lock to unlink, and this
                # replace would resurrect the session after it.
                raise RuntimeError('qishui session logged out; '
                                   'refusing to persist state')
            tmp.replace(STATE)
            os.chmod(STATE, 0o600)
        finally:
            try: tmp.unlink()
            except FileNotFoundError: pass

    async def _persist_throttled(self, keep_cookie_cache=False):
        """Save rotated session cookies after account API calls.

        context.request calls rotate cookies into the browser jar
        only; without a periodic storage_state dump a restart
        restored the pre-rotation state and the session died early.
        Throttled: shelf/feed draws are frequent, rotation is not."""
        if not keep_cookie_cache:
            # Callers reach here after a context.request account
            # page, which may have rotated the jar: the cached
            # header must not keep presenting the pre-rotation
            # session. _absorb_response_cookies passes
            # keep_cookie_cache because it merged the rotation
            # into the cache itself.
            self._invalidate_cookie_cache()
        if not self._logged_in or not self.context:
            return
        if not hasattr(self.context, 'storage_state'):
            return
        if time.monotonic() - self._last_persist_at < 300:
            return
        # Recheck + stamp inside the save lock, stamp only after
        # a successful save: stamping first meant one failed
        # dump suppressed rotation persist for the whole 300s
        # window, and concurrent callers all passed the check
        # and dumped back to back.
        async with self._save_lock:
            if time.monotonic() - self._last_persist_at < 300:
                return
            try:
                await self._save_locked()
            except Exception:
                log.warning('qishui rotated session persist failed',
                            exc_info=True)
                return
            self._last_persist_at = time.monotonic()

    def _persist_later(self):
        """Background form of _persist_throttled for the catalog
        response paths (shelf/detail/radios).

        Two serial costs sat in front of those responses: the
        storage_state dump itself (Playwright IPC, once per
        300s throttle window, plus queueing on _save_lock behind
        another caller's dump only to re-check the throttle and
        skip), and the cookie-cache invalidation it performs --
        the next signed mode/radio page then paid the
        context.cookies() IPC serially before the signer. The
        dump only guards a restart, so it moves off the response
        path (like _absorb_response_cookies already does), and
        the worker refills the cookie cache in the background so
        the next feed page presents the rotated jar without the
        IPC. Single-flight with an again flag: a page landing
        while the worker runs re-invalidates and is picked up by
        the same worker instead of spawning a second dump."""
        self._invalidate_cookie_cache()
        task = self._persist_worker_task
        if task is not None and not task.done():
            self._persist_again = True
            return
        try:
            task = asyncio.create_task(self._persist_worker())
        except RuntimeError:
            return
        self._persist_worker_task = task
        self._persist_tasks.add(task)
        task.add_done_callback(self._persist_tasks.discard)

    async def _persist_worker(self):
        while True:
            self._persist_again = False
            try:
                if self.context:
                    await self._cookie_header()
            except Exception:
                log.warning('qishui cookie cache refill failed',
                            exc_info=True)
            await self._persist_throttled(keep_cookie_cache=True)
            if not self._persist_again:
                return

    def _shared_client(self, slot, **kwargs):
        client = getattr(self, slot)
        if client is None or client.is_closed:
            import httpx
            # httpx's default keepalive_expiry is 5s; a familiar
            # refill lands minutes after the previous draw (the
            # client refills at remaining<=3, ~3 songs later), so
            # the shared client still paid a fresh TCP+TLS
            # handshake serially in front of nearly every page.
            # 300s covers refill/tap cadence; httpcore discards a
            # connection the server has already closed instead of
            # reusing it.
            kwargs.setdefault('limits', httpx.Limits(
                max_keepalive_connections=4, keepalive_expiry=300))
            client = httpx.AsyncClient(**kwargs)
            setattr(self, slot, client)
        return client

    def _invalidate_cookie_cache(self):
        self._cookie_pairs = None
        self._cookie_cache_context = None

    async def _cookie_header(self):
        pairs = getattr(self, '_cookie_pairs', None)
        if pairs is not None \
                and getattr(self, '_cookie_cache_context', None) \
                is self.context:
            return '; '.join(f'{name}={value}'
                             for name, value in pairs.items())
        # Domain-aware, validated pairs: a same-name cookie
        # from another domain (douyin) overwrote the qishui
        # session depending on jar order, and a value carrying
        # ';' injected extra cookies into the joined header.
        ranked = {}
        for entry in await self.context.cookies():
            if not isinstance(entry, dict):
                continue
            name, value = entry.get('name'), entry.get('value')
            domain = str(entry.get('domain') or '').lower()
            if not (isinstance(name, str) and len(name) <= 128
                    and re.fullmatch(
                        r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+", name)
                    and isinstance(value, str) and value
                    and len(value) <= 8192
                    and not any(c == ';' or c.isspace()
                                or ord(c) < 32 or ord(c) == 127
                                for c in value)):
                continue
            # Dot-boundary match: plain endswith scored
            # evilqishui.com as qishui (2) and notdouyin.com
            # as douyin (1), so a lookalike-domain cookie
            # could win the same-name ranking over the real
            # session depending on jar order (measured).
            host = domain.lstrip('.')
            score = (2 if host == 'qishui.com'
                     or host.endswith('.qishui.com')
                     else 1 if host == 'douyin.com'
                     or host.endswith('.douyin.com')
                     else 0)
            if name not in ranked or score >= ranked[name][0]:
                ranked[name] = (score, value)
        pairs = {name: value for name, (_s, value)
                 in ranked.items()}
        header = '; '.join(f'{name}={value}'
                           for name, value in pairs.items())
        if header:
            self._cookie_pairs = pairs
            self._cookie_cache_context = self.context
        return header

    async def _absorb_response_cookies(self, response, owner=None):
        """Signed feed goes through httpx, not the browser jar, so
        its Set-Cookie rotation never reached the saved state."""
        try:
            jar = response.cookies
            # Empty rotation values overwrote the cached good
            # sessionid with '' (add_cookies filtered them,
            # the cache update did not).
            pairs = {name: jar[name] for name in jar
                     if name in self.SESSION_COOKIES
                     and isinstance(jar[name], str)
                     and jar[name] and len(jar[name]) <= 8192
                     and not any(c == ';' or c.isspace()
                                 or ord(c) < 32
                                 or ord(c) == 127
                                 for c in jar[name])}
        except Exception:
            pairs = {}
        if not pairs:
            return
        if owner is not None and self._account_id != owner:
            # Rotation from A's in-flight page landing after B
            # logged in merged A's session into B's jar/cache
            # and persisted it over B's saved state.
            log.warning('qishui cookie absorb dropped: account '
                        'changed mid-request')
            return
        # Merge the rotation into the cached header now (a dict
        # update): the next page presents the rotated cookie
        # without waiting on the browser jar. The jar absorb
        # (Playwright IPC) and the storage_state dump only guard
        # a restart / the context.request pages, so both move
        # off the response path -- they sat serially after the
        # upstream page, in front of the first song, on every
        # cookie rotation.
        if getattr(self, '_cookie_pairs', None) is not None \
                and getattr(self, '_cookie_cache_context', None) \
                is self.context:
            self._cookie_pairs.update(pairs)
        if not (self.context
                and hasattr(self.context, 'add_cookies')):
            return
        self._last_persist_at = -3600.0
        context = self.context

        async def absorb_and_persist():
            if owner is not None and self._account_id != owner:
                return
            try:
                await context.add_cookies([
                    {'name': name, 'value': value,
                     'domain': '.qishui.com', 'path': '/',
                     'secure': True}
                    for name, value in pairs.items() if value])
            except Exception:
                log.warning('qishui feed cookie absorb failed',
                            exc_info=True)
                return
            # A page that raced this absorb may have refilled
            # the cache from the pre-rotation jar; merge again
            # so the cache cannot stay stale behind the jar.
            if getattr(self, '_cookie_pairs', None) is not None \
                    and getattr(self, '_cookie_cache_context',
                                None) is context:
                self._cookie_pairs.update(pairs)
            await self._persist_throttled(keep_cookie_cache=True)

        task = asyncio.ensure_future(absorb_and_persist())
        self._persist_tasks.add(task)
        task.add_done_callback(self._persist_tasks.discard)

    async def _passport(self, address, method="POST", headers=None, body=None):
        # Let the real browser manage origin, cookies, UA and verification.
        headers = {'Accept':'application/json, text/javascript', **(headers or {})}
        try:
            return await self.page.evaluate("""async ([address,method,headers,body]) => {
            return await (async function(address,method,headers,body) { %s })(address,method,headers,body)
        }""" % SEND_SCRIPT, [address, method, headers, body])
        except Exception as exc:
            if 'Error: timeout' in str(exc) or 'Error: network' in str(exc):
                raise TimeoutError('browser network timeout') from None
            raise

    async def _passport_call(self, path, method='POST', form=None, extra_query=None):
        """Passport request with the same shape the Swift client sends:
        device query params plus csrf/stub/trace headers. The bare
        aid-only shape passes unscanned polls but confirmation is
        risk-controlled (2156) and no session cookie is issued."""
        trace = uuid.uuid4().hex
        query = {
            'aid': '386088', 'passport_jssdk_version': '2.4.13',
            'passport_jssdk_type': 'normal', 'is_from_ttaccountsdk': '1',
            'language': 'zh', 'account_sdk_source': 'web', 'p_js_v': '2.4.13',
            'p_js_t': 'pro', 'p_zt': '3.3.5', 'p_ver': '1.0.29',
            'p_bd': '1.0.0.41', 'is_from_iesaccountsaas': '1',
            'request_host': 'app%3A%2F%2Fresources', 'is_new_login': '1',
            'device_platform': 'PC', 'version_code': '3.5.2',
            'device_id': self.device_id, 'did': self.device_id,
            'install_id': self.install_id, 'iid': self.install_id,
            'biz_trace_id': trace[:8],
        }
        query.update(extra_query or {})
        body = None
        headers = {
            'X-Tt-Passport-Verify-Portrait': self.portrait_id,
            'X-Tt-Passport-Trace-Id': trace[:8],
            'X-Tt-Trace-Id': f'00-{trace}-{trace[:16]}-01',
        }
        if form is not None:
            body = urlencode(sorted(form.items()), quote_via=quote)
            headers['Content-Type'] = 'application/x-www-form-urlencoded'
            headers['X-Ss-Stub'] = hashlib.md5(body.encode()).hexdigest().upper()
        if self.context:
            try:
                jar = {c['name']: c['value'] for c in await self.context.cookies()}
                csrf = jar.get('passport_csrf_token') or jar.get('passport_csrf_token_default')
                if csrf:
                    headers['X-Tt-Passport-Csrf-Token'] = csrf
            except Exception:
                pass
        address = ORIGIN + path + '?' + urlencode(sorted(query.items()), quote_via=quote)
        return await self._passport(address, method, headers, body)

    async def start(self) -> dict[str, Any]:
        # A fresh login supersedes an earlier logout on this
        # object; without this the verified session could never
        # persist again.
        self._state_revoked = False
        await self._open()
        self.token = self.last_http = self.last_error_code = None
        self.scanned = self.confirmed = False
        self.next_poll = self.transients = self.profile_attempts = self.last_poll = 0
        self.last_stage = 'qrcode_request'
        r = await self._passport_call('/passport/web/get_qrcode/', 'GET', extra_query={
            'next': ORIGIN, 'need_logo': 'false', 'need_short_url': 'false'})
        self.last_stage = 'qrcode_response'
        data, code, _ = self._unpack(r)
        if code == 2046:
            return _result('verification_required', message='汽水要求在官方界面完成安全验证，后台暂不支持此步骤。')
        if code:
            return _result('failed', message=f'汽水暂未提供二维码（{code}）。')
        self.token = str(data.get('token') or '')
        now = time.time()
        self.expires = _expiry(data.get('expire_time'), now)
        if self.expires <= now:
            return _result('expired')
        if not self.token: raise RuntimeError("汽水音乐未返回二维码")
        from urllib.parse import urlsplit,parse_qs,urlencode
        import io,qrcode
        src=urlsplit(data.get('qrcode_index_url') or '')
        scan=parse_qs(src.query.replace('+','%2B')).get('token',[''])[0]
        if src.scheme!='https' or src.hostname!='bff-pc.qishui.com' or not scan:
            raise ValueError('无效扫码地址')
        dest='https://bff-pc.qishui.com/light/invoke/scan_login?'+urlencode(dict(token=scan,os='Windows',computer_name='imun Admin'))
        buf=io.BytesIO()
        qrcode.make(dest).save(buf,format='PNG')
        image=base64.b64encode(buf.getvalue()).decode()
        return {"qr": image, "status": "waiting", "expires_in": math.ceil(self.expires - now)}

    # --- Official verification (2046) -------------------------------------
    VERIFY_HOSTS = ('qishui.com', 'zijieapi.com', 'yhgfb-cn-static.com',
                    'bytetos.com', 'bytegoofy.com', 'bytegecko.com')
    VERIFY_VIEWPORT = {'width': 390, 'height': 700}

    @classmethod
    def _verification_url(cls, value):
        from urllib.parse import urlsplit
        if isinstance(value, str):
            address = value.strip()
        elif isinstance(value, dict):
            host = str(value.get('host') or '').strip()
            if host.lower().startswith('https://'):
                host = host[8:]
            if not host or any(c in host for c in '/@?#'):
                return None
            path = str(value.get('path') or '').strip()
            if not path.startswith('/'):
                path = '/' + path
            address = 'https://' + host + path
        else:
            return None
        if address.startswith('/'):
            address = ORIGIN + address
        parts = urlsplit(address)
        host = (parts.hostname or '').lower()
        if parts.scheme != 'https' or parts.username or parts.password:
            return None
        if not any(host == h or host.endswith('.' + h) for h in cls.VERIFY_HOSTS):
            return None
        return address

    @staticmethod
    def _verification_params(value, protecting=True):
        """Same flattening as Swift verificationParameters: dict / JSON
        string / query string -> form strings, identity keys protected."""
        if value is None:
            return {}
        if isinstance(value, dict):
            obj = value
        elif isinstance(value, str):
            text = value.strip()
            if not text:
                return {}
            try:
                obj = json.loads(text)
                if not isinstance(obj, dict):
                    raise ValueError
            except ValueError:
                from urllib.parse import parse_qsl
                if '=' not in text or text.startswith('{'):
                    raise ValueError('invalid verification params')
                obj = dict(parse_qsl(text, keep_blank_values=True))
                if not obj:
                    raise ValueError('invalid verification params')
        else:
            raise ValueError('invalid verification params')
        protected = {'token', 'aid', 'cookie', 'sessionid', 'sessionid_ss',
                     'next', 'device_id', 'did', 'install_id', 'iid',
                     'mstoken', 'account_sdk_source_info'}
        result = {}
        for key, item in obj.items():
            if protecting and str(key).lower() in protected:
                continue
            if isinstance(item, (dict, list)):
                result[str(key)] = json.dumps(item, ensure_ascii=False,
                                              separators=(',', ':'))
            elif isinstance(item, bool):
                result[str(key)] = 'true' if item else 'false'
            elif item is None:
                result[str(key)] = ''
            else:
                result[str(key)] = str(item)
        return result

    def _general_params(self):
        return {'device_id': self.device_id, 'install_id': self.install_id,
                'did': self.device_id, 'iid': self.install_id,
                'device_platform': 'PC', 'version_code': '3.5.2'}

    @staticmethod
    def _decision_summary(decision):
        # Structure only, never values that could be tickets/tokens: keys,
        # verify_from, component host/path, and short enum-like way/type
        # fields so the actual challenge kind (SMS/slider/...) is visible
        # in logs after a real scan. The client itself never parses the
        # ways; ucWebSecondVerify renders them from the decision.
        from urllib.parse import urlsplit
        ways = []
        def scan(value, depth=0):
            if depth > 3 or len(ways) >= 12:
                return
            if isinstance(value, dict):
                for key, item in value.items():
                    name = str(key).lower()
                    if any(w in name for w in ('way', 'type', 'scene', 'reason')) \
                            and isinstance(item, (str, int)) \
                            and re.fullmatch(r'[A-Za-z0-9_\-]{1,40}', str(item)):
                        ways.append(f'{name}={item}')
                    else:
                        scan(item, depth + 1)
            elif isinstance(value, list):
                for item in value[:8]:
                    scan(item, depth + 1)
        scan(decision)
        url = decision.get('url')
        host = path = ''
        if isinstance(url, str):
            parts = urlsplit(url)
            host, path = parts.hostname or '', parts.path[:120]
        elif isinstance(url, dict):
            host = str(url.get('host') or '')[:80]
            path = str(url.get('path') or '').split('?')[0][:120]
        event = decision.get('event_params')
        if isinstance(event, str):
            try:
                event = json.loads(event)
            except ValueError:
                event = {}
        return {
            'keys': sorted(str(k)[:48] for k in decision.keys()),
            'verify_from': str(decision.get('verify_from') or '')[:40],
            'url_host': host, 'url_path': path,
            'event_keys': sorted(str(k)[:48] for k in event.keys())
            if isinstance(event, dict) else [],
            'ways': ways,
        }

    async def _begin_verification(self, obj, data):
        decision = {**obj, **data}
        decision.pop('data', None)
        decision.setdefault('verify_portrait_id', self.portrait_id)
        if str(decision.get('verify_from') or '') == 'verify_center':
            payload = dict(decision)
            payload['aid'] = '386088'
            payload.pop('is_login', None)
            payload.update(self._general_params())
            self.last_stage = 'verify_ways_request'
            r = await self._passport_call(
                '/passport/safe/pack_verify_ways_data/', 'POST',
                form=self._verification_params(payload, protecting=False))
            self.last_stage = 'verify_ways_response'
            expanded, _code, _status = self._unpack(r)
            decision.update(expanded)
        url = self._verification_url(decision.get('url'))
        if not url:
            return _result('failed', message='汽水安全验证组件暂时不可用，请重新扫码。')
        decision['url'] = url
        log.warning('platform_login provider=qishui stage=verify_decision %s',
                    json.dumps(self._decision_summary(decision),
                               ensure_ascii=False))
        try:
            self.verify_biz = self._verification_params(decision.get('biz_params'))
        except ValueError:
            return _result('failed', message='汽水安全验证参数无法识别，请重新扫码。')
        self.scanned = True
        self.expires = max(self.expires, time.time() + 600)
        self.verify_state = 'running'
        self.verify_message = ''
        self.last_stage = 'verify_component'
        self._launch_verification(decision)
        return _result('verification_required', verify=True, retry_after=2,
                       expires_in=math.ceil(self.expires - time.time()),
                       message='汽水要求本人完成官方安全验证，点「完成安全验证」操作。')

    def _launch_verification(self, decision):
        self.verify_task = asyncio.create_task(self._run_verification(decision))

    async def _bridge_route(self, route):
        # Mirror the Swift native bridge: the component's cross-origin
        # calls (auth.zijieapi.com / bff-pc.qishui.com) are fetched with
        # this context's cookies and fulfilled with CORS headers, since
        # the component runs on the api.qishui.com origin.
        request = route.request
        cors = {'Access-Control-Allow-Origin': ORIGIN,
                'Access-Control-Allow-Credentials': 'true',
                'Access-Control-Allow-Headers': '*',
                'Access-Control-Allow-Methods': 'GET, POST, OPTIONS'}
        try:
            if request.method == 'OPTIONS':
                await route.fulfill(status=204, headers=cors)
                return
            response = await self.context.request.fetch(request)
            self._invalidate_cookie_cache()
            headers = {k: v for k, v in response.headers.items()
                       if k.lower() not in ('content-encoding', 'content-length',
                                            'transfer-encoding', 'set-cookie')}
            headers.update(cors)
            await route.fulfill(status=response.status, headers=headers,
                                body=await response.body())
        except Exception:
            try:
                await route.abort()
            except Exception:
                pass

    async def _run_verification(self, decision):
        try:
            page = self.verify_page = await self.context.new_page()
            await page.set_viewport_size(self.VERIFY_VIEWPORT)
            for host in ('auth.zijieapi.com', 'bff-pc.qishui.com'):
                await self.context.route(f'https://{host}/**', self._bridge_route)
            await page.goto(ORIGIN + '/', wait_until='domcontentloaded',
                            timeout=15000)
            assets = Path(__file__).with_name('assets')
            for name in ('react.production.min.js',
                         'react-dom.production.min.js'):
                await page.add_script_tag(
                    content=(assets / name).read_text(encoding='utf-8'))
            result = await page.evaluate(
                VERIFY_SCRIPT, {'decision': decision,
                                'general': self._general_params()})
            if self.verify_state == 'cancelled':
                return
            if isinstance(result, dict) and result.get('status') is True:
                self.verify_state = 'done'
                self.last_stage = 'verify_completed'
            else:
                self.verify_state = 'failed'
                self.verify_message = '安全验证未完成，可以重新扫码。'
        except Exception:
            if self.verify_state != 'cancelled':
                self.verify_state = 'failed'
                self.verify_message = '汽水安全验证组件未能加载，请重新扫码。'
        finally:
            for host in ('auth.zijieapi.com', 'bff-pc.qishui.com'):
                try:
                    await self.context.unroute(f'https://{host}/**',
                                               self._bridge_route)
                except Exception:
                    pass
            if self.verify_page:
                try:
                    await self.verify_page.close()
                except Exception:
                    pass
                self.verify_page = None

    async def verify_screenshot(self):
        if self.verify_state != 'running' or not self.verify_page:
            return {'status': self.verify_state or 'idle'}
        shot = await self.verify_page.screenshot(type='jpeg', quality=70)
        return {'status': 'running',
                'image': base64.b64encode(shot).decode(),
                'width': self.VERIFY_VIEWPORT['width'],
                'height': self.VERIFY_VIEWPORT['height']}

    async def verify_input(self, events):
        if self.verify_state != 'running' or not self.verify_page:
            return {'status': self.verify_state or 'idle'}
        page = self.verify_page
        width, height = (self.VERIFY_VIEWPORT['width'],
                         self.VERIFY_VIEWPORT['height'])
        for event in (events or [])[:60]:
            if not isinstance(event, dict):
                continue
            kind = event.get('t')
            def pos():
                x = min(1.0, max(0.0, float(event.get('x', 0)))) * width
                y = min(1.0, max(0.0, float(event.get('y', 0)))) * height
                return x, y
            try:
                if kind == 'down':
                    x, y = pos(); await page.mouse.move(x, y)
                    await page.mouse.down()
                elif kind == 'move':
                    x, y = pos(); await page.mouse.move(x, y)
                elif kind == 'up':
                    x, y = pos(); await page.mouse.move(x, y)
                    await page.mouse.up()
                elif kind == 'wheel':
                    x, y = pos(); await page.mouse.move(x, y)
                    await page.mouse.wheel(0, float(event.get('dy', 0)))
                elif kind == 'text':
                    filled = await self._type_into_verify(
                        page, str(event.get('text', ''))[:64])
                    return {'status': 'running', 'filled': filled,
                            'message': ('验证码已填入，请点画面里的「验证」。'
                                        if filled else
                                        '没能把验证码填进输入框，请点一下画面里的验证码框后再点「输入」。')}
                elif kind == 'key' and event.get('key') in (
                        'Enter', 'Backspace', 'Tab', 'Escape'):
                    await page.keyboard.press(event['key'])
            except (TypeError, ValueError):
                continue
        return {'status': 'running'}

    # Finds the verification component's text field (SMS code box first),
    # focuses it, types, and reads the value back. keyboard.type alone
    # went nowhere when focus was not in the field (2026-12-18 SMS
    # verify: placeholder stayed, code never landed).
    _FIND_INPUT_JS = """() => {
      const visible = el => {
        const r = el.getBoundingClientRect(), s = getComputedStyle(el);
        return r.width > 40 && r.height > 12 && s.visibility !== 'hidden'
          && s.display !== 'none' && !el.disabled && !el.readOnly;
      };
      const score = el => {
        const hint = [el.placeholder, el.name, el.id, el.autocomplete,
                      el.getAttribute('aria-label')].join(' ').toLowerCase();
        let n = 0;
        if (hint.includes('验证码') || hint.includes('code')) n += 10;
        if (el.autocomplete === 'one-time-code') n += 8;
        if (['tel', 'number'].includes(el.type)) n += 5;
        if (el.inputMode === 'numeric') n += 4;
        if (document.activeElement === el) n += 3;
        return n;
      };
      const inputs = [...document.querySelectorAll(
        'input[type="text"],input[type="tel"],input[type="number"],'
        + 'input:not([type])')].filter(visible)
        .sort((a, b) => score(b) - score(a));
      document.querySelectorAll('[data-imun-verify-target]')
        .forEach(el => el.removeAttribute('data-imun-verify-target'));
      if (!inputs.length) return false;
      inputs[0].setAttribute('data-imun-verify-target', '1');
      return true;
    }"""

    async def _type_into_verify(self, page, text):
        if not text:
            return False
        try:
            if not await page.evaluate(self._FIND_INPUT_JS):
                # No field found: fall back to raw typing in case the
                # component uses a custom editor, but report unfilled.
                await page.keyboard.type(text, delay=60)
                return False
            field = page.locator('[data-imun-verify-target="1"]').first
            await field.click(timeout=3000)
            await page.keyboard.press('Control+A')
            await page.keyboard.press('Backspace')
            await field.press_sequentially(text, delay=70, timeout=5000)
            if await field.input_value(timeout=2000) == text:
                return True
            # React controlled field ignored keystrokes: set via the
            # native value setter so React's tracker sees a change,
            # then dispatch input/change and read back again.
            await field.evaluate("""(el, value) => {
              const setter = Object.getOwnPropertyDescriptor(
                HTMLInputElement.prototype, 'value').set;
              setter.call(el, value);
              el.dispatchEvent(new Event('input', {bubbles: true}));
              el.dispatchEvent(new Event('change', {bubbles: true}));
            }""", text)
            return await field.input_value(timeout=2000) == text
        except Exception:
            return False

    async def verify_cancel(self):
        if self.verify_state == 'running':
            self.verify_state = 'cancelled'
            if self.verify_page:
                try:
                    await self.verify_page.evaluate(
                        'window.codaCancelVerification?.()')
                except Exception:
                    pass
        return {'status': self.verify_state or 'idle'}

    async def check(self) -> dict[str, Any]:
        self.last_http = self.last_error_code = None
        if not self.token or time.time() >= self.expires:
            return _result('failed' if self.confirmed else 'expired')
        if self.verify_state == 'running':
            return _result('verification_required', verify=True, retry_after=2,
                           expires_in=math.ceil(self.expires - time.time()),
                           message='汽水要求本人完成官方安全验证，点「完成安全验证」操作。')
        form_extra, query_extra = None, None
        if self.verify_state == 'done':
            # Verification finished in the component; re-poll the same QR
            # token with biz_params + isResend, exactly like Swift.
            self.verify_state = None
            form_extra, query_extra = self.verify_biz, {'isResend': 'true'}
            self.verify_biz = {}
            self.next_poll = self.last_poll = 0
        elif self.verify_state in ('failed', 'cancelled'):
            message = self.verify_message or '安全验证未完成，可以重新扫码。'
            self.verify_state = None
            return _result('failed', message=message)
        now = time.monotonic()
        if now < self.next_poll or now - self.last_poll < POLL_MIN:
            return _result('processing' if self.scanned or self.transients else 'waiting',
                           retry_after=max(2, math.ceil(self.next_poll - now)))
        self.last_poll = now
        await self._open()
        if self.confirmed:
            return await self._verify()
        self.last_stage = 'poll_request'
        form = dict(token=self.token, need_logo='false', need_short_url='false',
                    is_frontier='true', is_new_login='1', next=ORIGIN)
        for key, value in (form_extra or {}).items():
            form.setdefault(key, value)
        r = await self._passport_call('/passport/web/check_qrconnect/', 'POST',
                                      form=form, extra_query=query_extra)
        self.last_stage = 'poll_response'
        # _unpack needs the whole object for the 2046 decision; re-parse.
        obj = json.loads(r['text']) if isinstance(r.get('text'), str) else {}
        data, code, status = self._unpack(r)
        # Session may arrive as data.session_cookie rather than Set-Cookie;
        # inject before any verify path (2156 soft-verify or confirmed).
        await self._inject_session_cookie(data)
        if code == 2046:
            return await self._begin_verification(
                obj if isinstance(obj, dict) else {}, data)
        if status in ('expired', 'timeout', '-1') or code in (2, 10001):
            return _result('expired')
        if status in ('cancelled', 'canceled'):
            return _result('failed', message='本次扫码已取消。')
        confirmed = status in ('confirmed','3','success','confirm')
        scanned = status in ('1','scanned','scaned')
        self.scanned |= scanned or confirmed
        if code:
            if code == 2156 and self.transients < 10:
                # Phone already shows logged in but poll returns 2156 instead
                # of a confirmed status: the session cookie may already be
                # in the browser context, so verify the profile directly
                # instead of only re-polling until expiry.
                self.scanned = True
                self.transients += 1
                self.next_poll = time.monotonic() + 5
                try:
                    verified = await self._verify(soft=True)
                except TimeoutError:
                    verified = None
                if verified and verified.get('connected'):
                    return verified
                return _result('processing', retry_after=5,
                               message='手机已确认，正在核实汽水账号。')
            if (code == 7 or (code == 1049 and self.scanned)) and self.transients < 10:
                self.transients += 1
                self.next_poll = time.monotonic() + 5
                return _result('processing', retry_after=5, message=f'汽水暂未确认（{code}），正在复查。')
            return _result('failed', message=f'汽水未接受此次登录（{code}）。')
        self.transients = self.next_poll = 0
        if status in ('new', 'unscanned'):
            return _result('waiting')
        if scanned:
            return _result('scanned')
        if not confirmed:
            raise ValueError('unrecognized poll response')
        self.confirmed = True
        return await self._verify()

    async def _verify(self, restoring=False, soft=False):
        if not self.has_session_cookie and self.context:
            try:
                names = {c['name'] for c in await self.context.cookies()}
                self.has_session_cookie = bool(names & {'sessionid', 'sessionid_ss'})
            except Exception:
                pass
        self.last_stage = 'profile_request'
        self.last_http = self.last_error_code = None
        try:
            me = await self.context.request.get(ORIGIN + '/luna/pc/me?aid=386088', timeout=7000, max_redirects=0)
        finally:
            # /luna/pc/me rotates session cookies into the jar.
            self._invalidate_cookie_cache()
        self.last_http = me.status
        self.last_stage = 'profile_response'
        if me.status in (408, 502, 503, 504):
            raise TimeoutError('profile temporarily unavailable')
        profile = await me.json() if me.status == 200 else {}
        if not isinstance(profile, dict):
            raise ValueError('invalid profile')
        self.last_error_code = _business_code(profile, profile.get('data') if isinstance(profile.get('data'), dict) else {}) or None
        # First *valid* uid wins: a shell my_info (dict, no id)
        # shadowed the id-bearing user beside it and failed a
        # good login; the data-wrapped spelling counts too.
        data = profile.get('data') \
            if isinstance(profile.get('data'), dict) else {}
        candidates = [profile.get('my_info'), profile.get('user'),
                      data.get('my_info'), data.get('user'),
                      profile, data]
        info, uid_text = {}, ''
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            uid = candidate.get('id')
            if isinstance(uid, float) and uid.is_integer() \
                    and 0 < uid < 10 ** 20:
                uid = int(uid)
            text = str(uid).strip() \
                if type(uid) in (str, int) else ''
            if text.isascii() and text.isdigit() \
                    and len(text) <= 20 and int(text) > 0:
                info, uid_text = candidate, text.lstrip('0')
                break
        if not uid_text:
            info = next((c for c in candidates
                         if isinstance(c, dict)), {})
        # A non-numeric/negative/huge uid is not an account
        # identity to key feed/shelf state (and A->B detection)
        # on; only ''/'0'/'-1' were excluded before.
        if self.last_error_code or not uid_text.isascii() \
                or not uid_text.isdigit() or len(uid_text) > 20 \
                or int(uid_text) <= 0:
            self._logged_in = False
            self._set_account_id(None)
            if restoring:
                return _result('unverified', message='未能验证已保存的汽水账号。')
            if soft:
                return _result('processing', message='手机已确认，正在核实汽水账号。')
            self.profile_attempts += 1
            if self.profile_attempts >= 4:
                return _result('failed', message='手机已确认，但汽水账号资料校验未通过。')
            return _result('processing', message='手机已确认，正在核实汽水账号。')
        self._set_account_id(uid_text)
        self.last_stage = 'persist'
        # Persist on restore too: /luna/pc/me rotates session cookies
        # into the browser jar, and only saving at QR login left the
        # on-disk state aging out behind the live session. Best
        # effort: a persist failure must not fail a verified login.
        try:
            await self._save()
            self._last_persist_at = time.monotonic()
        except Exception:
            log.warning('qishui session persist failed', exc_info=True)
            if self._state_revoked:
                # Logout raced this verify: do not fall through
                # to _logged_in=True over a deleted STATE.
                self._logged_in = False
                self._set_account_id(None)
                raise
            if not restoring and not soft:
                raise
        if not restoring:
            self.token = None
        self._logged_in = True
        _note_healthy()
        nickname = info.get('nickname') or info.get('name')
        return _result('connected', nickname=(
            nickname.strip()[:128]
            if isinstance(nickname, str) and nickname.strip()
            else '汽水音乐用户'))

    def _set_account_id(self, uid):
        # Search snapshots are one account's ranking (rows +
        # cursor + search_id): an A->B switch without an
        # intervening logout (session expired, re-scanned as B)
        # served A's snapshot to B for its whole 300s TTL and
        # resumed paging from A's cursor (measured dig500-i).
        # Logout already cleared the cache; identity change
        # is the other door.
        if uid != self._account_id:
            self._search_cache.clear()
        self._account_id = uid

    async def restore(self) -> dict[str, Any]:
        self.restoring = True
        self._state_revoked = False
        self._logged_in = False
        self._account_id = None
        await self._open()
        return await self._verify(restoring=True)

    async def logout(self) -> dict[str, Any]:
        # Revoke first, synchronously: a _save already queued on
        # _save_lock (or mid-dump) must refuse its replace, and
        # the unlink below waits out any save already writing.
        self._state_revoked = True
        self._search_cache.clear()
        self._invalidate_cookie_cache()
        self._logged_in = False
        self._account_id = None
        try:
            if self.context:
                await self.context.clear_cookies()
        except Exception:
            log.warning('qishui cookie clear on logout failed',
                        exc_info=True)
        self.token = None; self.scanned = False
        async with self._save_lock:
            STATE.unlink(missing_ok=True)
        return {"configured": True, "connected": False}

    async def recommendations(self, count) -> list[CatalogItem] | None:
        count = clamp_int(count, 0, 100, 0)
        if not self._logged_in: return None
        owner = getattr(self, '_account_id', None)
        if not self.context: await self._open()
        # Same endpoint/shape as the Swift client (QishuiMusicAPI
        # recommendedPlaylists): JSON body, inner_block[].resources[]
        # .entity.playlist. The old code form-posted and parsed a
        # playlists/items list that upstream never sends, so the admin
        # test always counted 0. One call yields ~8-10; reroll to fill.
        found: dict[str, CatalogItem] = {}

        async def draw():
            r = await self.context.request.post(
                ORIGIN + "/luna/discover/mix", params={"aid": "386088"},
                headers={"Content-Type": "application/json; charset=utf-8"},
                data=json.dumps({"count": min(50, max(1, count))}),
                timeout=7000)
            if r.status != 200:
                log.warning("qishui recommendations upstream http=%s", r.status)
                limiter = _limiter_error(r.status, getattr(r, 'headers', {}) or {})
                if limiter is not None:
                    raise limiter
                return []
            body = await r.json()
            # Outer-envelope status (unwrap preserves it now):
            # a degraded shell's generic playlists are not the
            # account shelf, and must not clear the degraded
            # streak via _note_healthy below.
            unwrapped = unwrap(body)
            if status_failed(unwrapped):
                log.warning("qishui recommendations upstream "
                            "status_code=%s",
                            unwrapped.get('status_code'))
                return []
            return discover_playlists(body)

        # Rerolls are independent draws. One wide parallel round,
        # not 3+2 serial rounds: a draw yields ~8-10 playlists
        # with heavy overlap (live 2026-12-21: 3 draws = 22-26
        # unique, 5 = 35-41), so for a 30 shelf -- and for the
        # 60 pool a repeat shelf asks for -- the second round's
        # RTT was paid on essentially every draw. Five parallel
        # draws spend the same draw budget in one RTT; the second
        # round only retries when draws errored (a failed draw
        # does not spend the budget) or yielded nothing.
        for round_no, width in enumerate(
                (5 if count > 24 else 3, 2)):
            before = len(found)
            errors = 0
            limiter = None
            for items in await asyncio.gather(
                    *(draw() for _ in range(width)),
                    return_exceptions=True):
                if isinstance(items, Exception):
                    errors += 1
                    if isinstance(items, UpstreamProviderError):
                        limiter = items
                    log.warning("qishui recommendations draw failed",
                                exc_info=items)
                    continue
                for item in items:
                    found.setdefault(item.id, item)
            if limiter is not None and not found:
                # All draws limited: a second reroll round is
                # more hits inside the window. The shelf's
                # anonymous fallback is a different host.
                raise limiter
            if len(found) >= count or (
                    len(found) == before and not errors) or (
                    round_no == 0 and not errors and found):
                break
        if getattr(self, '_account_id', None) != owner or not self._logged_in:
            log.warning('qishui recommendations discarded: '
                        'account changed mid-draw')
            return None
        rows = list(found.values())[:count]
        if not rows:
            # e.g. status_code 1000006 with no inner_block: the account
            # cookie on the beta-luna.douyin.com host answers exactly
            # that (measured 2026-12-19); this api.qishui.com shape is
            # the one that can attribute the request to the account.
            log.warning("qishui recommendations empty (session may be stale)")
        if rows:
            _note_healthy()
            self._persist_later()
        return rows or None

    async def playlist_detail(self, remote_id, cursor='', count=50):
        """One playlist-detail page through the logged-in context.

        The anonymous detail page cannot see account-only tracks
        (and answers a shell for some playlists); the cookie shape
        is the same endpoint the shelf's playlists came from.
        Returns the unwrapped body, or None to fall back anonymous."""
        if not self._logged_in:
            return None
        owner = getattr(self, '_account_id', None)
        if not self.context:
            await self._open()
        r = await self.context.request.get(
            ORIGIN + "/luna/pc/playlist/detail",
            params={"aid": "386088", "playlist_id": remote_id,
                    "cursor": cursor, "count": count,
                    "app_name": "luna_pc", "device_platform": "windows",
                    "version_code": "30030000"}, timeout=7000)
        if r.status != 200:
            log.warning("qishui playlist detail http=%s", r.status)
            limiter = _limiter_error(r.status, getattr(r, 'headers', {}) or {})
            if limiter is not None:
                raise limiter
            return None
        if getattr(self, '_account_id', None) != owner or not self._logged_in:
            log.warning('qishui playlist detail discarded: '
                        'account changed mid-draw')
            return None
        try:
            data = unwrap(await r.json())
        except Exception:
            log.warning("qishui playlist detail unparseable",
                        exc_info=True)
            return None
        if status_failed(data):
            log.warning("qishui playlist detail status_code=%s",
                        data.get('status_code'))
            return None
        media = data.get('media_resources')
        if isinstance(media, dict):
            media = list(media.values())
        if not data.get('playlist') \
                and not isinstance(media, (list, dict)) \
                or (not cursor and isinstance(media, list)
                    and not media):
            # Shell page (stale session): returning it as healthy
            # cleared the degraded streak so reverify never
            # triggered, and the provider then failed the whole
            # detail instead of falling back anonymous. A first
            # page with a summary but zero tracks is the same
            # shell (track_count=0 read as healthy-empty and
            # pinned 600s, dig round 5): no _note_healthy, the
            # provider falls back anonymous and marks degraded.
            log.warning("qishui playlist detail shell page "
                        "playlist=%s", remote_id)
            return None
        _note_healthy()
        self._persist_later()
        return data

    async def discover_mix(self, channel) -> dict | None:
        """Logged-in pc discover/mix page (radios channel -2, playlists
        channel 0). The anonymous page draws from the generic pool:
        anon-vs-anon radio overlap was 19/30 vs anon-vs-cookie 9/30
        (2026-12-19), i.e. the cookie page is a different, account-
        attributed draw. Returns the unwrapped body or None."""
        if not self._logged_in:
            return None
        owner = getattr(self, '_account_id', None)
        if not self.context:
            await self._open()
        r = await self.context.request.post(
            ORIGIN + "/luna/pc/discover/mix",
            params={"aid": "386088", "app_name": "luna_pc", "region": "cn"},
            headers={"Content-Type": "application/json; charset=utf-8"},
            data=json.dumps({"block_type": "discover_playlist_mix",
                             "sub_channel_id": channel,
                             "exposure_radio_list": []}), timeout=7000)
        if r.status != 200:
            log.warning("qishui discover/mix channel=%s http=%s",
                        channel, r.status)
            limiter = _limiter_error(r.status, getattr(r, 'headers', {}) or {})
            if limiter is not None:
                raise limiter
            return None
        if getattr(self, '_account_id', None) != owner or not self._logged_in:
            log.warning('qishui discover/mix discarded: account '
                        'changed mid-draw')
            return None
        try:
            data = unwrap(await r.json())
        except Exception:
            log.warning("qishui discover/mix channel=%s unparseable",
                        channel, exc_info=True)
            return None
        if status_failed(data):
            log.warning("qishui discover/mix channel=%s status_code=%s",
                        channel, data.get('status_code'))
            return None
        blocks = data.get('inner_block')
        if isinstance(blocks, dict):
            # Dict-shaped inner_block is a real variant the
            # parsers accept; judging it a shell here threw
            # the account page away for the anonymous draw.
            blocks = list(blocks.values())
        if not as_list(blocks):
            # Shell page: not healthy (see playlist_detail).
            log.warning("qishui discover/mix channel=%s shell page",
                        channel)
            return None
        _note_healthy()
        self._persist_later()
        return data

    async def _ensure_page(self):
        """Signer page for account APIs (search). Restore opens only the
        API context; the bdms SDK lives in a page on the qishui origin."""
        if self.page:
            return
        if not self.context:
            await self._open()
        if self.page:
            return
        self.page = await self.context.new_page()
        await self.page.goto(ORIGIN + "/", wait_until="domcontentloaded", timeout=12000)
        seed = base64.urlsafe_b64encode(secrets.token_bytes(88)).decode().rstrip("=") + "=="
        if await self.page.evaluate("async (securitySeed) => {" + BOOTSTRAP + "}", seed) is not True:
            raise RuntimeError('汽水登录组件未就绪')

    async def _sign(self, url, headers, method="GET", body=""):
        """App signature (x-helios/x-medusa) from the host signer service:
        official bdms.node (metasecml) under Wine, 127.0.0.1 only. The web
        bdms.js a_bogus is not enough for /luna/pc/search/* — measured
        2026-12-18: a_bogus+msToken+login cookie still answers an empty
        body / empty_search, in CN and US egress alike; with helios/medusa
        the same request returns 20 tracks. msToken/a_bogus, when the
        signer returns them, ride along as _ms_token/_a_bogus for the
        caller to append to the query (Swift signedPCRequest shape)."""
        if time.monotonic() - self._sign_failed_at < 30:
            # Signer just failed; every search/page used to re-pay
            # its 10s timeout before falling back. Fail fast inside
            # the cooldown so callers reach the anonymous path now.
            raise RuntimeError("qishui signer cooling down")
        import httpx
        signer = os.getenv("QISHUI_SIGNER_URL", "http://127.0.0.1:18125/sign")
        token = os.getenv("QISHUI_SIGNER_TOKEN", "")
        payload = {"url": url, "method": method, "body": body, "headers": headers,
                   "ts_ms": int(time.time() * 1000)}
        try:
            # The signer is a 127.0.0.1 service: trust_env would
            # route it through any proxy in the environment,
            # serially in front of every signed page.
            client = self._shared_client(
                "_signer_client", timeout=10, trust_env=False)
            r = await client.post(signer, json=payload, headers=(
                {"Authorization": f"Bearer {token}"} if token else {}))
            r.raise_for_status()
        except Exception:
            self._sign_failed_at = time.monotonic()
            raise
        try:
            reply = r.json()
        except Exception:
            # Incomplete/unparseable signer replies re-paid the
            # signer on every page: only transport failures
            # started the cooldown.
            self._sign_failed_at = time.monotonic()
            raise RuntimeError("qishui signer incomplete") from None
        if not isinstance(reply, dict):
            self._sign_failed_at = time.monotonic()
            raise RuntimeError("qishui signer incomplete")
        signed = reply.get("headers") or {}
        if not isinstance(signed, dict):
            self._sign_failed_at = time.monotonic()
            raise RuntimeError("qishui signer incomplete")
        # Bool is not a signature (True rode through as the
        # literal header "True"); dict/list ms_token stringified
        # into the query the same way.
        signed = {str(k).lower(): str(v)[:8192]
                  for k, v in signed.items()
                  if isinstance(v, str)
                  or (isinstance(v, int)
                      and not isinstance(v, bool))}
        if not signed.get("x-helios") or not signed.get("x-medusa"):
            self._sign_failed_at = time.monotonic()
            raise RuntimeError("qishui signer incomplete")
        self._sign_last_ok_at = time.time()
        result = {"x-helios": signed["x-helios"], "x-medusa": signed["x-medusa"]}
        for field, key in (("ms_token", "_ms_token"), ("a_bogus", "_a_bogus")):
            value = reply.get(field)
            if isinstance(value, str) and value:
                result[key] = value[:8192]
            elif isinstance(value, int) \
                    and not isinstance(value, bool):
                result[key] = str(value)
        return result

    async def search_songs(self, query, limit, offset=0) -> list[CatalogItem] | None:
        page = await self.search_page(query, limit, offset)
        return page[0] if page is not None else None

    def _store_search_snapshot(self, cache_key, snapshot):
        # Evict oldest, not clear-all: the 65th distinct query
        # used to wipe every other query's resumable snapshot,
        # so their next load-more re-drew from page 1 (and a
        # deep offset then sliced short -- see search_page).
        if cache_key not in self._search_cache:
            while len(self._search_cache) >= 64:
                self._search_cache.pop(
                    next(iter(self._search_cache)))
        else:
            # Refreshing a snapshot must refresh its eviction
            # position: plain assignment kept the original
            # slot, so the just-resumed query was the first
            # evicted by the next distinct search (dig500-i).
            self._search_cache.pop(cache_key, None)
        self._search_cache[cache_key] = snapshot

    async def search_page(self, query, limit, offset=0):
        """(rows, exhausted) | None. exhausted is the paging
        witness page length cannot give: a deep offset after
        snapshot eviction draws only 10 cursor pages and slices
        short/empty while upstream still has more (measured
        offset=240 -> 0 rows, not exhausted), and an exact-fill
        final page is exhausted despite looking full.

        Logged-in account search: GET /luna/pc/search/track with the
        PC client shape (3.7.0) plus app signature. Returns None when
        not logged in or the signer/upstream fails, so the caller falls
        back to the public playlist corpus. A successful upstream answer
        with no songs returns [] — a legitimate zero-result (or a page
        past the end) must not resurrect corpus substring matches."""
        if not self._logged_in:
            return None
        owner = getattr(self, '_account_id', None)
        # Clamp like the catalog provider: negative limit/
        # offset sliced the cache from the wrong end.
        limit = clamp_int(limit, 1, 100, 50)
        offset = clamp_int(offset, 0, 100000, 0)
        query = string(query)[:512]
        if not query:
            # Blank query paid a signer draw for a generic page
            # and cached it as a healthy search answer.
            return [], True
        # NFKC like catalog's normalized key: "ＡＢＣ" and "abc"
        # are one search, not two signer draws (measured).
        cache_key = " ".join(unicodedata.normalize(
            'NFKC', str(query)).casefold().split())
        hit = self._search_cache.get(cache_key)
        if hit and hit[0] <= time.monotonic():
            hit = None
        if hit and (hit[2] or len(hit[1]) >= offset + limit):
            # Copies: cached rows handed out verbatim let a
            # caller's cover-fill/mutation rewrite the snapshot
            # every later search served.
            return ([row.model_copy(deep=True)
                     for row in hit[1][offset:offset + limit]],
                    bool(hit[2]))
        if not self.context:
            await self._open()
        jar_header = await self._cookie_header()
        if not jar_header:
            return None
        # Resume a shallower snapshot from its cursor instead of
        # re-drawing page 1: the ranking page 1 came from is the
        # ranking page 2 must continue.
        found: dict[str, CatalogItem] = (
            {row.id: row for row in hit[1]} if hit else {})
        cursor, visited = (hit[3] if hit and hit[3] else '0'), set()
        # One search_id for the whole paged search; a fresh id per page
        # presented each cursor page as a brand-new search upstream.
        search_id = hit[4] if hit and len(hit) > 4 and hit[4] else str(uuid.uuid4())
        exhausted = False

        def fail():
            # A failure after page 1 used to discard every song
            # already drawn (measured: 20 found, page 2 HTTP 500,
            # whole search fell back to corpus). Keep the snapshot
            # resumable from the failed page's cursor so the
            # retry/load-more continues this ranking instead of
            # re-drawing page 1 into the same failure. Still
            # return None: a short partial page served as healthy
            # would end client paging (short page == end).
            if found and getattr(self, '_account_id', None) == owner:
                self._store_search_snapshot(cache_key, (
                    time.monotonic() + 300, list(found.values()),
                    False, cursor, search_id))
            return None
        while len(found) < offset + limit and cursor not in visited and len(visited) < 10:
            visited.add(cursor)
            params = [
                ('aid', '386088'), ('app_name', 'luna_pc'), ('region', 'cn'),
                ('geo_region', 'cn'), ('os_region', 'cn'), ('sim_region', ''),
                ('device_id', self.device_id), ('cdid', ''), ('iid', self.install_id),
                ('version_name', '3.7.0'), ('version_code', '30070000'),
                ('channel', 'official'), ('build_mode', 'master'),
                ('network_carrier', ''), ('ac', 'wifi'), ('tz_name', 'Asia/Shanghai'),
                ('resolution', ''), ('device_platform', 'windows'),
                ('device_type', 'Windows'), ('os_version', 'Windows 11'),
                ('fp', self.device_id), ('q', query), ('cursor', cursor),
                ('count', '20'), ('search_id', search_id),
                ('search_method', 'input'),
                ('_rticket', str(int(time.time() * 1000))),
            ]
            url = ORIGIN + '/luna/pc/search/track?' + urlencode(params, quote_via=quote)
            headers = {
                'User-Agent': 'LunaPC/3.7.0(452316191)',
                'Accept': 'application/json', 'Accept-Encoding': 'identity',
                'X-Luna-Background-Type': 'foreground',
                'X-Luna-Is-Background-Req': '0', 'X-Luna-Is-Local-User': '0',
                'Cookie': jar_header,
            }
            try:
                signed = await self._sign(url, headers)
            except Exception:
                log.warning("qishui search signer unavailable")
                return fail()
            send = {k: v for k, v in headers.items() if k != 'Cookie'}
            # msToken/a_bogus ride in the query like the Swift
            # signedPCRequest and mode_feed_page; they used to be
            # popped and dropped here.
            for key, name in (('_ms_token', 'msToken'), ('_a_bogus', 'a_bogus')):
                value = signed.pop(key, None)
                if value:
                    url += f"&{name}={quote(value, safe='')}"
            send.update(signed)
            try:
                r = await self.context.request.get(
                    url, headers=send, timeout=7000)
                if r.status != 200:
                    log.warning("qishui search upstream http=%s",
                                r.status)
                    limiter = _limiter_error(r.status, getattr(r, 'headers', {}) or {})
                    if limiter is not None:
                        # Catalog cools account search down for
                        # the hint instead of re-hitting at 60s;
                        # corpus fallback is local, no extra hit.
                        fail()
                        raise limiter
                    return fail()
                text = await r.text()
                if not text or len(text) > 64 * 1024 * 1024:
                    log.warning("qishui search upstream empty body")
                    return fail()
                body = unwrap(json.loads(text))
            except UpstreamProviderError:
                raise
            except Exception:
                # Transport/parse failure mid-paging is the same
                # partial-page loss as an HTTP failure above; it
                # used to raise out and discard the snapshot.
                log.warning("qishui search page failed",
                            exc_info=True)
                return fail()
            if status_failed(body):
                # Degraded/empty_search answers carry a status_code and
                # an empty result_groups; that is a failure, not a
                # legitimate zero-result.
                log.warning("qishui search upstream status_code=%s",
                            body.get('status_code'))
                return fail()
            groups = body.get('result_groups')
            if isinstance(groups, dict):
                groups = list(groups.values())
            if not isinstance(groups, list) or not groups:
                # Empty result_groups is a shell answer, not a
                # legitimate zero result (that carries a group
                # with empty data): treating it as healthy
                # cleared the degraded streak and cached [].
                log.warning("qishui search upstream no result_groups "
                            "status_code=%s", body.get('status_code'))
                return fail()
            contributed = set()
            for group in groups[:64]:
                if not isinstance(group, dict):
                    continue
                # data=123 raised TypeError out of the None-fallback
                # contract; as_list treats any non-list as empty.
                # A {id: row} map is the same page shape variant.
                rows_data = group.get('data')
                if isinstance(rows_data, dict):
                    rows_data = list(rows_data.values())
                for row in as_list(rows_data)[:500]:
                    if isinstance(row, dict):
                        item = qishui_song(track_entity(row))
                        if item:
                            found.setdefault(item.id, item)
                            contributed.add(id(group))
            # The cursor belongs to the group that carried the
            # tracks: the first has_more group could be an artist
            # group, and following its cursor paged the wrong
            # stream (measured).
            page = next((g for g in groups if isinstance(g, dict)
                         and id(g) in contributed
                         and is_true(g.get('has_more'))),
                        None)
            if page is None and not contributed:
                # No group carried tracks (empty/shell data):
                # fall back to the first has_more group so an
                # empty first page can still page forward. When
                # tracks did arrive but their group is exhausted,
                # an artist group's has_more must not page the
                # wrong stream.
                page = next((g for g in groups
                             if isinstance(g, dict)
                             and is_true(g.get('has_more'))), {})
            elif page is None:
                page = {}
            # cursor_text, not str()[:512]: a float cursor
            # (12345.0) is the same cursor and read as no cursor
            # ended paging, an overlong cursor was truncated
            # into a different one, and cursor 0 is a cursor.
            nxt = (cursor_text(page.get('next_cursor'))
                   or cursor_text(body.get('next_cursor')))
            if not is_true(page.get('has_more')) or not nxt:
                exhausted = True
                break
            if nxt in visited:
                # Cursor cycle: upstream keeps handing back a
                # cursor already drawn. Without marking exhausted
                # the snapshot cached that cursor and every deeper
                # request re-drew the same page forever, never
                # converging.
                log.warning("qishui search cursor cycle query=%s",
                            query)
                exhausted = True
                break
            cursor = nxt
        rows = list(found.values())
        if getattr(self, '_account_id', None) != owner or not self._logged_in:
            # Account switched mid-draw: _set_account_id cleared
            # the cache, and storing this snapshot would seed
            # the NEW account's paging with the old account's
            # ranking/cursor (cross-account). Discard; caller
            # falls back and the next search draws as B.
            log.warning('qishui search discarded: account '
                        'changed mid-draw')
            return None
        self._store_search_snapshot(cache_key, (
            time.monotonic() + 300, rows, exhausted,
            '' if exhausted else cursor, search_id))
        _note_healthy()
        await self._persist_throttled()
        return ([row.model_copy(deep=True)
                 for row in rows[offset:offset + limit]],
                exhausted)

    async def signed_feed_page_full(self, path, payload):
        """One logged-in feed page: POST /luna/pc/feed/<path> with
        the Swift client's signedPCPost shape (full PC query, account
        cookie, x-helios/x-medusa, X-SS-STUB). This is the official
        熟悉/新鲜/默认推荐 stream: feed_preference in the payload only
        personalizes when upstream can see the account. Measured
        2026-12-19 against the production login, 5 pages each: the old
        anonymous minimal-parameter request returned 0/29 songs by
        artists in the account's recent 50 plays; this signed+cookie
        familiar request returned 9/29 (3 exact recent tracks), fresh
        0 exact recent tracks. Returns None when not logged in or the
        signer/upstream fails, so the caller falls back to the public
        anonymous feed. Returns (songs, next_cursor, has_more); a
        successful page with no songs is ([], cursor, has_more), not
        None, so callers can tell an empty draw from a broken signer
        (the radio cursor lives only in this response — discarding it
        made every radio refill redraw page 1)."""
        if not self._logged_in:
            return None
        owner = getattr(self, '_account_id', None)
        if not self.context:
            await self._open()
        page_started = time.monotonic()
        jar_header = await self._cookie_header()
        cookie_ms = int((time.monotonic() - page_started) * 1000)
        if not jar_header:
            return None
        params = [
            ('aid', '386088'), ('app_name', 'luna_pc'), ('region', 'cn'),
            ('geo_region', 'cn'), ('os_region', 'cn'), ('sim_region', ''),
            ('device_id', self.device_id), ('cdid', ''), ('iid', self.install_id),
            ('version_name', '3.3.0'), ('version_code', '30030000'),
            ('channel', 'official'), ('build_mode', 'master'),
            ('network_carrier', ''), ('ac', 'wifi'), ('tz_name', 'Asia/Shanghai'),
            ('resolution', ''), ('device_platform', 'windows'),
            ('device_type', 'Windows'), ('os_version', 'Windows 11'),
            ('fp', self.device_id),
        ]
        params.sort()
        url = ORIGIN + '/luna/pc/feed/' + path + '?' + urlencode(params, quote_via=quote)
        body = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                          separators=(',', ':'))
        headers = {
            'User-Agent': 'LunaPC/3.3.0(359450208)',
            'x-luna-background-type': 'foreground',
            'x-luna-is-background-req': '0', 'x-luna-is-local-user': '1',
            'Content-Type': 'application/json; charset=utf-8',
            'X-SS-STUB': hashlib.md5(body.encode()).hexdigest().upper(),
            'Cookie': jar_header,
        }
        sign_started = time.monotonic()
        try:
            signed = await self._sign(url, headers, method='POST', body=body)
        except Exception:
            log.warning("qishui feed %s signer unavailable "
                        "cookie_ms=%d sign_ms=%d", path, cookie_ms,
                        int((time.monotonic() - sign_started) * 1000))
            return None
        sign_ms = int((time.monotonic() - sign_started) * 1000)
        for key, name in (('_ms_token', 'msToken'), ('_a_bogus', 'a_bogus')):
            value = signed.pop(key, None)
            if value:
                url += f"&{name}={quote(value, safe='')}"
        headers.update(signed)
        upstream_started = time.monotonic()
        try:
            client = self._shared_client(
                "_feed_client", timeout=12, trust_env=False)
            r = await client.post(url, content=body.encode(),
                                  headers=headers)
        except Exception:
            log.warning("qishui feed %s upstream unavailable "
                        "cookie_ms=%d sign_ms=%d upstream_ms=%d",
                        path, cookie_ms, sign_ms,
                        int((time.monotonic() - upstream_started)
                            * 1000))
            return None
        upstream_ms = int((time.monotonic() - upstream_started)
                          * 1000)
        if getattr(self, '_account_id', None) != owner or not self._logged_in:
            # A's familiar/radio page must not be served (or
            # its cookie rotation absorbed) as B's after a
            # mid-draw switch (measured: songs + absorb both
            # landed under B).
            log.warning('qishui feed %s discarded: account '
                        'changed mid-draw', path)
            return None
        if r.status_code != 200 or not r.content \
                or len(r.content) > 64 * 1024 * 1024:
            log.warning("qishui feed %s upstream http=%s len=%s",
                        path, r.status_code, len(r.content))
            limiter = _limiter_error(r.status_code, getattr(r, 'headers', {}) or {})
            if limiter is not None:
                raise limiter
            return None
        try:
            data = unwrap(r.json())
        except Exception:
            log.warning("qishui feed %s unparseable body", path, exc_info=True)
            return None
        if status_failed(data):
            log.warning("qishui feed %s upstream status_code=%s",
                        path, data.get('status_code'))
            return None
        songs = {}
        items = data.get('items')
        if isinstance(items, dict):
            items = list(items.values())
        for row in as_list(items)[:500]:
            if isinstance(row, dict):
                item = qishui_song(track_entity(row))
                if item:
                    songs.setdefault(item.id, item)
        if not songs:
            log.warning("qishui feed %s returned no songs", path)
        else:
            _note_healthy()
        await self._absorb_response_cookies(r, owner)
        # cursor_text: float cursors survive, overlong ones are
        # discarded instead of truncated into a different cursor.
        cursor = cursor_text(data.get('next_cursor')) \
            or cursor_text(data.get('cursor'))
        has_more = is_true(data.get('has_more'))
        # Segment attribution for the soft-stop total in
        # provider_qishui: cookie IPC vs signer vs upstream.
        log.info("qishui feed page timing path=%s songs=%d "
                 "cookie_ms=%d sign_ms=%d upstream_ms=%d total_ms=%d",
                 path, len(songs), cookie_ms, sign_ms, upstream_ms,
                 int((time.monotonic() - page_started) * 1000))
        return list(songs.values()), cursor, has_more

    async def signed_feed_page(self, path, payload) -> list[CatalogItem] | None:
        page = await self.signed_feed_page_full(path, payload)
        return page[0] if page is not None else None

    async def mode_feed_page(self, payload) -> list[CatalogItem] | None:
        return await self.signed_feed_page('song-tab', payload)

    async def radio_feed_page_full(self, payload):
        """Logged-in radio page with its cursor. The anonymous
        radio/tracks page draws generic songs (0/16 by
        recently-played artists over 6 pages, 2026-12-19); the cookie
        page drew 3/18, and the Swift client always sends this
        signed+cookie and threads next_cursor through refills."""
        return await self.signed_feed_page_full('radio/tracks', payload)

    async def radio_feed_page(self, payload) -> list[CatalogItem] | None:
        page = await self.radio_feed_page_full(payload)
        return page[0] if page is not None else None

    async def signed_pc_post(self, path, payload):
        """One signed+cookie POST to /luna/pc/<path>; unwrapped body
        dict or None. Same shape as signed_feed_page_full (full PC
        query, X-SS-STUB, helios/medusa), for non-feed endpoints."""
        if not self._logged_in:
            return None
        owner = getattr(self, '_account_id', None)
        if not self.context:
            await self._open()
        jar_header = await self._cookie_header()
        if not jar_header:
            return None
        params = [
            ('aid', '386088'), ('app_name', 'luna_pc'), ('region', 'cn'),
            ('geo_region', 'cn'), ('os_region', 'cn'), ('sim_region', ''),
            ('device_id', self.device_id), ('cdid', ''), ('iid', self.install_id),
            ('version_name', '3.7.0'), ('version_code', '30070000'),
            ('channel', 'official'), ('build_mode', 'master'),
            ('network_carrier', ''), ('ac', 'wifi'), ('tz_name', 'Asia/Shanghai'),
            ('resolution', ''), ('device_platform', 'windows'),
            ('device_type', 'Windows'), ('os_version', 'Windows 11'),
            ('fp', self.device_id),
        ]
        params.sort()
        url = ORIGIN + '/luna/pc/' + path + '?' + urlencode(params, quote_via=quote)
        body = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                          separators=(',', ':'))
        headers = {
            'User-Agent': 'LunaPC/3.7.0(452316191)',
            'x-luna-background-type': 'foreground',
            'x-luna-is-background-req': '0', 'x-luna-is-local-user': '1',
            'Content-Type': 'application/json; charset=utf-8',
            'X-SS-STUB': hashlib.md5(body.encode()).hexdigest().upper(),
            'Cookie': jar_header,
        }
        try:
            signed = await self._sign(url, headers, method='POST', body=body)
        except Exception:
            log.warning("qishui pc %s signer unavailable", path)
            return None
        for key, name in (('_ms_token', 'msToken'), ('_a_bogus', 'a_bogus')):
            value = signed.pop(key, None)
            if value:
                url += f"&{name}={quote(value, safe='')}"
        headers.update(signed)
        try:
            client = self._shared_client("_feed_client", timeout=12,
                                         trust_env=False)
            r = await client.post(url, content=body.encode(), headers=headers)
        except Exception:
            log.warning("qishui pc %s upstream unavailable", path)
            return None
        if getattr(self, '_account_id', None) != owner or not self._logged_in:
            log.warning('qishui pc %s discarded: account changed', path)
            return None
        if r.status_code != 200 or not r.content or len(r.content) > 64 * 1024 * 1024:
            log.warning("qishui pc %s upstream http=%s len=%s",
                        path, r.status_code, len(r.content))
            limiter = _limiter_error(r.status_code,
                                     getattr(r, 'headers', {}) or {})
            if limiter is not None:
                raise limiter
            return None
        try:
            data = unwrap(r.json())
        except Exception:
            log.warning("qishui pc %s unparseable body", path, exc_info=True)
            return None
        if status_failed(data):
            log.warning("qishui pc %s upstream status_code=%s",
                        path, data.get('status_code'))
            return None
        await self._absorb_response_cookies(r, owner)
        return data

    async def track_streams(self, track_id):
        """Full-length playback streams for one track via the logged-in
        account (POST /luna/pc/track_v2, Swift signedPCPost shape).
        Returns [{url, bitrate, quality, format, size, duration_ms,
        encrypted}] or None. Preview/restricted ranges are excluded;
        encrypted (spade) streams are flagged, not decrypted here."""
        data = await self.signed_pc_post('track_v2', {
            'track_id': str(track_id), 'media_type': 'track',
            'queue_type': 'favorite_track_playlist', 'scene_name': 'library',
        })
        if not data:
            log.info('qishui track_v2 empty track=%s', track_id)
            return None
        streams = parse_track_streams(data)
        if not streams:
            # video_model sometimes arrives as an opaque string; the
            # Swift client then follows track_player.url_player_info
            # (GetPlayInfo) and parses PlayInfoList instead.
            player = data.get('track_player') or {}
            info_url = player.get('url_player_info') if isinstance(
                player, dict) else None
            if isinstance(info_url, str) and info_url.startswith('https://'):
                host = info_url.split('/')[2].split(':')[0].lower()
                if any(host == h or host.endswith('.' + h)
                       for h in _MEDIA_HOSTS):
                    try:
                        client = self._shared_client(
                            "_feed_client", timeout=12, trust_env=False)
                        r = await client.get(info_url, headers={
                            'User-Agent': 'Mozilla/5.0'})
                        body = r.json() if r.status_code == 200 else {}
                        result = body.get('Result') or body.get('result') or {}
                        info = result.get('Data') or result.get('data') or {}
                        streams = parse_track_streams({
                            'track': data.get('track'),
                            'track_player': {'video_model':
                                             info.get('PlayInfoList')
                                             or info.get('play_info_list')
                                             or []}})
                        log.info('qishui track_v2 player_info http=%s '
                                 'streams=%d', r.status_code, len(streams))
                    except Exception:
                        log.warning('qishui track_v2 player_info failed',
                                    exc_info=True)
        log.info('qishui track_v2 track=%s keys=%s streams=%d '
                 'encrypted=%d bitrates=%s', track_id,
                 sorted(data.keys())[:12], len(streams),
                 sum(1 for x in streams if x['encrypted']),
                 [x['bitrate'] for x in streams])
        return streams


_MEDIA_HOSTS = ("douyin.com", "qishui.com", "douyinvod.com", "bytedance.com",
                "bytedance.net", "bytecdn.cn", "bytecdntp.com", "snssdk.com",
                "byted.org", "bytevcloud.com")


def _num(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def parse_track_streams(data):
    """Stream candidates from a track_v2 body (port of the Swift
    client's playbackResources): full-duration only, preview ranges
    excluded, spade-encrypted entries flagged via `encrypted`."""
    if not isinstance(data, dict):
        return []
    seo = data.get('seo_track') if isinstance(data.get('seo_track'), dict) else {}
    track = {}
    for cand in (data.get('track'), data.get('track_info'), seo.get('track')):
        if isinstance(cand, dict) and cand:
            track = cand
            break
    player = data.get('track_player') or seo.get('track_player') or {}
    if not isinstance(player, dict):
        player = {}
    full_ms = int(_num(track.get('duration')))
    if full_ms <= 0:
        return []
    expiry = _num(player.get('expire_at'))
    if expiry > 0 and expiry <= time.time():
        return []
    model = player.get('video_model')
    for _ in range(3):
        if not isinstance(model, str):
            break
        try:
            model = json.loads(model)
        except ValueError:
            break
    rng = track.get('playable_range') if isinstance(
        track.get('playable_range'), dict) else {}
    playable = _num(rng.get('duration'))
    restricted = _num(rng.get('start')) != 0 or (
        0 < playable < full_ms - 1000)
    out = []

    def collect(node, duration_ms, auth, depth):
        if depth > 12:
            return
        if isinstance(node, list):
            for entry in node:
                collect(entry, duration_ms, auth, depth + 1)
            return
        if not isinstance(node, dict):
            return
        meta = node.get('video_meta') if isinstance(
            node.get('video_meta'), dict) else {}
        enc = {}
        for key in ('encrypt_info', 'EncryptInfo', 'encryptInfo'):
            if isinstance(node.get(key), dict):
                enc = node[key]
                break
        own = auth
        for key in ('play_auth', 'PlayAuth', 'spade_a'):
            if isinstance(node.get(key), str) and node[key]:
                own = node[key]
                break
        else:
            for key in ('spade_a', 'SpadeA', 'spadeA', 'PlayAuth', 'play_auth'):
                if isinstance(enc.get(key), str) and enc[key]:
                    own = enc[key]
                    break
        dur = _num(node.get('video_duration') or node.get('duration')
                   or node.get('Duration') or meta.get('duration'))
        ms = (dur if dur > 1000 else dur * 1000) if dur > 0 else duration_ms
        url = ''
        for key in ('main_url', 'main_play_url', 'MainPlayUrl', 'MainUrl',
                    'url', 'backup_url', 'backup_play_url', 'BackupPlayUrl',
                    'BackupUrl', 'backup_url_1'):
            value = node.get(key)
            if isinstance(value, str) and value.startswith('https://'):
                host = value.split('/')[2].split(':')[0].lower()
                if any(host == h or host.endswith('.' + h)
                       for h in _MEDIA_HOSTS):
                    url = value
                    break
        if url and not restricted and ms >= full_ms - 1000:
            rate = 0
            for key in ('bitrate', 'Bitrate', 'BitRate'):
                rate = int(_num(node.get(key)))
                if rate:
                    break
            if not rate:
                rate = int(_num(meta.get('bitrate')
                                or meta.get('real_bitrate')))
            if 0 < rate < 10000:  # kbps spelling
                rate *= 1000
            quality = ''
            for src in (node, meta):
                for key in ('quality', 'Quality', 'definition', 'gear_des_key'):
                    if isinstance(src.get(key), str) and src[key]:
                        quality = src[key]
                        break
                if quality:
                    break
            fmt = ''
            for src in (node, meta):
                for key in ('codec_type', 'format', 'Format', 'vtype'):
                    if isinstance(src.get(key), str) and src[key]:
                        fmt = src[key].lower()
                        break
                if fmt:
                    break
            out.append({
                'url': url, 'bitrate': rate or None, 'quality': quality,
                'format': fmt,
                'size': int(_num(node.get('size') or node.get('Size')
                                 or node.get('file_size') or meta.get('size'))),
                'duration_ms': full_ms, 'encrypted': bool(own),
            })
        for child in node.values():
            collect(child, ms, own, depth + 1)

    collect(model, 0, '', 0)
    # Same URL can appear via main+backup spellings; keep the richest.
    best = {}
    for item in out:
        prev = best.get(item['url'])
        if prev is None or (item['bitrate'] or 0) > (prev['bitrate'] or 0):
            best[item['url']] = item
    return sorted(best.values(), key=lambda x: x['bitrate'] or 0, reverse=True)

# Module-level async facade preserves the legacy account(port, action) call style.
_default: QishuiAccount | None = None
last_stage = 'initialize'
last_http = last_error_code = None
# Restore backoff shared by check() and _ensure_account(): after a
# failed restore, search/feed fall back to anonymous for 60s instead
# of relaunching Chromium on every call. -3600 = no backoff.
_restore_failed_at = -3600.0
# Consecutive degraded (anonymous-fallback) answers: at 3, one
# throttled profile reverify runs so a silently expired session is
# detected (and its rotation persisted) without an admin visit.
_degraded_streak = 0
_last_reverify_at = -3600.0
_reverify_task = None


def _note_healthy():
    global _degraded_streak
    _degraded_streak = 0


def account_identity():
    """Stable id of the logged-in account, None when logged out or
    not yet restored. Feed/shelf state keys off this so an A->B
    switch (connected throughout) still resets personalization."""
    account = _default
    if account is not None and account._logged_in:
        return account._account_id or f'obj:{id(account)}'
    return None


def note_degraded():
    global _degraded_streak, _last_reverify_at, _reverify_task
    if _default is None and not STATE.exists():
        return
    _degraded_streak += 1
    if _degraded_streak < 3:
        return
    now = time.monotonic()
    if now - _last_reverify_at < 300:
        return
    if _reverify_task is not None and not _reverify_task.done():
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    _last_reverify_at = now
    _degraded_streak = 0
    _reverify_task = loop.create_task(_reverify_session())
    _reverify_task.add_done_callback(
        lambda task: task.exception()
        if not task.cancelled() else None)


async def _reverify_session():
    global _restore_failed_at
    account = _default
    if account is not None and account._logged_in and account.context:
        try:
            result = await account._verify(restoring=True)
        except Exception:
            log.warning('qishui session reverify failed', exc_info=True)
            return
        if result.get('connected'):
            _restore_failed_at = -3600.0
            log.info('qishui session reverify ok after degraded streak')
        else:
            _restore_failed_at = time.monotonic()
            log.warning('qishui session no longer verifies after '
                        'degraded streak; account answers stay degraded')
        return
    # Not restored yet: a restore attempt is the reverify.
    restored = await _ensure_account()
    if restored is None:
        log.warning('qishui session restore failed after degraded streak')


def _snapshot(obj):
    global last_stage, last_error_code, last_http
    last_stage, last_error_code, last_http = obj.last_stage, obj.last_error_code, obj.last_http


def signer_observability():
    """Signer status for healthz: configured + cooldown only.

    Never calls the signer (a health poll must not pay a
    signature, and the URL/token are not health data). The
    cooldown is the observable that matters: while it runs,
    signed qishui pages fail fast to the anonymous path."""
    failed_at = getattr(_default, "_sign_failed_at", None) \
        if _default is not None else None
    cooldown = 0.0
    if isinstance(failed_at, (int, float)):
        cooldown = max(0.0, 30.0 - (time.monotonic()
                                     - failed_at))
    return {
        # A default 127.0.0.1 signer URL always applies, so
        # this is configured unless explicitly blanked out.
        "configured": os.getenv("QISHUI_SIGNER_URL", None)
        != "",
        "cooldown_seconds": round(cooldown, 1),
        "cooling_down": cooldown > 0,
        "last_ok_at": (getattr(_default, "_sign_last_ok_at", None)
                       if _default is not None else None),
    }


async def close_account():
    global _default
    obj, _default = _default, None
    if obj:
        _snapshot(obj)
        await obj._dispose_browser()


async def start():
    global _default, _restore_failed_at
    # A fresh login attempt supersedes any restore backoff.
    _restore_failed_at = -3600.0
    await close_account()
    obj = _default = QishuiAccount()
    try:
        result = await obj.start()
        if not result.get('qr'):
            await close_account()
        return result
    except BaseException:
        await close_account()
        raise
    finally:
        _snapshot(obj)


async def check():
    global _default, last_stage, last_error_code, last_http
    global _restore_failed_at
    last_stage, last_error_code, last_http = 'status_route', None, None
    pending = _default and _default.token
    if not pending and not STATE.exists():
        return _result('idle')
    if not _default:
        _default = QishuiAccount()
    obj = _default
    try:
        try:
            result = await (obj.check() if pending else obj.restore())
        except Exception:
            if not pending:
                # Restore threw: stamp the backoff so the next
                # search/feed does not immediately relaunch the
                # browser restore that just failed.
                _restore_failed_at = time.monotonic()
            raise
        if result.get('connected'):
            _restore_failed_at = -3600.0
        elif result['status'] in ('expired','failed','unverified') or (
                result['status'] == 'verification_required'
                and not result.get('verify')):
            # Closing the browser here without stamping the backoff
            # let the next search/feed restore relaunch Chromium,
            # alternating with every admin status check. Stamp it
            # so _ensure_account falls back to anonymous for 60s.
            _restore_failed_at = time.monotonic()
            await close_account()
        return result
    finally:
        _snapshot(obj)


async def verify_screenshot():
    if not _default:
        return {'status': 'idle'}
    return await _default.verify_screenshot()


async def verify_input(events):
    if not _default:
        return {'status': 'idle'}
    return await _default.verify_input(events)


async def verify_cancel():
    if not _default:
        return {'status': 'idle'}
    return await _default.verify_cancel()


async def logout():
    global _restore_failed_at
    _restore_failed_at = -3600.0
    # Go through the account object when there is one: it
    # revokes state persistence and unlinks under the save
    # lock, so an in-flight rotation save cannot replace STATE
    # back after this unlink. Bare unlink only when no account
    # object exists to have a save in flight.
    account = _default
    logout_method = getattr(account, 'logout', None)
    try:
        if callable(logout_method):
            await logout_method()
        else:
            STATE.unlink(missing_ok=True)
    finally:
        # Even if clearing cookies throws, the saved state must
        # not survive a logout. The account is revoked by then,
        # so no queued save can write it back after this.
        STATE.unlink(missing_ok=True)
        await close_account()
    return dict(configured=True,connected=False,status='idle')



_restore_lock = asyncio.Lock()


async def _ensure_account():
    """The shared logged-in account, restoring the saved session on
    first use; None when no session is saved or it no longer verifies.
    Serialized: mode feed pages and search can arrive together and must
    not both launch a restore browser."""
    global _default, _restore_failed_at
    # Fast path: an already-restored account must not queue on
    # the restore lock behind another caller's restore/reverify
    # check before every feed page.
    account = _default
    if account is not None and account._logged_in:
        return account
    queued_at = time.monotonic()
    async with _restore_lock:
        # Attribution for the cold first tap (2026-12-22 00:32
        # CST: familiar assembly 4847ms, of which the signed
        # page was only 1732ms -- the other ~3.1s was this lock,
        # queued behind the shelf's restore, with no log line
        # naming it). Only log a real queue, not lock noise.
        wait_ms = int((time.monotonic() - queued_at) * 1000)
        if wait_ms >= 250:
            log.info('qishui account restore wait ms=%d', wait_ms)
        if not _default:
            if not STATE.exists():
                return None
            _default = QishuiAccount()
        if not _default._logged_in:
            if time.monotonic() - _restore_failed_at < 60:
                # Restore just failed (expired session, browser
                # trouble): every search/feed/shelf used to queue on
                # this lock and re-run the whole browser restore
                # serially before falling back to anonymous.
                return None
            restore_started = time.monotonic()
            try:
                info = await _default.restore()
            except Exception:
                # A restore that throws (browser launch, profile
                # timeout) stamped no backoff, so every search /
                # feed / shelf request re-ran the whole browser
                # restore before falling back anonymous.
                _restore_failed_at = time.monotonic()
                log.warning("qishui saved session restore raised; "
                            "account endpoints fall back to "
                            "anonymous", exc_info=True)
                return None
            if not info.get('connected'):
                _restore_failed_at = time.monotonic()
                log.warning("qishui saved session restore status=%s; "
                            "account endpoints fall back to anonymous",
                            info.get('status'))
                return None
            _restore_failed_at = -3600.0
            log.info('qishui account restore ms=%d',
                     int((time.monotonic() - restore_started)
                         * 1000))
        return _default


def _warm_failure_kind(exc):
    """Classify a warm failure for the one-line log: a signer
    that answers wrongly (incomplete signature, HTTP error) is
    a real fault to fix; a timeout/connect failure at startup
    is usually the signer still coming up and the first real
    page simply signs cold."""
    message = str(exc)
    if "signer incomplete" in message:
        return "signer-incomplete"
    status = getattr(getattr(exc, "response", None),
                     "status_code", None)
    if isinstance(status, int):
        return f"signer-http-{status}"
    name = type(exc).__name__
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)) \
            or "Timeout" in name:
        return "transient-timeout"
    if isinstance(exc, (ConnectionError, OSError)) \
            or "Connect" in name:
        return "transient-connect"
    return "error"


async def warm_account() -> bool:
    """Restore the saved session at process startup, off the
    first tap.

    Lifespan warmed the resolve sources and the NAS sync but
    not this account, so after every deploy/restart the first
    shelf/mode/search request paid the whole restore serially
    (Chromium launch + storage_state context + /luna/pc/me +
    persist), and concurrent first requests queued on the
    restore lock behind it. Measured 2026-12-22 00:32 CST,
    container up 55 idle minutes: playlists 6.5s, familiar
    assembly 4847ms of which ~3.1s was restore queue, then a
    cold signer (582ms vs 40-107ms warm) and cold cookie jar
    (34ms vs 0ms). Warming here moves all three off the tap;
    a tap that still lands mid-restore queues exactly as
    before, no worse. No saved session: _ensure_account
    returns None without launching a browser."""
    started = time.monotonic()
    account = await _ensure_account()
    if account is None:
        log.info('qishui account warm skipped ms=%d',
                 int((time.monotonic() - started) * 1000))
        return False
    # _verify invalidated the cookie cache; refill it now so
    # the first signed page does not pay the context.cookies()
    # IPC serially (cookie_ms=34 cold, 0 warm).
    try:
        if account.context:
            await account._cookie_header()
    except Exception as exc:
        # One line, no traceback: warm is best-effort at every
        # startup, and a full traceback per boot (500+ lines
        # with chained signer/transport frames) buried the log
        # lines that matter. kind= distinguishes a real signer
        # fault from a startup transient.
        log.warning('qishui account warm cookie refill failed '
                    'kind=%s error=%s: %s',
                    _warm_failure_kind(exc), type(exc).__name__,
                    str(exc).replace("\n", " ")[:160])
    # One throwaway signature warms the signer client/process
    # (sign_ms=582 cold, 40-107ms warm). No cookie rides along:
    # the signer only signs the URL/body shape. A warm failure
    # must not stamp the 30s signer cooldown -- that would
    # degrade the first real page to anonymous fill, worse
    # than the cold sign it was trying to save -- so restore
    # whatever cooldown state preceded the attempt.
    sign_started = time.monotonic()
    cooldown_before = account._sign_failed_at
    try:
        # Real search shape: the bare feed/song-tab POST {}
        # warm payload was rejected by the signer with HTTP
        # 500 on every boot (3/3 measured), so the signer was
        # never actually warmed. Sign the same URL/headers
        # shape search_page sends (device params + cookie).
        jar_header = await account._cookie_header() \
            if account.context else ''
        params = [
            ('aid', '386088'), ('app_name', 'luna_pc'),
            ('device_id', account.device_id),
            ('iid', account.install_id),
            ('version_name', '3.7.0'),
            ('version_code', '30070000'),
            ('device_platform', 'windows'),
            ('fp', account.device_id), ('q', 'warm'),
            ('cursor', '0'), ('count', '1'),
            ('_rticket', str(int(time.time() * 1000))),
        ]
        await account._sign(
            ORIGIN + '/luna/pc/search/track?'
            + urlencode(params, quote_via=quote),
            {'User-Agent': 'LunaPC/3.7.0(452316191)',
             'Accept': 'application/json',
             'Accept-Encoding': 'identity',
             'X-Luna-Background-Type': 'foreground',
             'X-Luna-Is-Background-Req': '0',
             'X-Luna-Is-Local-User': '0',
             'Cookie': jar_header})
        sign_ms = int((time.monotonic() - sign_started) * 1000)
    except Exception as exc:
        account._sign_failed_at = cooldown_before
        sign_ms = -1
        log.warning('qishui account warm signer failed kind=%s '
                    'error=%s: %s; first page signs cold',
                    _warm_failure_kind(exc), type(exc).__name__,
                    str(exc).replace("\n", " ")[:160])
    log.info('qishui account warm ready ms=%d sign_ms=%d',
             int((time.monotonic() - started) * 1000), sign_ms)
    return True


async def search_songs(query, limit, offset=0):
    """Account search for catalog aggregation; None when not logged in
    (caller falls back to the public playlist corpus). Restores the
    saved session on first use, like check() does."""
    page = await search_page(query, limit, offset)
    return page[0] if page is not None else None


async def search_page(query, limit, offset=0):
    """(rows, exhausted) | None, for catalog paging."""
    account = await _ensure_account()
    if not account:
        return None
    return await account.search_page(query, limit, offset)


async def mode_feed_page(payload):
    """One logged-in mode-feed page for the catalog provider; None when
    not logged in (caller falls back to the anonymous public feed)."""
    account = await _ensure_account()
    if not account:
        return None
    return await account.mode_feed_page(payload)


async def recommendations(count):
    """Logged-in recommended playlists, restoring the saved session on
    first use. This used to read _default only, so after a server
    restart it silently returned None until a check/search/mode call
    happened to restore the account first."""
    account = await _ensure_account()
    return await account.recommendations(count) if account else None


async def discover_mix(channel):
    """Logged-in pc discover/mix body; None when not logged in."""
    account = await _ensure_account()
    return await account.discover_mix(channel) if account else None


async def radio_feed_page(payload):
    """One logged-in radio page; None when not logged in (caller
    falls back to the anonymous public page)."""
    account = await _ensure_account()
    if not account:
        return None
    return await account.radio_feed_page(payload)


async def radio_feed_page_full(payload):
    """One logged-in radio page as (songs, next_cursor, has_more);
    None when not logged in or the signer/upstream fails."""
    account = await _ensure_account()
    if not account:
        return None
    return await account.radio_feed_page_full(payload)


async def playlist_detail(remote_id, cursor='', count=50):
    """One logged-in playlist-detail page; None when not logged in
    (caller falls back to the anonymous public page)."""
    account = await _ensure_account()
    if not account:
        return None
    return await account.playlist_detail(remote_id, cursor, count)

async def track_streams(track_id):
    """Logged-in full-length streams for one qishui track; None when
    not logged in or upstream fails."""
    account = await _ensure_account()
    return await account.track_streams(track_id) if account else None
