import asyncio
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
    # title, nickname or id.
    return str(value).strip()[:4096] if value is not None and not isinstance(value, (dict, list)) else ""


def first_text(*values: Any) -> str:
    return next((text for value in values if (text := string(value))), "")


def image_url(value: Any) -> str:
    if isinstance(value, dict):
        value = value.get("url") or value.get("picUrl") or value.get("uri")
    if isinstance(value, list):
        value = value[0] if value else ""
    url = string(value)
    if not url.startswith(("https://", "http://")):
        return ""
    # NetEase's cover CDN serves the same object over https; the plain-http
    # form it still returns for most playlists is blocked by ATS on iOS
    # and blanked by the licensed export, so upgrade it here once.
    if url.startswith("http://"):
        host = url[7:].split("/", 1)[0].split(":", 1)[0].lower()
        if host == "music.126.net" or host.endswith(".music.126.net"):
            url = "https://" + url[7:]
    return url


def bounded_int(value: Any, default: int = 0) -> int:
    # Cap as well as floor: 1e308 used to become a 309-digit int in
    # play_count/duration_ms JSON. No real count or duration comes
    # near 10**15.
    try:
        return min(10 ** 15, max(0, int(float(value))))
    except (TypeError, ValueError, OverflowError):
        return default
