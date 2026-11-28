from __future__ import annotations

import datetime as dt

import pytest
from pydantic import ValidationError

from app.models import Cabin, FareQueryLeg, LegRole, SearchRequest
from tests.conftest import future


def req(**kw):
    base = {"origin": "DFW", "destination": "CDG", "depart_date": future(30), "cabin": "BUSINESS"}
    base.update(kw)
    return SearchRequest.model_validate(base)


def test_normalizes_iata_and_cabin_synonyms():
    r = req(origin=" dfw ", destination="cdg", cabin="coach", currency="eur")
    assert (r.origin, r.destination, r.cabin, r.currency) == ("DFW", "CDG", Cabin.ECONOMY, "EUR")


def test_accepts_camel_case():
    r = SearchRequest.model_validate(
        {"origin": "JFK", "destination": "LHR", "departDate": future(10).isoformat(), "returnDate": None}
    )
    assert r.depart_date == future(10)


@pytest.mark.parametrize("code", ["DF", "DFWX", "D1W", "", "дфв"])
def test_rejects_bad_iata(code):
    with pytest.raises(ValidationError):
        req(origin=code)


@pytest.mark.parametrize(
    "kw",
    [
        {"depart_date": dt.date.today() - dt.timedelta(days=2)},
        {"depart_date": future(400)},
        {"return_date": future(20)},  # раньше depart (30)
        {"destination": "DFW"},
        {"adults": 0},
        {"adults": 5, "children": 5},
        {"adults": 1, "infants": 2},
        {"currency": "US"},
        {"max_stops": 7},
        {"cabin": "LUXURY"},
        {"unexpected_field": 1},
    ],
)
def test_rejects_invalid_requests(kw):
    with pytest.raises(ValidationError):
        req(**kw)


def test_flown_leg_requires_cabin_but_unused_does_not():
    with pytest.raises(ValidationError):
        FareQueryLeg(origin="DFW", destination="CDG", date=future(), role=LegRole.MAIN)
    leg = FareQueryLeg(origin="BCN", destination="JFK", date=future(), role=LegRole.FAKE_RETURN)
    assert leg.cabin is None
