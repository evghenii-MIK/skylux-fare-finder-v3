"""Планировщик гипотез.

Контракт: первая гипотеза всегда baseline (``HackType.STANDARD``).
Сейчас есть только ``BaselinePlanner``; генератор 64 сценариев
(ELR / fake return / open-jaw) переносится следующим шагом и реализует тот же протокол.
"""

from __future__ import annotations

from typing import Protocol

from app.models import (
    FareQuery,
    FareQueryLeg,
    HackType,
    Hypothesis,
    LegRole,
    Passengers,
    SearchRequest,
)


class HypothesisPlanner(Protocol):
    def plan(self, request: SearchRequest) -> list[Hypothesis]: ...


def passengers_of(req: SearchRequest) -> Passengers:
    return Passengers(adults=req.adults, children=req.children, infants=req.infants)


def baseline_hypothesis(req: SearchRequest, *, max_results: int = 20) -> Hypothesis:
    legs = [FareQueryLeg(origin=req.origin, destination=req.destination, date=req.depart_date, cabin=req.cabin)]
    if req.return_date is not None:
        legs.append(
            FareQueryLeg(origin=req.destination, destination=req.origin, date=req.return_date, cabin=req.cabin)
        )
    return Hypothesis(
        id="h00-base",
        hack_type=HackType.STANDARD,
        label="Прямой тариф",
        query=FareQuery(
            legs=tuple(legs),
            passengers=passengers_of(req),
            currency=req.currency,
            max_stops=req.max_stops,
            max_results=max_results,
        ),
    )


class BaselinePlanner:
    def plan(self, request: SearchRequest) -> list[Hypothesis]:
        return [baseline_hypothesis(request)]


__all__ = ["HypothesisPlanner", "BaselinePlanner", "baseline_hypothesis", "passengers_of", "LegRole"]
