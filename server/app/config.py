import logging
import os
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(case_sensitive=False, extra='ignore')
    database_url: str = 'sqlite:////data/imun.db'
    jwt_secret: SecretStr = SecretStr('')
    jwt_issuer: str = 'imun-server'
    access_token_minutes: int = Field(default=60 * 24 * 14, ge=1, le=525600)
    # Absolute cap on a login chain: sliding refresh may renew the
    # 14-day token, but never past this many days from the original
    # login; after that the user must sign in again.
    refresh_absolute_days: int = Field(default=90, ge=1, le=3650)
    # Request-body caps enforced by middleware before parsing: ordinary
    # JSON vs the admin endpoints that carry a whole LX script. The
    # script envelope must hold a 5 MB script JSON-escaped: non-ASCII
    # characters expand to \uXXXX (2x their UTF-8 bytes) and quotes /
    # newlines double, so the old 6 MB cap 413'd legitimate near-cap
    # scripts. 16 MB covers the realistic worst case; the 5 MB script
    # cap itself is still enforced after parsing. Upper bounds on
    # every knob: a typo'd env value (extra zeros) used to silently
    # disable the protection it was meant to tune.
    body_limit_bytes: int = Field(default=64 * 1024, ge=1024,
                                  le=1024 * 1024)
    script_body_limit_bytes: int = Field(default=16 * 1024 * 1024,
                                         ge=1024, le=64 * 1024 * 1024)
    # Without an Idempotency-Key, a same-title playlist create inside
    # this window is treated as a double-submit retry.
    playlist_dedupe_seconds: int = Field(default=10, ge=0, le=3600)
    request_timeout_seconds: float = Field(default=6.0, gt=0, le=30)
    register_enabled: bool = True
    max_favorites_per_user: int = Field(default=10000, ge=1, le=1000000)
    max_playlists_per_user: int = Field(default=1000, ge=1, le=100000)
    # The reorder endpoint validates against this same cap (and its
    # body limit scales with it), so the two cannot drift apart.
    max_songs_per_playlist: int = Field(default=10000, ge=1, le=50000)
    catalog_max_limit: int = Field(default=100, ge=1, le=100)
    # Song file cache: local disk first, NAS archive behind it. The
    # container mounts host /opt/imun/cache and /mnt/nas-music at
    # these same paths; env SONG_CACHE_DIR / SONG_CACHE_NAS_DIR /
    # SONG_CACHE_MAX_BYTES / PUBLIC_BASE_URL override.
    song_cache_dir: str = '/opt/imun/cache'
    song_cache_nas_dir: str = '/mnt/nas-music/imun-cache'
    song_cache_max_bytes: int = Field(default=20 * 1024 ** 3, ge=0,
                                      le=10 * 1024 ** 4)
    public_base_url: str = 'https://api.anyther.top/imun'

    @property
    def database_is_sqlite(self) -> bool:
        return self.database_url.startswith('sqlite')

    def validate_runtime(self) -> None:
        secret = self.jwt_secret.get_secret_value()
        # 32 spaces passed the length check; surrounding
        # whitespace usually means a quoting accident in the
        # env file, and the trimmed value is what another
        # tool would compute signatures with.
        if len(secret) < 32 or secret != secret.strip() \
                or len(set(secret)) < 8:
            raise RuntimeError('Set JWT_SECRET to a random value of at least 32 characters')
        if not self.jwt_issuer.strip():
            raise RuntimeError('Set JWT_ISSUER to a non-empty value')
        # A malformed public base URL used to boot green (healthz
        # ok) while every signed cache URL it minted was broken:
        # playback failed only on the phone. Fail loud at startup
        # instead; query/fragment/whitespace can never be part of
        # a base the cache path is appended to.
        base = urlsplit(self.public_base_url)
        try:
            port = base.port
        except ValueError:
            port = -1
        if (base.scheme not in ('http', 'https') or not base.hostname
                or base.query or base.fragment or port == -1
                or base.username or base.password
                or '\\' in self.public_base_url
                # Dot segments normalize away in the client,
                # so signed cache URLs minted under
                # /a/../b landed on /b and 404ed on the phone
                # while healthz stayed green.
                or any(seg in ('.', '..')
                       for seg in base.path.split('/'))
                or any(ch.isspace() or ord(ch) < 0x20
                       or ord(ch) == 0x7f
                       for ch in self.public_base_url)):
            raise RuntimeError(
                'Set PUBLIC_BASE_URL to an http(s) base URL '
                'without query or fragment')
        scheme = self.database_url.split(':', 1)[0].lower()
        if scheme not in ('sqlite', 'postgresql', 'postgresql+psycopg'):
            raise RuntimeError(
                'Set DATABASE_URL to a sqlite or postgresql URL')
        # An empty cache dir is Path('') == '.', so health/
        # identity/cache files silently landed in the process cwd
        # (/app in the container) instead of the mounted cache.
        # The NAS dir alone may be empty: that is the documented
        # "no archive" configuration song_cache/admin already
        # handle, and rejecting it here made local-only operation
        # unbootable instead of merely unarchived.
        if not self.song_cache_dir.strip() \
                or not Path(self.song_cache_dir).is_absolute():
            raise RuntimeError(
                'Set SONG_CACHE_DIR to an absolute path')
        if self.song_cache_nas_dir.strip() \
                and not Path(self.song_cache_nas_dir).is_absolute():
            raise RuntimeError(
                'Set SONG_CACHE_NAS_DIR to an absolute path '
                '(or empty for no NAS archive)')


def secret_value(value: SecretStr) -> str:
    return value.get_secret_value()


settings = Settings()
# App logs were invisible in production: nothing configured logging,
# so root stayed at WARNING and every log.info (prefetch accepted,
# identity search outcome) was silently dropped. Configure once here
# (config is imported by every entry point) so docker logs show them.
_LOG_LEVEL = os.getenv('LOG_LEVEL', 'INFO').strip().upper()
logging.basicConfig(
    level=getattr(logging, _LOG_LEVEL, logging.INFO)
    if _LOG_LEVEL in ('DEBUG', 'INFO', 'WARNING', 'ERROR',
                      'CRITICAL') else logging.INFO,
    format='%(asctime)s %(levelname)s %(name)s %(message)s')
if _LOG_LEVEL not in ('DEBUG', 'INFO', 'WARNING', 'ERROR',
                      'CRITICAL'):
    logging.getLogger('imun.config').warning(
        'LOG_LEVEL=%r not recognised; using INFO', _LOG_LEVEL)
logging.getLogger('httpx').setLevel(logging.WARNING)
