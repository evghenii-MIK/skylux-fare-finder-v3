"""Pydantic-модели: строгая валидация входа (S2) и нейтральная к провайдеру модель тарифа.

API отдаёт camelCase, принимает и camelCase, и snake_case.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from enum import StrEnum
from typing import Annotated

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)
from pydantic.alias_generators import to_camel

MAX_BOOKING_HORIZON_DAYS = 361  # дальше авиакомпании не продают
MAX_TRIP_LENGTH_DAYS = 330
MAX_PASSENGERS = 9


def _upper_strip(value: object) -> object:
    return value.strip().upper() if isinstance(value, str) else value


IataCode = Annotated[
    str,
    BeforeValidator(_upper_strip),
    StringConstraints(pattern=r"^[A-Z]{3}$"),
]
CurrencyCode = Annotated[
    str,
    BeforeValidator(_upper_strip),
    StringConstraints(pattern=r"^[A-Z]{3}$"),
]
CarrierCode = Annotated[str, BeforeValidator(_upper_strip), StringConstraints(pattern=r"^[A-Z0-9]{2,3}$")]


def utc_today() -> dt.date:
    return dt.datetime.now(dt.UTC).date()


class ApiModel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")


class Cabin(StrEnum):
    ECONOMY = "ECONOMY"
    PREMIUM_ECONOMY = "PREMIUM_ECONOMY"
    BUSINESS = "BUSINESS"
    FIRST = "FIRST"

    @classmethod
    def parse(cls, value: object) -> object:
        """Принимает синонимы из старого API (COACH, PREMIUM)."""
        if not isinstance(value, str):
            return value
        v = value.strip().upper().replace("-", "_").replace(" ", "_")
        return {"COACH": "ECONOMY", "PREMIUM": "PREMIUM_ECONOMY", "PREMIUM_COACH": "PREMIUM_ECONOMY"}.get(v, v)


CabinField = Annotated[Cabin, BeforeValidator(Cabin.parse)]


class HackType(StrEnum):
    STANDARD = "standard"
    EXTRA_LEG = "extra_leg"
    FAKE_RETURN = "fake_return"
    OPEN_JAW = "open_jaw"
    HIDDEN_CITY = "hidden_city"
    MULTI_CITY = "multi_city"


class RiskLevel(StrEnum):
    NONE = "none"
    MEDIUM = "medium"
    HIGH = "high"


# ---------------------------------------------------------------- API request


def _not_in_past(value: dt.date) -> dt.date:
    today = utc_today()
    if value < today:
        raise ValueError("дата в прошлом")
    if value > today + dt.timedelta(days=MAX_BOOKING_HORIZON_DAYS):
        raise ValueError(f"дата дальше {MAX_BOOKING_HORIZON_DAYS} дней от сегодня")
    return value


FutureDate = Annotated[dt.date, AfterValidator(_not_in_past)]


class SearchRequest(ApiModel):
    origin: IataCode
    destination: IataCode
    depart_date: FutureDate
    return_date: FutureDate | None = None
    cabin: CabinField = Cabin.ECONOMY
    adults: int = Field(1, ge=1, le=MAX_PASSENGERS)
    children: int = Field(0, ge=0, le=MAX_PASSENGERS - 1)
    infants: int = Field(0, ge=0, le=MAX_PASSENGERS - 1)
    currency: CurrencyCode = "USD"
    max_stops: int | None = Field(None, ge=0, le=3)

    @model_validator(mode="after")
    def _check_consistency(self) -> SearchRequest:
        if self.origin == self.destination:
            raise ValueError("origin и destination совпадают")
        if self.return_date is not None:
            if self.return_date < self.depart_date:
                raise ValueError("return_date раньше depart_date")
            if (self.return_date - self.depart_date).days > MAX_TRIP_LENGTH_DAYS:
                raise ValueError(f"поездка длиннее {MAX_TRIP_LENGTH_DAYS} дней")
        if self.adults + self.children > MAX_PASSENGERS:
            raise ValueError(f"не больше {MAX_PASSENGERS} пассажиров с местом")
        if self.infants > self.adults:
            raise ValueError("младенцев без места не больше, чем взрослых")
        return self


# ----------------------------------------------------- provider-neutral query


class LegRole(StrEnum):
    MAIN = "main"  # реально летим, cabin обязан совпасть с запрошенным
    EXTRA = "extra"  # extra leg после пункта назначения, не летим
    FAKE_RETURN = "fake_return"  # «обратный» билет, не летим
    POSITIONING = "positioning"  # подлёт, который реально летим

    @property
    def flown(self) -> bool:
        return self in (LegRole.MAIN, LegRole.POSITIONING)


class FareQueryLeg(ApiModel):
    origin: IataCode
    destination: IataCode
    date: dt.date
    role: LegRole = LegRole.MAIN
    # None = любой класс (разрешено только для unused-плеч)
    cabin: CabinField | None = None

    @model_validator(mode="after")
    def _check(self) -> FareQueryLeg:
        if self.origin == self.destination:
            raise ValueError("плечо с одинаковыми origin и destination")
        if self.role.flown and self.cabin is None:
            raise ValueError("для flown-плеча cabin обязателен")
        return self


class Passengers(ApiModel):
    adults: int = Field(1, ge=1, le=MAX_PASSENGERS)
    children: int = Field(0, ge=0)
    infants: int = Field(0, ge=0)


class FareQuery(ApiModel):
    """Один запрос к провайдеру: multi-city из 1–6 плеч."""

    model_config = ConfigDict(frozen=True)

    legs: tuple[FareQueryLeg, ...] = Field(min_length=1, max_length=6)
    passengers: Passengers = Passengers()
    currency: CurrencyCode = "USD"
    max_stops: int | None = Field(None, ge=0, le=3)
    max_results: int = Field(20, ge=1, le=250)  # P5: не тянуть лишнее

    def cache_key(self) -> str:
        return self.model_dump_json()


class FareSegment(ApiModel):
    carrier: CarrierCode
    flight_number: str
    origin: IataCode
    destination: IataCode
    departure_at: dt.datetime | None = None
    arrival_at: dt.datetime | None = None
    cabin: CabinField | None = None  # фактический класс от провайдера
    booking_code: str | None = None


class FareSlice(ApiModel):
    origin: IataCode
    destination: IataCode
    segments: list[FareSegment] = Field(min_length=1)
    unused: bool = False
    role: LegRole = LegRole.MAIN

    @property
    def cabins(self) -> set[Cabin | None]:
        return {s.cabin for s in self.segments}


class FareOption(ApiModel):
    """Одно предложение от провайдера. Цена — общая за всех пассажиров."""

    provider: str
    price: Decimal = Field(ge=0)
    currency: CurrencyCode
    slices: list[FareSlice] = Field(min_length=1)
    validating_carrier: str | None = None

    def itinerary_key(self) -> tuple[tuple[str, str, str, str], ...]:
        return tuple(
            (s.carrier, s.flight_number, s.origin, s.departure_at.isoformat() if s.departure_at else "")
            for sl in self.slices
            for s in sl.segments
        )


# -------------------------------------------------------------- hypotheses


class Hypothesis(ApiModel):
    id: str
    hack_type: HackType
    label: str
    query: FareQuery

    @property
    def is_baseline(self) -> bool:
        return self.hack_type is HackType.STANDARD


# ------------------------------------------------------------ API response


class SearchResult(ApiModel):
    rank: int
    hypothesis_id: str
    hack_type: HackType
    label: str
    price: Decimal
    currency: str
    savings: Decimal | None = None
    savings_pct: float | None = None
    risk_level: RiskLevel
    risk_reasons: list[str] = []
    slices: list[FareSlice]
    booking_codes: list[str] = []


class HypothesisError(ApiModel):
    hypothesis_id: str
    code: str
    message: str


class SearchMeta(ApiModel):
    provider: str
    hypotheses_total: int
    hypotheses_succeeded: int = 0
    hypotheses_empty: int = 0
    hypotheses_failed: int = 0
    hypotheses_skipped: int = 0
    rejected_by_cabin_guard: int = 0
    elapsed_ms: int = 0
    errors: list[HypothesisError] = []


class SearchResponse(ApiModel):
    request: SearchRequest
    baseline: SearchResult | None
    results: list[SearchResult]
    warnings: list[str] = []
    meta: SearchMeta
