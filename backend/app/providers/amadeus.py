"""Адаптер к официальному API Amadeus for Developers (Flight Offers Search v2).

Официальный путь с собственным ключом (OAuth2 client credentials), вместо
внутреннего API Matrix. Ни имитации браузера, ни ротации ключей, ни обхода
лимитов: на 429 уважаем Retry-After, на 401 один раз обновляем токен.

Формат запроса/ответа: POST /v2/shopping/flight-offers.
Перед продом сверить тарифный план и лимиты аккаунта; против живого API этот
адаптер ещё не прогонялся (тесты идут на httpx.MockTransport).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import time
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from app.errors import ProviderConfigError, UpstreamAuthError, UpstreamError
from app.models import Cabin, FareOption, FareQuery, FareSegment, FareSlice
from app.providers.base import FareProvider
from app.providers.http import HttpTransport

log = logging.getLogger(__name__)

TOKEN_PATH = "/v1/security/oauth2/token"
OFFERS_PATH = "/v2/shopping/flight-offers"
TOKEN_REFRESH_MARGIN_SEC = 60.0


def amadeus_error_parser(response: httpx.Response) -> tuple[str | None, str]:
    """{"errors":[{"status":400,"code":477,"title":"INVALID FORMAT","detail":"..."}]}

    В сообщение берём только code/title/detail, а не всё тело (S6).
    """
    try:
        body = response.json()
    except ValueError:
        return None, f"HTTP {response.status_code}"
    errors = body.get("errors") if isinstance(body, dict) else None
    if isinstance(errors, list) and errors and isinstance(errors[0], dict):
        first = errors[0]
        code = first.get("code")
        title = str(first.get("title") or "").strip()
        detail = str(first.get("detail") or "").strip()
        message = ": ".join(p for p in (title, detail) if p)[:300] or f"HTTP {response.status_code}"
        return (str(code) if code is not None else None), message
    if isinstance(body, dict) and "error_description" in body:  # OAuth endpoint
        return str(body.get("error")), str(body["error_description"])[:300]
    return None, f"HTTP {response.status_code}"


class AmadeusProvider(FareProvider):
    name = "amadeus"

    def __init__(
        self,
        transport: HttpTransport,
        *,
        base_url: str,
        client_id: str | None,
        client_secret: str | None,
        clock: Any = time.monotonic,
    ) -> None:
        self._t = transport
        self._base = base_url.rstrip("/")
        self._client_id = client_id
        self._client_secret = client_secret
        self._clock = clock
        self._token: str | None = None
        self._token_expires = 0.0
        self._token_lock = asyncio.Lock()

    @property
    def configured(self) -> bool:
        return bool(self._client_id and self._client_secret)

    # ------------------------------------------------------------ auth

    async def _get_token(self, *, force: bool = False) -> str:
        if not self.configured:
            raise ProviderConfigError("Amadeus: не заданы SKYLUX_AMADEUS_CLIENT_ID / _SECRET")
        async with self._token_lock:
            if not force and self._token and self._clock() < self._token_expires - TOKEN_REFRESH_MARGIN_SEC:
                return self._token
            resp = await self._t.request(
                "POST",
                self._base + TOKEN_PATH,
                data={
                    "grant_type": "client_credentials",
                    "client_id": self._client_id,
                    "client_secret": self._client_secret,
                },
            )
            body = _json(resp, self.name)
            token = body.get("access_token")
            if not isinstance(token, str) or not token:
                raise UpstreamError("token response without access_token", provider=self.name)
            self._token = token
            self._token_expires = self._clock() + float(body.get("expires_in") or 0)
            return token

    # ---------------------------------------------------------- search

    async def search(self, query: FareQuery) -> list[FareOption]:
        body = build_offers_body(query)
        token = await self._get_token()
        try:
            resp = await self._post_offers(body, token)
        except UpstreamAuthError:
            # Токен мог истечь раньше срока: одна попытка с новым токеном.
            token = await self._get_token(force=True)
            resp = await self._post_offers(body, token)
        return parse_offers(_json(resp, self.name), query, provider=self.name)

    async def _post_offers(self, body: dict[str, Any], token: str) -> httpx.Response:
        return await self._t.request(
            "POST",
            self._base + OFFERS_PATH,
            json=body,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/vnd.amadeus+json"},
        )


# ------------------------------------------------------------------ mapping


def build_offers_body(query: FareQuery) -> dict[str, Any]:
    origin_destinations = []
    cabin_restrictions = []
    for idx, leg in enumerate(query.legs, start=1):
        od_id = str(idx)
        origin_destinations.append(
            {
                "id": od_id,
                "originLocationCode": leg.origin,
                "destinationLocationCode": leg.destination,
                "departureDateTimeRange": {"date": leg.date.isoformat()},
            }
        )
        if leg.cabin is not None:
            cabin_restrictions.append(
                {"cabin": leg.cabin.value, "coverage": "ALL_SEGMENTS", "originDestinationIds": [od_id]}
            )

    travelers: list[dict[str, Any]] = []
    pax = query.passengers
    for _ in range(pax.adults):
        travelers.append({"id": str(len(travelers) + 1), "travelerType": "ADULT"})
    for _ in range(pax.children):
        travelers.append({"id": str(len(travelers) + 1), "travelerType": "CHILD"})
    for i in range(pax.infants):
        travelers.append(
            {"id": str(len(travelers) + 1), "travelerType": "HELD_INFANT", "associatedAdultId": str(i + 1)}
        )

    flight_filters: dict[str, Any] = {}
    if cabin_restrictions:
        flight_filters["cabinRestrictions"] = cabin_restrictions
    if query.max_stops is not None:
        flight_filters["connectionRestriction"] = {"maxNumberOfConnections": query.max_stops}

    criteria: dict[str, Any] = {"maxFlightOffers": query.max_results}
    if flight_filters:
        criteria["flightFilters"] = flight_filters

    return {
        "currencyCode": query.currency,
        "originDestinations": origin_destinations,
        "travelers": travelers,
        "sources": ["GDS"],
        "searchCriteria": criteria,
    }


def _json(resp: httpx.Response, provider: str) -> dict[str, Any]:
    try:
        body = resp.json()
    except ValueError as exc:
        raise UpstreamError("invalid JSON from upstream", provider=provider, upstream_status=resp.status_code) from exc
    if not isinstance(body, dict):
        raise UpstreamError("unexpected JSON shape", provider=provider, upstream_status=resp.status_code)
    return body


def parse_offers(body: dict[str, Any], query: FareQuery, *, provider: str) -> list[FareOption]:
    """Строгий разбор: ошибка внутри 200-ответа или битая структура -> UpstreamError (R1)."""
    if body.get("errors"):
        fake = httpx.Response(200, json=body)
        code, message = amadeus_error_parser(fake)
        raise UpstreamError(f"error in 200 response: {message}", provider=provider, upstream_code=code)

    data = body.get("data")
    if not isinstance(data, list):
        raise UpstreamError("response has no 'data' list", provider=provider)

    options: list[FareOption] = []
    for raw in data:
        try:
            options.append(_parse_offer(raw, query, provider))
        except (KeyError, TypeError, ValueError, InvalidOperation) as exc:
            # Одно битое предложение не валит весь ответ, но и не молчим.
            log.warning("amadeus: skip malformed offer id=%s: %s", _safe_id(raw), exc)
    if data and not options:
        raise UpstreamError("all offers in response are malformed", provider=provider)
    return options


def _safe_id(raw: object) -> str:
    return str(raw.get("id")) if isinstance(raw, dict) else "?"


def _parse_offer(raw: dict[str, Any], query: FareQuery, provider: str) -> FareOption:
    price = raw["price"]
    currency = str(price["currency"])
    if currency != query.currency:
        raise ValueError(f"currency {currency} != requested {query.currency}")
    total = Decimal(str(price["grandTotal"]))

    # segmentId -> (cabin, RBD) из первого пассажира (у всех одинаково по сегментам)
    fare_details: dict[str, tuple[Cabin | None, str | None]] = {}
    traveler_pricings = raw.get("travelerPricings") or []
    if traveler_pricings:
        for fd in traveler_pricings[0].get("fareDetailsBySegment") or []:
            cabin_raw = fd.get("cabin")
            cabin = Cabin(cabin_raw) if cabin_raw in Cabin.__members__ else None
            fare_details[str(fd["segmentId"])] = (cabin, fd.get("class"))

    itineraries = raw["itineraries"]
    if len(itineraries) != len(query.legs):
        raise ValueError(f"{len(itineraries)} itineraries for {len(query.legs)} legs")

    slices: list[FareSlice] = []
    for leg, itin in zip(query.legs, itineraries, strict=True):
        segments = []
        for seg in itin["segments"]:
            cabin, rbd = fare_details.get(str(seg.get("id")), (None, None))
            segments.append(
                FareSegment(
                    carrier=seg["carrierCode"],
                    flight_number=str(seg["number"]),
                    origin=seg["departure"]["iataCode"],
                    destination=seg["arrival"]["iataCode"],
                    departure_at=_dt(seg["departure"].get("at")),
                    arrival_at=_dt(seg["arrival"].get("at")),
                    cabin=cabin,
                    booking_code=rbd,
                )
            )
        slices.append(
            FareSlice(
                origin=segments[0].origin,
                destination=segments[-1].destination,
                segments=segments,
                role=leg.role,
                unused=not leg.role.flown,
            )
        )

    carriers = raw.get("validatingAirlineCodes") or []
    return FareOption(
        provider=provider,
        price=total,
        currency=currency,
        slices=slices,
        validating_carrier=carriers[0] if carriers else None,
    )


def _dt(value: object) -> dt.datetime | None:
    return dt.datetime.fromisoformat(value) if isinstance(value, str) else None
