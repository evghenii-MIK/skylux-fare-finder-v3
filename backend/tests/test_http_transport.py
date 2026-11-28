from __future__ import annotations

import asyncio
import datetime as dt

import httpx
import pytest

from app.errors import RateLimitedError, UpstreamAuthError, UpstreamError, UpstreamTimeoutError
from app.providers.http import HttpTransport, RetryPolicy, build_http_client, parse_retry_after
from app.ratelimit import AsyncRateLimiter

URL = "https://fares.test/v1/search"


def make_transport(handler, sleep, *, concurrency=4, policy=None, limiter=None):
    client = build_http_client(
        connect_timeout=1, read_timeout=1, max_connections=8, transport=httpx.MockTransport(handler)
    )
    t = HttpTransport(
        provider="test",
        client=client,
        semaphore=asyncio.Semaphore(concurrency),
        limiter=limiter or AsyncRateLimiter(1000, 1000),
        policy=policy or RetryPolicy(attempts=3, base_delay=0.5, max_delay=8, retry_after_cap=30),
        error_parser=lambda r: ("E42", f"upstream says {r.status_code}"),
        sleep=sleep,
    )
    return t, client


def sequence(*responses):
    """Обработчик MockTransport, отдающий ответы по очереди (исключения — бросает)."""
    it = iter(responses)
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        item = next(it)
        if isinstance(item, Exception):
            raise item
        return item

    handler.calls = calls  # type: ignore[attr-defined]
    return handler


async def test_retries_5xx_with_exponential_backoff(recording_sleep):
    h = sequence(httpx.Response(503), httpx.Response(502), httpx.Response(200, json={"ok": 1}))
    t, client = make_transport(h, recording_sleep)
    resp = await t.request("GET", URL)
    assert resp.json() == {"ok": 1}
    assert len(h.calls) == 3
    assert len(recording_sleep.delays) == 2
    assert all(0 < d <= 8 for d in recording_sleep.delays)
    await client.aclose()


async def test_gives_up_after_max_attempts(recording_sleep):
    h = sequence(*[httpx.Response(500)] * 3)
    t, client = make_transport(h, recording_sleep)
    with pytest.raises(UpstreamError) as ei:
        await t.request("GET", URL)
    assert ei.value.upstream_status == 500
    assert ei.value.upstream_code == "E42"
    assert len(h.calls) == 3
    await client.aclose()


async def test_retries_timeouts_and_network_errors(recording_sleep):
    h = sequence(httpx.ReadTimeout("slow"), httpx.ConnectError("down"), httpx.Response(200, json={}))
    t, client = make_transport(h, recording_sleep)
    assert (await t.request("GET", URL)).status_code == 200
    assert len(h.calls) == 3
    await client.aclose()


async def test_timeout_exhausted_raises_typed_error(recording_sleep):
    h = sequence(*[httpx.ReadTimeout("slow")] * 3)
    t, client = make_transport(h, recording_sleep)
    with pytest.raises(UpstreamTimeoutError):
        await t.request("GET", URL)
    await client.aclose()


async def test_429_respects_retry_after_and_pauses_limiter(recording_sleep):
    limiter = AsyncRateLimiter(1000, 1000, clock=recording_sleep.clock, sleep=recording_sleep)
    h = sequence(httpx.Response(429, headers={"Retry-After": "2"}), httpx.Response(200, json={}))
    t, client = make_transport(h, recording_sleep, limiter=limiter)
    assert (await t.request("GET", URL)).status_code == 200
    # tenacity ждёт ровно Retry-After, без экспоненты; лимитер был поставлен на паузу
    assert recording_sleep.delays == [pytest.approx(2.0)]
    assert limiter.paused_for == 0
    await client.aclose()


async def test_429_with_too_long_retry_after_is_not_retried(recording_sleep):
    h = sequence(httpx.Response(429, headers={"Retry-After": "600"}))
    t, client = make_transport(h, recording_sleep)
    with pytest.raises(RateLimitedError) as ei:
        await t.request("GET", URL)
    assert ei.value.retry_after == 600
    assert len(h.calls) == 1
    await client.aclose()


@pytest.mark.parametrize("status", [400, 404, 422])
async def test_client_errors_are_not_retried(recording_sleep, status):
    h = sequence(httpx.Response(status))
    t, client = make_transport(h, recording_sleep)
    with pytest.raises(UpstreamError) as ei:
        await t.request("GET", URL)
    assert not ei.value.retryable
    assert len(h.calls) == 1
    await client.aclose()


async def test_auth_errors_are_typed_and_not_retried(recording_sleep):
    h = sequence(httpx.Response(401))
    t, client = make_transport(h, recording_sleep)
    with pytest.raises(UpstreamAuthError):
        await t.request("GET", URL)
    assert len(h.calls) == 1
    await client.aclose()


async def test_semaphore_caps_concurrency():
    active = 0
    peak = 0

    async def handler(request):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1
        return httpx.Response(200, json={})

    t, client = make_transport(handler, asyncio.sleep, concurrency=3)
    await asyncio.gather(*(t.request("GET", URL) for _ in range(12)))
    assert peak == 3
    await client.aclose()


async def test_single_client_is_reused_for_all_requests(recording_sleep):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={})

    t, client = make_transport(handler, recording_sleep)
    for _ in range(5):
        await t.request("GET", URL)
    assert t.client is client
    assert len(seen) == 5
    assert seen[0].headers["User-Agent"].startswith("SkyLux-FareFinder/")
    await client.aclose()


def test_parse_retry_after_formats():
    now = dt.datetime(2026, 1, 1, 12, 0, 0, tzinfo=dt.UTC)
    assert parse_retry_after("5") == 5
    assert parse_retry_after("Thu, 01 Jan 2026 12:00:30 GMT", now=now) == pytest.approx(30)
    assert parse_retry_after("garbage") is None
    assert parse_retry_after(None) is None
    assert parse_retry_after("-3") == 0
