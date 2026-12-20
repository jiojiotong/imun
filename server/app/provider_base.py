import asyncio
import re
from abc import ABC, abstractmethod
import re
from typing import Any

import httpx

from .schemas import CatalogDetail, CatalogItem


class ProviderNotConfigured(RuntimeError):
    pass


class CatalogProvider(ABC):
    name: str
    # Browser-shaped defaults: the bare httpx UA / missing Referer is
    # an easy bot signal for both upstreams and drew degraded/generic
    # answers on otherwise identical anonymous requests. Subclasses
    # point the Referer at their own web origin.
    _user_agent = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                   "AppleWebKit/605.1.15 (KHTML, like Gecko) "
                   "Version/17.0 Safari/605.1.15")
    _referer = ""

    _shared_client: httpx.AsyncClient | None = None
    _shared_client_loop = None

    def shared_client(self, timeout: float) -> httpx.AsyncClient:
        """One keep-alive client per provider per event loop.

        Every catalog call used to build a fresh AsyncClient, paying
        TCP+TLS to the same upstream on every shelf/search/detail
        (and on every 50-song batch of a large playlist). The loop
        check keeps test processes that spin fresh loops from
        reusing a pool bound to a dead one."""
        loop = asyncio.get_running_loop()
        client = self._shared_client
        if client is None or client.is_closed \
                or self._shared_client_loop is not loop:
            headers = {"User-Agent": self._user_agent,
                       "Accept-Language": "zh-CN,zh;q=0.9"}
            if self._referer:
                headers["Referer"] = self._referer
            client = httpx.AsyncClient(
                timeout=timeout, trust_env=False, follow_redirects=False,
                headers=headers,
                limits=httpx.Limits(max_connections=32,
                                    max_keepalive_connections=16))
            self._shared_client = client
            self._shared_client_loop = loop
        elif client.timeout != httpx.Timeout(timeout):
            # A later caller's timeout was silently ignored once
            # the pool existed (settings change / tighter budget
            # never took effect for the process lifetime).
            client.timeout = httpx.Timeout(timeout)
        return client

    @abstractmethod
    async def playlists(self, limit: int = 30) -> list[CatalogItem]:
        raise NotImplementedError

    @abstractmethod
    async def search_songs(self, query: str, limit: int = 50, offset: int = 0) -> list[CatalogItem]:
        raise NotImplementedError

    @abstractmethod
    async def playlist(self, remote_id: str) -> CatalogDetail:
        raise NotImplementedError


def as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def string(value: Any) -> str:
    # Cap at the source: a malformed upstream title/artist/id of
    # megabytes otherwise rides into the response, the music index
    # and the client verbatim. 4096 chars is far past any real
    # title, nickname or id. A bool is never a title/id/artist:
    # string(True) used to mint a song literally titled "True"
    # (and an id "True" that passed the qishui id regex).
    if value is None or isinstance(value, (dict, list, bool)):
        return ""
    # Invisible format/bidi characters are not a title/id/artist
    # either: a zero-width-only name passed first_text, then the
    # schema cleaned it to "" and the shelf/search row rendered
    # blank instead of dropping or falling back (measured).
    text = re.sub(
        r"[\u00ad\u061c\u180e\u200b\u200e\u200f"
        r"\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff]+",
        "", str(value))
    return text.strip()[:4096]


def is_true(value: Any) -> bool:
    """Upstream boolean flags arrive as true/1/"true"/"1"."""
    return (value is True
            or (value == 1 and not isinstance(value, bool))
            or (isinstance(value, str)
                and value.strip().lower() in ("true", "1")))


def _flag_true(value: Any) -> bool:
    if value is True:
        return True
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in (
            "1", "true", "yes", "y", "private", "hidden", "only_me")
    return False


def _flag_false(value: Any) -> bool:
    if value is False:
        return True
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value == 0
    if isinstance(value, str):
        text = value.strip().lower()
        # "00" / "0.0" / "+0" are the same false a
        # re-serializing proxy sends: public="00" leaked a
        # private playlist, privacy="0.0" dropped a public one.
        return text in ("false", "no", "n", "public", "") or bool(
            re.fullmatch(r"[+-]?0+([.]0+)?", text))
    return False


def is_private_row(row: dict) -> bool:
    """Playlist privacy across upstream spellings.

    The checks were per-site tuple memberships
    (privacy not in (0, "0"), is_private in (True, "1", "true")):
    variants like is_private="True"/2/"yes", private=true,
    public=false or visibility="private" leaked private
    playlists onto the public shelf, while privacy="00" dropped
    a public one. Normalize every spelling; anything
    unrecognized in a privacy field reads as private (fail
    closed), absence reads as public."""
    if not isinstance(row, dict):
        return True
    if "privacy" in row and row["privacy"] is not None:
        value = row["privacy"]
        if isinstance(value, str):
            text = value.strip()
            if text.isdigit():
                if int(text) != 0:
                    return True
            elif not _flag_false(text):
                return True
            # privacy="0.0" falls through _flag_false: public.
        elif isinstance(value, bool):
            if value:
                return True
        elif isinstance(value, (int, float)):
            if value != 0:
                return True
        else:
            return True
    for key in ("is_private", "isPrivate", "private"):
        if key in row and _flag_true(row[key]):
            return True
    if "public" in row and _flag_false(row["public"]) \
            and row["public"] not in (None, ""):
        return True
    visibility = row.get("visibility")
    if isinstance(visibility, str) and visibility.strip().lower() \
            in ("private", "hidden", "only_me", "onlyme", "self"):
        return True
    return False


def first_text(*values: Any) -> str:
    return next((text for value in values if (text := string(value))), "")


def image_url(value: Any) -> str:
    if isinstance(value, dict):
        # Field-wise, not `or`: a present-but-unusable url must
        # not shadow a usable picUrl/uri beside it.
        for key in ("url", "picUrl", "uri"):
            if url := image_url(value.get(key)):
                return url
        return ""
    if isinstance(value, list):
        # Try every entry: a plain-http/garbage head used to end
        # the chain even when a later https cover was fine.
        for entry in value:
            if url := image_url(entry):
                return url
        return ""
    url = string(value)
    # Whitespace/control/backslash anywhere is not a usable
    # address (the schema's clean_url bar): returning it as
    # usable suppressed every later candidate, then the schema
    # blanked it and the row lost its cover entirely (measured).
    if "\\" in url or any(ord(ch) <= 0x20 or ord(ch) == 0x7f
                          for ch in url):
        return ""
    if url.startswith("//"):
        # Protocol-relative is the same https cover, not a
        # missing one; a bare // or ///path has no host.
        if not re.match(r"//[A-Za-z0-9.-]+(?::[0-9]+)?/", url):
            return ""
        url = "https:" + url
    # Upper-case scheme is the same address; rejecting it
    # blanked covers every caller that did not pre-normalize.
    match = re.match(r"(https?)://", url, re.IGNORECASE)
    if not match:
        return ""
    url = match.group(1).lower() + url[match.end(1):]
    # NetEase's cover CDN serves the same object over https; the plain-http
    # form it still returns for most playlists is blocked by ATS on iOS
    # and blanked by the licensed export, so upgrade it here once.
    if url.startswith("http://"):
        host = url[7:].split("/", 1)[0].split(":", 1)[0].lower()
        if host == "music.126.net" or host.endswith(".music.126.net"):
            url = "https://" + url[7:]
        else:
            # Any other plain-http cover is blocked by ATS exactly
            # the same way, but a non-empty cover_url suppressed
            # every fill/fallback downstream. Report it missing so
            # the next candidate (or the cover-fill batch) runs.
            return ""
    return url


def cover_url(*values: Any) -> str:
    """First usable cover among candidates, tried in order.

    `image_url(a or b)` breaks the chain when `a` is present but
    unusable (plain http, garbage): the `or` never reaches `b`."""
    for value in values:
        if url := image_url(value):
            return url
    return ""


def bounded_int(value: Any, default: int = 0) -> int:
    # Cap as well as floor: 1e308 used to become a 309-digit int in
    # play_count/duration_ms JSON. No real count or duration comes
    # near 10**15. A bool is not a count (True read as play_count
    # 1), and inf/nan payloads fall to the default.
    if isinstance(value, bool):
        return default
    if isinstance(value, str):
        # Display-count spellings upstream sends for play
        # counts: "1,234", "12.3万", "1.2亿", "3千" all read
        # as 0 through float().
        text = value.strip().replace(",", "").replace("，", "")
        multiplier = 1
        for suffix, mult in (("亿", 10 ** 8), ("万", 10 ** 4),
                             ("千", 10 ** 3)):
            if text.endswith(suffix):
                multiplier = mult
                text = text[:-len(suffix)].strip()
                break
        try:
            return min(10 ** 15,
                       max(0, int(float(text) * multiplier)))
        except (TypeError, ValueError, OverflowError):
            return default
    try:
        return min(10 ** 15, max(0, int(float(value))))
    except (TypeError, ValueError, OverflowError):
        return default
