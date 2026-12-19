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
    remote_id: str = Field(pattern=r"^[A-Za-z0-9_\-:.]{1,128}$")
    title: str = Field(min_length=1, max_length=512)
    subtitle: str = Field(default="", max_length=1024)
    cover_url: str = ""
    metadata: dict[str, str] = Field(
        default_factory=dict, validation_alias=AliasChoices("metadata", "payload")
    )

    _valid_cover = field_validator("cover_url")(clean_url)


    @field_validator('metadata')
    @classmethod
    def validate_metadata(cls, data):
        allowed = {'artist', 'artists', 'album', 'artist_id', 'album_id', 'duration_ms', 'track_count', 'play_count',
                   'qq_mid', 'qq_media_mid', 'kugou_hash', 'kugou_album_audio_id', 'bodian_music_id'}
        if set(data) - allowed or any(len(v) > 1024 for v in data.values()):
            raise ValueError('Invalid metadata')
        return data

    @model_validator(mode='after')
    def catalog_kinds_stay_catalog_providers(self):
        if self.provider not in ('netease', 'qishui') and self.kind != 'song':
            raise ValueError('Only songs can be favorited from this provider')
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
