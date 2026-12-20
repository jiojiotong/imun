from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import secrets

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


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, _ITERATIONS)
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
        digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, rounds)
        return hmac.compare_digest(digest.hex(), digest_hex.lower())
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
