from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from app.errors import ProviderConfigError, UpstreamError
from app.models import Cabin, FareQuery, FareQueryLeg, LegRole, Passengers
from app.providers.amadeus import AmadeusProvider, amadeus_error_parser, build_offers_body
from app.providers.http import HttpTransport, RetryPolicy, build_http_client
from app.ratelimit import AsyncRateLimiter
from tests.conftest import future

BASE = "https://amadeus.test"


def fake_return_query() -> FareQuery:
    return FareQuery(
        legs=(
            FareQueryLeg(origin="DFW", destination="CDG", date=future(30), cabin=Cabin.BUSINESS),
            FareQueryLeg(origin="BCN", destination="JFK", date=future(60), role=LegRole.FAKE_RETURN),
        ),
        passengers=Passengers(adults=2, infants=1),
    )


OFFER = {
    "id": "1",
    "price": {"currency": "USD", "grandTotal": "2474.09"},
    "validatingAirlineCodes": ["AF"],
    "itineraries": [
        {
            "segments": [
                {
                    "id": "1",
                    "carrierCode": "AF",
                    "number": "21",
                    "departure": {"iataCode": "DFW", "at": "2026-12-27T17:00:00"},
                    "arrival": {"iataCode": "CDG", "at": "2026-12-28T09:00:00"},
                }
            ]
        },
        {
            "segments": [
                {
                    "id": "2",
                    "carrierCode": "DL",
                    "number": "169",
                    "departure": {"iataCode": "BCN", "at": "2027-01-26T10:00:00"},
                    "arrival": {"iataCode": "JFK", "at": "2027-01-26T13:00:00"},
                }
            ]
        },
    ],
    "travelerPricings": [
        {
            "fareDetailsBySegment": [
                {"segmentId": "1", "cabin": "BUSINESS", "class": "Z"},
                {"segmentId": "2", "cabin": "ECONOMY", "class": "V"},
            ]
        }
    ],
}


class Api:
    """Мини-эмулятор Amadeus для MockTransport."""

    def __init__(self, offers_responses):
        self.offers_responses = list(offers_responses)
        self.token_calls = 0
        self.offer_calls: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/security/oauth2/token":
            self.token_calls += 1
            return httpx.Response(200, json={"access_token": f"tok{self.token_calls}", "expires_in": 1799})
        self.offer_calls.append(request)
        return self.offers_responses.pop(0)


def make_provider(api, *, configured=True):
    client = build_http_client(connect_timeout=1, read_timeout=1, max_connections=4, transport=httpx.MockTransport(api))

    async def no_sleep(_):
        await asyncio.sleep(0)

    t = HttpTransport(
        provider="amadeus",
        client=client,
        semaphore=asyncio.Semaphore(2),
        limiter=AsyncRateLimiter(1000, 1000),
        policy=RetryPolicy(attempts=3, base_delay=0, max_delay=0),
        error_parser=amadeus_error_parser,
        sleep=no_sleep,
    )
    p = AmadeusProvider(
        t,
        base_url=BASE,
        client_id="id" if configured else None,
        client_secret="secret" if configured else None,
    )
    return p, client


def test_body_restricts_cabin_only_on_flown_legs_and_maps_travelers():
    body = build_offers_body(fake_return_query())
    assert body["searchCriteria"]["flightFilters"]["cabinRestrictions"] == [
        {"cabin": "BUSINESS", "coverage": "ALL_SEGMENTS", "originDestinationIds": ["1"]}
    ]
    types = [t["travelerType"] for t in body["travelers"]]
    assert types == ["ADULT", "ADULT", "HELD_INFANT"]
    assert body["travelers"][2]["associatedAdultId"] == "1"
    assert body["searchCriteria"]["maxFlightOffers"] == 20


async def test_parses_offer_with_real_cabins_and_unused_flags():
    api = Api([httpx.Response(200, json={"data": [OFFER]})])
    p, client = make_provider(api)
    [opt] = await p.search(fake_return_query())
    assert str(opt.price) == "2474.09"
    main, fake = opt.slices
    assert (main.segments[0].cabin, main.segments[0].booking_code, main.unused) == (Cabin.BUSINESS, "Z", False)
    assert (fake.segments[0].cabin, fake.segments[0].booking_code, fake.unused) == (Cabin.ECONOMY, "V", True)
    sent = json.loads(api.offer_calls[0].content)
    assert sent["originDestinations"][1]["originLocationCode"] == "BCN"
    assert api.offer_calls[0].headers["Authorization"] == "Bearer tok1"
    await client.aclose()


async def test_error_inside_200_is_upstream_error_not_empty_success():
    """R1: внутренняя ошибка в ответе 200 не должна стать «0 рейсов»."""
    body = {"errors": [{"status": 500, "code": 141, "title": "SYSTEM ERROR HAS OCCURRED"}]}
    api = Api([httpx.Response(200, json=body)])
    p, client = make_provider(api)
    with pytest.raises(UpstreamError) as ei:
        await p.search(fake_return_query())
    assert ei.value.upstream_code == "141"
    await client.aclose()


@pytest.mark.parametrize("payload", [{}, {"data": None}, {"meta": {}}, ["not", "a", "dict"]])
async def test_malformed_body_is_upstream_error(payload):
    api = Api([httpx.Response(200, json=payload)])
    p, client = make_provider(api)
    with pytest.raises(UpstreamError):
        await p.search(fake_return_query())
    await client.aclose()


async def test_empty_data_is_a_valid_empty_result():
    api = Api([httpx.Response(200, json={"data": []})])
    p, client = make_provider(api)
    assert await p.search(fake_return_query()) == []
    await client.aclose()


async def test_token_is_cached_between_searches():
    api = Api([httpx.Response(200, json={"data": []}), httpx.Response(200, json={"data": []})])
    p, client = make_provider(api)
    await p.search(fake_return_query())
    await p.search(fake_return_query())
    assert api.token_calls == 1
    await client.aclose()


async def test_expired_token_is_refreshed_once_on_401():
    api = Api([httpx.Response(401, json={"errors": [{"code": 38190, "title": "Invalid access token"}]}),
               httpx.Response(200, json={"data": [OFFER]})])
    p, client = make_provider(api)
    assert len(await p.search(fake_return_query())) == 1
    assert api.token_calls == 2
    assert api.offer_calls[1].headers["Authorization"] == "Bearer tok2"
    await client.aclose()


async def test_400_carries_upstream_code_and_short_message():
    body = {"errors": [{"status": 400, "code": 477, "title": "INVALID FORMAT", "detail": "bad date"}]}
    api = Api([httpx.Response(400, json=body)])
    p, client = make_provider(api)
    with pytest.raises(UpstreamError) as ei:
        await p.search(fake_return_query())
    assert (ei.value.upstream_status, ei.value.upstream_code) == (400, "477")
    assert "INVALID FORMAT" in ei.value.message
    assert len(api.offer_calls) == 1  # 4xx не ретраим
    await client.aclose()


async def test_currency_mismatch_offer_is_dropped_and_all_bad_raises():
    bad = {**OFFER, "price": {"currency": "EUR", "grandTotal": "10"}}
    api = Api([httpx.Response(200, json={"data": [bad]})])
    p, client = make_provider(api)
    with pytest.raises(UpstreamError):
        await p.search(fake_return_query())
    await client.aclose()


async def test_not_configured_raises_config_error_without_network():
    api = Api([])
    p, client = make_provider(api, configured=False)
    assert not p.configured
    with pytest.raises(ProviderConfigError):
        await p.search(fake_return_query())
    assert api.token_calls == 0
    await client.aclose()
