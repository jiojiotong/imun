from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import secrets
import unicodedata

import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from .config import secret_value, settings
from .db import User, db_session
from .ops import Revocation
from sqlalchemy.orm import object_session

bearer = HTTPBearer(auto_error=False)
_ITERATIONS = 600_000


def _normalized(value: str) -> str:
    return unicodedata.normalize("NFC", value)


# Invisible format characters at a password edge are the
# whitespace-edge trap in another spelling: the user copies a
# password with a leading zero-width space / BOM / bidi mark,
# registers happily, then types it back without the invisible
# character and can never sign in. New-password surfaces reject
# these edges exactly like leading/trailing whitespace; login
# stays lenient so accounts created before the rule still work.
_INVISIBLE_EDGE = frozenset(
    "\u00ad\u061c\u180e\u200b\u200c\u200d\u200e\u200f"
    "\u202a\u202b\u202c\u202d\u202e\u2060\u2061\u2062\u2063"
    "\u2064\u2066\u2067\u2068\u2069\ufeff\ufe0f")


def password_has_invisible_edge(value: str) -> bool:
    return bool(value) and (value[0] in _INVISIBLE_EDGE
                            or value[-1] in _INVISIBLE_EDGE)


def same_password(first: str, second: str) -> bool:
    """Equality the way hashing sees it: composed and decomposed
    spellings of the same accented password are one password, so
    "change to the same password" checks must not let the other
    spelling through as a different one."""
    return _normalized(first) == _normalized(second)


def hash_password(password: str) -> str:
    # NFC first: the same accented password typed on two devices
    # can arrive composed (\u00e9) from one keyboard and decomposed
    # (e + combining acute) from another; hashing the raw bytes
    # made the second device's correct password a 401 forever.
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", _normalized(password).encode(), salt, _ITERATIONS)
    return f"pbkdf2_sha256${_ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        scheme, rounds, salt_hex, digest_hex = encoded.split("$", 3)
        if scheme != "pbkdf2_sha256":
            return False
        # The stored hash is data, not authority: a corrupt or
        # hand-edited rounds value (10**12) made one login attempt
        # burn CPU effectively forever, and oversized salt/digest
        # hex rode along. Bound all three to what hash_password
        # can legitimately have written (with headroom to raise
        # _ITERATIONS later).
        rounds = int(rounds)
        if not 1 <= rounds <= 2_000_000:
            return False
        salt = bytes.fromhex(salt_hex)
        if not 8 <= len(salt) <= 64 or not 32 <= len(digest_hex) <= 128:
            return False
        # Candidates: NFC (what hash_password writes now), the raw
        # spelling, and NFD. A hash stored before normalization
        # may be of any of them (a mixed composed/decomposed
        # password hashes to neither pure form), and every
        # spelling of the same password must still get in. ASCII
        # passwords collapse to one candidate, so the common path
        # pays one pbkdf2 exactly as before.
        candidates = dict.fromkeys((
            _normalized(password), password,
            unicodedata.normalize("NFD", password)))
        for candidate in candidates:
            digest = hashlib.pbkdf2_hmac(
                "sha256", candidate.encode(), salt, rounds)
            if hmac.compare_digest(digest.hex(), digest_hex.lower()):
                return True
        return False
    except (TypeError, ValueError):
        return False


def account_binding(user: User) -> str:
    secret = secret_value(settings.jwt_secret).encode()
    db = object_session(user)
    changed = db.get(Revocation, user.id) if db else None
    stamp = f'{user.id}:{user.password_hash}'
    if changed:
        stamp += ':' + changed.changed
    return hmac.new(secret, stamp.encode(), hashlib.sha256).hexdigest()


def issue_token(user: User) -> str:
    secret = secret_value(settings.jwt_secret)
    if len(secret) < 32:
        raise RuntimeError("JWT_SECRET must be configured with at least 32 characters")
    now = datetime.now(timezone.utc)
    claims = {
        "sub": str(user.id), "iss": settings.jwt_issuer, "iat": now,
        "account": account_binding(user),
        # Unique per issuance: without a jti, two logins inside one
        # second minted the identical JWT string, so logging out one
        # device revoked the other too -- and the other device's
        # re-login resurrected the shared string. Verification does
        # not require jti, so tokens issued before this change stay
        # valid until they expire or refresh into a jti token.
        "jti": secrets.token_hex(16),
        "exp": now + timedelta(minutes=settings.access_token_minutes),
    }
    return jwt.encode(claims, secret, algorithm="HS256")


def current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    db: Session = Depends(db_session),
) -> User:
    secret = secret_value(settings.jwt_secret)
    if credentials is None or len(secret) < 32:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="登录 imun 账号后继续")
    try:
        claims = jwt.decode(credentials.credentials, secret, algorithms=["HS256"], issuer=settings.jwt_issuer, options={"require": ["exp", "iat", "sub", "iss"]})
        # Strict decimal subject: int() alone accepted True,
        # 1.9 and " 1 " spellings no issuer here produces.
        if not isinstance(claims["sub"], str) \
                or not claims["sub"].isdigit():
            raise ValueError("bad subject")
        user_id = int(claims["sub"])
    except (jwt.PyJWTError, KeyError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="imun 登录已失效") from exc
    user = db.get(User, user_id)
    # Bytes comparison: compare_digest(str, str) raises TypeError
    # on a non-ASCII claim instead of simply not matching.
    if (user is None or not user.is_active
            or not hmac.compare_digest(
                str(claims.get('account', '')).encode(
                    'utf-8', 'surrogatepass'),
                account_binding(user).encode())):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="账号不可用")
    return user


def optional_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    db: Session = Depends(db_session),
) -> User | None:
    """Logged-in user or None, never 401: catalog browsing stays
    open to anonymous clients, but refresh=true (which bypasses
    the cache and hits the upstream) only takes effect for a
    logged-in user -- anonymous refresh was a free upstream
    hammer anyone could drive per key every 30s."""
    if credentials is None:
        return None
    try:
        return current_user(credentials, db)
    except HTTPException:
        return None


def verified_subject(token: str) -> int | None:
    """User id of a genuinely issued token, ignoring expiry.

    Logout uses this so repeating a logout (token already revoked,
    or expired since) is idempotent instead of 401ing: the caller
    proves possession of a real token, and revoking its chain again
    is a no-op. A forged or garbled token returns None."""
    secret = secret_value(settings.jwt_secret)
    if not token or len(secret) < 32:
        return None
    try:
        claims = jwt.decode(
            token, secret, algorithms=["HS256"],
            issuer=settings.jwt_issuer,
            options={"require": ["exp", "iat", "sub", "iss"],
                     "verify_exp": False})
        if not isinstance(claims["sub"], str) \
                or not claims["sub"].isdigit():
            return None
        return int(claims["sub"])
    except (jwt.PyJWTError, KeyError, TypeError, ValueError):
        return None
