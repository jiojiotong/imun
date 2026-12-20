from datetime import datetime
import json
import logging
from typing import Any, Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator

Provider = Literal["netease", "qishui"]
# Favorites also accept songs carried by the other client platforms
# (QQ/KuGou/Bodian): the heart button on such a track builds an item
# under its own provider with playback handles in metadata, exactly
# like personal playlists. Catalog kinds (playlist/album/artist/
# radio) stay netease/qishui-only -- there is no detail route to
# replay a QQ playlist favorite through.
FavoriteProvider = Literal["netease", "qishui", "qq", "kugou", "bodian"]
FavoriteKind = Literal["song", "playlist", "album", "artist", "radio"]


def clean_url(value: str) -> str:
    # Control characters / spaces / backslashes in a stored cover
    # URL broke clients and log lines downstream; such a value is
    # not a usable address, drop it like an overlong one.
    if (len(value) > 4096 or "\\" in value
            or any(ord(ch) <= 0x20 or ord(ch) == 0x7f for ch in value)):
        return ""
    return value if value.startswith(("https://", "http://")) else ""


# --- Shared sanitize-then-store rules for favorites & playlist songs ---
# Both surfaces store client-supplied display data; they used to disagree
# (favorites rejected what playlists truncated/filtered, so the same song
# could be savable in one place and 422 in the other). One rule now:
# clean control characters, truncate overlong display fields, drop
# unknown/empty metadata keys, and only reject what cannot be stored at
# all (an empty remote id, a provider/kind mismatch) -- with a reason.
import re as _re

_CONTROL_CHARS = _re.compile(r"[\x00-\x1f\x7f]+")
METADATA_KEYS = {'artist', 'artists', 'album', 'artist_id', 'album_id',
                 'duration_ms', 'track_count', 'play_count',
                 'qq_mid', 'qq_media_mid', 'kugou_hash',
                 'kugou_album_audio_id', 'bodian_music_id'}


def clean_text(value: str, limit: int) -> str:
    return _CONTROL_CHARS.sub(" ", value).strip()[:limit]


def clean_remote_id(value: str) -> str:
    # Special characters are allowed (some platforms mint ids with
    # punctuation) and control/whitespace characters are stripped.
    # Overlong ids are rejected, never truncated: two distinct ids
    # sharing a 256-character prefix used to truncate to the same
    # stored id and silently merge into one favorite/playlist song.
    cleaned = _CONTROL_CHARS.sub("", value).strip()
    if not cleaned:
        raise ValueError("歌曲编号不能为空")
    if len(cleaned) > 256:
        raise ValueError("歌曲编号太长（最多 256 位）")
    return cleaned


def clean_title(value: str) -> str:
    return clean_text(value, 512) or "未知标题"


def clean_subtitle(value: str) -> str:
    return clean_text(value, 1024)


def clean_metadata(data: dict) -> dict:
    # Unknown keys drop. A known key sent empty is kept as an
    # explicit clear signal: the favorite merge deletes that key
    # instead of the old value living forever because empty values
    # were filtered out before the merge ever saw them. Callers
    # storing a fresh row strip the empty entries again.
    return {k: clean_text(v, 1024) for k, v in data.items()
            if k in METADATA_KEYS and isinstance(v, str)}


def clean_payload(data: dict) -> dict:
    """Stored favorite payload as the client contract promises:
    a string-to-string dict. Rows written by older builds (or a
    hand-edited database) can carry numbers or nested objects;
    returning those verbatim failed the client's whole favorites
    decode, so numbers coerce to their string form and anything
    else unrepresentable is dropped."""
    cleaned = {}
    for key, value in data.items():
        if not isinstance(key, str):
            continue
        if isinstance(value, bool) or value is None:
            continue
        if isinstance(value, (int, float)):
            value = str(value)
        if isinstance(value, str) and value.strip():
            cleaned[key] = clean_text(value, 1024)
    return cleaned


def clean_display_name(value: str) -> str:
    """Account display name: control chars out, whitespace folded,
    capped at 32 chars. Empty stays empty (email-prefix fallback)."""
    return " ".join(clean_text(value, 64).split())[:32].strip()


class Credentials(BaseModel):
    # extra=forbid: a typo'd field (passwrod=) used to be silently
    # swallowed and the request failed later for a confusing reason
    # -- or, worse, succeeded without the field the client meant.
    model_config = ConfigDict(extra="forbid")
    email: EmailStr
    password: str = Field(min_length=10, max_length=256)
    # Optional for older clients; new clients require a name at
    # registration. Empty stores as email-prefix fallback. The
    # wire cap is headroom for surrounding whitespace; the stored
    # name is cleaned and capped at 32 by clean_display_name (a
    # 32-char name typed with a trailing space used to 422).
    display_name: str = Field(default="", max_length=128)


class LoginCredentials(BaseModel):
    # Login is lenient about length (like it is about surrounding
    # whitespace): an account created before the 10-character rule
    # -- or restored from an older database -- must still be able
    # to sign in and then change its password. Registration and
    # password change keep enforcing the minimum on the new value.
    model_config = ConfigDict(extra="forbid")
    email: EmailStr
    password: str = Field(min_length=1, max_length=256)


class ProfileResponse(BaseModel):
    user_id: int
    email: str
    display_name: str = ""
    has_avatar: bool = False
    avatar_version: int = 0


class ProfileUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Wire headroom like registration; clean_display_name caps
    # the stored name at 32 after folding whitespace.
    display_name: str = Field(min_length=1, max_length=128)


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int
    user_id: int
    display_name: str = ""
    has_avatar: bool = False
    avatar_version: int = 0


class CatalogItem(BaseModel):
    id: str
    provider: Provider
    kind: FavoriteKind
    title: str
    subtitle: str = ""
    cover_url: str = ""
    duration_ms: int | None = None
    play_count: int = 0
    track_count: int = 0
    metadata: dict[str, str] = Field(default_factory=dict)

    _valid_cover = field_validator("cover_url")(clean_url)

    # Upstream display fields are truncated to the same widths the
    # favorites store uses: a malformed 1MB title/subtitle/metadata
    # value otherwise rides into responses and the music index.
    @field_validator("id", "title", "subtitle", mode="before")
    @classmethod
    def _truncate_display(cls, value, info):
        if isinstance(value, str):
            limit = {"id": 256, "title": 512}.get(info.field_name, 1024)
            return clean_text(value, limit)
        return value

    @field_validator("metadata", mode="before")
    @classmethod
    def _truncate_metadata(cls, value):
        if isinstance(value, dict):
            return {k: clean_text(v, 1024) for k, v in value.items()
                    if isinstance(k, str) and isinstance(v, str) and v.strip()}
        return value

    @field_validator("duration_ms", "play_count", "track_count",
                     mode="before")
    @classmethod
    def _bound_counts(cls, value, info):
        # bool is not a count: pydantic's lax int read True as 1.
        # NaN used to pass through for pydantic to reject, which
        # crashed the whole shelf parse over one upstream item;
        # sanitize like inf instead (duration unknown, count 0).
        empty = None if info.field_name == "duration_ms" else 0
        if isinstance(value, bool):
            return empty
        if not isinstance(value, (int, float)):
            return value
        if isinstance(value, float) and not value == value:
            return empty
        if value in (float("inf"), float("-inf")):
            return 10 ** 15 if value > 0 else 0
        return min(10 ** 15, max(0, int(value)))


class CatalogDetail(BaseModel):
    id: str
    provider: Provider
    kind: FavoriteKind = "playlist"
    title: str = ""
    subtitle: str = ""
    cover_url: str = ""
    track_count: int = 0
    items: list[CatalogItem] = Field(default_factory=list)
    metadata: dict[str, str] = Field(default_factory=dict)

    _valid_cover = field_validator("cover_url")(clean_url)

    @field_validator("id", "title", "subtitle", mode="before")
    @classmethod
    def _truncate_display(cls, value, info):
        return CatalogItem._truncate_display.__func__(cls, value, info)

    @field_validator("metadata", mode="before")
    @classmethod
    def _truncate_metadata(cls, value):
        return CatalogItem._truncate_metadata.__func__(cls, value)

    @field_validator("track_count", mode="before")
    @classmethod
    def _bound_counts(cls, value, info):
        return CatalogItem._bound_counts.__func__(cls, value, info)


class FavoriteCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    provider: FavoriteProvider
    kind: FavoriteKind
    remote_id: str
    title: str
    subtitle: str = ""
    cover_url: str = ""
    metadata: dict[str, str] = Field(
        default_factory=dict, validation_alias=AliasChoices("metadata", "payload")
    )

    _valid_cover = field_validator("cover_url")(clean_url)
    _clean_remote_id = field_validator("remote_id")(clean_remote_id)
    _clean_title = field_validator("title")(clean_title)
    _clean_subtitle = field_validator("subtitle")(clean_subtitle)
    _clean_metadata = field_validator("metadata")(clean_metadata)

    @model_validator(mode='after')
    def catalog_kinds_stay_catalog_providers(self):
        if self.provider not in ('netease', 'qishui') and self.kind != 'song':
            raise ValueError('该平台只能收藏歌曲，不能收藏歌单/专辑/歌手/电台')
        return self


class FavoriteResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    kind: str
    provider: str
    remote_id: str
    title: str
    subtitle: str
    cover_url: str
    payload: dict[str, str] = Field(default_factory=dict)
    created_at: datetime

    @field_validator("payload", mode="before")
    @classmethod
    def decode_payload(cls, value: Any) -> dict[str, str]:
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except json.JSONDecodeError:
                # A corrupt stored payload reads as empty metadata;
                # the favorite keeps its title but loses its
                # playback handles, which must not be silent.
                logging.getLogger('imun.schemas').warning(
                    'favorite payload undecodable bytes=%d',
                    len(value))
                return {}
        return clean_payload(value) if isinstance(value, dict) else {}
