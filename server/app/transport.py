import asyncio
import json
import logging
import math
import random
import ssl
import time
from datetime import timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

import httpx

logger = logging.getLogger("imun.providers")
_RETRIES = 1
_RETRY_STATUS = {408, 425}
_MAX_BODY_BYTES = 64 * 1024 * 1024
# Per-attempt total budget as a multiple of the client's read
# timeout: httpx timeouts are per-phase inactivity allowances, so
# a slow drip (one byte just inside every read window) held a
# catalog request -- and its _pending slot -- indefinitely, and
# redirect hops each restarted the clock. 3x leaves room for
# connect+TLS+TTFB+body phases that each legitimately take a
# while; catalog's own outer timeouts (16-25s) still bound the
# whole call including retries.
_TOTAL_BUDGET_FACTOR = 3.0
# (provider, host, path) -> (cooldown_until, status, strike_until).
# An upstream that just told us to wait (429/503 + Retry-After)
# was re-hit by every following tap/search for the whole hint
# window: catalog dedupes identical keys, but a different search
# keyword is a different key on the same limited endpoint. Fail
# fast with the remaining wait instead of spending upstream
# quota (and extending some limiters' windows) per tap. Two
# strikes engage it: one spurious 429 must not block a healthy
# endpoint for the full hint, and a success clears the strike.
_cooldowns: dict[tuple[str, str, str],
                 tuple[float, int, float]] = {}
_COOLDOWN_CAP = 256


class UpstreamProviderError(RuntimeError):
    def __init__(self, provider: str, message: str,
                 status_code: int | None = None,
                 retry_after: int | None = None):
        super().__init__(message)
        self.provider = provider
        self.status_code = status_code
        # Clamped upstream Retry-After seconds (429/503), so the
        # catalog layer can pass a sane hint to the client instead
        # of a bare 502 with no wait guidance.
        self.retry_after = retry_after


def parse_retry_after(value: str | None) -> int | None:
    """Retry-After header -> clamped seconds, or None.

    Both forms (delta-seconds and HTTP-date) occur upstream; the
    raw value is attacker/upstream-controlled, so clamp to
    [1, 300] -- an unclamped hint told clients to wait years or
    retry instantly against a rate limiter."""
    if not value:
        return None
    text = value.strip()
    # Delta-seconds variants seen in the wild: "+5", "1.5",
    # a joined duplicate header "5, 10", and absurd digit counts
    # (int() of 5000 digits raises ValueError past Python's
    # conversion cap, which used to read as "no hint" and retry
    # after 1s against a limiter asking for ~forever).
    head = text.split(",", 1)[0].strip()
    digits = head.removeprefix("+").removeprefix("-")
    if digits.isdigit():
        if len(digits) > 9:
            return 1 if head.startswith("-") else 300
        return max(1, min(300, int(head)))
    try:
        fractional = float(head)
    except ValueError:
        fractional = None
    if fractional is not None and math.isfinite(fractional):
        return max(1, min(300, math.ceil(fractional)))
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        # HTTP-dates are GMT by definition; a missing zone marker
        # made .timestamp() read the wall time as server-local
        # (Asia/Shanghai: a +120s hint parsed as already past,
        # clamped to 1s, retry straight into the limiter).
        when = when.replace(tzinfo=timezone.utc)
    seconds = int(when.timestamp() - time.time())
    return max(1, min(300, seconds))


def _cooldown_remaining(key: tuple[str, str, str]) -> tuple[int, int] | None:
    entry = _cooldowns.get(key)
    if entry is None:
        return None
    until, status, strike_until = entry
    now = time.monotonic()
    if until <= now and strike_until <= now:
        _cooldowns.pop(key, None)
        return None
    if until <= now:
        return None  # one strike only; next hit decides
    return status, max(1, math.ceil(until - now))


def _note_cooldown(key: tuple[str, str, str], status: int,
                   seconds: int, force: bool = False) -> None:
    now = time.monotonic()
    entry = _cooldowns.get(key)
    if force or (entry is not None and entry[2] > now):
        # Second strike inside the strike window: engage.
        _cooldowns[key] = (now + seconds, status,
                           now + max(seconds, 60))
        return
    if len(_cooldowns) >= _COOLDOWN_CAP:
        for old in [k for k, (until, _s, strike)
                    in _cooldowns.items()
                    if until <= now and strike <= now]:
            del _cooldowns[old]
        while len(_cooldowns) >= _COOLDOWN_CAP:
            _cooldowns.pop(next(iter(_cooldowns)), None)
    # Strike window is at least 60s, not the hint itself: with
    # Retry-After: 1 the retry wait (1s + jitter) outlived the
    # 1s strike window, so every request reset the strike and
    # the cooldown NEVER engaged -- measured 3 requests = 6
    # upstream 429 hits, cooldown still unengaged.
    _cooldowns[key] = (0.0, status, now + max(seconds, 60))


def _is_tls_failure(exc: BaseException) -> bool:
    seen = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ssl.SSLError):
            return True
        current = current.__cause__ or current.__context__
    return False


def _attempt_budget(client: httpx.AsyncClient, kwargs: dict) -> float:
    timeout = kwargs.get("timeout", client.timeout)
    if isinstance(timeout, httpx.Timeout):
        read = timeout.read or timeout.connect or 6.0
    elif isinstance(timeout, (int, float)) and timeout > 0:
        read = float(timeout)
    else:
        read = 6.0
    return max(1.0, read * _TOTAL_BUDGET_FACTOR)


async def request_json(
    client: httpx.AsyncClient,
    provider: str,
    method: str,
    url: str,
    retry: bool = True,
    **kwargs: object,
) -> dict:
    """Make a JSON request with bounded retries for transient errors.

    The body is streamed with the size cap enforced while reading
    (the old client.request() fully downloaded -- and gzip-
    expanded -- the body before the cap was checked, so the cap
    bounded nothing), error-status bodies are never read at all,
    and one total deadline covers connect, headers and drip.
    """
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        _port = parts.port
    except ValueError:
        raise UpstreamProviderError(
            provider, f"{provider} upstream request failed") from None
    if parts.username or parts.password:
        # Credentials in an upstream URL ride into logs and
        # the Authorization header of a host that never asked.
        raise UpstreamProviderError(
            provider, f"{provider} upstream request failed")
    if parts.scheme not in ("http", "https") or not host:
        # A redirect target or config slip must never turn this
        # into a file/ftp fetch; httpx would raise a bare
        # ValueError/UnsupportedProtocol that escaped as a 500.
        raise UpstreamProviderError(
            provider, f"{provider} upstream request failed")
    path = parts.path or "/"
    cookie_sink = kwargs.pop("_set_cookie_sink", None)
    cooldown_key = (provider, host.lower(), path)
    cooling = _cooldown_remaining(cooldown_key)
    if cooling is not None:
        status, remaining = cooling
        raise UpstreamProviderError(
            provider, f"{provider} upstream returned HTTP {status}",
            status, retry_after=remaining)
    # retry=False for stateful draws (qishui feed pages): the
    # identical payload re-sent after a timeout is a second
    # upstream draw, not a replay of the first.
    retries = (2 if provider == "qishui"
               and path.endswith("/playlist/detail")
               else _RETRIES) if retry else 0
    budget = _attempt_budget(client, kwargs)
    limiter_hits = 0
    for attempt in range(retries + 1):
        try:
            body = await _request_once(
                client, provider, method, url, budget, kwargs,
                attempt, cookie_sink)
            if body is not None:
                _cooldowns.pop(cooldown_key, None)
                return body
            # _request_once returns None only via _RetrySignal,
            # handled below; this line is unreachable.
            raise UpstreamProviderError(
                provider, f"{provider} upstream request failed")
        except _RetrySignal as signal:
            if signal.cooldown_seconds:
                limiter_hits += 1
            if attempt < retries and signal.wait is not None:
                logger.warning(
                    "provider=%s path=%s retry=%d status=%s wait=%.1f",
                    provider, path, attempt + 1,
                    signal.status_code, signal.wait)
                # Jitter: every client that got the same hint
                # retried in the same second, re-tripping the
                # limiter as a herd. The hint is a floor.
                await asyncio.sleep(signal.wait + random.uniform(0, 0.5))
                continue
            if signal.cooldown_seconds:
                # Two limiter answers inside ONE request (the
                # retry was also limited) is already the second
                # strike: engage now instead of needing a whole
                # extra request (2 more upstream hits) to learn.
                _note_cooldown(cooldown_key, signal.status_code or 429,
                               signal.cooldown_seconds,
                               force=limiter_hits >= 2)
            raise UpstreamProviderError(
                provider,
                f"{provider} upstream returned HTTP {signal.status_code}",
                signal.status_code,
                retry_after=signal.retry_after) from None
        except UpstreamProviderError:
            raise
        except httpx.TimeoutException as exc:
            if attempt < retries:
                logger.warning("provider=%s path=%s retry=%d reason=timeout", provider, path, attempt + 1)
                await asyncio.sleep(0.4 * (2**attempt)
                                    + random.uniform(0, 0.4))
                continue
            raise UpstreamProviderError(provider, f"{provider} upstream timed out") from exc
        except (httpx.UnsupportedProtocol, httpx.InvalidURL,
                httpx.TooManyRedirects) as exc:
            # Deterministic (redirect to file/ftp, malformed URL):
            # retrying cannot help and used to double the hit.
            raise UpstreamProviderError(
                provider, f"{provider} upstream request failed") from exc
        except httpx.RequestError as exc:
            if _is_tls_failure(exc):
                # Certificate/TLS failure is deterministic and a
                # security signal; do not retry into it.
                logger.warning(
                    "provider=%s path=%s tls failure", provider, path)
                raise UpstreamProviderError(
                    provider,
                    f"{provider} upstream request failed") from exc
            if attempt < retries:
                logger.warning("provider=%s path=%s retry=%d reason=request_error", provider, path, attempt + 1)
                await asyncio.sleep(0.4 * (2**attempt)
                                    + random.uniform(0, 0.4))
                continue
            raise UpstreamProviderError(provider, f"{provider} upstream request failed") from exc
    raise UpstreamProviderError(provider, f"{provider} upstream request failed")


class _RetrySignal(Exception):
    """Internal: retryable status, with the wait the upstream
    asked for (None = do not retry, raise with the hint)."""

    def __init__(self, status_code: int, wait: float | None,
                 retry_after: int | None,
                 cooldown_seconds: int = 0):
        super().__init__(status_code)
        self.status_code = status_code
        self.wait = wait
        self.retry_after = retry_after
        self.cooldown_seconds = cooldown_seconds


async def _request_once(client, provider, method, url, budget,
                        kwargs, attempt, cookie_sink=None) -> dict:
    deadline = time.monotonic() + budget

    async def remaining() -> float:
        left = deadline - time.monotonic()
        if left <= 0:
            raise httpx.ReadTimeout("upstream total budget exceeded")
        return left

    # Enter the stream under the same deadline: connect/header
    # drip is phase-timed by httpx, not total-timed.
    stream_ctx = client.stream(method, url, **kwargs)
    try:
        response = await asyncio.wait_for(
            stream_ctx.__aenter__(), await remaining())
    except asyncio.TimeoutError:
        raise httpx.ReadTimeout(
            "upstream total budget exceeded") from None
    try:
        status = response.status_code
        if cookie_sink is not None:
            # Capture rotation from THIS response's headers:
            # reading the shared client jar after the call raced
            # a concurrent request's clear-on-acquire (rotation
            # lost) or absorbed another request's cookies.
            try:
                for raw in response.headers.get_list("set-cookie"):
                    pair = raw.split(";", 1)[0]
                    name, sep, value = pair.partition("=")
                    if sep and name.strip():
                        cookie_sink[name.strip()] = value.strip()
            except Exception:
                pass
        if status == 429 or status in _RETRY_STATUS or status >= 500:
            # Never read an error body: a 429/500 carrying a
            # gzip bomb or a slow drip delayed (or OOM'd) the
            # retry decision itself.
            hint = parse_retry_after(
                response.headers.get("retry-after"))
            if status == 429:
                if hint is None or hint <= 5:
                    raise _RetrySignal(
                        status, float(hint or 1), hint or 60,
                        cooldown_seconds=hint or 15)
                raise _RetrySignal(status, None, hint,
                                   cooldown_seconds=hint)
            if hint is not None and hint > 5:
                # 5xx/408/425 with a real wait: the old code
                # retried after 0.4s regardless, straight back
                # into the limiter/maintenance window. Only 503
                # engaged the cooldown; a 500/408/425 with
                # Retry-After was re-hit by every following tap
                # (measured 3 taps = 3 hits, no cooldown).
                raise _RetrySignal(
                    status, None, hint,
                    cooldown_seconds=hint)
            raise _RetrySignal(
                status,
                float(hint) if hint else 0.4 * (2 ** attempt),
                hint,
                # A small-hint limiter answer still counts as a
                # strike: without it a 503+Retry-After:3 was
                # re-hit by every tap forever (the retry inside
                # one request is the second strike and engages).
                cooldown_seconds=hint or 0)
        if not 200 <= status < 300:
            hint = parse_retry_after(
                response.headers.get("retry-after"))
            if status in (403, 408, 425) and hint:
                # A limiter/maintenance 403/408/425 carrying a
                # real Retry-After: catalog maps it to 503+hint,
                # but transport never noted a cooldown, so every
                # following tap re-hit the upstream inside the
                # window it was told to wait out (measured
                # 403+Retry-After:120 x3 taps = 3 hits). Route
                # through the same two-strike cooldown as 429.
                raise _RetrySignal(status, None, hint,
                                   cooldown_seconds=hint)
            raise UpstreamProviderError(
                provider,
                f"{provider} upstream returned HTTP {status}",
                status,
                retry_after=hint)
        chunks = []
        total = 0
        stream = response.aiter_bytes(64 * 1024)
        while True:
            try:
                chunk = await asyncio.wait_for(
                    stream.__anext__(), await remaining())
            except StopAsyncIteration:
                break
            except asyncio.TimeoutError:
                raise httpx.ReadTimeout(
                    "upstream total budget exceeded") from None
            total += len(chunk)
            if total > _MAX_BODY_BYTES:
                raise UpstreamProviderError(
                    provider,
                    f"{provider} upstream returned an oversized body")
            chunks.append(chunk)
        content = b"".join(chunks)
    finally:
        await stream_ctx.__aexit__(None, None, None)
    if status == 204 and not content:
        # No-content is a successful empty answer, not invalid
        # JSON to fail the whole provider call on.
        return {}
    try:
        text = content.decode(response.encoding or "utf-8")
    except (UnicodeDecodeError, LookupError) as exc:
        raise UpstreamProviderError(
            provider,
            f"{provider} upstream returned invalid JSON") from exc
    try:
        # A fat playlist detail is MBs of JSON; parsing it
        # inline stalls the loop for every other request.
        if len(content) > 256 * 1024:
            body = await asyncio.to_thread(json.loads, text)
        else:
            body = json.loads(text)
    except (ValueError, RecursionError) as exc:
        # RecursionError: a deeply nested body (100k '[') is
        # malformed input, not a server bug to 500 on.
        raise UpstreamProviderError(
            provider,
            f"{provider} upstream returned invalid JSON") from exc
    if not isinstance(body, dict):
        raise UpstreamProviderError(
            provider,
            f"{provider} upstream returned an unexpected JSON shape")
    return body
