"""NetEase eapi transport with one consistent, persistent PC device profile.

The QR login risk check on the phone sees the requesting device profile:
an empty deviceId, an iPhone UA paired with a Windows PC encrypted header,
and no profile cookies reads as an abnormal device and the scan is blocked.
Keep every field describing the same desktop client, and reuse one stable
device identity across restarts (stored next to the saved credentials).
"""
import hashlib, json, logging, os, random, secrets, time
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


def _identity_path():
    return Path(os.environ.get('NETEASE_DEVICE_PATH', '/data/platforms/netease-device.json'))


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
    global _identity
    if _identity is not None:
        return _identity
    path = _identity_path()
    try:
        saved = json.loads(path.read_text())
        if isinstance(saved, dict) and len(str(saved.get('deviceId', ''))) == 52:
            _identity = {k: str(saved.get(k) or _new_identity()[k])
                         for k in ('deviceId', '_ntes_nuid', 'NMTID')}
            return _identity
    except (OSError, ValueError):
        pass
    _identity = _new_identity()
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = path.with_name(path.name + '.tmp')
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w') as f:
            json.dump(_identity, f)
        os.replace(tmp, path)
        os.chmod(path, 0o600)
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


def header(cookies, csrf=None):
    now = int(time.time())
    ident = identity()
    h = {'os': 'pc', 'appver': APPVER,
         'osver': 'Microsoft-Windows-10-Professional-build-19045-64bit',
         'deviceId': ident['deviceId'], 'sDeviceId': ident['deviceId'],
         'versioncode': '140', 'mobilename': '', 'buildver': str(now),
         'resolution': '1920x1080', 'channel': 'netease',
         'requestId': f'{now * 1000}_{random.randrange(10000):04d}',
         '__csrf': csrf if csrf is not None else cookies.get('__csrf', '')}
    for k in ('MUSIC_U', 'NMTID'):
        if cookies.get(k):
            h[k] = cookies[k]
    if 'NMTID' not in h:
        h['NMTID'] = ident['NMTID']
    return h


def _profile_cookies(cookies):
    """Cookie header fields a real desktop client sends on every request."""
    ident = identity()
    merged = dict(cookies)
    merged.update({
        'os': 'pc', 'appver': APPVER,
        'osver': 'Microsoft-Windows-10-Professional-build-19045-64bit',
        'deviceId': ident['deviceId'], 'sDeviceId': ident['deviceId'],
        'versioncode': '140', 'channel': 'netease',
        '_ntes_nuid': cookies.get('_ntes_nuid') or ident['_ntes_nuid'],
        'NMTID': cookies.get('NMTID') or ident['NMTID'],
    })
    return '; '.join(f'{k}={v}' for k, v in merged.items() if v)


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
