from __future__ import annotations

import datetime as dt
from collections import Counter

import pytest

from app.geo import city_of, default_index
from app.hypothesis_generator import HypothesisGenerator, PlanConfig, requested_cabin_is_flown_only
from app.models import MAX_BOOKING_HORIZON_DAYS, Cabin, HackType, LegRole, SearchRequest, utc_today
from tests.conftest import future

E, F, M = LegRole.EXTRA, LegRole.FAKE_RETURN, LegRole.MAIN


def dfw_cdg(**kw) -> SearchRequest:
    return SearchRequest(origin="DFW", destination="CDG", depart_date=future(30), cabin=Cabin.BUSINESS, **kw)


@pytest.fixture(scope="module")
def plan():
    return HypothesisGenerator().plan(dfw_cdg())


def offsets(h):
    d0 = h.query.legs[0].date
    return [(leg.date - d0).days for leg in h.query.legs]


def shape(h):
    return [(leg.origin, leg.destination, leg.role) for leg in h.query.legs]


def block(plan, prefix):
    return [h for h in plan if h.label.startswith(prefix)]


# ----------------------------------------------------------- general


def test_dfw_cdg_produces_exactly_64(plan):
    assert len(plan) == 64


def test_block_sizes_match_v21_layout(plan):
    sizes = {
        "base": 1,
        "ELR": 4,
        "Fake return": 4,
        "Шаг 1": 16,
        "Шаг 2": 17,
        "Open-jaw пара": 12,
        "Open-jaw откуда": 3,
        "Open-jaw куда": 5,
        "Open-jaw дата": 2,
    }
    got = {k: (1 if k == "base" else len(block(plan, k))) for k in sizes}
    assert got == sizes
    assert sum(sizes.values()) == 64
    assert Counter(h.hack_type for h in plan) == {
        HackType.STANDARD: 1,
        HackType.EXTRA_LEG: 4,
        HackType.FAKE_RETURN: 37,
        HackType.OPEN_JAW: 22,
    }


def test_baseline_first_and_only_once(plan):
    assert plan[0].hack_type is HackType.STANDARD
    assert shape(plan[0]) == [("DFW", "CDG", M)]
    assert sum(h.is_baseline for h in plan) == 1


def test_ids_and_queries_are_unique(plan):
    assert len({h.id for h in plan}) == 64
    assert len({h.query.cache_key() for h in plan}) == 64


def test_every_hypothesis_starts_with_the_flown_business_leg(plan):
    for h in plan:
        first = h.query.legs[0]
        assert (first.origin, first.destination, first.role, first.cabin) == ("DFW", "CDG", M, Cabin.BUSINESS)
        assert first.date == future(30)


def test_cabin_only_on_flown_legs(plan):
    """Cabin Guard на уровне плана: flown = BUSINESS, unused = любой класс."""
    assert all(requested_cabin_is_flown_only(h, Cabin.BUSINESS) for h in plan)
    assert all(leg.role in (E, F) for h in plan for leg in h.query.legs[1:])


def test_dates_are_chronological_and_sellable(plan):
    horizon = utc_today() + dt.timedelta(days=MAX_BOOKING_HORIZON_DAYS)
    for h in plan:
        dates = [leg.date for leg in h.query.legs]
        assert dates == sorted(dates)
        assert dates[-1] <= horizon


def test_no_leg_within_one_city(plan):
    for h in plan:
        for leg in h.query.legs:
            assert city_of(leg.origin) != city_of(leg.destination)


def test_pax_and_currency_propagate():
    p = HypothesisGenerator().plan(dfw_cdg(adults=2, children=1, currency="EUR"))
    assert {(h.query.passengers.adults, h.query.passengers.children, h.query.currency) for h in p} == {(2, 1, "EUR")}


# ------------------------------------------------------------ blocks


def test_elr_windows_and_destinations(plan):
    near_cdg = default_index().near("CDG", 10)
    elr = block(plan, "ELR")
    assert [offsets(h) for h in elr] == [[0, 2], [0, 4], [0, 7], [0, 14]]
    assert [shape(h)[1] for h in elr] == [("CDG", x, E) for x in near_cdg[:4]]
    assert near_cdg[:4] == ["LON", "AMS", "FRA", "IST"]


def test_fake_return_windows_and_pairs(plan):
    fr = block(plan, "Fake return")
    assert [offsets(h) for h in fr] == [[0, 4], [0, 7], [0, 30], [0, 45]]
    assert [shape(h)[1] for h in fr] == [("CDG", "DFW", F), ("CDG", "ATL", F), ("CDG", "DEN", F), ("LON", "DFW", F)]


def test_combo_step1_shape(plan):
    far = set(default_index().far("CDG", 6))
    s1 = block(plan, "Шаг 1")
    for h in s1:
        (_, _, m), (_, z, e), (f, back, fr) = shape(h)
        assert (m, e, fr, back) == (M, E, F, "DFW")
        assert offsets(h) == [0, 2, 20]
        assert f in far
        if z in far:  # ELR прямо в дальний хаб -> fake return оттуда
            assert f == z
    assert ("CDG", "DXB", E) in [shape(h)[1] for h in s1]


def test_combo_step2_covers_far_by_days_minus_duplicate(plan):
    s2 = block(plan, "Шаг 2")
    combos = {(shape(h)[2][0], offsets(h)[2]) for h in s2}
    far = default_index().far("CDG", 6)
    assert len(far) == 6
    assert combos == {(f, d) for f in far for d in (20, 30, 45)} - {(far[0], 20)}
    assert {shape(h)[1] for h in s2} == {shape(block(plan, "Шаг 1")[0])[1]}


def test_open_jaw_layout(plan):
    pairs = block(plan, "Open-jaw пара")
    assert len({shape(h)[2][:2] for h in pairs}) == 12
    for h in block(plan, "Open-jaw"):
        (_, _, m), (rf, rt, r1), (a, b, r2) = shape(h)
        assert (m, r1, r2) == (M, F, E)  # disconnected ELR всегда последним
        o = offsets(h)
        assert o[2] - o[1] == 2
    assert {offsets(h)[1] for h in block(plan, "Open-jaw дата")} == {14, 21}
    assert {shape(h)[1][1] for h in block(plan, "Open-jaw куда")} >= {"ATL", "MEX"}  # MEX — другая страна


# ------------------------------------------------------------ limits / edge cases


@pytest.mark.parametrize("limit", [1, 10, 36])
def test_limit_truncates_by_priority(limit):
    p = HypothesisGenerator(config=PlanConfig(limit=limit)).plan(dfw_cdg())
    assert len(p) == limit and p[0].is_baseline


def test_raising_limit_does_not_invent_duplicates():
    p = HypothesisGenerator(config=PlanConfig(limit=200)).plan(dfw_cdg())
    assert len(p) == 64  # больше уникальных сценариев при этих настройках нет


def test_late_departure_drops_legs_beyond_sale_horizon():
    late = SearchRequest(origin="DFW", destination="CDG", depart_date=future(355), cabin=Cabin.BUSINESS)
    horizon = utc_today() + dt.timedelta(days=MAX_BOOKING_HORIZON_DAYS)
    p = HypothesisGenerator().plan(late)
    assert p[0].is_baseline and len(p) < 64
    assert all(leg.date <= horizon for h in p for leg in h.query.legs)


def test_unknown_airport_still_gets_baseline():
    r = SearchRequest(origin="ZZZ", destination="QQQ", depart_date=future(30), cabin=Cabin.ECONOMY)
    p = HypothesisGenerator().plan(r)
    assert p[0].is_baseline
    assert all(requested_cabin_is_flown_only(h, Cabin.ECONOMY) for h in p)


def test_round_trip_keeps_both_real_legs_in_cabin():
    r = dfw_cdg(return_date=future(40))
    p = HypothesisGenerator().plan(r)
    assert shape(p[0]) == [("DFW", "CDG", M), ("CDG", "DFW", M)]
    assert len(p) > 1
    for h in p:
        assert all(requested_cabin_is_flown_only(h, Cabin.BUSINESS) for h in p)
        flown = [leg for leg in h.query.legs if leg.role.flown]
        assert len(flown) == 2 and flown[1].date == future(40)
