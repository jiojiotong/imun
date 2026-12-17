"""Qishui QR account bridge. Uses official api.qishui.com and Passport's real browser signer."""
from __future__ import annotations
import asyncio, base64, hashlib, json, math, os, secrets, time, uuid
from urllib.parse import urlencode, quote
from pathlib import Path
from typing import Any
from .schemas import CatalogItem
from .provider_qishui_data import qishui_playlist, unwrap
try:
    from playwright.async_api import async_playwright
except ImportError:  # dependency is optional until this provider is used
    async_playwright = None

ORIGIN = "https://api.qishui.com"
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

def _expiry(raw, now):
    try:
        ttl = float(raw)
    except (ValueError, TypeError):
        ttl = 0
    if not math.isfinite(ttl) or ttl <= 0:
        ttl = QR_TTL
    if ttl > 1_000_000_000:
        return min(ttl, now + 600)
    return now + min(ttl, 600)


def _result(status, **extra):
    return dict(configured=True, connected=status == 'connected', status=status, **extra)


def _business_code(obj, data):
    for raw in (data.get('error_code'), obj.get('error_code'), obj.get('status_code')):
        if raw is None or raw == '':
            continue
        text = str(raw)
        if not text.isascii() or len(text) > 9 or not text.removeprefix('-').isdigit():
            raise ValueError('invalid platform code')
        if int(text):
            return int(text)
    return 0


class QishuiAccount:
    def __init__(self, playwright=None, executable=EXE):
        self._pw = playwright; self._owned = False; self.browser = self.context = self.page = None
        self.executable = executable
        self.token = None; self.expires = 0.0; self.last_poll = 0.0; self.scanned = False
        self._logged_in = False
        self.last_stage = 'initialize'
        self.last_error_code = self.last_http = None
        self.next_poll = self.transients = self.profile_attempts = 0
        self.confirmed = False
        self.has_session_cookie = False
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
        except Exception:
            pass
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
            pass
        return device, install, portrait

    def _unpack(self, response):
        self.last_http = response.get('status')
        if self.last_http is not None and not 200 <= self.last_http < 300:
            if self.last_http in (408, 502, 503, 504):
                raise TimeoutError('upstream temporarily unavailable')
            raise RuntimeError('upstream HTTP error')
        obj = json.loads(response['text'])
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
            pairs = {str(k): str(v) for k, v in raw.items()}
        cookies = [{'name': name, 'value': value, 'domain': '.qishui.com',
                    'path': '/', 'secure': True}
                   for name, value in pairs.items()
                   if name in self.SESSION_COOKIES and value
                   and len(value) <= 4096
                   and not any(c.isspace() or ord(c) < 32 for c in value)]
        self.has_session_cookie = any(
            c['name'] in ('sessionid', 'sessionid_ss') for c in cookies)
        if cookies and self.context:
            await self.context.add_cookies(cookies)
        return self.has_session_cookie

    async def _save(self):
        STATE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp=STATE.with_suffix(".tmp")
        tmp.touch(mode=0o600,exist_ok=True)
        await self.context.storage_state(path=str(tmp))
        tmp.replace(STATE)
        os.chmod(STATE, 0o600)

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

    async def check(self) -> dict[str, Any]:
        self.last_http = self.last_error_code = None
        if not self.token or time.time() >= self.expires:
            return _result('failed' if self.confirmed else 'expired')
        now = time.monotonic()
        if now < self.next_poll or now - self.last_poll < POLL_MIN:
            return _result('processing' if self.scanned or self.transients else 'waiting',
                           retry_after=max(2, math.ceil(self.next_poll - now)))
        self.last_poll = now
        await self._open()
        if self.confirmed:
            return await self._verify()
        self.last_stage = 'poll_request'
        r = await self._passport_call('/passport/web/check_qrconnect/', 'POST', form=dict(
            token=self.token, need_logo='false', need_short_url='false',
            is_frontier='true', is_new_login='1', next=ORIGIN))
        self.last_stage = 'poll_response'
        data, code, status = self._unpack(r)
        # Session may arrive as data.session_cookie rather than Set-Cookie;
        # inject before any verify path (2156 soft-verify or confirmed).
        await self._inject_session_cookie(data)
        if code == 2046:
            return _result('verification_required', message='汽水要求本人完成官方安全验证，后台暂不支持此步骤。')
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
        me = await self.context.request.get(ORIGIN + '/luna/pc/me?aid=386088', timeout=7000, max_redirects=0)
        self.last_http = me.status
        self.last_stage = 'profile_response'
        if me.status in (408, 502, 503, 504):
            raise TimeoutError('profile temporarily unavailable')
        profile = await me.json() if me.status == 200 else {}
        if not isinstance(profile, dict):
            raise ValueError('invalid profile')
        self.last_error_code = _business_code(profile, profile.get('data') if isinstance(profile.get('data'), dict) else {}) or None
        info = profile.get('my_info') or profile.get('user') or profile
        uid = info.get('id') if isinstance(info, dict) else None
        if self.last_error_code or type(uid) not in (str, int) or str(uid).strip() in ('', '0', '-1'):
            self._logged_in = False
            if restoring:
                return _result('unverified', message='未能验证已保存的汽水账号。')
            if soft:
                return _result('processing', message='手机已确认，正在核实汽水账号。')
            self.profile_attempts += 1
            if self.profile_attempts >= 4:
                return _result('failed', message='手机已确认，但汽水账号资料校验未通过。')
            return _result('processing', message='手机已确认，正在核实汽水账号。')
        if not restoring:
            self.last_stage = 'persist'
            await self._save()
            self.token = None
        self._logged_in = True
        return _result('connected', nickname=str(info.get('nickname') or info.get('name') or '汽水音乐用户'))

    async def restore(self) -> dict[str, Any]:
        self.restoring = True
        self._logged_in = False
        await self._open()
        return await self._verify(restoring=True)

    async def logout(self) -> dict[str, Any]:
        if self.context:
            await self.context.clear_cookies()
        self.token = None; self.scanned = False
        if STATE.exists(): STATE.unlink()
        return {"configured": True, "connected": False}

    async def recommendations(self, count) -> list[CatalogItem] | None:
        if not self._logged_in: return None
        if not self.context: await self._open()
        r = await self.context.request.post(ORIGIN + "/luna/discover/mix", params={"aid":"386088"}, data={"count":min(50,max(1,int(count)))})

        if r.status != 200: return None
        raw = await r.json(); rows = (unwrap(raw).get("playlists") or unwrap(raw).get("items") or [])
        result = [x for x in (qishui_playlist(x) for x in rows) if x is not None]
        return result[:count] or None

# Module-level async facade preserves the legacy account(port, action) call style.
_default: QishuiAccount | None = None
last_stage = 'initialize'
last_http = last_error_code = None


def _snapshot(obj):
    global last_stage, last_error_code, last_http
    last_stage, last_error_code, last_http = obj.last_stage, obj.last_error_code, obj.last_http


async def close_account():
    global _default
    obj, _default = _default, None
    if obj:
        _snapshot(obj)
        await obj._dispose_browser()


async def start():
    global _default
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
    last_stage, last_error_code, last_http = 'status_route', None, None
    pending = _default and _default.token
    if not pending and not STATE.exists():
        return _result('idle')
    if not _default:
        _default = QishuiAccount()
    obj = _default
    try:
        result = await (obj.check() if pending else obj.restore())
        if result['status'] in ('expired','verification_required','failed','unverified'):
            await close_account()
        return result
    finally:
        _snapshot(obj)


async def logout():
    STATE.unlink(missing_ok=True)
    await close_account()
    return dict(configured=True,connected=False,status='idle')

async def recommendations(count):
    return await _default.recommendations(count) if _default else None
