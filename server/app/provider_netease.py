"""NetEase catalogue: account-personalized shelf/search when the server
account is logged in, public anonymous endpoints as fallback."""
import asyncio
import json
import logging


from .config import settings
from .provider_base import CatalogProvider, as_dict, as_list, bounded_int, cover_url, is_private_row, string
from .schemas import CatalogDetail, CatalogItem
from .transport import UpstreamProviderError, request_json

log = logging.getLogger('imun.netease_catalog')

_API = "https://music.163.com/api"
_BATCH = 50


def _id(value: object) -> str:
    text = string(value)
    return text if text.isascii() and text.isdigit() and len(text) <= 20 and text[0] != "0" else ""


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
    if text.isascii() and text.removeprefix("-").isdigit() \
            and len(text) <= 9:
        return int(text)
    return None


def _rows(value: object) -> list:
    if not isinstance(value, list):
        raise UpstreamProviderError("netease", "Missing public catalogue results")
    return value


def _song(row: dict) -> CatalogItem | None:
    sid, title = _id(row.get("id")), string(row.get("name"))
    if not sid or not title:
        return None
    artists = [a for a in as_list(row.get("ar") or row.get("artists"))[:32]
               if isinstance(a, dict) and string(a.get("name"))]
    first = artists[0] if artists else {}
    names = " / ".join(string(a["name"]) for a in artists)
    album = as_dict(row.get("al") or row.get("album"))
    metadata = {"artist": string(first.get("name")), "artist_id": _id(first.get("id")),
                "artists": names, "album": string(album.get("name")), "album_id": _id(album.get("id"))}
    return CatalogItem(
        id=sid, provider="netease", kind="song", title=title, subtitle=names or metadata["album"],
        cover_url=cover_url(album.get("picUrl"), row.get("picUrl")), play_count=bounded_int(row.get("playCount")),
        duration_ms=bounded_int(row.get("dt") or row.get("duration")) or None,
        metadata={k: v for k, v in metadata.items() if v},
    )


def _summary(row: dict) -> CatalogItem | None:
    pid, title = _id(row.get("id")), string(row.get("name"))
    if not pid or not title or is_private_row(row):
        return None
    return CatalogItem(
        id=pid, provider="netease", kind="playlist", title=title,
        subtitle=string(as_dict(row.get("creator")).get("nickname")),
        cover_url=cover_url(row.get("coverImgUrl"), row.get("picUrl")), play_count=bounded_int(row.get("playCount")),
        track_count=bounded_int(row.get("trackCount")),
    )


class NeteaseCatalog(CatalogProvider):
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
        extra = {}
        if cookies:
            extra["headers"] = {"Cookie": "; ".join(
                f"{key}={value}" for key, value in cookies.items())}
        client = self.shared_client(settings.request_timeout_seconds)
        data = await request_json(
            client, self.name, "GET", _API + path, params=params, **extra)
        if cookies:
            # Set-Cookie rotation lands in the shared jar even
            # though the account cookie rode as a header; persist
            # it or the on-disk session ages out behind the jar.
            try:
                from . import account_netease
                account_netease.absorb_cookies(
                    {name: client.cookies[name]
                     for name in client.cookies})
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
        except Exception:
            log.warning("netease personalized shelf failed", exc_info=True)
            rows = None
        if rows:
            rows = rows[:limit]
            # Short personalized page != healthy full shelf: it
            # used to pin the short list for shelf_seconds.
            short = len(rows) < limit
            self.degraded_shelf = short
            if short:
                log.warning("netease shelf short personalized page "
                            "playlists=%d limit=%d", len(rows), limit)
            log.info("netease shelf via account playlists=%d", len(rows))
            return rows, short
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
        degraded = bool(cookies) and not account_netease.session_fresh()
        if cookies and account_netease.session_stale():
            cookies = {}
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
            if not isinstance(songs, list):
                if songs is None and _code(result.get("songCount")) == 0:
                    return []
                raise UpstreamProviderError(
                    self.name, "Missing public catalogue results")
            found = {}
            for row in songs[:1000]:
                if (item := _song(as_dict(row))):
                    found.setdefault(item.id, item)
            return list(found.values())[:limit]

        try:
            headers = {"Referer": "https://music.163.com/"}
            if cookies:
                headers["Cookie"] = "; ".join(
                    f"{key}={value}" for key, value in cookies.items())
            data = await request_json(
                client,
                self.name, "POST", _API + "/cloudsearch/pc",
                data={"s": query, "type": "1", "limit": str(limit),
                      "offset": str(offset), "total": "true"},
                headers=headers)
            if cookies:
                try:
                    account_netease.absorb_cookies(
                        {name: client.cookies[name]
                         for name in client.cookies})
                except Exception:
                    log.warning("netease cookie absorb failed",
                                exc_info=True)
            if _code(as_dict(data).get("code")) != 200:
                raise UpstreamProviderError(
                    self.name, "NetEase cloudsearch request rejected")
            items = parse_search(data)
        except UpstreamProviderError:
            degraded = True
            self.degraded_search = True
            log.warning("netease cloudsearch failed; /search/get fallback "
                        "logged_in=%s", bool(cookies), exc_info=True)
            data = await self._get("/search/get", cookies=cookies,
                                   s=query, type=1, limit=limit, offset=offset)
            items = parse_search(data)
        await self._fill_covers(items)
        self.degraded_search = degraded
        if degraded:
            account_netease.note_degraded()
        return items, degraded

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
                return [song for raw in _rows(details.get("songs"))
                        if (song := _song(as_dict(raw))) and song.cover_url]
            # Batches are independent; serially they stacked an
            # upstream RTT (plus retry) per 50 songs on search.
            # return_exceptions: one failed batch used to discard the
            # covers every other batch had already fetched.
            for songs in await asyncio.gather(*(
                    batch_covers(missing[start:start + _BATCH])
                    for start in range(0, len(missing), _BATCH)),
                    return_exceptions=True):
                if isinstance(songs, Exception):
                    log.warning("netease search cover batch failed",
                                exc_info=songs)
                    continue
                for song in songs:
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
        # Account cookie first: anonymous detail answers a shell /
        # truncated trackIds for some playlists the account can see
        # whole. A known-stale cookie is withheld and the answer is
        # degraded (short TTL), like search.
        from . import account_netease
        cookies = account_netease.saved_cookies()
        degraded = bool(cookies) and not account_netease.session_fresh()
        if cookies and account_netease.session_stale():
            cookies = {}
        try:
            data = await self._get("/v6/playlist/detail",
                                   cookies=cookies or None,
                                   id=remote_id, n=10, s=0)
        except UpstreamProviderError:
            if not cookies:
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
        preview = as_list(row.get("tracks"))[:10000]
        # Cap membership: a malformed trackIds of a million entries
        # otherwise becomes 20000 batch tasks under the semaphore.
        # trackIds=null/[] (shell-ish detail) must not discard the
        # preview tracks that did arrive: fall back to their ids.
        raw_ids = row.get("trackIds")
        ids = [i for t in (raw_ids[:10000]
                           if isinstance(raw_ids, list) else [])
               if (i := _id(as_dict(t).get("id")))]
        if not ids:
            ids = [i for t in preview
                   if (i := _id(as_dict(t).get("id")))]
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
            async with semaphore:
                query = json.dumps([{"id": int(i)} for i in batch],
                                   separators=(",", ":"))
                details = await self._get("/v3/song/detail",
                                          cookies=cookies or None,
                                          c=query)
                wanted = set(batch)
                return [song for raw in _rows(details.get("songs"))
                        if (song := _song(as_dict(raw)))
                        and song.id in wanted]

        # One failed batch of a large playlist must not discard the
        # dozens that succeeded: serve the partial list (track_count
        # describes what is served) and only fail when nothing at
        # all resolved.
        failed_batches = 0
        for batch_result in await asyncio.gather(*(
                batch_songs(missing[start:start + _BATCH])
                for start in range(0, len(missing), _BATCH)),
                return_exceptions=True):
            if isinstance(batch_result, Exception):
                failed_batches += 1
                log.warning("netease playlist batch failed playlist=%s",
                            remote_id, exc_info=batch_result)
                continue
            for song in batch_result:
                songs[song.id] = song
        if failed_batches:
            degraded = True
        items = [songs[i] for i in ids if i in songs]
        if ids and not items:
            raise UpstreamProviderError(self.name, "Incomplete public song metadata")
        if len(items) != len(ids):
            log.warning("netease playlist songs unavailable playlist=%s "
                        "served=%d of %d", remote_id, len(items), len(ids))
        if degraded:
            account_netease.note_degraded()
        return CatalogDetail(id=summary.id, provider=self.name, kind="playlist", title=summary.title,
                             subtitle=summary.subtitle, cover_url=summary.cover_url,
                             track_count=len(items), items=items), degraded
