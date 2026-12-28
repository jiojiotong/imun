"""NetEase catalogue: account-personalized shelf/search when the server
account is logged in, public anonymous endpoints as fallback."""
import asyncio
import json
import time
import logging
import re


from .config import settings
from .provider_base import CatalogProvider, as_dict, as_list, bounded_int, clamp_int, cover_url, is_private_row, string
from .schemas import CatalogDetail, CatalogItem
from .transport import UpstreamProviderError, request_json

log = logging.getLogger('imun.netease_catalog')

_API = "https://music.163.com/api"
# Song-detail batch size (playlist membership + search cover
# fill). Upstream honors 200 ids per /v3/song/detail call at
# sublinear cost (live 2026-12-21: 50 ids 2.29s, 100 2.41s,
# 200 2.68s, all complete). At 50, a 1000-song playlist was 20
# batches behind a 6-wide semaphore = 4 serial waves; at 200
# it is 5 batches in one wave. The c= query stays ~2.4k chars.
_BATCH = 200


def _id(value: object) -> str:
    # A JSON float id (123456.0) or its string form ("123456.0")
    # is the same identity, not a missing one: string() turned the
    # float into "123456.0", isdigit failed, and the song/trackId
    # silently dropped. Integral floats below 10**20 convert back
    # exactly; anything larger (or fractional/bool/huge-int) is
    # not an identity we can trust.
    if isinstance(value, bool):
        return ""
    if isinstance(value, float):
        return (str(int(value))
                if value.is_integer() and 0 < value < 10 ** 20 else "")
    text = string(value)
    if re.fullmatch(r"[0-9]+[.]0+", text):
        text = text.split(".")[0]
    if not (text.isascii() and text.isdigit() and len(text) <= 20):
        return ""
    # "00123" is the same identity _uid_text already
    # canonicalizes for accounts; rejecting it dropped the song.
    return text.lstrip("0")


def _first_positive(*values) -> int:
    """First usable count/duration among spellings: a malformed
    but truthy first spelling (dt="-5"/"abc") must not shadow a
    valid duration beside it via `a or b`."""
    for value in values:
        if (number := bounded_int(value)) > 0:
            return number
    return 0


def _cover_text(value, _depth: int = 0) -> str:
    """Normalize one cover candidate: protocol-relative
    //p1.music.126.net/… and an upper-case scheme are the same
    https cover, not a missing one. Whitespace/control/backslash
    anywhere makes it unusable (schema clean_url bar)."""
    if _depth > 8:
        return ""
    if isinstance(value, dict):
        # First *usable* field: {url: http://…, picUrl:
        # https://…} picked http, cover_url rejected it, and
        # the https cover beside it was lost (measured).
        for key in ("url", "picUrl", "uri"):
            if text := _cover_text(value.get(key), _depth + 1):
                if cover_url(text):
                    return text
        return ""
    if isinstance(value, list):
        for entry in value[:256]:
            if text := _cover_text(entry, _depth + 1):
                if cover_url(text):
                    return text
        return ""
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if not text or "\\" in text or any(
            ord(ch) <= 0x20 or ord(ch) == 0x7f for ch in text):
        return ""
    if text.startswith("//"):
        if not re.match(r"//[A-Za-z0-9.-]+(?::[0-9]+)?/", text):
            return ""
        return "https:" + text
    match = re.match(r"(https?)://", text, re.IGNORECASE)
    if match:
        return match.group(1).lower() + text[match.end(1):]
    return text


def _covers(*values) -> str:
    return cover_url(*(_cover_text(value) for value in values))


def _code(value: object) -> int | None:
    """Business code, tolerant of the string form ("200") upstream
    sometimes sends: a strict != 200 degraded the whole chain
    (daily/personalized/search) on a healthy answer. Bool/float
    garbage is not a code."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    text = string(value)
    # "+200" / "200.0" / "2e2" spellings of the same code (a
    # proxy that re-serialized the body): strict digit check
    # degraded the whole chain on a healthy answer, like the
    # string form did. status_failed already read e-notation.
    if re.fullmatch(r"[+-]?[0-9]{1,9}([.]0+)?([eE][+-]?[0-9]{1,3})?",
                    text):
        number = float(text)
        return int(number) if number.is_integer() \
            and abs(number) < 10 ** 10 else None
    return None


def _is_limiter(exc) -> bool:
    """429, or a 403/408/425/503 carrying a real Retry-After:
    falling back to another endpoint on the same host is a
    second hit inside the limiter window and masks the typed
    wait catalog passes to the client (measured cloudsearch
    403+Retry-After:120 -> /search/get + cover-fill hits, rows
    served degraded with no wait guidance)."""
    return isinstance(exc, UpstreamProviderError) and (
        exc.status_code == 429
        or (bool(exc.retry_after)
            and exc.status_code in (403, 408, 425, 503)))


def _rows(value: object) -> list:
    # A songs map ({id: row}) is a nesting variant of the list
    # shape, not a missing result: raising here discarded a whole
    # search/detail page the upstream did answer.
    if isinstance(value, dict):
        return list(value.values())
    if not isinstance(value, list):
        raise UpstreamProviderError("netease", "Missing public catalogue results")
    return value


def _song(row: dict) -> CatalogItem | None:
    row = as_dict(row)
    # Nested-row variant ({song: {...}} / {track: {...}}): the
    # wrapper has no id/name of its own, so the old parse dropped
    # a song the page carried. Only unwrap when the outer row is
    # not itself a song, so a real row never swaps identity.
    def identity(r):
        # songId/trackId + title are the same identity spellings
        # other NetEase surfaces use; requiring id+name dropped
        # rows a page actually carried.
        return (_id(r.get("id")) or _id(r.get("songId"))
                or _id(r.get("trackId")),
                string(r.get("name")) or string(r.get("title")))
    if not all(identity(row)):
        for key in ("song", "track"):
            nested = as_dict(row.get(key))
            if all(identity(nested)):
                row = nested
                break
    sid, title = identity(row)
    if not sid or not title:
        return None

    def named_artists(value):
        # Bare-string spellings (ar="周杰伦", ar=["周杰伦"]) carry
        # the same singer identity as the dict form; dropping
        # them lost the artist for identity matching.
        if isinstance(value, (dict, str)):
            value = [value]
        artists = []
        seen = set()
        # Scan past shell entries: 32 nulls before the named
        # singer dropped her entirely (cap is on named credits).
        for entry in as_list(value)[:256]:
            if len(artists) >= 32:
                break
            if isinstance(entry, str) and string(entry):
                entry = {"name": string(entry)}
            if isinstance(entry, dict) and string(entry.get("name")):
                # The same singer listed twice (ar + a featured
                # repeat, or under an alias spelling with the
                # same id) rendered "A / A-alias" and skewed
                # identity matching; dedupe on id when present,
                # else name, keeping a same-name different-id
                # singer.
                artist_id = _id(entry.get("id"))
                key = (("id", artist_id) if artist_id else
                       ("name",
                        string(entry.get("name")).casefold()))
                if key not in seen:
                    seen.add(key)
                    artists.append(entry)
        return artists

    # ar=[null, {name: null}] is truthy, so `ar or artists` never
    # reached a valid artists list beside it — the song lost its
    # singer for identity matching. Same for a shell al={picUrl:
    # null} shadowing a full album: merge field-wise.
    artists = named_artists(row.get("ar")) \
        or named_artists(row.get("artists"))
    # Duplicate credits ("A / A", same id or no id) identity-match
    # as two singers; named_artists already dedupes on
    # (id, casefolded name), so a same-name different-id singer
    # stays -- that is a different singer, not a duplicate credit.
    first = artists[0] if artists else {}
    names = " / ".join(string(a["name"]) for a in artists)
    album = as_dict(row.get("al"))
    album_alt = as_dict(row.get("album"))
    metadata = {"artist": string(first.get("name")), "artist_id": _id(first.get("id")),
                "artists": names,
                # Bare-string album spelling, like bare-string
                # artists above, is not a missing album.
                "album": string(album.get("name"))
                or string(album.get("title"))
                or string(album_alt.get("name"))
                or string(album_alt.get("title"))
                or string(row.get("al")
                          if isinstance(row.get("al"), str) else "")
                or string(row.get("album")
                          if isinstance(row.get("album"), str)
                          else ""),
                "album_id": _id(album.get("id"))
                or _id(album_alt.get("id"))}
    return CatalogItem(
        id=sid, provider="netease", kind="song", title=title, subtitle=names or metadata["album"],
        cover_url=_covers(album.get("picUrl"), album_alt.get("picUrl"),
                          row.get("picUrl"), row.get("coverImgUrl"),
                          row.get("cover_url")),
        play_count=_first_positive(row.get("playCount"),
                                   row.get("play_count")),
        duration_ms=_first_positive(row.get("dt"),
                                    row.get("duration")) or None,
        metadata={k: v for k, v in metadata.items() if v},
    )


def _creator_name(creator) -> str:
    # Creator as a one-entry list is the same spelling variant
    # as the bare dict/string forms, not a missing subtitle.
    if isinstance(creator, list):
        # First *named* entry: a blank head shadowed the named
        # creator beside it.
        creator = next((c for c in creator[:32]
                        if (isinstance(c, str) and string(c))
                        or (isinstance(c, dict) and (
                            string(c.get("nickname"))
                            or string(c.get("name"))
                            or string(c.get("userName"))))), {})
    if isinstance(creator, str):
        return string(creator)
    creator = as_dict(creator)
    return (string(creator.get("nickname"))
            or string(creator.get("name"))
            or string(creator.get("userName")))


def _summary(row: dict) -> CatalogItem | None:
    # Nested {playlist: {...}} wrapper (personalized variant):
    # the wrapper has no id/name of its own.
    if not ((_id(row.get("id")) or _id(row.get("playlistId")))
            and (string(row.get("name"))
                 or string(row.get("title")))):
        nested = as_dict(row.get("playlist"))
        if (_id(nested.get("id"))
                or _id(nested.get("playlistId"))) and (
                string(nested.get("name"))
                or string(nested.get("title"))):
            # Nested identity whole; privacy is fail-closed
            # across BOTH layers. Riding the wrapper's flags
            # over the nested row's (the old merge) let a
            # public wrapper (privacy=0) overwrite a private
            # nested playlist (privacy=1) and leak it onto the
            # shelf (measured); a private wrapper around a
            # public-looking nested row must stay private too.
            if is_private_row(row) or is_private_row(nested):
                return None
            row = nested
    pid = _id(row.get("id")) or _id(row.get("playlistId"))
    title = string(row.get("name")) or string(row.get("title"))
    if not pid or not title or is_private_row(row):
        return None
    return CatalogItem(
        id=pid, provider="netease", kind="playlist", title=title,
        # creator as a bare nickname string is the same spelling
        # variant as the dict form, not a missing subtitle.
        # A blank-string creator shadowed the description
        # (conditional-expression precedence), unlike every
        # other first-usable chain here.
        subtitle=(string(row.get("creator"))
                  if isinstance(row.get("creator"), str)
                  else _creator_name(row.get("creator")))
        or string(row.get("description"))[:256]
        or string(row.get("desc"))[:256],
        cover_url=_covers(row.get("coverImgUrl"), row.get("picUrl"),
                          row.get("cover_url"), row.get("cover")),
        play_count=_first_positive(row.get("playCount"),
                                   row.get("play_count")),
        track_count=_first_positive(row.get("trackCount"),
                                    row.get("track_count")),
    )


class NeteaseCatalog(CatalogProvider):
    # Detail batches / cover fill budget themselves below
    # catalog.py's 16s indexed cap: unbounded, a slow large
    # playlist was cancelled by that cap and every song already
    # resolved was discarded instead of served partial.
    _DETAIL_DEADLINE = 12.0
    _COVER_FILL_DEADLINE = 6.0
    name = "netease"
    _referer = "https://music.163.com/"

    def __init__(self):
        # Legacy mirrors for admin/tests; catalog.py reads the
        # (rows, degraded) tuple each fetch returns instead, so two
        # concurrent draws cannot stamp each other's TTL/header.
        self.degraded_shelf = False
        self.degraded_search = False
        self._account_key = None
        self._account_key_seen = False

    def _check_account_key(self):
        """A->B switch: drop degraded mirrors keyed to the old
        account. (Catalog cache invalidation rides platform_login's
        identity observation; there is no seen ring here.)"""
        try:
            from . import account_netease
            key = account_netease.account_identity()
        except Exception:
            key = None
        if not self._account_key_seen:
            self._account_key_seen = True
            self._account_key = key
        elif key != self._account_key:
            self._account_key = key
            self.degraded_shelf = False
            self.degraded_search = False
            log.info("netease account identity changed; degraded "
                     "state reset")

    async def _get(self, path: str, cookies: dict | None = None,
                   **params: str | int) -> dict:
        # Shared keep-alive client; account cookies ride as a header
        # so the pool itself stays account-free. No environment proxy
        # or redirect to another host.
        # Explicit Cookie header even when anonymous: clear-on-
        # acquire does not stop a concurrent account response
        # from dropping a rotated MUSIC_U into the shared jar
        # between this request's acquire and its send, and httpx
        # then merges the jar into the anonymous request
        # (measured) -- defeating the stale-cookie withholding.
        # An explicit header (empty included) suppresses the
        # jar merge at request build.
        extra = {"headers": {"Cookie": "; ".join(
            f"{key}={value}" for key, value in cookies.items())
            if cookies else ""}}
        client = self.shared_client(settings.request_timeout_seconds)
        from . import account_netease as _acct
        owner = _acct.account_identity() if cookies else None
        rotated = {}
        if cookies:
            extra["_set_cookie_sink"] = rotated
        data = await request_json(
            client, self.name, "GET", _API + path, params=params,
            **extra)
        if cookies:
            # Set-Cookie rotation from this response's headers
            # (not the shared jar: a concurrent acquire clears
            # it, and another request's rotation could be
            # absorbed under this owner); persist it or the
            # on-disk session ages out behind the jar.
            try:
                from . import account_netease
                account_netease.absorb_cookies(rotated, owner)
            except Exception:
                log.warning("netease cookie absorb failed",
                            exc_info=True)
        if _code(data.get("code")) != 200:
            raise UpstreamProviderError(self.name, "NetEase public catalogue request rejected")
        return data

    async def playlists(self, limit: int = 30) -> list[CatalogItem]:
        rows, _degraded = await self.playlists_with_status(limit)
        return rows

    async def playlists_with_status(
            self, limit: int = 30) -> tuple[list[CatalogItem], bool]:
        limit = clamp_int(limit, 1, 100, 30)
        self._check_account_key()
        # 推荐歌单 shelf: the logged-in account's personalized playlists
        # first (profile-verified in account_netease; anonymous/bogus
        # calls to that endpoint return generic playlists with code
        # 200). The anonymous hot list is only the fallback — it was
        # the whole shelf before, so recommendations never reflected
        # the account (hot vs personalized overlap 0/30, 2026-12-19).
        try:
            from . import account_netease
            async with asyncio.timeout(8):
                rows = await account_netease.personalized_playlists(limit)
        except Exception as exc:
            if _is_limiter(exc):
                raise
            log.warning("netease personalized shelf failed", exc_info=True)
            rows = None
        if rows:
            # Duplicate ids in the personalized draw counted toward
            # a "full" shelf: [1,1,2,2,3] at limit=5 read healthy
            # (long TTL) while showing three playlists twice.
            # Wrong-kind/provider/blank-title rows likewise.
            deduped = {}
            for row in rows:
                # Normalized identity, like catalog cleaning:
                # "0123" beside "123" (and a "0" placeholder)
                # counted toward a full healthy shelf, then
                # catalog deduped/dropped them and the short
                # shelf pinned for the long TTL.
                rid = row.id.strip()
                if rid.isascii() and rid.isdigit():
                    rid = rid.lstrip("0")
                if row.kind == "playlist" and rid \
                        and row.provider == self.name \
                        and row.title.strip():
                    deduped.setdefault(
                        rid, row if rid == row.id else
                        row.model_copy(update={"id": rid}))
            rows = list(deduped.values())[:limit]
            if rows:
                # Short personalized page != healthy full shelf:
                # it used to pin the short list for shelf_seconds.
                short = len(rows) < limit
                self.degraded_shelf = short
                if short:
                    # Feed the reverify streak like search/detail
                    # degraded answers: a stale session answering
                    # short shelves forever never re-verified.
                    from . import account_netease as _acct
                    _acct.note_degraded()
                    log.warning("netease shelf short personalized "
                                "page playlists=%d limit=%d",
                                len(rows), limit)
                log.info("netease shelf via account playlists=%d",
                         len(rows))
                return rows, short
            log.warning("netease shelf account rows unusable; "
                        "anonymous hot fallback")
        self.degraded_shelf = True
        from . import account_netease
        account_netease.note_degraded()
        log.warning("netease shelf anonymous hot fallback")
        data = await self._get("/playlist/list", cat="全部", order="hot", limit=limit, offset=0)
        found = {}
        for row in _rows(data.get("playlists"))[:1000]:
            if (item := _summary(as_dict(row))):
                found.setdefault(item.id, item)
        return list(found.values())[:limit], True

    async def search_songs(self, query: str, limit: int = 50, offset: int = 0) -> list[CatalogItem]:
        rows, _degraded = await self.search_songs_with_status(
            query, limit, offset)
        return rows

    async def search_songs_with_status(
            self, query: str, limit: int = 50,
            offset: int = 0) -> tuple[list[CatalogItem], bool]:
        rows, degraded, _more = await self.search_page(
            query, limit, offset)
        return rows, degraded

    async def search_page(
            self, query: str, limit: int = 50,
            offset: int = 0) -> tuple[list[CatalogItem], bool, bool]:
        """(rows, degraded, has_more): has_more from songCount,
        not page length -- a full page with deleted/duplicate
        rows filtered out served 20 of 24 with songCount=100
        and length-based paging ended there (measured)."""
        # Clamp before anything reaches the upstream or a slice:
        # limit=-5/offset=-2 rode into the cloudsearch body
        # verbatim and [:limit] then trimmed from the wrong end.
        limit = clamp_int(limit, 1, 100, 50)
        offset = clamp_int(offset, 0, 100000, 0)
        # Send the normalized text, not the raw object: a
        # list/int/whitespace-padded query rode into the
        # cloudsearch body verbatim (form-encoded garbage).
        query = string(query)[:512]
        if not query:
            # Blank query drew a generic page upstream and
            # cached it as a healthy answer for "" (qishui
            # already guards this). The mirror must say
            # degraded too, not keep the last healthy value.
            self.degraded_search = True
            return [], True, False
        self._check_account_key()
        # Anonymous /search/get silently degrades: it answers 10
        # generic, unrelated songs for most queries (晴天/周杰伦/稻香
        # measured 2026-12-19) while the same request with the account
        # cookie — and /cloudsearch/pc either way — returns the real
        # 30. Use cloudsearch (the Swift client's searchDirect shape)
        # with the saved account cookies when present; /search/get
        # with cookies is only the fallback.
        from . import account_netease
        cookies = account_netease.saved_cookies()
        # Cookie present != session alive: cloudsearch answers code
        # 200 either way, so an expired MUSIC_U used to be cached as
        # a healthy answer for the long TTL. Only a recently
        # profile-verified session counts healthy; unverified/stale
        # answers are degraded (short TTL + header) and feed the
        # reverify streak. A known-stale cookie is not sent at all.
        # Only a CONFIRMED stale session degrades the answer;
        # a lapsed freshness window is unverified, not degraded
        # (dig round 6) -- it schedules a reverify instead of
        # stamping degraded headers on a live session's rows.
        degraded = bool(cookies) \
            and account_netease.session_stale()
        if cookies and degraded:
            cookies = {}
        elif cookies:
            account_netease.note_unverified()
        self.degraded_search = degraded
        client = self.shared_client(settings.request_timeout_seconds)

        def parse_search(data):
            # Validate shape here, inside the cloudsearch try: a
            # malformed cloudsearch body (result/songs of the
            # wrong type, songs=null with a nonzero songCount)
            # used to raise only after the fallback window had
            # closed, so /search/get never ran. songs=null with
            # songCount>0 is malformed, not a healthy zero result
            # to cache for the long TTL; songCount==0 with songs
            # present trusts the rows actually returned.
            result = data.get("result") if isinstance(data, dict) else None
            if not isinstance(result, dict):
                raise UpstreamProviderError(
                    self.name, "Missing public catalogue results")
            songs = result.get("songs")
            if isinstance(songs, dict):
                # {id: row} map variant of the list shape.
                songs = list(songs.values())
            if not isinstance(songs, list):
                if songs is None and _code(result.get("songCount")) == 0:
                    return [], False
                raise UpstreamProviderError(
                    self.name, "Missing public catalogue results")
            found = {}
            for row in songs[:1000]:
                if (item := _song(as_dict(row))):
                    found.setdefault(item.id, item)
            if not found and songs:
                # Rows arrived but none parsed: a shell/garbage
                # page, not a healthy zero result to cache for
                # the long TTL (songCount absent read healthy).
                raise UpstreamProviderError(
                    self.name,
                    "Missing public catalogue results")
            if not found:
                # songs=[] with a songCount past this offset is
                # the same malformed shell as songs=null: caching
                # it as a healthy zero-result hid every match
                # for the long TTL instead of falling back.
                count = _code(result.get("songCount"))
                if count is not None and count > offset:
                    raise UpstreamProviderError(
                        self.name,
                        "Missing public catalogue results")
            total = _code(result.get("songCount"))
            # Client advances offset by limit: another page
            # exists iff the total reaches past this window.
            # No total: a raw page that filled the window is
            # the only witness left.
            has_more = (total > offset + limit
                        if total is not None
                        else len(songs) >= limit)
            return list(found.values())[:limit], has_more

        try:
            headers = {"Referer": "https://music.163.com/",
                       # Explicit even when anonymous (jar race,
                       # see _get): a withheld stale cookie must
                       # not re-enter via a concurrent rotation.
                       "Cookie": "; ".join(
                           f"{key}={value}"
                           for key, value in cookies.items())
                       if cookies else ""}
            owner = account_netease.account_identity() \
                if cookies else None
            rotated = {}
            data = await request_json(
                client,
                self.name, "POST", _API + "/cloudsearch/pc",
                data={"s": query, "type": "1", "limit": str(limit),
                      "offset": str(offset), "total": "true"},
                headers=headers,
                _set_cookie_sink=rotated if cookies else None)
            if cookies:
                try:
                    account_netease.absorb_cookies(rotated, owner)
                except Exception:
                    log.warning("netease cookie absorb failed",
                                exc_info=True)
            if _code(as_dict(data).get("code")) != 200:
                raise UpstreamProviderError(
                    self.name, "NetEase cloudsearch request rejected")
            items, has_more = parse_search(data)
        except UpstreamProviderError as exc:
            if _is_limiter(exc):
                # Rate-limited: /search/get on the same host is
                # not a fallback, it is a second hit inside the
                # limiter window (and its failure then masked
                # the typed wait catalog passes through).
                raise
            degraded = True
            self.degraded_search = True
            log.warning("netease cloudsearch failed; /search/get fallback "
                        "logged_in=%s", bool(cookies), exc_info=True)
            data = await self._get("/search/get", cookies=cookies,
                                   s=query, type=1, limit=limit, offset=offset)
            items, has_more = parse_search(data)
        await self._fill_covers(items)
        self.degraded_search = degraded
        if degraded:
            account_netease.note_degraded()
        return items, degraded, has_more

    async def _fill_covers(self, items: list[CatalogItem]) -> None:
        # /search/get albums carry only picId, never picUrl, so search
        # results (and queues built from them) had no artwork at all.
        # One batched song-detail call per page supplies al.picUrl.
        missing = [item for item in items if not item.cover_url]
        if not missing:
            return
        covers: dict[str, str] = {}
        try:
            async def batch_covers(batch):
                query = json.dumps([{"id": int(item.id)} for item in batch],
                                   separators=(",", ":"))
                details = await self._get("/v3/song/detail", c=query)
                found = []
                for raw in _rows(details.get("songs")):
                    raw = as_dict(raw)
                    # Cover fill needs only id+artwork: a detail
                    # row whose title spelling _song rejects
                    # still carries the cover search lacked.
                    song = _song(raw)
                    if song and song.cover_url:
                        found.append(song)
                        continue
                    sid = (_id(raw.get("id"))
                           or _id(raw.get("songId"))
                           or _id(raw.get("trackId")))
                    # Merge field-wise: a shell al={picUrl: null}
                    # shadowed the album cover beside it (the
                    # _song path above already merges).
                    album = as_dict(raw.get("al"))
                    album_alt = as_dict(raw.get("album"))
                    cover = _covers(album.get("picUrl"),
                                    album_alt.get("picUrl"),
                                    album.get("url_cover"),
                                    album_alt.get("url_cover"),
                                    raw.get("picUrl"),
                                    raw.get("coverImgUrl"),
                                    raw.get("cover_url"),
                                    raw.get("url_cover"))
                    if sid and cover:
                        found.append(CatalogItem(
                            id=sid, provider="netease", kind="song",
                            title="x", cover_url=cover))
                return found
            # Batches are independent; serially they stacked an
            # upstream RTT (plus retry) per 50 songs on search.
            # One failed batch must not discard the covers every
            # other batch fetched, and best-effort artwork must
            # not eat the whole search budget: bound the wait,
            # cancel stragglers, keep what landed.
            tasks = [asyncio.create_task(batch_covers(
                missing[start:start + _BATCH]))
                for start in range(0, len(missing), _BATCH)]
            try:
                done, pending = await asyncio.wait(
                    tasks, timeout=self._COVER_FILL_DEADLINE)
            except asyncio.CancelledError:
                for task in tasks:
                    task.cancel()
                raise
            for task in pending:
                task.cancel()
            if pending:
                # Await the cancellations: un-awaited stragglers
                # kept running into the next search, holding the
                # shared client and logging late failures against
                # a request that already answered.
                await asyncio.wait(pending, timeout=1.0)
                log.warning("netease search cover fill deadline "
                            "pending=%d/%d", len(pending), len(tasks))
            for task in done:
                if task.cancelled():
                    continue
                songs = task.exception()
                if songs is not None:
                    log.warning("netease search cover batch failed",
                                exc_info=songs)
                    continue
                for song in task.result():
                    covers[song.id] = song.cover_url
        except UpstreamProviderError:
            # Artwork is best-effort: a detail outage must not fail search.
            log.warning("netease search cover fill failed songs=%d",
                        len(missing), exc_info=True)
        for item in missing:
            if cover := covers.get(item.id):
                item.cover_url = cover

    async def playlist(self, remote_id: str) -> CatalogDetail:
        detail, _degraded = await self.playlist_with_status(remote_id)
        return detail

    async def playlist_with_status(
            self, remote_id: str) -> tuple[CatalogDetail, bool]:
        self._check_account_key()
        if not remote_id or _id(remote_id) != remote_id:
            raise ValueError("Invalid NetEase playlist ID")
        detail_started = time.monotonic()
        detail_deadline = detail_started + self._DETAIL_DEADLINE
        # Account cookie first: anonymous detail answers a shell /
        # truncated trackIds for some playlists the account can see
        # whole. A known-stale cookie is withheld and the answer is
        # degraded (short TTL), like search.
        from . import account_netease
        cookies = account_netease.saved_cookies()
        # Only a CONFIRMED stale session degrades the answer;
        # a lapsed freshness window is unverified, not degraded
        # (dig round 6) -- it schedules a reverify instead of
        # stamping degraded headers on a live session's rows.
        degraded = bool(cookies) \
            and account_netease.session_stale()
        if cookies and degraded:
            cookies = {}
        elif cookies:
            account_netease.note_unverified()
        try:
            data = await self._get("/v6/playlist/detail",
                                   cookies=cookies or None,
                                   id=remote_id, n=10, s=0)
        except UpstreamProviderError as exc:
            if not cookies or _is_limiter(exc):
                # Anonymous retry on the same host inside a
                # limiter window masks the 429/503+Retry-After.
                raise
            log.warning("netease playlist detail with account cookie "
                        "failed; anonymous retry playlist=%s",
                        remote_id, exc_info=True)
            degraded = True
            cookies = {}
            data = await self._get("/v6/playlist/detail",
                                   id=remote_id, n=10, s=0)
        row = as_dict(data.get("playlist"))
        summary = _summary(row)
        if not summary or summary.id != remote_id:
            raise UpstreamProviderError(self.name, "Public playlist unavailable or ID mismatch")

        # Public detail embeds a preview. Its public trackIds define
        # membership and order. Deleted songs leave invalid/zero ids
        # and trackCount drift in real playlists; one dead entry used
        # to blank the whole playlist. Serve the songs that resolve,
        # in playlist order, and only fail when none do.
        preview = row.get("tracks")
        if isinstance(preview, dict):
            preview = list(preview.values())
        preview = as_list(preview)[:10000]
        # Cap membership: a malformed trackIds of a million entries
        # otherwise becomes 20000 batch tasks under the semaphore.
        # trackIds=null/[] (shell-ish detail) must not discard the
        # preview tracks that did arrive: fall back to their ids.
        raw_ids = row.get("trackIds")
        if isinstance(raw_ids, dict):
            raw_ids = list(raw_ids.values())

        def track_id(entry):
            # Bare ids (1, "2", 3.0) and nested spellings
            # ({track: {id}}, {trackId}) are membership too: the
            # old as_dict(entry).get("id") dropped every one, so a
            # variant-shaped trackIds served 1 of 6 tracks as a
            # healthy (long-TTL) detail.
            if isinstance(entry, dict):
                return (_id(entry.get("id"))
                        or _id(entry.get("trackId"))
                        or _id(as_dict(entry.get("track")).get("id"))
                        or _id(as_dict(entry.get("song")).get("id")))
            return _id(entry)

        ids = [i for t in (raw_ids[:10000]
                           if isinstance(raw_ids, list) else [])
               if (i := track_id(t))]
        if not ids:
            ids = [i for t in preview if (i := track_id(t))]
        if summary.track_count and not ids:
            raise UpstreamProviderError(
                self.name, "Incomplete public playlist index")
        songs = {item.id: item for t in preview if (item := _song(as_dict(t)))}
        missing = list(dict.fromkeys(i for i in ids if i not in songs))
        # A large playlist is dozens of 50-song batches; serially
        # each paid an upstream RTT (6s timeout, retried) in front
        # of the shelf, easily eating the whole catalog budget.
        # Bounded-concurrent instead; completeness is still checked
        # over the whole id list before returning.
        semaphore = asyncio.Semaphore(6)

        async def batch_songs(batch):
            nonlocal degraded
            async with semaphore:
                query = json.dumps([{"id": int(i)} for i in batch],
                                   separators=(",", ":"))
                try:
                    details = await self._get(
                        "/v3/song/detail",
                        cookies=cookies or None, c=query)
                except UpstreamProviderError as exc:
                    if not cookies or _is_limiter(exc):
                        raise
                    # Detail page accepted the cookie but a
                    # batch rejected it (rotation mid-flight):
                    # anonymous batches still resolve most
                    # tracks instead of serving a partial list.
                    degraded = True
                    log.warning("netease playlist batch cookie "
                                "rejected; anonymous retry "
                                "playlist=%s", remote_id)
                    details = await self._get(
                        "/v3/song/detail", c=query)
                wanted = set(batch)
                return [song for raw in _rows(details.get("songs"))
                        if (song := _song(as_dict(raw)))
                        and song.id in wanted]

        # One failed batch of a large playlist must not discard the
        # dozens that succeeded: serve the partial list (track_count
        # describes what is served) and only fail when nothing at
        # all resolved.
        failed_batches = 0
        tasks = [asyncio.create_task(batch_songs(
            missing[start:start + _BATCH]))
            for start in range(0, len(missing), _BATCH)]
        if tasks:
            try:
                done, pending = await asyncio.wait(
                    tasks, timeout=max(
                        0.0, detail_deadline - time.monotonic()))
            except asyncio.CancelledError:
                for task in tasks:
                    task.cancel()
                raise
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.wait(pending, timeout=1.0)
                # Deadline, not failure of the whole detail:
                # serve what resolved (preview + landed batches)
                # degraded instead of catalog's cap cancelling
                # everything.
                failed_batches += len(pending)
                log.warning("netease playlist batch deadline "
                            "playlist=%s pending=%d/%d",
                            remote_id, len(pending), len(tasks))
            for task in done:
                if task.cancelled():
                    failed_batches += 1
                    continue
                batch_result = task.exception()
                if batch_result is not None:
                    failed_batches += 1
                    log.warning("netease playlist batch failed "
                                "playlist=%s", remote_id,
                                exc_info=batch_result)
                    continue
                for song in task.result():
                    songs[song.id] = song
        if failed_batches:
            degraded = True
        # raw_ids may be the {id: row} map variant (converted to
        # a list above); counting preview there marked a complete
        # detail degraded on every draw. And membership past the
        # 10000 cap is truncation like a short trackIds list:
        # served healthy, the missing tail never re-drew for the
        # full detail TTL (measured 15000 -> 10000, degraded
        # False).
        raw_membership = (len(raw_ids)
                          if isinstance(raw_ids, (list, dict))
                          else len(preview))
        if raw_membership > 10000:
            degraded = True
            log.warning("netease playlist membership capped "
                        "playlist=%s ids=%d",
                        remote_id, raw_membership)
        if summary.track_count > raw_membership:
            # trackIds truncated/shelled (summary says 100,
            # membership lists 2): the partial list served as
            # healthy and pinned for the full detail TTL, so
            # the missing 98 never re-drew (measured). Short
            # TTL + degraded header, like qishui's truncation.
            # Raw length, not valid ids: a full-length list
            # with deleted/invalid entries is complete
            # membership, not truncation -- degraded there
            # would short-TTL the detail forever.
            degraded = True
            log.warning("netease playlist membership truncated "
                        "playlist=%s track_count=%d ids=%d",
                        remote_id, summary.track_count,
                        raw_membership)
        items = [songs[i] for i in ids if i in songs]
        if ids and not items:
            raise UpstreamProviderError(self.name, "Incomplete public song metadata")
        if len(items) != len(ids):
            log.warning("netease playlist songs unavailable playlist=%s "
                        "served=%d of %d", remote_id, len(items), len(ids))
        if degraded:
            account_netease.note_degraded()
        log.info("netease playlist detail timing playlist=%s "
                 "songs=%d batches=%d degraded=%s ms=%d",
                 remote_id, len(items), len(tasks), degraded,
                 int((time.monotonic() - detail_started) * 1000))
        return CatalogDetail(id=summary.id, provider=self.name, kind="playlist", title=summary.title,
                             subtitle=summary.subtitle, cover_url=summary.cover_url,
                             play_count=summary.play_count,
                             track_count=len(items), items=items), degraded
