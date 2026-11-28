"""Общие фикстуры. Никаких живых запросов: только моки и httpx.MockTransport."""

from __future__ import annotations

import asyncio
import datetime as dt
from collections.abc import Awaitable, Callable
from decimal import Decimal

import pytest

from app.models import Cabin, FareOption, FareQuery, FareSegment, FareSlice, LegRole
from app.providers.base import FareProvider


def future(days: int = 30) -> dt.date:
    return dt.datetime.now(dt.UTC).date() + dt.timedelta(days=days)


def make_option(
    price: str,
    *legs: tuple[str, str, Cabin | None, LegRole],
    flight_base: int = 100,
    carrier: str = "AA",
) -> FareOption:
    """legs: (origin, destination, cabin, role) — по одному сегменту на slice."""
    slices = []
    for i, (o, d, cabin, role) in enumerate(legs):
        seg = FareSegment(
            carrier=carrier,
            flight_number=str(flight_base + i),
            origin=o,
            destination=d,
            departure_at=dt.datetime.combine(future(), dt.time(10, 0)),
            cabin=cabin,
            booking_code="Z" if cabin is Cabin.BUSINESS else "V",
        )
        slices.append(FareSlice(origin=o, destination=d, segments=[seg], role=role, unused=not role.flown))
    return FareOption(provider="fake", price=Decimal(price), currency="USD", slices=slices)


Handler = Callable[[FareQuery], Awaitable[list[FareOption]]]


class FakeProvider(FareProvider):
    """Сценарный провайдер: ответ выбирается по маршруту первого плеча."""

    name = "fake"

    def __init__(self, handler: Handler | None = None) -> None:
        self.calls: list[FareQuery] = []
        self._handler = handler
        self.closed = False

    async def search(self, query: FareQuery) -> list[FareOption]:
        self.calls.append(query)
        if self._handler is None:
            return []
        return await self._handler(query)

    async def aclose(self) -> None:
        self.closed = True


class RecordingSleep:
    """Подмена asyncio.sleep и часов: запоминает задержки и двигает виртуальное время."""

    def __init__(self) -> None:
        self.delays: list[float] = []
        self.now = 1000.0

    def clock(self) -> float:
        return self.now

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)
        self.now += delay
        await asyncio.sleep(0)


@pytest.fixture
def recording_sleep() -> RecordingSleep:
    return RecordingSleep()
