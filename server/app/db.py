from collections.abc import Generator
from datetime import datetime

from sqlalchemy import ForeignKey, Boolean, DateTime, Integer, String, Text, UniqueConstraint, create_engine, event, inspect, text
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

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


def init_db(bind=None) -> None:
    bind = bind or engine
    Base.metadata.create_all(bind)
    # Migration for databases created before audio_sources.capabilities:
    # create_all never alters existing tables, so add the column by hand.
    # Existing rows keep NULL (= capability unknown) until re-probed.
    columns = {column["name"] for column in inspect(bind).get_columns("audio_sources")}
    if "capabilities" not in columns:
        with bind.begin() as connection:
            connection.execute(
                text("ALTER TABLE audio_sources ADD COLUMN capabilities TEXT"))
    log_columns = {c["name"] for c in inspect(bind).get_columns("playback_logs")}
    for column in ("duration_ms", "resolve_ms"):
        if column not in log_columns:
            with bind.begin() as connection:
                connection.execute(text(
                    f"ALTER TABLE playback_logs ADD COLUMN {column} INTEGER"))
    song_columns = {c["name"] for c in inspect(bind).get_columns("playlist_songs")}
    if "position" not in song_columns:
        with bind.begin() as connection:
            connection.execute(text(
                "ALTER TABLE playlist_songs ADD COLUMN position INTEGER NOT NULL DEFAULT 0"))
    # create_all does not add indexes to pre-existing tables either.
    with bind.begin() as connection:
        connection.execute(text(
            "CREATE INDEX IF NOT EXISTS ix_playlist_songs_playlist_id "
            "ON playlist_songs (playlist_id)"))


def db_session() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
