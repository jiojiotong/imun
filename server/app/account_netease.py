"""Isolated NetEase QR login; credentials are saved only after profile verification.

Transport is the weapi path from login-v1 (music.163.com + params/encSecKey
encryption, desktop Safari UA): that build scanned without the phone-side
"device environment abnormal" risk block. The later eapi transport
(interface.music.163.com) triggered the block, so QR login, profile,
logout and recommendations all stay on weapi. Credential format
{cookies, user_id, nickname} is unchanged from both versions.
"""
import asyncio, base64, json, os, time
from pathlib import Path
from urllib.parse import quote

import httpx
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad
from qrcode import make as make_qr

from .schemas import CatalogItem

_BASE = "https://music.163.com"
_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15"
_SECRET = "kumone2026abcDEF"
_ENCSEC = ("38cef2efdbcc1cfd6a44d81620dae5d23091f50ef27e01a1b1bb7e998e0fde2d" + "7ab6002a9e79a3c195f661cbde80e21e6245997b11b54d28407115822f95d447" + "7cc06b5a77de46fab6568410abf1229abef81b4c8588f386149010d190bb0b04" + "f064be330bd877a4d4b99514febbdb4335b10744b13d9f7ee24d314d6e62cdc9")
_TIMEOUT = httpx.Timeout(8.0, connect=4.0)
_lock = asyncio.Lock()
_flow = None
last_stage = 'initialize'
last_error_code = None
def _store_path():
    return Path(os.environ.get("NETEASE_CREDENTIALS_PATH", "/data/platforms/netease.json"))


def _save(obj):
    path = _store_path(); path.parent.mkdir(mode=0o700, parents=True, exist_ok=True); os.chmod(path.parent, 0o700)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f: json.dump(obj, f, ensure_ascii=False)
    os.chmod(tmp, 0o600); os.replace(tmp, path); os.chmod(path, 0o600)


def _read():
    try: return json.loads(_store_path().read_text())
    except (OSError, ValueError): return None


def _code(raw):
    text = str(raw)
    if not text.removeprefix('-').isascii() or not text.removeprefix('-').isdigit() or len(text) > 9:
        raise ValueError('invalid response code')
    return int(text)


def _result(status, **extra):
    return dict(configured=True, connected=status == 'connected', status=status, **extra)


def _enc(payload):
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    a = AES.new(b"0CoJUm6Qyw8W8jud", AES.MODE_CBC, b"0102030405060708").encrypt(pad(raw, 16))
    b = AES.new(_SECRET.encode(), AES.MODE_CBC, b"0102030405060708").encrypt(pad(base64.b64encode(a), 16))
    return {"params": base64.b64encode(b).decode(), "encSecKey": _ENCSEC}


async def _post(client, endpoint, payload):
    body = dict(payload)
    body.setdefault("csrf_token", client.cookies.get("__csrf", ""))
    r = await client.post(_BASE + "/weapi" + endpoint, data=_enc(body),
                          headers={"Referer": _BASE + "/", "User-Agent": _UA})
    r.raise_for_status()
    result = r.json()
    if not isinstance(result, dict):
        raise ValueError('invalid platform response')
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
    if not isinstance(person, dict):
        return None
    uid = person.get('userId')
    if not str(uid).isascii() or not str(uid).isdigit() or int(uid) <= 0:
        return None
    return person


async def start() -> dict:
    global _flow, last_stage, last_error_code
    async with _lock:
        last_stage, last_error_code = 'qrcode_request', None
        if _flow: await _flow["client"].aclose(); _flow = None
        client = httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=False, trust_env=False)
        try:
            data = await _post(client, "/login/qrcode/unikey", {"type": 3, "csrf_token": ""})
            last_stage = 'qrcode_response'
            last_error_code = _code(data.get('code'))
            key = data.get("unikey")
            if last_error_code != 200 or not isinstance(key, str) or not key: raise RuntimeError("NetEase QR key unavailable")
            url = _BASE + "/login?codekey=" + quote(key, safe="")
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
            if not user or str(user['userId']) != str(saved.get('user_id')):
                return _result('unverified', message='未能验证已保存的网易云账号。')
            return _result('connected', nickname=user.get('nickname', ''))

        f, now = _flow, time.monotonic()
        if now - f['created'] >= 300:
            return await _finish('failed' if f.get('confirmed') else 'expired')
        if now - f['last'] < 1.5:
            return _result(f['status'])
        f['last'] = now
        if not f.get('confirmed'):
            last_stage = 'poll_request'
            data = await _post(f['client'], '/login/qrcode/client/login', {'key': f['key'], 'type': 3, 'csrf_token': ''})
            last_stage = 'poll_response'
            code = _code(data.get('code'))
            if code == 800:
                last_error_code = code
                return await _finish('expired')
            if code in (801, 802):
                f['status'] = 'scanned' if code == 802 else 'waiting'
                f['unknown'] = 0
                return _result(f['status'])
            if code != 803:
                # Unknown business states (including 8821) are not QR expiry.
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
        _save({'cookies': dict(f['client'].cookies), 'user_id': person['userId'],
               'nickname': person.get('nickname', '')})
        return await _finish('connected', nickname=person.get('nickname', ''))


async def logout() -> dict:
    global _flow
    async with _lock:
        if _flow: await _flow["client"].aclose(); _flow = None
        cred = _read()
        if cred:
            async with httpx.AsyncClient(timeout=_TIMEOUT, trust_env=False, follow_redirects=False, cookies=cred.get("cookies", {})) as c:
                try: await _post(c, "/logout", {})
                except (ValueError,httpx.HTTPError): pass
        try: _store_path().unlink()
        except FileNotFoundError: pass
        return {"configured": True, "connected": False, "status": "idle"}


def _song(row):
    if not isinstance(row, dict) or row.get("id") is None: return None
    album = row.get("al") or row.get("album") or {}; artists = row.get("ar") or row.get("artists") or []
    names = " / ".join(x.get("name", "") for x in artists if isinstance(x, dict))
    return CatalogItem(id=str(row["id"]), provider="netease", kind="song", title=str(row.get("name", "")), subtitle=names,
        cover_url=album.get("picUrl", "") if isinstance(album, dict) else "", duration_ms=row.get("dt"),
        metadata={k:v for k,v in {"artist":names,"album":album.get("name", "") if isinstance(album,dict) else ""}.items() if v})


async def recommendations(count: int) -> list[CatalogItem] | None:
    """Return personalized daily recommended songs; None if unauthenticated/unavailable."""
    cred = _read()
    if not cred: return None
    async with httpx.AsyncClient(timeout=_TIMEOUT, trust_env=False, follow_redirects=False, cookies=cred.get("cookies", {})) as client:
        try:
            data = await _post(client, "/v3/discovery/recommend/songs", {})
        except (httpx.HTTPError, ValueError): return None
    songs = (data.get("data") or {}).get("dailySongs") or []
    return [item for row in songs[:max(0, min(int(count), 100))] if (item := _song(row))]


async def cancel_pending():
    global _flow
    async with _lock:
        if _flow:
            await _flow['client'].aclose()
            _flow = None
