from datetime import datetime
import json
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
    return value if len(value) <= 4096 and value.startswith(("https://", "http://")) else ""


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
    # punctuation); control/whitespace characters are stripped and the
    # result truncated to the column width instead of rejected.
    cleaned = _CONTROL_CHARS.sub("", value).strip()[:256]
    if not cleaned:
        raise ValueError("歌曲编号不能为空")
    return cleaned


def clean_title(value: str) -> str:
    return clean_text(value, 512) or "未知标题"


def clean_subtitle(value: str) -> str:
    return clean_text(value, 1024)


def clean_metadata(data: dict) -> dict:
    return {k: clean_text(v, 1024) for k, v in data.items()
            if k in METADATA_KEYS and isinstance(v, str) and v.strip()}


class Credentials(BaseModel):
    email: EmailStr
    password: str = Field(min_length=10, max_length=256)


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int
    user_id: int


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
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime

    @field_validator("payload", mode="before")
    @classmethod
    def decode_payload(cls, value: Any) -> dict[str, Any]:
        if isinstance(value, dict):
            return value
        if isinstance(value, str):
            try:
                decoded = json.loads(value)
                return decoded if isinstance(decoded, dict) else {}
            except json.JSONDecodeError:
                return {}
        return {}
