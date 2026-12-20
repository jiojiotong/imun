"""NetEase eapi transport with one consistent, persistent PC device profile.

The QR login risk check on the phone sees the requesting device profile:
an empty deviceId, an iPhone UA paired with a Windows PC encrypted header,
and no profile cookies reads as an abnormal device and the scan is blocked.
Keep every field describing the same desktop client, and reuse one stable
device identity across restarts (stored next to the saved credentials).
"""
import hashlib, json, logging, os, random, re, secrets, threading, time, uuid
from pathlib import Path

from Crypto.Cipher import AES
from Crypto.Util.Padding import pad

KEY = b'e82ckenh8dichen8'
APPVER = '3.1.17.204416'
UA = ('Mozilla/5.0 (Windows NT 10.0; WOW64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Safari/537.36 Chrome/91.0.4472.164 '
      'NeteaseMusicDesktop/' + APPVER)

log = logging.getLogger('imun.netease_eapi')
_identity = None
_identity_lock = threading.Lock()


def _identity_path():
    # An empty env var used to resolve to Path('.') and the
    # identity was written to ./.tmp in the working directory.
    return Path(os.environ.get('NETEASE_DEVICE_PATH')
                or '/data/platforms/netease-device.json')


def _valid_hex(value, length):
    return isinstance(value, str) and len(value) == length \
        and all(ch in '0123456789abcdefABCDEF' for ch in value)


def _persist_identity(path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Unique tmp per save (account_netease._save already does):
    # the shared .tmp let concurrent saves truncate/replace
    # each other's half-written identity.
    tmp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w') as f:
            json.dump(_identity, f)
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def _new_identity():
    # deviceId format used by the desktop client / public implementations:
    # 52 hex chars. _ntes_nuid/NMTID are the long-lived tracking cookies a
    # real client always carries; generate once and persist with the device.
    return {
        'deviceId': secrets.token_hex(26),
        '_ntes_nuid': secrets.token_hex(16),
        'NMTID': secrets.token_hex(16),
    }


def identity():
    """Stable device identity, persisted under /data/platforms when possible."""
    # Concurrent first calls minted two devices and persisted
    # whichever landed last; the QR flow then presented a
    # device that changed mid-login.
    with _identity_lock:
        return _identity_locked()


def _identity_locked():
    global _identity
    if _identity is not None:
        return _identity
    path = _identity_path()
    repaired = False
    try:
        saved = json.loads(path.read_text())
        if isinstance(saved, dict):
            # Validate shape, not just length: a 52-char garbage
            # deviceId / dict NMTID stringified into headers and
            # cookies verbatim (measured), and a regenerated
            # _ntes_nuid was never persisted, so it changed on
            # every restart -- the risk-check trip this file
            # exists to prevent.
            fresh = _new_identity()
            _identity = {}
            for key, length in (('deviceId', 52),
                                ('_ntes_nuid', 32), ('NMTID', 32)):
                if _valid_hex(saved.get(key), length):
                    _identity[key] = saved[key]
                else:
                    _identity[key] = fresh[key]
                    repaired = True
            if not repaired:
                return _identity
    except (OSError, ValueError):
        pass
    if _identity is None:
        _identity = _new_identity()
    try:
        _persist_identity(path)
    except OSError:
        # Unwritable state dir: keep the in-process identity, but
        # say so -- a fresh device per restart trips QR risk checks.
        log.warning('netease device identity not persisted; '
                    'next restart mints a new device', exc_info=True)
    return _identity


def chain_id():
    """QR login chain id, same shape public implementations append."""
    return f"v1_{identity()['deviceId']}_web_login_{int(time.time() * 1000)}"


def encrypt(path, payload):
    text = json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
    md5 = hashlib.md5(f'nobody{path}use{text}md5forencrypt'.encode()).hexdigest()
    blob = f'{path}-36cd479b6b5-{text}-36cd479b6b5-{md5}'.encode()
    return AES.new(KEY, AES.MODE_ECB).encrypt(pad(blob, 16)).hex().upper()


_COOKIE_NAME = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+\Z")


def _safe_cookie_value(value):
    # A value carrying ';' or controls injects extra cookie
    # fields into the profile header (measured: MUSIC_U
    # 'a; os=evil' rode through verbatim).
    return isinstance(value, str) and value \
        and len(value) <= 8192 and all(
        ch not in ';\r\n' and ord(ch) > 0x20 and ord(ch) != 0x7f
        for ch in value)


def header(cookies, csrf=None):
    if not isinstance(cookies, dict):
        cookies = {}
    now = int(time.time())
    ident = identity()
    h = {'os': 'pc', 'appver': APPVER,
         'osver': 'Microsoft-Windows-10-Professional-build-19045-64bit',
         'deviceId': ident['deviceId'], 'sDeviceId': ident['deviceId'],
         'versioncode': '140', 'mobilename': '', 'buildver': str(now),
         'resolution': '1920x1080', 'channel': 'netease',
         'requestId': f'{now * 1000}_{random.randrange(10000):04d}',
         '__csrf': (csrf if _safe_cookie_value(csrf)
                    else cookies.get('__csrf', '')
                    if _safe_cookie_value(cookies.get('__csrf'))
                    else '')}
    for k in ('MUSIC_U', 'NMTID'):
        if _safe_cookie_value(cookies.get(k)):
            h[k] = cookies[k]
    if 'NMTID' not in h:
        h['NMTID'] = ident['NMTID']
    return h


def _profile_cookies(cookies):
    """Cookie header fields a real desktop client sends on every request."""
    if not isinstance(cookies, dict):
        cookies = {}
    ident = identity()
    merged = dict(cookies)
    merged.update({
        'os': 'pc', 'appver': APPVER,
        'osver': 'Microsoft-Windows-10-Professional-build-19045-64bit',
        'deviceId': ident['deviceId'], 'sDeviceId': ident['deviceId'],
        'versioncode': '140', 'channel': 'netease',
        '_ntes_nuid': (cookies.get('_ntes_nuid')
                       if _safe_cookie_value(
                           cookies.get('_ntes_nuid'))
                       else ident['_ntes_nuid']),
        'NMTID': (cookies.get('NMTID')
                  if _safe_cookie_value(cookies.get('NMTID'))
                  else ident['NMTID']),
    })
    # Names join the same header: "x; evil=1" as a name
    # injected just as surely as a bad value (measured).
    return '; '.join(f'{k}={v}' for k, v in merged.items()
                     if isinstance(k, str) and len(k) <= 128
                     and _COOKIE_NAME.match(k)
                     and _safe_cookie_value(v))


async def post(client, path, payload=None):
    from http.cookies import SimpleCookie
    url = f'https://interface.music.163.com/eapi{path}'
    # Use only cookies the HTTP client selects for this host, path and time.
    # A flattened jar can contain conflicting names from unrelated paths.
    scoped = SimpleCookie(client.build_request('POST', url).headers.get('cookie', ''))
    cookies = {key: item.value for key, item in scoped.items()}
    body = dict(payload or {})
    body['header'] = header(cookies)
    body['e_r'] = False
    headers = {'User-Agent': UA, 'Referer': 'https://music.163.com',
               'Content-Type': 'application/x-www-form-urlencoded',
               'Cookie': _profile_cookies(cookies)}
    r = await client.post(url, data={'params': encrypt('/api' + path, body)}, headers=headers)
    r.raise_for_status()
    result = r.json()
    if not isinstance(result, dict):
        raise ValueError('invalid platform response')
    return result
