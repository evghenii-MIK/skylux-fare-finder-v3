"""Адаптер к itamx для локальной R&D-разработки (ELR, fake return, open-jaw).
Работает только при ENVIRONMENT=local или test. В production не используется.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
from decimal import Decimal
from typing import Any

from app.errors import ProviderConfigError, UpstreamError
from app.models import Cabin, FareOption, FareQuery, FareSegment, FareSlice
from app.providers.base import FareProvider

log = logging.getLogger(__name__)

ALLOWED_ENVS = frozenset({"local", "test"})


def ensure_matrix_allowed(env: str) -> None:
    if env not in ALLOWED_ENVS:
        raise ProviderConfigError(
            f"MatrixProvider разрешён только при ENVIRONMENT=local|test, сейчас {env!r}",
            code="matrix_not_allowed",
        )


class MatrixProvider(FareProvider):
    name = "matrix"

    def __init__(self, *, env: str) -> None:
        ensure_matrix_allowed(env)
        try:
            # Импорт здесь, чтобы не тянуть itamx в production-сборку
            from itamx import MatrixClient  # type: ignore
            from itamx.models import PaxCount, Slice  # type: ignore
        except ImportError as e:
            raise ProviderConfigError(
                "itamx не установлен. Установите его для локальной разработки.",
                code="matrix_missing_dependency",
            ) from e
        self._MatrixClient = MatrixClient
        self._PaxCount = PaxCount
        self._Slice = Slice
        self._client = MatrixClient()

    async def search(self, query: FareQuery) -> list[FareOption]:
        # itamx синхронный, поэтому уводим вызов в отдельный поток
        return await asyncio.to_thread(self._search_sync, query)

    def _search_sync(self, query: FareQuery) -> list[FareOption]:
        try:
            slices = []
            for leg in query.legs:
                slices.append(
                    self._Slice(
                        origin=leg.origin,
                        destination=leg.destination,
                        date=leg.date,
                    )
                )
            pax = self._PaxCount(
                adults=query.passengers.adults,
                children=query.passengers.children,
                infants=query.passengers.infants,
            )
            # sorts="default" из-за issue #1 в itamx
            raw = self._client.search(
                slices=slices,
                cabin=query.cabin.value,
                pax=pax,
                currency=query.currency,
                max_stops=query.max_stops,
                sorts="default",
                cache_ttl=0,
            )
        except Exception as e:
            raise UpstreamError(
                f"itamx search failed: {e}",
                code="matrix_upstream_error",
            ) from e

        options: list[FareOption] = []
        for sol in raw.solutionList or []:
            opt = self._parse_solution(sol, query)
            if opt is not None:
                options.append(opt)
        return options[: query.max_results]

    def _parse_solution(self, sol: Any, query: FareQuery) -> FareOption | None:
        try:
            slices = []
            for idx, sl in enumerate(sol.itinerary.slices):
                legs = query.legs[idx] if idx < len(query.legs) else None
                if legs is None:
                    continue
                # itamx возвращает cabins как список, берём первый
                cabin_str = sl.cabins[0] if sl.cabins else None
                cabin = Cabin(cabin_str) if cabin_str else None
                segments = []
                for seg in sl.segments:
                    segments.append(
                        FareSegment(
                            origin=seg.origin,
                            destination=seg.destination,
                            departure=seg.departure,
                            arrival=seg.arrival,
                            carrier=seg.carrier,
                            cabin=cabin,
                            booking_code=getattr(seg, "bookingCode", None),
                        )
                    )
                slices.append(
                    FareSlice(
                        origin=legs.origin,
                        destination=legs.destination,
                        cabin=cabin,
                        unused=False,
                        segments=segments,
                    )
                )
            if not slices:
                return None
            return FareOption(
                price=Decimal(str(sol.price)),
                currency=query.currency,
                slices=slices,
                provider=self.name,
            )
        except Exception as e:
            log.warning("Failed to parse itamx solution: %s", e)
            return None

    async def aclose(self) -> None:
        # itamx не предоставляет явного метода закрытия
        pass