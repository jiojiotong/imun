import asyncio
import json
import logging
from urllib.parse import urlsplit

import httpx

logger = logging.getLogger("imun.providers")
_RETRIES = 1
_RETRY_STATUS = {408, 425}


class UpstreamProviderError(RuntimeError):
    def __init__(self, provider: str, message: str, status_code: int | None = None):
        super().__init__(message)
        self.provider = provider
        self.status_code = status_code


async def request_json(
    client: httpx.AsyncClient,
    provider: str,
    method: str,
    url: str,
    **kwargs: object,
) -> dict:
    """Make a JSON request with bounded retries for transient errors."""
    path = urlsplit(url).path or "/"
    retries = 2 if provider == "qishui" and path.endswith("/playlist/detail") else _RETRIES
    for attempt in range(retries + 1):
        try:
            response = await client.request(method, url, **kwargs)
            retryable = response.status_code in _RETRY_STATUS or response.status_code >= 500
            if retryable and attempt < retries:
                logger.warning("provider=%s path=%s retry=%d status=%d", provider, path, attempt + 1, response.status_code)
                await asyncio.sleep(0.4 * (2**attempt))
                continue
            if not 200 <= response.status_code < 300:
                raise UpstreamProviderError(
                    provider, f"{provider} upstream returned HTTP {response.status_code}", response.status_code
                )
            if len(response.content) > 64 * 1024 * 1024:
                raise UpstreamProviderError(
                    provider,
                    f"{provider} upstream returned an oversized body")
            try:
                # A fat playlist detail is MBs of JSON; parsing it
                # inline stalls the loop for every other request.
                if len(response.content) > 256 * 1024:
                    body = await asyncio.to_thread(response.json)
                else:
                    body = response.json()
            except (ValueError, json.JSONDecodeError) as exc:
                raise UpstreamProviderError(provider, f"{provider} upstream returned invalid JSON") from exc
            if not isinstance(body, dict):
                raise UpstreamProviderError(provider, f"{provider} upstream returned an unexpected JSON shape")
            return body
        except UpstreamProviderError:
            raise
        except httpx.TimeoutException as exc:
            if attempt < retries:
                logger.warning("provider=%s path=%s retry=%d reason=timeout", provider, path, attempt + 1)
                await asyncio.sleep(0.4 * (2**attempt))
                continue
            raise UpstreamProviderError(provider, f"{provider} upstream timed out") from exc
        except httpx.RequestError as exc:
            if attempt < retries:
                logger.warning("provider=%s path=%s retry=%d reason=request_error", provider, path, attempt + 1)
                await asyncio.sleep(0.4 * (2**attempt))
                continue
            raise UpstreamProviderError(provider, f"{provider} upstream request failed") from exc
    raise UpstreamProviderError(provider, f"{provider} upstream request failed")
