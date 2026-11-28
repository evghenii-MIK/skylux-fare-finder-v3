"""HTTP-транспорт для адаптеров провайдеров (P1, P2, P3, R5 из код-ревью).

* один ``httpx.AsyncClient`` на процесс (создаётся в lifespan, сюда передаётся);
* общий ``asyncio.Semaphore`` ограничивает число одновременных запросов;
* общий ``AsyncRateLimiter`` ограничивает частоту;
* ретраи tenacity с экспоненциальным backoff + jitter на 5xx, таймауты и сетевые сбои;
* 429: уважаем ``Retry-After`` (и ставим на паузу весь лимитер), а если сервис
  просит ждать дольше ``retry_after_cap`` — сдаёмся и отдаём ``RateLimitedError``.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import email.utils
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx
from tenacity import (
    AsyncRetrying,
    RetryCallState,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential_jitter,
)

from app.errors import (
    RateLimitedError,
    UpstreamAuthError,
    UpstreamError,
    UpstreamTimeoutError,
)
from app.ratelimit import AsyncRateLimiter

log = logging.getLogger(__name__)

USER_AGENT = "SkyLux-FareFinder/3.0 (+internal B2B tool)"

# Парсер тела ошибки конкретного провайдера: response -> (upstream_code, message)
ErrorParser = Callable[[httpx.Response], tuple[str | None, str]]
Sleep = Callable[[float], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    attempts: int = 3
    base_delay: float = 0.5
    max_delay: float = 8.0
    retry_after_cap: float = 30.0


def build_http_client(
    *,
    connect_timeout: float,
    read_timeout: float,
    max_connections: int,
    transport: httpx.AsyncBaseTransport | None = None,
) -> httpx.AsyncClient:
    """Единственное место, где создаётся AsyncClient (вызывается из lifespan)."""
    return httpx.AsyncClient(
        timeout=httpx.Timeout(read_timeout, connect=connect_timeout),
        limits=httpx.Limits(max_connections=max_connections, max_keepalive_connections=max_connections),
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        transport=transport,
        follow_redirects=False,
    )


def parse_retry_after(value: str | None, *, now: dt.datetime | None = None) -> float | None:
    """Retry-After бывает в секундах или HTTP-датой (RFC 9110 §10.2.3)."""
    if not value:
        return None
    value = value.strip()
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=dt.UTC)
    now = now or dt.datetime.now(dt.UTC)
    return max(0.0, (when - now).total_seconds())


def default_error_parser(response: httpx.Response) -> tuple[str | None, str]:
    return None, f"HTTP {response.status_code}"


class _BackoffOrRetryAfter:
    """tenacity wait: Retry-After для 429, иначе экспонента с jitter."""

    def __init__(self, policy: RetryPolicy) -> None:
        self._exp = wait_exponential_jitter(multiplier=policy.base_delay, max=policy.max_delay)

    def __call__(self, state: RetryCallState) -> float:
        exc = state.outcome.exception() if state.outcome else None
        if isinstance(exc, RateLimitedError) and exc.retry_after is not None:
            return exc.retry_after
        return self._exp(state)


class HttpTransport:
    def __init__(
        self,
        *,
        provider: str,
        client: httpx.AsyncClient,
        semaphore: asyncio.Semaphore,
        limiter: AsyncRateLimiter,
        policy: RetryPolicy = RetryPolicy(),
        error_parser: ErrorParser = default_error_parser,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self.provider = provider
        self._client = client
        self._semaphore = semaphore
        self._limiter = limiter
        self._policy = policy
        self._error_parser = error_parser
        self._sleep = sleep

    @property
    def client(self) -> httpx.AsyncClient:
        return self._client

    def _should_retry(self, exc: BaseException) -> bool:
        if isinstance(exc, RateLimitedError):
            return exc.retry_after is None or exc.retry_after <= self._policy.retry_after_cap
        return isinstance(exc, UpstreamError) and exc.retryable

    async def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        """Выполнить запрос с ретраями. Возвращает только 2xx, иначе бросает UpstreamError."""
        retrying = AsyncRetrying(
            stop=stop_after_attempt(self._policy.attempts),
            wait=_BackoffOrRetryAfter(self._policy),
            retry=retry_if_exception(self._should_retry),
            sleep=self._sleep,
            reraise=True,
            before_sleep=self._log_retry,
        )
        async for attempt in retrying:
            with attempt:
                return await self._once(method, url, **kwargs)
        raise AssertionError("unreachable")  # pragma: no cover

    async def _once(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        async with self._semaphore:
            await self._limiter.acquire()
            try:
                response = await self._client.request(method, url, **kwargs)
            except httpx.TimeoutException as exc:
                raise UpstreamTimeoutError(f"timeout: {type(exc).__name__}", provider=self.provider) from exc
            except httpx.TransportError as exc:
                raise UpstreamError(
                    f"network error: {type(exc).__name__}", provider=self.provider, retryable=True
                ) from exc
        return self._check(response)

    def _check(self, response: httpx.Response) -> httpx.Response:
        status = response.status_code
        if 200 <= status < 300:
            return response

        upstream_code, message = self._error_parser(response)
        if status == 429:
            retry_after = parse_retry_after(response.headers.get("Retry-After"))
            if retry_after is not None:
                self._limiter.pause(min(retry_after, self._policy.retry_after_cap))
            raise RateLimitedError(f"rate limited: {message}", provider=self.provider, retry_after=retry_after)
        if status in (401, 403):
            raise UpstreamAuthError(f"auth failed: {message}", provider=self.provider, upstream_status=status)
        retryable = status >= 500 or status == 408
        raise UpstreamError(
            message,
            provider=self.provider,
            upstream_status=status,
            upstream_code=upstream_code,
            retryable=retryable,
        )

    def _log_retry(self, state: RetryCallState) -> None:
        exc = state.outcome.exception() if state.outcome else None
        delay = state.next_action.sleep if state.next_action else 0
        log.warning(
            "upstream retry provider=%s attempt=%d in=%.2fs error=%s",
            self.provider,
            state.attempt_number,
            delay,
            getattr(exc, "code", type(exc).__name__),
        )
