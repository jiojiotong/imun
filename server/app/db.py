from collections.abc import Generator
from datetime import datetime

from sqlalchemy import ForeignKey, Boolean, DateTime, Integer, LargeBinary, String, Text, UniqueConstraint, create_engine, event, inspect, text
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, deferred, mapped_column, sessionmaker

from .config import settings


connect_args = {"check_same_thread": False} if settings.database_is_sqlite else {}
engine = create_engine(settings.database_url, connect_args=connect_args, pool_pre_ping=True)

if settings.database_is_sqlite:
    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_connection, _record):
        # WAL: readers (auth check on every request, catalog index)
        # no longer queue behind a writer (playback log, index store)
        # and vice versa. busy_timeout is explicit instead of the
        # driver default so a contended write waits a bounded spell
        # in its thread instead of erroring or hanging unbounded.
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA busy_timeout=5000")
            cursor.execute("PRAGMA synchronous=NORMAL")
            # FK enforcement is per-connection in SQLite and off by
            # default: without this the ondelete=CASCADE declarations
            # below were decoration and orphans could be written.
            cursor.execute("PRAGMA foreign_keys=ON")
        finally:
            cursor.close()
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String(320), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(512))
    # Profile shown on the client's library page. Empty name means
    # "fall back to the email prefix" (accounts from before names
    # existed); avatar bytes live in the row (client downsizes to a
    # small JPEG) so backups carry them with the account. Deferred:
    # auth loads the user row on every request and must not drag
    # the image along.
    display_name: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    avatar_data: Mapped[bytes | None] = deferred(mapped_column(LargeBinary, nullable=True, default=None))
    avatar_content_type: Mapped[str] = mapped_column(String(32), default="", nullable=False)
    avatar_version: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)


class Favorite(Base):
    __tablename__ = "favorites"
    __table_args__ = (UniqueConstraint("user_id", "provider", "kind", "remote_id", name="uq_favorite_key"),
                      {"sqlite_autoincrement": True})

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(32), index=True)
    provider: Mapped[str] = mapped_column(String(32), index=True)
    remote_id: Mapped[str] = mapped_column(String(256), index=True)
    title: Mapped[str] = mapped_column(String(512))
    subtitle: Mapped[str] = mapped_column(String(1024), default="")
    cover_url: Mapped[str] = mapped_column(Text, default="")
    payload: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)


class Playlist(Base):
    __tablename__ = "playlists"
    __table_args__ = {"sqlite_autoincrement": True}

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(512))
    # NULL on rows created before this column existed (migration
    # below); the same-title double-submit dedupe only trusts rows
    # that carry a real creation time.
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime, default=datetime.utcnow, nullable=True)


class PlaylistIdempotency(Base):
    """One row per (user, Idempotency-Key) playlist create.

    A retry carrying the same key returns the playlist the first
    attempt created instead of a duplicate. The fingerprint binds the
    key to its original request shape; reusing the key for a different
    title/song is a 409, not a silent replay of the wrong playlist.
    Deleting the playlist cascades the key away, so a later create
    with the same key starts fresh.
    """

    __tablename__ = "playlist_idempotency"

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    playlist_id: Mapped[int] = mapped_column(
        ForeignKey("playlists.id", ondelete="CASCADE"), index=True)
    fingerprint: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, nullable=False)


class PlaylistSong(Base):
    __tablename__ = "playlist_songs"
    __table_args__ = (UniqueConstraint("playlist_id", "provider", "remote_id", name="uq_playlist_song"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    playlist_id: Mapped[int] = mapped_column(ForeignKey("playlists.id", ondelete="CASCADE"), index=True)
    provider: Mapped[str] = mapped_column(String(32))
    remote_id: Mapped[str] = mapped_column(String(256))
    payload: Mapped[str] = mapped_column(Text)
    # User order within the playlist. Legacy rows migrate to 0 and
    # keep insertion order via the id tiebreak; new rows append at
    # max(position)+1 and an explicit reorder rewrites 0..n-1.
    # Deliberately unindexed: on old databases this column only
    # appears via the init_db migration below.
    position: Mapped[int] = mapped_column(Integer, default=0, nullable=False)


class AudioSource(Base):
    """Admin-managed LX script, synced to logged-in clients for playback.

    sqlite_autoincrement keeps ids from being reused after deletion, so a
    client's managedID can never silently point at a different source.
    """

    __tablename__ = "audio_sources"
    __table_args__ = {"sqlite_autoincrement": True}

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    script: Mapped[str] = mapped_column(Text)
    version: Mapped[str] = mapped_column(String(64), default="")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    source_url: Mapped[str] = mapped_column(Text, default="")
    # Declared LX capabilities as JSON text ({platform: {actions, qualitys}}),
    # captured by the admin probe sandbox at import/re-probe time. NULL means
    # unknown (never probed, forced import, or script edited since probing).
    # Deliberately unindexed: on old databases this column only appears via
    # the init_db migration below, after create_all has already run.
    capabilities: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow,
                                                 onupdate=datetime.utcnow, nullable=False)


class PlaybackLog(Base):
    """One client-reported playback attempt through one music source.

    Playback resolution runs on-device (LX runtime), so the server only
    learns which source served or failed a song from these reports.
    Deliberately no URL/token/script columns: a report can never carry
    a playable address. Pruned on write (see playback_logs.prune).
    """

    __tablename__ = "playback_logs"
    __table_args__ = {"sqlite_autoincrement": True}

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(512))
    artist: Mapped[str] = mapped_column(String(512), default="")
    # LX platform code the source was asked on (wy/tx/kg/kw/mg/qs).
    platform: Mapped[str] = mapped_column(String(32), default="")
    source_name: Mapped[str] = mapped_column(String(200), index=True)
    # audio_sources.id when the script is server-managed; NULL otherwise.
    # No FK: logs must survive the source being deleted.
    source_managed_id: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    result: Mapped[str] = mapped_column(String(8))  # success | fail
    reason: Mapped[str] = mapped_column(String(200), default="")
    quality: Mapped[str] = mapped_column(String(32), default="")
    # Attempt wall time (wave delay excluded) and whole-song resolve time;
    # NULL from older clients. Added by init_db migration on old DBs.
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    resolve_ms: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow,
                                                 nullable=False, index=True)


def _add_column(bind, table, column, ddl):
    columns = {c["name"] for c in inspect(bind).get_columns(table)}
    if column not in columns:
        if bind.dialect.name != "sqlite":
            # DATETIME/BLOB are SQLite spellings; Postgres
            # (a supported DATABASE_URL) rejects both, so the
            # profile/playlist migrations crashed boot there.
            ddl = ddl.replace("DATETIME", "TIMESTAMP") \
                     .replace("BLOB", "BYTEA")
        with bind.begin() as connection:
            connection.execute(text(f"ALTER TABLE {table} ADD COLUMN {ddl}"))


# Hand-rolled migrations, registered by name in imun_schema_migrations
# so what has run on a given database is auditable instead of implied
# by column sniffing. Every step stays idempotent (column/index checks)
# so a database that received a change before the registry existed --
# or a registry row lost in a restore -- converges instead of crashing.
# New schema changes: append a (name, step) pair; never rename a name.
def _migration_0001(bind):
    # audio_sources.capabilities: existing rows keep NULL (= capability
    # unknown) until re-probed.
    _add_column(bind, "audio_sources", "capabilities", "capabilities TEXT")


def _migration_0002(bind):
    for column in ("duration_ms", "resolve_ms"):
        _add_column(bind, "playback_logs", column, f"{column} INTEGER")


def _migration_0003(bind):
    _add_column(bind, "playlist_songs", "position",
                "position INTEGER NOT NULL DEFAULT 0")
    # create_all does not add indexes to pre-existing tables either.
    with bind.begin() as connection:
        connection.execute(text(
            "CREATE INDEX IF NOT EXISTS ix_playlist_songs_playlist_id "
            "ON playlist_songs (playlist_id)"))


def _migration_0004(bind):
    _add_column(bind, "playlists", "created_at", "created_at DATETIME")


def _migration_0005(bind):
    _add_column(bind, "users", "display_name",
                "display_name VARCHAR(64) NOT NULL DEFAULT ''")
    _add_column(bind, "users", "avatar_data", "avatar_data BLOB")
    _add_column(bind, "users", "avatar_content_type",
                "avatar_content_type VARCHAR(32) NOT NULL DEFAULT ''")
    _add_column(bind, "users", "avatar_version",
                "avatar_version INTEGER NOT NULL DEFAULT 0")


MIGRATIONS = (
    ("0001_audio_source_capabilities", _migration_0001),
    ("0002_playback_log_durations", _migration_0002),
    ("0003_playlist_song_position", _migration_0003),
    ("0004_playlist_created_at", _migration_0004),
    ("0005_user_profile", _migration_0005),
)


def init_db(bind=None) -> None:
    bind = bind or engine
    Base.metadata.create_all(bind)
    with bind.begin() as connection:
        connection.execute(text(
            "CREATE TABLE IF NOT EXISTS imun_schema_migrations ("
            "name VARCHAR(128) PRIMARY KEY, applied_at "
            + ("DATETIME" if bind.dialect.name == "sqlite"
               else "TIMESTAMP") + ")"))
        applied = {row[0] for row in connection.execute(text(
            "SELECT name FROM imun_schema_migrations"))}
    for name, step in MIGRATIONS:
        # Always run the (idempotent) step, registry or not: the
        # registry row surviving a partial restore / dropped
        # column used to skip the step forever, so the column
        # never came back and every query naming it 500ed. The
        # registry stays as the audit record of first application.
        step(bind)
        if name in applied:
            continue
        insert = ("INSERT OR IGNORE INTO imun_schema_migrations "
                  "(name, applied_at) VALUES (:name, :at)"
                  if bind.dialect.name == "sqlite" else
                  "INSERT INTO imun_schema_migrations "
                  "(name, applied_at) VALUES (:name, :at) "
                  "ON CONFLICT (name) DO NOTHING")
        with bind.begin() as connection:
            connection.execute(text(insert),
                               {"name": name, "at": datetime.utcnow()})


def db_session() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
