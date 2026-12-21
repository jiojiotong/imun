import asyncio
import math
import re
import unicodedata
from abc import ABC, abstractmethod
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
        # The pool is account-free by design (account cookies ride
        # as explicit headers), but httpx still stores every
        # Set-Cookie in the shared jar and replays it on later
        # requests: a rotated MUSIC_U from an account search was
        # sent on the next anonymous/stale-withheld request,
        # defeating the withholding (measured). Clear on acquire;
        # the caller that just made an account request absorbs
        # rotation from the jar before its next acquire.
        client.cookies.clear()
        if client.timeout != httpx.Timeout(timeout):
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


def clamp_int(value: Any, low: int, high: int,
              default: int) -> int:
    """Limit/offset/count clamp that survives nan/inf/None/str.

    int(limit) at every provider entry crashed on a nan/inf/None
    limit (measured) instead of clamping like the negative and
    overlarge values already did."""
    if isinstance(value, bool):
        return default
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(number):
        return default
    return max(low, min(int(number), high))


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
    if isinstance(value, int) and value.bit_length() > 14000:
        # str() of a >4300-digit int raises ValueError (digit
        # cap) out of every parser that stringifies an upstream
        # id/title/cursor; it is not display text either way.
        return ""
    # Invisible format/bidi characters are not a title/id/artist
    # either: a zero-width-only name passed first_text, then the
    # schema cleaned it to "" and the shelf/search row rendered
    # blank instead of dropping or falling back (measured).
    text = re.sub(
        r"[\x7f-\u009f\u2028\u2029\u00ad\u061c\u180e"
        r"\u200b\u200e\u200f\u202a-\u202e\u2060-\u2064"
        r"\u2066-\u206f\ufe00-\ufe0f\ufeff\ufff9-\ufffb"
        r"\U000e0001\U000e0020-\U000e007f"
        r"\U000e0100-\U000e01ef]+",
        "", str(value))
    # Lone surrogates / C0 controls are not display text either:
    # a surrogate title rode into the JSON response and broke
    # encoding, a control-char nickname broke log lines.
    text = "".join(
        ch for ch in text
        if not 0xD800 <= ord(ch) <= 0xDFFF)
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", text)
    return text.strip()[:4096]


def is_true(value: Any) -> bool:
    """Upstream boolean flags arrive as true/1/"true"/"1".

    has_more spellings "yes"/"y"/"on"/2 read as False here while
    _flag_true accepted them for privacy: paging stopped after
    page 1 on a page that said it had more (measured)."""
    if value is True:
        return True
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        # Numeric 1 only: 2 is an enum value on some surfaces,
        # not a boolean (established helper semantics).
        return value == 1
    return (isinstance(value, str)
            and unicodedata.normalize("NFKC", value).strip().lower()
            in ("true", "1", "yes", "y", "on"))


def _flag_true(value: Any) -> bool:
    if value is True:
        return True
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value != 0
    if isinstance(value, str):
        return unicodedata.normalize(
            "NFKC", value).strip().lower() in (
            "1", "true", "yes", "y", "private", "hidden", "only_me")
    return False


def _flag_false(value: Any) -> bool:
    if value is False:
        return True
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value == 0
    if isinstance(value, str):
        text = unicodedata.normalize(
            "NFKC", value).strip().lower()
        # "00" / "0.0" / "+0" / "0e0" / ".0" / fullwidth zero are
        # the same false a re-serializing proxy sends:
        # public="00" leaked a private playlist,
        # privacy="0.0" dropped a public one.
        return text in ("false", "no", "n", "public", "") or bool(
            re.fullmatch(
                r"[+-]?(0+([.]0*)?|[.]0+)([eE][+-]?[0-9]+)?",
                text))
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
    # Fail closed in every privacy field, not just `privacy`:
    # is_private="garbage" / public="garbage" /
    # visibility="friends" used to read as public and leak the
    # row onto the shelf, against this function's own rule.
    for key in ("is_private", "isPrivate", "private"):
        if key in row and row[key] not in (None, "") \
                and not _flag_false(row[key]):
            return True
    for key in ("public", "is_public", "isPublic",
                "visible", "is_visible"):
        if key in row and row[key] not in (None, "") \
                and not _flag_true(row[key]):
            return True
    if "visibility" in row and row["visibility"] not in (None, ""):
        visibility = row["visibility"]
        if not (isinstance(visibility, str)
                and visibility.strip().lower()
                in ("public", "open", "all", "everyone")):
            return True
    return False


def first_text(*values: Any) -> str:
    return next((text for value in values if (text := string(value))), "")


def image_url(value: Any, _depth: int = 0) -> str:
    # A cover nested thousands of lists deep (hostile/malformed
    # body) recursed to RecursionError out of the song parse.
    if _depth > 8:
        return ""
    if isinstance(value, dict):
        # Field-wise, not `or`: a present-but-unusable url must
        # not shadow a usable picUrl/uri beside it.
        for key in ("url", "picUrl", "uri"):
            if url := image_url(value.get(key), _depth + 1):
                return url
        return ""
    if isinstance(value, list):
        # Try every entry: a plain-http/garbage head used to end
        # the chain even when a later https cover was fine.
        for entry in value[:256]:
            if url := image_url(entry, _depth + 1):
                return url
        return ""
    if isinstance(value, str) and len(value.strip()) > 4096:
        # string() would truncate it into a broken 4096-char
        # address the schema accepts, suppressing every later
        # candidate; an overlong cover is a missing cover.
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
    # Authority must be a real host[:port]: https:///x.jpg (no
    # host), https://user:pass@cdn/x.jpg (credentials riding
    # into responses/logs) and https://cdn:99999/x.jpg all read
    # as usable covers, suppressing the fallback/cover-fill,
    # then failed to load on the client (measured).
    authority = url.split("://", 1)[1].split("/", 1)[0] \
        .split("?", 1)[0].split("#", 1)[0]
    host_port = re.fullmatch(
        r"(\[[0-9A-Fa-f:]+\]|[A-Za-z0-9._-]+)(?::([0-9]{1,5}))?",
        authority)
    if not host_port or not any(ch.isalnum()
                                for ch in host_port.group(1)):
        return ""
    # ".cdn" / "cdn.." / "-cdn-" are not hosts a client can
    # resolve; returning them suppressed the usable fallback.
    host_name = host_port.group(1)
    if not host_name.startswith("["):
        if host_name.endswith(".."):
            return ""
        labels = host_name.removesuffix(".").split(".")
        if any(not re.fullmatch(
                r"[A-Za-z0-9]([A-Za-z0-9_-]*[A-Za-z0-9])?",
                label) for label in labels):
            return ""
    if host_port.group(2) and not 1 <= int(host_port.group(2)) <= 65535:
        return ""
    # NetEase's cover CDN serves the same object over https; the plain-http
    # form it still returns for most playlists is blocked by ATS on iOS
    # and blanked by the licensed export, so upgrade it here once.
    if url.startswith("http://"):
        host = url[7:].split("/", 1)[0].split(":", 1)[0].lower()
        if host == "music.126.net" or host.endswith(".music.126.net"):
            # http://p1.music.126.net:80/… upgraded to
            # https://…:80/… (TLS to the plain-http port, dead
            # cover); a nonstandard port is a different service
            # entirely, not this cover over https.
            port = host_port.group(2)
            if port and int(port) != 80:
                return ""
            tail = url[7:]
            cut = min((tail.find(ch) for ch in "/?#"
                       if tail.find(ch) >= 0), default=len(tail))
            url = "https://" + host + tail[cut:]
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
        # "1 234" / "12.3 万" spaced display forms read as 0.
        text = re.sub(r"\s+", "", value.strip()) \
            .replace(",", "").replace("，", "")
        # Display counts arrive as "10万+" / "1,234+": the plus
        # read as malformed and zeroed the count.
        text = text.removesuffix("+").strip()
        multiplier = 1
        for suffix, mult in (("亿", 10 ** 8), ("万", 10 ** 4),
                             ("千", 10 ** 3)):
            if text.endswith(suffix):
                multiplier = mult
                text = text[:-len(suffix)].strip()
                break
        try:
            number = float(text) * multiplier
            if number == float('inf'):
                # "1e308万" overflowed to inf and read as 0,
                # below a plain "9999万"; cap like 1e308 does.
                return 10 ** 15
            return min(10 ** 15, max(0, int(number)))
        except (TypeError, ValueError, OverflowError):
            return default
    try:
        return min(10 ** 15, max(0, int(float(value))))
    except (TypeError, ValueError, OverflowError):
        return default


def search_norm(text: Any) -> str:
    """Punctuation/width/case-insensitive search term form,
    shared by the qishui corpus, licensed export and local
    index so the three legs tokenize identically."""
    import unicodedata
    return "".join(
        ch for ch in unicodedata.normalize(
            "NFKC", text or "").casefold()
        if not unicodedata.category(ch).startswith(("P", "Z", "C")))


# Separators a pasted "歌手、歌名" / "歌手，歌名" / "歌手_歌名"
# query actually carries. The old split set (space/hyphen/
# middot/slash/pipe) left CJK punctuation and underscore
# inside one joined token, so the reversed-order query never
# matched a song indexed title-first (measured dig500-i).
# Apostrophes stay inside the token: "don't" norms to "dont".
_SEARCH_SPLIT = re.compile(
    r"[\s\-·・/\\|、，。：；！？…—–_~～+&@#%*=<>《》〈〉"
    r"「」『』【】()（）\[\]{}<>\"“”«»‹›]+")


def search_tokens(query: Any) -> list[str]:
    """Order-free AND tokens for a search query.

    No 16-token cap: the 17th token was silently ignored, so
    a query whose first 16 tokens matched returned songs the
    full query ruled out (measured dig500-i). Real queries
    arrive cleaned to 200 chars (catalog) / 100 (admin), so
    the deduped token count is naturally bounded; the 1000-
    char input bound keeps a direct caller from building an
    unbounded LIKE/AND chain."""
    text = str(query or "")[:1000]
    return list(dict.fromkeys(
        token for token in (
            search_norm(part)
            for part in _SEARCH_SPLIT.split(text)) if token))
