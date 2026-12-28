from datetime import datetime
import ipaddress as _ipaddress
import json
import re as _re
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
    """Usable cover URL or "" -- the SAME bar provider_base.image_url
    applies upstream (dig round 4: the two disagreed, so a plain-http
    or credentialed/bad-host cover the provider side reported missing
    was stored verbatim from a client payload, then blanked by ATS /
    the licensed export while suppressing every cover fill; an
    upper-case scheme or protocol-relative cover the provider side
    accepted was blanked here). One implementation lives here;
    image_url delegates its string case to it.
    """
    if not isinstance(value, str):
        return ""
    url = value.strip()
    if (len(url) > 4096 or "\\" in url
            or any(ord(ch) <= 0x20 or ord(ch) == 0x7f for ch in url)):
        return ""
    if url.startswith("//"):
        # Protocol-relative is the same https cover; a bare // or
        # ///path has no host.
        if not _re.match(r"//[A-Za-z0-9.-]+(?::[0-9]+)?/", url):
            return ""
        url = "https:" + url
    match = _re.match(r"(https?)://", url, _re.IGNORECASE)
    if not match:
        return ""
    url = match.group(1).lower() + url[match.end(1):]
    # Authority must be a real host[:port]: no host, credentials
    # riding into responses/logs, or an out-of-range port all read
    # as usable covers that then fail to load on the client.
    authority = url.split("://", 1)[1].split("/", 1)[0] \
        .split("?", 1)[0].split("#", 1)[0]
    host_port = _re.fullmatch(
        r"(\[[0-9A-Fa-f:]+\]|[A-Za-z0-9._-]+)(?::([0-9]{1,5}))?",
        authority)
    if not host_port or not any(ch.isalnum()
                                for ch in host_port.group(1)):
        return ""
    host_name = host_port.group(1)
    if not host_name.startswith("["):
        if host_name.endswith(".."):
            return ""
        labels = host_name.removesuffix(".").split(".")
        if any(not _re.fullmatch(
                r"[A-Za-z0-9]([A-Za-z0-9_-]*[A-Za-z0-9])?",
                label) for label in labels):
            return ""
    # Private/loopback cover hosts (dig round 7): a stored
    # cover pointing at 127.0.0.1 / 192.168.x / localhost /
    # *.local is never a CDN cover -- it is a client payload
    # aiming the phone (or a server-side fetcher) at the LAN.
    # Numeric spellings (2130706433, 0x7f000001, 0177.0.0.1)
    # decode inet_aton-style before judging.
    bare_host = host_name.strip("[]").lower().removesuffix(".")
    if bare_host == "localhost" \
            or bare_host.endswith((".localhost", ".local",
                                   ".internal", ".home.arpa")):
        return ""
    address = None
    try:
        address = _ipaddress.ip_address(bare_host)
    except ValueError:
        parts = bare_host.split(".")
        if 1 <= len(parts) <= 4 and all(
                _re.fullmatch(r"0[xX][0-9a-fA-F]+|[0-9]+", part)
                for part in parts):
            try:
                values = [int(part, 0) if part.lower().startswith(
                    "0x") else int(part, 8)
                    if len(part) > 1 and part.startswith("0")
                    else int(part) for part in parts]
                if len(values) == 1:
                    packed = values[0]
                    if 0 <= packed <= 0xFFFFFFFF:
                        address = _ipaddress.IPv4Address(packed)
                elif all(0 <= value <= 255
                         for value in values[:-1]) \
                        and 0 <= values[-1] < 256 ** (
                            5 - len(values)):
                    packed = values[-1]
                    for index, value in enumerate(values[:-1]):
                        packed += value << (24 - 8 * index)
                    address = _ipaddress.IPv4Address(packed)
            except ValueError:
                address = None
    if address is not None and (
            address.is_private or address.is_loopback
            or address.is_link_local or address.is_multicast
            or address.is_reserved or address.is_unspecified):
        return ""
    if host_port.group(2) and not 1 <= int(host_port.group(2)) <= 65535:
        return ""
    if url.startswith("http://"):
        host = url[7:].split("/", 1)[0].split(":", 1)[0].lower()
        if host == "music.126.net" or host.endswith(".music.126.net"):
            # NetEase cover CDN serves the same object over https;
            # a nonstandard port is a different service entirely.
            port = host_port.group(2)
            if port and int(port) != 80:
                return ""
            tail = url[7:]
            cut = min((tail.find(ch) for ch in "/?#"
                       if tail.find(ch) >= 0), default=len(tail))
            url = "https://" + host + tail[cut:]
        else:
            # Any other plain-http cover is blocked by ATS; report
            # it missing so the fill/fallback runs.
            return ""
    return url


def prefer_cover(new: str, old: str) -> str:
    """Merge rule for stored covers: a plain-http (or unusable) new
    cover never overwrites a stored https one (dig round 4). Both
    sides pass clean_url first, so a legacy stored http value is
    judged by the same bar; an https new cover still wins."""
    cleaned_new = clean_url(new or "")
    cleaned_old = clean_url(old or "")
    if cleaned_new:
        return cleaned_new
    return cleaned_old


# --- Shared sanitize-then-store rules for favorites & playlist songs ---
# Both surfaces store client-supplied display data; they used to disagree
# (favorites rejected what playlists truncated/filtered, so the same song
# could be savable in one place and 422 in the other). One rule now:
# clean control characters, truncate overlong display fields, drop
# unknown/empty metadata keys, and only reject what cannot be stored at
# all (an empty remote id, a provider/kind mismatch) -- with a reason.
# Beyond C0/DEL controls: invisible format characters and bidi
# overrides. A display name or playlist title made only of
# zero-width spaces stored as an invisible name (profile rename
# accepted it as non-empty), U+202E reversed the rendering of
# everything after it in lists, and a remote id carrying U+200B
# stored as a second favorite beside the same id without it.
# ZWJ/ZWNJ stay: emoji sequences and Indic/Persian text need them.
# Format characters vanish outright (a space in their place would
# split CJK titles); real controls become a space, as before.
_FORMAT_CHARS = _re.compile(
    r"[\u00ad\u061c\u180e\u200b\u200e\u200f"
    r"\u202a-\u202e\u2060-\u2064\u2066-\u206f"
    r"\ufe00-\ufe0f\ufeff\ufff9-\ufffb"
    r"\U000e0001\U000e0020-\U000e007f"
    r"\U000e0100-\U000e01ef]+")
_CONTROL_CHARS = _re.compile(r"[\x00-\x1f\x7f-\u009f\u2028\u2029]+")
METADATA_KEYS = {'artist', 'artists', 'album', 'artist_id', 'album_id',
                 'duration_ms', 'track_count', 'play_count',
                 'qq_mid', 'qq_media_mid', 'kugou_hash',
                 'kugou_album_audio_id', 'bodian_music_id'}


def clean_text(value: str, limit: int) -> str:
    # Truncation can land right after a joiner (emoji ZWJ sequence
    # cut at the cap); a trailing joiner renders as nothing and
    # can glue the next UI element's text onto this field. A cut
    # inside a flag emoji likewise leaves a lone regional
    # indicator (clean_display_name already dropped it; titles
    # and subtitles kept the boxed half-flag, measured dig500-i).
    text = _CONTROL_CHARS.sub(
        " ", _FORMAT_CHARS.sub("", value)).strip()[:limit] \
        .rstrip("\u200c\u200d").strip()
    trailing = 0
    for ch in reversed(text):
        if not "\U0001f1e6" <= ch <= "\U0001f1ff":
            break
        trailing += 1
    if trailing % 2:
        text = text[:-1].rstrip("\u200c\u200d").strip()
    return text


def clean_remote_id(value: str) -> str:
    # Special characters are allowed (some platforms mint ids with
    # punctuation) and control/whitespace characters are stripped.
    # Overlong ids are rejected, never truncated: two distinct ids
    # sharing a 256-character prefix used to truncate to the same
    # stored id and silently merge into one favorite/playlist song.
    # No platform id contains whitespace or format/bidi chars;
    # internal spaces from a paste stored a second copy.
    cleaned = "".join(
        _CONTROL_CHARS.sub("", _FORMAT_CHARS.sub("", value)).split())
    if not cleaned:
        raise ValueError("歌曲编号不能为空")
    if len(cleaned) > 256:
        raise ValueError("歌曲编号太长（最多 256 位）")
    return cleaned


def clean_title(value: str) -> str:
    return clean_text(value, 512) or "未知标题"


def clean_subtitle(value: str) -> str:
    return clean_text(value, 1024)


_HANDLE_KEYS = {'qq_mid', 'qq_media_mid', 'kugou_hash',
                'kugou_album_audio_id', 'bodian_music_id'}


def _clean_handle(key: str, value: str) -> str:
    # Playback handles never contain whitespace, controls or
    # format/bidi characters: the generic clean turned a
    # pasted tab into a space inside the handle, and a
    # zero-width/bidi char stored a second handle variant
    # resolve then sent upstream verbatim and missed (the
    # remote-id clean already strips both). Case is preserved
    # (QQ mids / KuGou hashes are case-sensitive identities).
    v = "".join(_CONTROL_CHARS.sub(
        "", _FORMAT_CHARS.sub("", value)).split())
    if key in ('bodian_music_id', 'kugou_album_audio_id'):
        # Numeric handles follow the remote-id variant rule:
        # unicode digits (０１２３) and leading zeros are the
        # same id, or handle and row identity disagree.
        import unicodedata
        digits = []
        for ch in v:
            try:
                digits.append(str(unicodedata.digit(ch)))
            except ValueError:
                digits = None
                break
        if digits:
            v = "".join(digits).lstrip('0') or '0'
    return v


def clean_metadata(data: dict) -> dict:
    # Unknown keys drop. A known key sent empty is kept as an
    # explicit clear signal: the favorite merge deletes that key
    # instead of the old value living forever because empty values
    # were filtered out before the merge ever saw them. Callers
    # storing a fresh row strip the empty entries again.
    cleaned = {}
    for k, v in data.items():
        if k not in METADATA_KEYS or not isinstance(v, str):
            continue
        if k in _HANDLE_KEYS or k.endswith('_id'):
            # artist_id/album_id are identities too: the generic
            # clean turned a pasted tab into a space inside them
            # while the catalog surface stripped it, so the same
            # artist read back under two ids.
            cleaned[k] = _clean_handle(k, v)[:1024]
        else:
            cleaned[k] = clean_text(v, 1024)
    return cleaned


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
        if isinstance(value, int):
            # A several-thousand-digit stored integer raised
            # ValueError (digit cap) out of the favorites read;
            # coerce_metadata_input already drops these on write.
            if abs(value) > 10 ** 18:
                continue
            value = str(value)
        elif isinstance(value, float):
            # inf/nan stored as the literal strings "inf"/"nan"
            # rode to the client as metadata values.
            if value != value or abs(value) == float("inf"):
                continue
            value = str(int(value)) if value.is_integer() \
                else str(value)
        if isinstance(value, str) and value.strip():
            # Handle keys keep handle cleaning on read too:
            # clean_text turned a stored tab into a space
            # inside qq_mid, which resolve sent upstream.
            cleaned[key] = (_clean_handle(key, value)[:1024]
                            if key in _HANDLE_KEYS
                            or key.endswith('_id')
                            else clean_text(value, 1024))
    return cleaned


def coerce_metadata_input(value):
    """Metadata as the favorites/playlist surfaces accept it.

    One sanitize-then-store rule for both: numeric values coerce
    to their string form (a duration_ms sent as a JSON number is
    the same metadata the catalog surface already coerces), and
    bool/null/nested values drop instead of 422ing one surface
    while the other silently stored the song without them.
    Non-dict input passes through for pydantic to reject."""
    if not isinstance(value, dict):
        return value
    cleaned = {}
    for key, item in value.items():
        if not isinstance(key, str):
            continue
        if isinstance(item, str):
            cleaned[key] = item
        elif isinstance(item, bool) or item is None:
            continue
        elif isinstance(item, int):
            # A several-thousand-digit JSON integer must not
            # reach str() (digit cap) or the stored payload.
            if abs(item) <= 10 ** 18:
                cleaned[key] = str(item)
        elif isinstance(item, float) and item == item \
                and abs(item) != float('inf'):
            cleaned[key] = (str(int(item)) if item.is_integer()
                            else str(item))
    return cleaned


def clean_display_name(value: str) -> str:
    """Account display name: control chars out, whitespace folded,
    capped at 32 chars. Empty stays empty (email-prefix fallback)."""
    name = " ".join(clean_text(value, 64).split())[:32].strip()
    # The 32-char cut can land inside an emoji sequence: a
    # trailing ZWJ glues the next UI text onto the name, and a
    # lone regional indicator renders as a boxed letter instead
    # of half a flag. Drop the dangling piece.
    name = name.rstrip("\u200c\u200d").strip()
    trailing = 0
    for ch in reversed(name):
        if not "\U0001f1e6" <= ch <= "\U0001f1ff":
            break
        trailing += 1
    if trailing % 2:
        name = name[:-1].rstrip("\u200c\u200d").strip()
    return name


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
            if info.field_name == "id":
                # Never truncate an identity: two distinct ids
                # sharing a 256-char prefix merged into one
                # catalog song (licensed exports carry arbitrary
                # ids; every provider parser caps its own well
                # under this). Reject like clean_remote_id does.
                # No platform id contains whitespace: "a b"
                # stored as a catalog identity while the
                # favorite/playlist clean (clean_remote_id)
                # strips it to "ab", so the same song split
                # into two identities (measured).
                cleaned = "".join(clean_text(value, 4096).split())
                if len(cleaned) > 256:
                    raise ValueError("歌曲编号太长（最多 256 位）")
                return cleaned
            limit = {"title": 512}.get(info.field_name, 1024)
            return clean_text(value, limit)
        return value

    @field_validator("metadata", mode="before")
    @classmethod
    def _truncate_metadata(cls, value):
        if isinstance(value, dict):
            # Cap the entry count and key width too: 500 entries
            # of 1KB values rode into responses/index verbatim
            # (measured 512KB on one item). Real catalog metadata
            # is a handful of short keys.
            cleaned = {}
            for k, v in value.items():
                if len(cleaned) >= 32:
                    break
                # Numeric metadata (duration_ms: 123 in a
                # licensed export) coerces like clean_payload
                # instead of dropping silently.
                if isinstance(v, int) and not isinstance(v, bool):
                    # float(10**400) raised OverflowError out of
                    # validation (not a ValidationError): a licensed
                    # export carrying one crashed reload_exports at
                    # boot instead of being refused. Drop like
                    # coerce_metadata_input does on write.
                    if abs(v) > 10 ** 18:
                        continue
                    v = str(v)
                elif isinstance(v, float) \
                        and v == v and abs(v) != float("inf"):
                    v = str(int(v)) if v.is_integer() else str(v)
                if not (isinstance(k, str) and len(k) <= 64
                        and isinstance(v, str) and v.strip()):
                    continue
                # Key identity cleans like values: " artist" and
                # "artist<ZWSP>" stored beside "artist" as three
                # keys, and identity matching read only one
                # (measured). First spelling wins on collision.
                k = ''.join(clean_text(k, 64).split())
                if not k or k in cleaned:
                    continue
                # Id/handle metadata never contains whitespace:
                # clean_text turned an internal tab into a
                # space inside artist_id, a different identity.
                if k.endswith('_id') or k in _HANDLE_KEYS:
                    v = _clean_handle(k, v)
                    if not v:
                        continue
                    cleaned[k] = v[:1024]
                else:
                    # A zero-width-only value cleans to empty;
                    # storing the empty key shadowed real
                    # metadata downstream.
                    v = clean_text(v, 1024)
                    if v:
                        cleaned[k] = v
            return cleaned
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
            return 10 ** 15 if value > 0 else empty
        bounded = min(10 ** 15, max(0, int(value)))
        # duration_ms=0 is "unknown" on every provider surface
        # (they all emit `or None`); a licensed export carrying
        # 0 served a zero-length song instead.
        return empty if bounded == 0 else bounded


class CatalogDetail(BaseModel):
    id: str
    provider: Provider
    kind: FavoriteKind = "playlist"
    title: str = ""
    subtitle: str = ""
    cover_url: str = ""
    track_count: int = 0
    # Detail dropped the summary's play_count on every provider
    # (and licensed exports could not even carry one): the
    # shelf showed 播放数, the opened playlist showed none.
    play_count: int = 0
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

    @field_validator("track_count", "play_count", mode="before")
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
    _coerce_metadata = field_validator(
        "metadata", mode="before")(coerce_metadata_input)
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
            except ValueError:
                # JSONDecodeError, plus the plain ValueError a
                # several-thousand-digit integer in the stored
                # payload raises at json.loads (digit cap): one
                # corrupt row 500ed the whole favorites list.
                # A corrupt stored payload reads as empty metadata;
                # the favorite keeps its title but loses its
                # playback handles, which must not be silent.
                logging.getLogger('imun.schemas').warning(
                    'favorite payload undecodable bytes=%d',
                    len(value))
                return {}
        return clean_payload(value) if isinstance(value, dict) else {}
