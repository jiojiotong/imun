import hashlib
import hmac
import logging
import secrets
import threading
import time
from pathlib import Path
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from sqlalchemy import delete, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from .db import db_session
from .ops import AdminSession, Operator, event
from .security import (hash_password, password_has_invisible_edge,
                       same_password, verify_password)

log = logging.getLogger('imun.admin_auth')
router = APIRouter(prefix='/admin')
ASSETS = Path(__file__).parent / 'web'
COOKIE = 'imun_admin_session'
TTL = 8*3600

# Serializes operator password transitions with session issuance:
# verification/hashing stay outside, the recheck-and-commit runs
# inside. Without it two concurrent password changes both
# returned ok while only the last password survived (the first
# admin's new password was dead on arrival), and a login that
# verified the old password could mint its session after a
# change had deleted every session, surviving the change.
_ADMIN_WRITE_LOCK = threading.RLock()


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def write_request(request: Request):
    if request.method == 'GET':
        return
    if request.headers.get('x-imun-console') != '1' or request.headers.get('content-type','').split(';')[0].strip().lower() != 'application/json':
        raise HTTPException(403, '请在管理页面提交')
    if request.headers.get('sec-fetch-site') == 'cross-site':
        raise HTTPException(403, '请在管理页面提交')
    origin = request.headers.get('origin')
    # Scheme from the request itself (proxy headers make it
    # https in production): hardcoding https refused every
    # write from a plain-http local deployment, whose Origin
    # is honestly http://localhost. Compare parsed origins:
    # an explicit default port (https://host:443) is the
    # same origin the browser sent, not a mismatch.
    if origin:
        from urllib.parse import urlsplit
        try:
            parsed = urlsplit(origin)
            origin_port = parsed.port
        except ValueError:
            raise HTTPException(403, '请求来源不匹配')
        host = request.headers.get('host', '')
        if host.startswith('[') and ']' in host:
            host_name = host[1:host.index(']')]
            rest = host[host.index(']') + 1:]
            # "[::1]:abc" crashed int() into a 500 and
            # "[::1]junk" sailed through as host ::1; anything
            # after the bracket that is not :digits is a
            # malformed Host, not a same-origin write.
            if rest and not (rest.startswith(':')
                             and rest[1:].isdigit()):
                raise HTTPException(403, '请求来源不匹配')
            host_port = rest[1:] if rest.startswith(':') else ''
        else:
            host_name, _, host_port = host.rpartition(':')
            if not host_port.isdigit():
                host_name, host_port = host, ''
        scheme = request.url.scheme
        default_port = 443 if scheme == 'https' else 80
        if (parsed.scheme != scheme
                or (parsed.hostname or '') != host_name.lower()
                or (origin_port or default_port)
                != (int(host_port) if host_port else default_port)
                or parsed.path not in ('', '/')
                or parsed.query or parsed.fragment
                or parsed.username or parsed.password):
            raise HTTPException(403, '请求来源不匹配')


def admin_only(request: Request, response: Response, db: Session = Depends(db_session)):
    write_request(request)
    # A session row alone is not authority: if the operator was
    # cleared for re-activation (or never initialized), a leftover
    # session from the previous operator must not keep full admin
    # access while the console shows the activation screen.
    operator = db.get(Operator, 1)
    if not operator or not operator.password_hash:
        raise HTTPException(401, '请登录管理员账号')
    token = request.cookies.get(COOKIE,'')
    record = db.get(AdminSession, digest(token)) if token else None
    if not record or record.expires <= time.time():
        raise HTTPException(401, '请登录管理员账号')
    # The password-change route replaces this session outright;
    # renewing first emitted two Set-Cookie headers for the same
    # cookie (the doomed old token, then the new one) and left
    # which session the browser kept to header order. A failed
    # change simply renews on the next request instead.
    if record.expires - time.time() < TTL // 2 \
            and not request.scope.get('path', '').endswith(
                '/admin/api/password'):
        # Sliding renewal: an admin mid-probe at the 8h mark used
        # to be bounced to login and lose the run. Extend the row
        # and re-issue the cookie (its max-age would otherwise
        # drop it at the original deadline regardless). The update
        # is atomic and conditional: mutating the ORM row and
        # committing used to 500 (StaleDataError) when a concurrent
        # logout/password change deleted the row first, and two
        # renewals raced the same write.
        now = int(time.time())
        renewed = db.execute(
            update(AdminSession)
            .where(AdminSession.digest == record.digest,
                   AdminSession.expires > now,
                   AdminSession.expires < now + TTL // 2)
            .values(expires=now + TTL),
            execution_options={'synchronize_session': False}).rowcount
        db.commit()
        if not renewed:
            # Either another request already renewed it (fine) or
            # the session is gone (logout / password change).
            fresh = db.get(AdminSession, record.digest,
                           populate_existing=True)
            if not fresh or fresh.expires <= time.time():
                raise HTTPException(401, '请登录管理员账号')
            record = fresh
        else:
            record.expires = now + TTL
        response.set_cookie(COOKIE, token, max_age=TTL, path=cookie_path(request),
                            httponly=True, secure=cookie_secure(request),
                            samesite='strict')
    return record


def cookie_secure(request):
    # Secure cookies are accepted on http://localhost (a
    # secure context) but silently dropped on a plain-http
    # LAN address, where write_request otherwise supports
    # the deployment: login there could never stick.
    if request.url.scheme == 'https':
        return True
    host = request.headers.get('host', '').strip().lower()
    if host.startswith('[') and ']' in host:
        # [::1] with or without a port: rsplit(':', 1) left a
        # bare '[' / '[::', so the cookie lost Secure on exactly
        # the loopback address that could have kept it.
        host = host[1:host.index(']')]
    else:
        name, _, port = host.rpartition(':')
        if port.isdigit():
            host = name
    return host in ('localhost', '127.0.0.1', '::1')


def cookie_path(request):
    return request.scope.get('root_path','').rstrip('/') + '/admin/'


def sign_in(request, response, db, action):
    now = int(time.time())
    token = secrets.token_urlsafe(36)
    db.execute(delete(AdminSession).where(AdminSession.expires <= now))
    previous = request.cookies.get(COOKIE)
    if previous:
        db.execute(delete(AdminSession).where(AdminSession.digest == digest(previous)))
    db.add(AdminSession(digest=digest(token),expires=now+TTL))
    event(db,action)
    db.commit()
    response.set_cookie(COOKIE, token, max_age=TTL, path=cookie_path(request),
                        httponly=True, secure=cookie_secure(request), samesite='strict')
    return {'ok':True}


class AdminCredentials(BaseModel):
    model_config = ConfigDict(extra='forbid')
    # New/changed admin passwords: at least 10, up to 128. The old
    # 6-12 window both allowed a 6-character console password and
    # forbade a long passphrase. Login still accepts the existing
    # password whatever its length (see Login), so this only bites
    # at activation / password change.
    password: SecretStr = Field(min_length=10, max_length=128)


class Login(BaseModel):
    model_config = ConfigDict(extra='forbid')
    # Existing installations may have longer (or shorter, from
    # before the minimum) passwords: login must accept whatever
    # is stored, up to the user-password cap, or the operator is
    # locked out by validation before verification even runs.
    password: SecretStr = Field(min_length=1, max_length=256)


class Activation(AdminCredentials):
    code: SecretStr = Field(min_length=12,max_length=128)


class Change(AdminCredentials):
    current: SecretStr = Field(min_length=1,max_length=256)


@router.get('/')
def page():
    return FileResponse(ASSETS/'index.html',media_type='text/html')


@router.get('/app.js')
def script():
    return FileResponse(ASSETS/'app.js',media_type='text/javascript')


@router.get('/probe.js')
def probe_script():
    return FileResponse(ASSETS/'probe.js',media_type='text/javascript')


@router.get('/probe-worker.js')
def probe_worker_script():
    # Same-origin worker so this response carries its own CSP (set in
    # main.controls): eval allowed for the untrusted LX script, everything
    # else sealed. A Blob worker would inherit the admin page CSP instead
    # and eval would be refused.
    return FileResponse(ASSETS/'probe-worker.js',media_type='text/javascript')


@router.get('/screen.css')
def style():
    return FileResponse(ASSETS/'screen.css',media_type='text/css')


@router.get('/api/session')
def status(request: Request,db: Session = Depends(db_session)):
    operator = db.get(Operator,1)
    token = request.cookies.get(COOKIE,'')
    record = db.get(AdminSession,digest(token)) if token else None
    initialized = bool(operator and operator.password_hash)
    return {'initialized': initialized,
            'authenticated': bool(initialized and record
                                  and record.expires>time.time())}


@router.post('/api/activate', dependencies=[Depends(write_request)])
def activate(values: Activation,request: Request,response: Response,db: Session=Depends(db_session)):
    code = digest(values.code.get_secret_value().strip())
    op = db.get(Operator,1)
    if not op or op.password_hash or not hmac.compare_digest(code,op.activation_digest) or op.valid_until < time.time():
        log.warning('admin activation rejected client=%s',
                    request.client.host if request.client else 'unknown')
        raise HTTPException(403,'激活码无效或已过期')
    password = values.password.get_secret_value()
    if password != password.strip() or password_has_invisible_edge(password) or not 10 <= len(password) <= 128 or same_password(password, values.code.get_secret_value().strip()):
        raise HTTPException(422,'管理员密码须为 10 到 128 位、不要带首尾空格或不可见字符，且不能与激活码相同')
    saved = hash_password(password)
    count = db.execute(update(Operator).where(Operator.id==1,Operator.password_hash=='',
                       Operator.activation_digest==code, Operator.valid_until>=int(time.time()))
                       .values(password_hash=saved,activation_digest='',valid_until=0)).rowcount
    if not count:
        raise HTTPException(409,'初始化状态已变化，请刷新')
    # Activation starts a new operator era: sessions minted for a
    # previous operator (left behind when the password hash was
    # cleared for re-activation) die here, like a password change
    # kills them, instead of riding along under the new password.
    db.execute(delete(AdminSession))
    return sign_in(request,response,db,'管理员已激活')


@router.post('/api/login', dependencies=[Depends(write_request)])
def login(values: Login,request: Request,response: Response,db: Session=Depends(db_session)):
    op = db.get(Operator,1)
    snapshot = op.password_hash if op else ''
    if not snapshot or not verify_password(values.password.get_secret_value(),snapshot):
        log.warning('admin login failed client=%s',
                    request.client.host if request.client else 'unknown')
        raise HTTPException(401,'管理员密码不正确')
    with _ADMIN_WRITE_LOCK:
        fresh = db.get(Operator,1,populate_existing=True)
        if not fresh or fresh.password_hash != snapshot:
            # Password changed while pbkdf2 ran: this login
            # verified the old password and must not mint a
            # session that survives the change.
            raise HTTPException(401,'管理员密码不正确')
        log.info('admin login ok client=%s',
                 request.client.host if request.client else 'unknown')
        return sign_in(request,response,db,'管理员登录')


@router.post('/api/password',dependencies=[Depends(admin_only)])
def change(values: Change,request: Request,response: Response,db: Session=Depends(db_session)):
    op = db.get(Operator,1)
    snapshot = op.password_hash if op else ''
    if not snapshot or not verify_password(values.current.get_secret_value(),snapshot):
        log.warning('admin password change rejected: bad current client=%s',
                    request.client.host if request.client else 'unknown')
        raise HTTPException(403,'原密码不正确')
    if values.password.get_secret_value() != values.password.get_secret_value().strip() or password_has_invisible_edge(values.password.get_secret_value()) or not 10 <= len(values.password.get_secret_value()) <= 128 or same_password(values.password.get_secret_value(), values.current.get_secret_value()):
        raise HTTPException(422,'新密码须为 10 到 128 位、不要带首尾空格或不可见字符且须与原密码不同')
    new_hash = hash_password(values.password.get_secret_value())
    with _ADMIN_WRITE_LOCK:
        fresh = db.get(Operator,1,populate_existing=True)
        if not fresh or fresh.password_hash != snapshot:
            # Another window changed it first: that password is
            # the live one, and this caller must hear so instead
            # of an ok for a password that no longer works.
            raise HTTPException(403,'原密码不正确')
        fresh.password_hash = new_hash
        db.execute(delete(AdminSession))
        return sign_in(request,response,db,'更改管理员密码，已注销其他设备')


@router.post('/api/logout')
def logout(request: Request,response: Response,db:Session=Depends(db_session)):
    # Idempotent: repeating a logout (lost response, second tab,
    # already-expired session) answers ok and clears the cookie
    # instead of 401ing through admin_only. The write-request
    # (CSRF) checks still apply.
    write_request(request)
    token = request.cookies.get(COOKIE,'')
    record = db.get(AdminSession, digest(token)) if token else None
    if record is not None:
        db.delete(record)
        event(db,'管理员退出')
        db.commit()
    response.delete_cookie(COOKIE,path=cookie_path(request),secure=cookie_secure(request),httponly=True,samesite='strict')
    return {'ok':True}
