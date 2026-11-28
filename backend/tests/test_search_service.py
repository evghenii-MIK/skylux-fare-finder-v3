from __future__ import annotations

import asyncio

import pytest

from app.errors import RateLimitedError, UpstreamError, UpstreamTimeoutError
from app.models import (
    Cabin,
    FareQuery,
    FareQueryLeg,
    HackType,
    Hypothesis,
    LegRole,
    SearchRequest,
)
from app.planner import baseline_hypothesis
from app.search_service import SearchService
from tests.conftest import FakeProvider, future, make_option

B, Y = Cabin.BUSINESS, Cabin.ECONOMY
M, F = LegRole.MAIN, LegRole.FAKE_RETURN


def request() -> SearchRequest:
    return SearchRequest(origin="DFW", destination="CDG", depart_date=future(30), cabin=B)


def hyp(hid: str, *legs: tuple[str, str, LegRole], hack=HackType.FAKE_RETURN) -> Hypothesis:
    q = FareQuery(
        legs=tuple(
            FareQueryLeg(origin=o, destination=d, date=future(30), role=r, cabin=B if r.flown else None)
            for o, d, r in legs
        )
    )
    return Hypothesis(id=hid, hack_type=hack, label=hid, query=q)


class StaticPlanner:
    def __init__(self, *extra: Hypothesis) -> None:
        self.extra = extra

    def plan(self, req):
        return [baseline_hypothesis(req), *self.extra]


def by_first_leg(table):
    async def handler(q: FareQuery):
        key = f"{q.legs[0].origin}{q.legs[0].destination}{len(q.legs)}"
        action = table[key]
        if isinstance(action, Exception):
            raise action
        if callable(action):
            return await action()
        return action

    return handler


async def test_baseline_error_fails_the_whole_search():
    provider = FakeProvider(by_first_leg({"DFWCDG1": UpstreamError("boom", provider="fake", upstream_status=500)}))
    with pytest.raises(UpstreamError):
        await SearchService(provider).run(request())


async def test_baseline_timeout_is_typed():
    async def hang():
        await asyncio.sleep(10)

    provider = FakeProvider(by_first_leg({"DFWCDG1": hang}))
    with pytest.raises(UpstreamTimeoutError):
        await SearchService(provider, baseline_timeout_sec=0.05).run(request())


async def test_empty_baseline_is_retried_once_then_warned():
    provider = FakeProvider(by_first_leg({"DFWCDG1": []}))
    resp = await SearchService(provider).run(request())
    assert len(provider.calls) == 2
    assert resp.baseline is None and resp.results == []
    assert resp.meta.hypotheses_empty == 1
    assert any("не найден" in w for w in resp.warnings)


async def test_partial_results_survive_failed_hypotheses():
    table = {
        "DFWCDG1": [make_option("5638.50", ("DFW", "CDG", B, M), flight_base=1)],
        "DFWCDG2": [make_option("2474.09", ("DFW", "CDG", B, M), ("BCN", "JFK", Y, F), flight_base=10)],
        "DFWLHR2": RateLimitedError("slow down", provider="fake", retry_after=5),
        "DFWFCO2": RuntimeError("bug in adapter"),
    }
    planner = StaticPlanner(
        hyp("h1", ("DFW", "CDG", M), ("BCN", "JFK", F)),
        hyp("h2", ("DFW", "LHR", M), ("LHR", "JFK", F)),
        hyp("h3", ("DFW", "FCO", M), ("FCO", "JFK", F)),
    )
    resp = await SearchService(FakeProvider(by_first_leg(table)), planner=planner).run(request())

    assert resp.baseline is not None and str(resp.baseline.price) == "5638.50"
    [top] = resp.results
    assert top.hypothesis_id == "h1" and top.rank == 1
    assert str(top.savings) == "3164.41" and top.savings_pct == pytest.approx(56.12)
    assert top.risk_level.value == "high" and top.risk_reasons
    assert resp.meta.hypotheses_failed == 2
    assert {e.code for e in resp.meta.errors} == {"upstream_rate_limited", "internal_error"}
    assert any("open-jaw" in w for w in resp.warnings)


async def test_cabin_guard_and_baseline_filter_are_applied():
    table = {
        "DFWCDG1": [make_option("5000", ("DFW", "CDG", B, M), flight_base=1)],
        "DFWCDG2": [
            make_option("900", ("DFW", "CDG", Y, M), ("BCN", "JFK", Y, F), flight_base=20),  # flown в economy
            make_option("6000", ("DFW", "CDG", B, M), ("BCN", "JFK", Y, F), flight_base=30),  # дороже baseline
            make_option("3000", ("DFW", "CDG", B, M), ("BCN", "JFK", Y, F), flight_base=40),
        ],
    }
    planner = StaticPlanner(hyp("h1", ("DFW", "CDG", M), ("BCN", "JFK", F)))
    resp = await SearchService(FakeProvider(by_first_leg(table)), planner=planner).run(request())
    assert [str(r.price) for r in resp.results] == ["3000"]
    assert resp.meta.rejected_by_cabin_guard == 1
    for r in resp.results:
        for sl in r.slices:
            if not sl.unused:
                assert all(s.cabin is B for s in sl.segments)


async def test_duplicate_itineraries_keep_cheapest():
    same = (("DFW", "CDG", B, M), ("BCN", "JFK", Y, F))
    table = {
        "DFWCDG1": [make_option("5000", ("DFW", "CDG", B, M), flight_base=1)],
        "DFWCDG2": [make_option("3000", *same, flight_base=50), make_option("2800", *same, flight_base=50)],
    }
    planner = StaticPlanner(hyp("h1", ("DFW", "CDG", M), ("BCN", "JFK", F)))
    resp = await SearchService(FakeProvider(by_first_leg(table)), planner=planner).run(request())
    assert [str(r.price) for r in resp.results] == ["2800"]


async def test_budget_exhaustion_marks_skipped_not_failed():
    async def hang():
        await asyncio.sleep(10)

    table = {"DFWCDG1": [make_option("5000", ("DFW", "CDG", B, M))], "DFWLHR2": hang}
    planner = StaticPlanner(hyp("h1", ("DFW", "LHR", M), ("LHR", "JFK", F)))
    resp = await SearchService(FakeProvider(by_first_leg(table)), planner=planner, budget_sec=0.05).run(request())
    assert resp.meta.hypotheses_skipped == 1 and resp.meta.hypotheses_failed == 0


async def test_progress_callback_reaches_total():
    table = {"DFWCDG1": [make_option("5000", ("DFW", "CDG", B, M))], "DFWCDG2": []}
    planner = StaticPlanner(hyp("h1", ("DFW", "CDG", M), ("BCN", "JFK", F)))
    seen = []
    await SearchService(FakeProvider(by_first_leg(table)), planner=planner).run(request(), seen.append)
    assert seen[-1].completed == seen[-1].total == 2
