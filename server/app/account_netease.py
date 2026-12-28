"""Isolated NetEase QR login; credentials are saved only after profile verification.

QR transport is the desktop client's plain /api path
(interface.music.163.com/api/login/qrcode/*, form type=3, persistent
device profile cookies, chainId in the QR URL) -- the path current
public implementations (api-enhanced) use. The weapi QR path now answers
8821 after phone confirmation (risk control demanding NetEase's captcha
SDK; reproduced 2026-12-17 and reported publicly), and the eapi path
triggered the phone-side device-environment block. Profile, logout and
recommendations stay on weapi. Credential format
{cookies, user_id, nickname} is unchanged.
"""
import asyncio, base64, json, logging, os, re, threading, time, uuid
from pathlib import Path
from urllib.parse import quote

import httpx
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad
from qrcode import make as make_qr

from .provider_base import clamp_int, string
from .provider_netease import _song as _catalog_song
from .provider_netease import _summary as _catalog_summary
from .schemas import CatalogItem
from . import netease_eapi as _eapi_mod
from .transport import UpstreamProviderError, parse_retry_after

_BASE = "https://music.163.com"
_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15"
_SECRET = "kumone2026abcDEF"
_ENCSEC = ("38cef2efdbcc1cfd6a44d81620dae5d23091f50ef27e01a1b1bb7e998e0fde2d" + "7ab6002a9e79a3c195f661cbde80e21e6245997b11b54d28407115822f95d447" + "7cc06b5a77de46fab6568410abf1229abef81b4c8588f386149010d190bb0b04" + "f064be330bd877a4d4b99514febbdb4335b10744b13d9f7ee24d314d6e62cdc9")
_TIMEOUT = httpx.Timeout(8.0, connect=4.0)
_lock = asyncio.Lock()
# Serializes credential-file read-modify-write (absorb_cookies),
# _save and logout's unlink. absorb runs on catalog paths that do
# not hold _lock, so without this an absorb that read the file
# before logout could write the old credential back after the
# unlink -- resurrecting a logged-out account. RLock: absorb
# holds it across its _save call. Held only for sync file work,
# never across an await.
_store_lock = threading.RLock()
log = logging.getLogger('imun.netease_account')
_flow = None
# Session freshness for catalog calls that ride the saved cookie
# without a profile check (search, playlist detail): an expired
# MUSIC_U still answers code 200 with generic rows, so "cookie
# present" must not be cached as healthy for the long TTL. Verified
# by _verified_client/check/login; stale once a profile check fails.
_session_verified_at = -3600.0
_session_verified_uid = None
_session_stale = False
# (uid, monotonic) of the last failed profile check: a stale /
# unreachable session re-paid the profile RTT serially before
# every shelf draw's hot fallback (degraded shelf TTL is 60s).
_profile_failed = (None, -3600.0)
_degraded_streak = 0
_last_reverify_at = -3600.0
_reverify_task = None
_SESSION_FRESH_SECONDS = 1800.0
# Cookie names worth absorbing back from a rotating upstream; the
# shared catalog client jar also collects anonymous tracking cookies
# that must not be persisted as account state.
_ROTATING_COOKIES = {'MUSIC_U', 'MUSIC_R_T', 'MUSIC_A_T', '__csrf',
                     'NMTID', 'sDeviceId'}
last_stage = 'initialize'
last_error_code = None
last_message = ''
_COOKIE_NAME = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+\Z")


def _cookie_pair_ok(name, value) -> bool:
    # Size caps too: a 100k-char MUSIC_U / 5k-char name in the
    # saved file rode into every catalog Cookie header verbatim.
    return (isinstance(name, str) and len(name) <= 128
            and bool(_COOKIE_NAME.match(name))
            and isinstance(value, str) and bool(value)
            and len(value) <= 8192
            and not any(c == ';' or c.isspace()
                        or ord(c) < 32 or ord(c) == 127
                        for c in value))


def _uid_text(value) -> str:
    """Canonical account id or ''.

    A float userId (123.0, re-serialized) and a leading-zero
    spelling ("00123") are the same account; strict str
    comparison read both as a different/stale account and
    degraded every personalized answer."""
    if isinstance(value, bool) or value is None:
        return ''
    if isinstance(value, float):
        if not value.is_integer() or not 0 < value < 10 ** 20:
            return ''
        return str(int(value))
    if isinstance(value, int):
        # str() of a several-thousand-digit int raises ValueError
        # (digit cap); it is not a uid either way.
        return str(value) if 0 < value < 10 ** 20 else ''
    text = str(value).strip()
    if re.fullmatch(r'[0-9]+[.]0+', text):
        text = text.split('.')[0]
    if not text.isascii() or not text.isdigit() or len(text) > 20:
        return ''
    return text.lstrip('0') or ''


def _store_path():
    return Path(os.environ.get("NETEASE_CREDENTIALS_PATH", "/data/platforms/netease.json"))


def _save(obj):
    with _store_lock:
        path = _store_path(); path.parent.mkdir(mode=0o700, parents=True, exist_ok=True); os.chmod(path.parent, 0o700)
        # Unique tmp per save: a shared name let concurrent saves
        # truncate/replace each other's half-written file.
        tmp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as f: json.dump(obj, f, ensure_ascii=False)
            os.chmod(tmp, 0o600); os.replace(tmp, path); os.chmod(path, 0o600)
        finally:
            try: tmp.unlink()
            except FileNotFoundError: pass


def _read():
    """Saved credential, shape-validated. A malformed file (a
    list, cookies as a string, non-string cookie values) used to
    crash every reader with AttributeError/TypeError -- including
    logout, which then never reached the unlink and could not
    clear the bad file at all."""
    try:
        cred = json.loads(_store_path().read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(cred, dict):
        return None
    cookies = cred.get('cookies')
    if not isinstance(cookies, dict):
        return None
    cred = dict(cred)
    # A cookie value carrying ';' or whitespace/control would
    # inject extra cookies (or split the header) when catalog
    # calls join the saved jar into one Cookie header. The
    # name joins the same header: "MUSIC_U; evil=x" as a name
    # injected just as surely, so names must be cookie tokens.
    cred['cookies'] = {k: v for k, v in cookies.items()
                       if _cookie_pair_ok(k, v)}
    uid = _uid_text(cred.get('user_id'))
    if uid:
        cred['user_id'] = uid
    else:
        cred.pop('user_id', None)
    return cred


def account_identity():
    """Stable id of the saved account (None when logged out), so an
    A->B switch is distinguishable from staying connected."""
    cred = _read()
    return (cred.get('user_id') or None) if cred else None


def session_fresh() -> bool:
    # Uid-bound like _verified_client: A verified, then the
    # credential file swapped to B inside the window, read B's
    # (possibly expired) cookie as fresh -- search/detail served
    # generic rows as healthy for the long TTL (measured).
    # Likewise A's stale mark withheld B's fresh cookie.
    if _session_stale or time.monotonic() \
            - _session_verified_at >= _SESSION_FRESH_SECONDS:
        return False
    if not _session_verified_uid:
        return True
    cred = _read()
    return bool(cred) and cred.get('user_id') \
        == _session_verified_uid


def session_unverified() -> bool:
    """Cookie present, freshness window lapsed, but no profile
    check has CONFIRMED it dead. Distinct from session_stale
    (dig round 6): search/detail used to stamp every answer
    degraded the moment the 30min fresh window expired, so a
    perfectly live session served degraded headers + short
    TTLs until something re-verified it. Unverified answers
    are not degraded; they trigger a throttled reverify."""
    return bool(_read()) and not session_fresh() \
        and not session_stale()


def note_unverified():
    """Schedule one throttled profile reverify for a lapsed
    freshness window (the unverified counterpart of
    note_degraded's streak)."""
    global _last_reverify_at, _reverify_task
    if session_fresh() or session_stale() or not _read():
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
    _reverify_task = loop.create_task(_reverify_session())
    _reverify_task.add_done_callback(
        lambda task: task.exception()
        if not task.cancelled() else None)


def session_stale() -> bool:
    if not _session_stale:
        return False
    stale_uid = _profile_failed[0]
    if not stale_uid:
        return True
    cred = _read()
    return bool(cred) and cred.get('user_id') == stale_uid


def _mark_verified(uid=None):
    global _session_verified_at, _session_stale, _degraded_streak
    global _session_verified_uid, _profile_failed
    _session_verified_at = time.monotonic()
    if uid:
        _session_verified_uid = _uid_text(uid) or None
    _session_stale = False
    _degraded_streak = 0
    _profile_failed = (None, -3600.0)


def _mark_stale(uid=None):
    global _session_stale, _profile_failed
    _session_stale = True
    _profile_failed = (_uid_text(uid) or _profile_failed[0],
                       time.monotonic())


def absorb_cookies(cookies, expected_uid=None) -> bool:
    """Persist Set-Cookie rotation back into the saved credential.

    Upstream rotates MUSIC_R_T/__csrf on ordinary calls; discarding
    them left the on-disk session to age out while the live jar had
    already moved on. Only known names merge, and only when a saved
    account exists to attach them to."""
    if not cookies:
        return False
    # Whole read-merge-write under _store_lock: logout's unlink
    # takes the same lock, so absorb either lands before the
    # unlink (and is deleted with it) or reads after it (no
    # credential, no write-back of the logged-out session).
    with _store_lock:
        cred = _read()
        if not cred or not cred.get('user_id'):
            return False
        if expected_uid and cred.get('user_id') \
                != _uid_text(expected_uid):
            # Rotation harvested from account A's in-flight
            # request landing after B logged in merged A's
            # MUSIC_U into B's credential file (cross-account
            # session transplant). The caller captures the
            # identity its request rode as; a mismatch drops it.
            log.warning('netease cookie absorb dropped: '
                        'account changed mid-request')
            return False
        merged = dict(cred.get('cookies') or {})
        changed = False
        for name, value in dict(cookies).items():
            if name in _ROTATING_COOKIES \
                    and _cookie_pair_ok(name, value) \
                    and merged.get(name) != value:
                merged[name] = value
                changed = True
        if not changed:
            return False
        try:
            _save({**cred, 'cookies': merged})
        except OSError:
            log.warning('netease rotated cookie persist failed', exc_info=True)
            return False
        return True


def note_degraded():
    """Consecutive degraded answers trigger one profile reverify
    (throttled): a silently expired session otherwise degrades
    every shelf/search until someone opens the admin page."""
    global _degraded_streak, _last_reverify_at, _reverify_task
    if not _read():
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
    client = await _verified_client(force=True)
    if client is not None:
        await client.aclose()
        log.info('netease session reverify ok after degraded streak')
    else:
        log.warning('netease session reverify failed after degraded '
                    'streak; account answers stay degraded')


def _code(raw):
    # "200" (string) is a healthy answer upstream sends for
    # daily/personalized; strict int comparison degraded the
    # whole chain. Bool is not a code (True == 1).
    if isinstance(raw, bool):
        raise ValueError('invalid response code')
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float) and raw.is_integer():
        return int(raw)
    text = str(raw).strip()
    # "+200" / "200.0" / "2e2" are the same code re-serialized;
    # raising here failed the whole login check on a healthy
    # answer.
    import re as _re
    if not _re.fullmatch(
            r'[+-]?[0-9]{1,9}([.]0+)?([eE][+-]?[0-9]{1,3})?', text):
        raise ValueError('invalid response code')
    number = float(text)
    if not number.is_integer() or abs(number) >= 10 ** 10:
        raise ValueError('invalid response code')
    return int(number)


def _code_is(raw, expected):
    try:
        return _code(raw) == expected
    except ValueError:
        return False


def _extract_cookies(client):
    """Flatten the httpx jar without CookieConflict.

    Upstream sets the same name (e.g. MUSIC_R_T) on several domains/paths;
    dict(client.cookies) raises CookieConflict on duplicates (2026-12-17:
    QR confirmed, profile verified, persist died). Iterate the raw jar and
    keep one value per name, preferring interface.music.163.com, then
    music.163.com, then parent-domain cookies.
    """
    rank = {'interface.music.163.com': 3, 'music.163.com': 2,
            '.music.163.com': 1, '163.com': 0, '.163.com': 0}
    best = {}
    for cookie in client.cookies.jar:
        if not _cookie_pair_ok(cookie.name, cookie.value):
            # Empty/injected pairs must not overwrite a good
            # same-name cookie from another domain, nor ride
            # into the saved credential at login.
            continue
        score = rank.get(cookie.domain or '', -1)
        if cookie.name not in best or score >= best[cookie.name][0]:
            best[cookie.name] = (score, cookie.value)
    return {name: value for name, (score, value) in best.items()}


def _result(status, **extra):
    return dict(configured=True, connected=status == 'connected', status=status, **extra)


def _enc(payload):
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    a = AES.new(b"0CoJUm6Qyw8W8jud", AES.MODE_CBC, b"0102030405060708").encrypt(pad(raw, 16))
    b = AES.new(_SECRET.encode(), AES.MODE_CBC, b"0102030405060708").encrypt(pad(base64.b64encode(a), 16))
    return {"params": base64.b64encode(b).decode(), "encSecKey": _ENCSEC}


async def _post(client, endpoint, payload):
    body = dict(payload)
    body.setdefault("csrf_token", _extract_cookies(client).get("__csrf", ""))
    r = await client.post(_BASE + "/weapi" + endpoint, data=_enc(body),
                          headers={"Referer": _BASE + "/", "User-Agent": _UA})
    r.raise_for_status()
    result = r.json()
    if not isinstance(result, dict):
        raise ValueError('invalid platform response')
    return result


async def _qr_post(client, endpoint, payload):
    """Desktop plain-/api QR transport with the persistent device profile."""
    global last_message
    cookies = _extract_cookies(client)
    r = await client.post(
        "https://interface.music.163.com/api" + endpoint,
        data={k: str(v) for k, v in payload.items()},
        headers={"Referer": _BASE + "/", "User-Agent": _eapi_mod.UA,
                 "Content-Type": "application/x-www-form-urlencoded",
                 "Cookie": _eapi_mod._profile_cookies(cookies)})
    r.raise_for_status()
    result = r.json()
    if not isinstance(result, dict):
        raise ValueError('invalid platform response')
    last_message = str(result.get('message') or result.get('msg') or '')[:200]
    return result


async def _profile(client):
    global last_stage, last_error_code
    last_stage, last_error_code = 'profile_request', None
    data = await _post(client, '/nuser/account/get', {})
    last_stage = 'profile_response'
    code = _code(data.get('code'))
    if code != 200:
        last_error_code = code
        return None
    person = data.get('profile')
    if not isinstance(person, dict) or not _uid_text(
            person.get('userId')):
        # account={id, userName} spelling of the same profile:
        # a shell profile beside it failed verification of a
        # live session.
        account = data.get('account')
        # First *valid* spelling: a garbage account.id beside a
        # real userId shadowed it and failed verification.
        account_uid = ''
        if isinstance(account, dict):
            account_uid = (_uid_text(account.get('id'))
                           or _uid_text(account.get('userId')))
        if account_uid:
            person = {'userId': account_uid,
                      'nickname': account.get('userName')
                      or account.get('nickname') or ''}
        elif not isinstance(person, dict):
            return None
    uid = _uid_text(person.get('userId'))
    if not uid:
        return None
    person = {**person, 'userId': uid}
    return person


async def start() -> dict:
    global _flow, last_stage, last_error_code
    async with _lock:
        last_stage, last_error_code = 'qrcode_request', None
        if _flow: await _flow["client"].aclose(); _flow = None
        client = httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=False, trust_env=False)
        try:
            data = await _qr_post(client, "/login/qrcode/unikey", {"type": 3})
            last_stage = 'qrcode_response'
            last_error_code = _code(data.get('code'))
            key = data.get("unikey")
            if last_error_code != 200 or not isinstance(key, str) \
                    or not key.strip() or len(key) > 512 \
                    or any(c.isspace() or ord(c) < 32
                           or ord(c) == 127 for c in key):
                raise RuntimeError("NetEase QR key unavailable")
            url = (_BASE + "/login?codekey=" + quote(key, safe="")
                   + "&chainId=" + quote(_eapi_mod.chain_id(), safe=""))
            import io
            out = io.BytesIO(); make_qr(url).save(out, format="PNG")
            _flow = {"client": client, "key": key, "created": time.monotonic(), "last": 0.0, "status": "waiting"}
            last_error_code = None
            return {"qr": base64.b64encode(out.getvalue()).decode(), "status": "waiting", "expires_in": 300}
        except BaseException:
            await client.aclose(); raise


async def _finish(status, **extra):
    global _flow
    old, _flow = _flow, None
    if old:
        await old['client'].aclose()
    return _result(status, **extra)


async def check() -> dict:
    global last_stage, last_error_code
    async with _lock:
        last_stage, last_error_code = 'poll_begin', None
        if not _flow:
            saved = _read()
            if not saved:
                return _result('idle')
            async with httpx.AsyncClient(timeout=_TIMEOUT, trust_env=False, cookies=saved['cookies']) as client:
                user = await _profile(client)
                rotated = _extract_cookies(client)
            if not user or user['userId'] != saved.get('user_id'):
                _mark_stale(saved.get('user_id'))
                return _result('unverified', message='未能验证已保存的网易云账号。')
            absorb_cookies(rotated, saved.get('user_id'))
            _mark_verified(user.get('userId'))
            return _result('connected', nickname=string(user.get('nickname')))

        f, now = _flow, time.monotonic()
        if now - f['created'] >= 300:
            return await _finish('failed' if f.get('confirmed') else 'expired')
        if now - f['last'] < 1.5:
            return _result(f['status'])
        f['last'] = now
        if not f.get('confirmed'):
            last_stage = 'poll_request'
            data = await _qr_post(f['client'], '/login/qrcode/client/login', {'key': f['key'], 'type': 3})
            last_stage = 'poll_response'
            code = _code(data.get('code'))
            if code == 800:
                last_error_code = code
                return await _finish('expired')
            if code in (801, 802):
                f['status'] = 'scanned' if code == 802 else 'waiting'
                f['unknown'] = 0
                return _result(f['status'])
            if code in (8821, 8810, -462):
                # Risk-control rejection (8821: captcha SDK demanded on the
                # old weapi path). Retrying the same QR cannot pass; fail
                # fast with the upstream wording instead of spinning.
                last_error_code = code
                return await _finish('failed', message=(
                    f'网易云风控拦截（{code}）：{last_message or "请切换其他登录方式"}。'
                    '不要反复扫码；稍后再试，或改用网页登录导入 Cookie。'))
            if code != 803:
                # Unknown business states are not QR expiry.
                last_error_code = code
                f['unknown'] = f.get('unknown', 0) + 1
                if f['unknown'] > 3:
                    return await _finish('failed', message=f'网易云未确认登录（{code}）。')
                f['status'] = 'processing'
                return _result('processing', message=f'网易云暂未确认（{code}），正在复查。', retry_after=5)
            # A confirmed QR may be single-use. Never consume it twice.
            f.update(confirmed=True, status='processing', attempts=0)

        person = await _profile(f['client'])
        if not person:
            f['attempts'] += 1
            if f['attempts'] >= 4:
                return await _finish('failed', message='手机已确认，但网易云账号资料校验未通过。')
            return _result('processing', message='手机已确认，正在核实网易云账号。')
        last_stage = 'persist'
        _save({'cookies': _extract_cookies(f['client']), 'user_id': person['userId'],
               'nickname': string(person.get('nickname'))})
        _mark_verified(person.get('userId'))
        return await _finish('connected', nickname=string(person.get('nickname')))


async def logout() -> dict:
    global _flow, _session_verified_at, _session_stale, _degraded_streak
    global _session_verified_uid
    _session_verified_at = -3600.0
    _session_verified_uid = None
    _session_stale = False
    _degraded_streak = 0
    async with _lock:
        try:
            if _flow: await _flow["client"].aclose(); _flow = None
            cred = _read()
            if cred and cred.get("cookies"):
                try:
                    async with httpx.AsyncClient(timeout=_TIMEOUT, trust_env=False, follow_redirects=False, cookies=cred["cookies"]) as c:
                        await _post(c, "/logout", {})
                except Exception:
                    # Local credentials are deleted either way; the
                    # upstream session may outlive the logout. Any
                    # failure here (malformed saved shape included)
                    # must not block clearing the local file.
                    log.warning('netease upstream logout failed',
                                exc_info=True)
        finally:
            # Unconditional: a malformed credential file must
            # still be removable by logging out. Under
            # _store_lock so a concurrent absorb_cookies cannot
            # write the credential back after the unlink.
            with _store_lock:
                try: _store_path().unlink()
                except FileNotFoundError: pass
        return {"configured": True, "connected": False, "status": "idle"}


def _song(row):
    # One parser for both surfaces: the account copy had drifted
    # from the catalog one (float ids dropped, shell ar/al
    # shadowing valid spellings, dt="-5" shadowing duration,
    # protocol-relative covers blanked), so a daily song could
    # lose its singer/artwork that the same song kept in search.
    return _catalog_song(row) if isinstance(row, dict) else None


def saved_cookies() -> dict:
    """Saved account cookies for catalog calls that personalize or
    degrade when anonymous (search); {} when no account is saved."""
    cred = _read()
    return dict(cred.get("cookies") or {}) if cred else {}


async def _verified_client(force=False):
    """Client whose saved session still verifies as the saved user.

    Daily/personalized endpoints answer code 200 with generic content
    for anonymous AND for an expired/bogus MUSIC_U (measured
    2026-12-19: bogus cookie -> 31 generic daily songs, 30 generic
    personalized playlists), so a 200 there never proves login. Only
    the profile check separates the account's own recommendations
    from the generic shelf; without it an expired session silently
    degrades to generic content labelled personalized.

    The check is one serial upstream RTT (plus a fresh TLS
    handshake) in front of every shelf draw, so a session verified
    for this same account inside the freshness window skips it --
    the same window search/detail already trust the cookie under.
    The uid binding matters: a credential file swapped A->B inside
    the window must re-verify, or B's expired cookie would serve
    generic content under A's verification. force=True is the
    degraded-streak reverify, whose whole point is the check.
    """
    global _profile_failed
    cred = _read()
    if not cred:
        return None
    client = httpx.AsyncClient(timeout=_TIMEOUT, trust_env=False,
                               follow_redirects=False,
                               cookies=cred.get("cookies", {}))
    if not force and session_fresh() and _session_verified_uid \
            and _session_verified_uid == cred.get("user_id"):
        return client
    if not force and _profile_failed[0] == cred.get("user_id") \
            and time.monotonic() - _profile_failed[1] < 300:
        # Profile just failed for this account: go straight to
        # the caller's fallback instead of re-paying the RTT.
        await client.aclose()
        return None
    try:
        user = await _profile(client)
    except Exception:
        log.warning("netease account profile check failed", exc_info=True)
        _profile_failed = (cred.get("user_id"), time.monotonic())
        await client.aclose()
        return None
    if not user or user.get("userId") != cred.get("user_id"):
        log.warning("netease saved session no longer verifies; "
                    "personalized endpoints would serve generic content")
        _mark_stale(cred.get("user_id"))
        await client.aclose()
        return None
    absorb_cookies(_extract_cookies(client), cred.get("user_id"))
    _mark_verified(user.get("userId"))
    return client


async def recommendations(count: int) -> list[CatalogItem] | None:
    """Return personalized daily recommended songs; None if unauthenticated/unavailable."""
    owner = account_identity()
    client = await _verified_client()
    if client is None:
        return None
    try:
        try:
            data = await _post(client, "/v3/discovery/recommend/songs", {})
        except httpx.HTTPStatusError as exc:
            # Limiter answer must not fall through to the
            # anonymous same-host shelf (second hit, masked
            # wait); other HTTP errors keep the None contract.
            hint = parse_retry_after(
                exc.response.headers.get('retry-after'))
            if exc.response.status_code == 429 or (
                    hint and exc.response.status_code
                    in (403, 408, 425, 503)):
                raise UpstreamProviderError(
                    'netease',
                    'netease upstream returned HTTP '
                    f'{exc.response.status_code}',
                    exc.response.status_code,
                    retry_after=hint or 60) from None
            log.warning("netease daily recommendations request failed",
                        exc_info=True)
            return None
        except (httpx.HTTPError, ValueError):
            log.warning("netease daily recommendations request failed",
                        exc_info=True)
            return None
        finally:
            absorb_cookies(_extract_cookies(client), owner)
    finally:
        await client.aclose()
    if account_identity() != owner:
        # A->B switch mid-draw: A's daily list must not be
        # served (or cached) as B's (absorb was owner-bound,
        # the result was not; measured).
        log.warning('netease daily recommendations discarded: '
                    'account changed mid-draw')
        return None
    if not _code_is(data.get("code"), 200):
        log.warning("netease daily recommendations code=%s", data.get("code"))
        return None
    # A malformed body (data as a list) used to raise AttributeError
    # out of the fallback contract: callers expect None, not a crash.
    body = data.get("data")
    # Try each spelling until one yields parseable rows: a
    # shell dailySongs=[{garbage}] shadowed the real songs
    # beside it via `or` and the daily list came back None.
    found = {}
    if isinstance(body, dict):
        for spelling in ("dailySongs", "recommendSongs", "songs"):
            songs = body.get(spelling)
            if isinstance(songs, dict):
                songs = list(songs.values())
            if not isinstance(songs, list):
                continue
            for row in songs[:1000]:
                if (item := _song(row)):
                    found.setdefault(item.id, item)
            if found:
                break
    # Parse/dedupe before slicing: slicing first let invalid or
    # duplicate rows eat slots from the daily list.
    rows = list(found.values())[:clamp_int(count, 0, 100, 0)]
    return rows or None


def _playlist(row):
    # Same delegation as _song: playCount="abc" shadowing a
    # valid play_count and protocol-relative covers blanking
    # were account-shelf-only losses.
    return _catalog_summary(row) if isinstance(row, dict) else None


async def personalized_playlists(count: int) -> list[CatalogItem] | None:
    """Logged-in personalized playlists for the 推荐歌单 shelf.

    The shelf used the anonymous hot list (/playlist/list order=hot),
    so it never reflected the account (measured 2026-12-19: hot vs
    personalized overlap 0/30). Anonymous/bogus-cookie calls to this
    endpoint also return 30 generic playlists with code 200, hence
    the profile verification in _verified_client.
    """
    owner = account_identity()
    client = await _verified_client()
    if client is None:
        return None
    try:
        try:
            data = await _post(client, "/personalized/playlist",
                               {"limit": clamp_int(count, 1, 100, 30),
                                "total": True, "n": 1000})
        except httpx.HTTPStatusError as exc:
            # Limiter answer must not fall through to the
            # anonymous same-host shelf (second hit, masked
            # wait); other HTTP errors keep the None contract.
            hint = parse_retry_after(
                exc.response.headers.get('retry-after'))
            if exc.response.status_code == 429 or (
                    hint and exc.response.status_code
                    in (403, 408, 425, 503)):
                raise UpstreamProviderError(
                    'netease',
                    'netease upstream returned HTTP '
                    f'{exc.response.status_code}',
                    exc.response.status_code,
                    retry_after=hint or 60) from None
            log.warning("netease personalized playlists request failed",
                        exc_info=True)
            return None
        except (httpx.HTTPError, ValueError):
            log.warning("netease personalized playlists request failed",
                        exc_info=True)
            return None
        finally:
            absorb_cookies(_extract_cookies(client), owner)
    finally:
        await client.aclose()
    if account_identity() != owner:
        log.warning('netease personalized playlists discarded: '
                    'account changed mid-draw')
        return None
    if not _code_is(data.get("code"), 200):
        log.warning("netease personalized playlists code=%s", data.get("code"))
        return None
    # Empty/shell result=[] shadowed data.playlists beside it
    # (only None fell through); try each spelling until rows
    # parse, like recommendations().
    found = {}
    candidates = [data.get("result")]
    if isinstance(data.get("data"), dict):
        candidates += [data["data"].get("playlists"),
                       data["data"].get("result")]
    for rows in candidates:
        if isinstance(rows, dict):
            rows = list(rows.values())
        if not isinstance(rows, list):
            continue
        for row in rows[:1000]:
            if (item := _playlist(row)) and item.title:
                found.setdefault(item.id, item)
        if found:
            break
    # Clamp like recommendations(): a negative count sliced
    # [:-1] and returned nearly the whole shelf.
    return list(found.values())[:clamp_int(count, 0, 100, 0)] or None


async def cancel_pending():
    global _flow
    async with _lock:
        if _flow:
            await _flow['client'].aclose()
            _flow = None
