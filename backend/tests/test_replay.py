from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.errors import ProviderConfigError
from app.hypothesis_generator import HypothesisGenerator
from app.models import Cabin, FareQuery, FareQueryLeg, LegRole, SearchRequest
from app.providers.replay import ReplayProvider, write_fixture
from app.search_service import SearchService
from server import create_app
from tests.conftest import future, make_option

FIXTURES = Path(__file__).parent / "fixtures" / "replay"
B = Cabin.BUSINESS


def dfw_cdg() -> SearchRequest:
    return SearchRequest(origin="DFW", destination="CDG", depart_date=future(30), cabin=B)


# -------------------------------------------------------------- gating


@pytest.mark.parametrize("env", ["local", "test"])
def test_allowed_in_local_and_test(env):
    assert ReplayProvider(FIXTURES, env=env).fixture_count == 4


@pytest.mark.parametrize("env", ["production", "dev", "staging", ""])
def test_refuses_other_environments(env):
    with pytest.raises(ProviderConfigError) as ei:
        ReplayProvider(FIXTURES, env=env)
    assert ei.value.code == "replay_not_allowed"


def test_server_refuses_to_start_with_replay_in_production():
    s = Settings(_env_file=None, env="production", provider="replay", api_key="k", replay_dir=str(FIXTURES))
    with pytest.raises(ProviderConfigError):
        create_app(s)


def test_environment_variable_is_read(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "production")
    assert Settings(_env_file=None).env == "production"
    monkeypatch.setenv("ENVIRONMENT", "prod")
    assert Settings(_env_file=None).is_production


def test_broken_fixture_is_config_error(tmp_path):
    (tmp_path / "bad.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(ProviderConfigError):
        ReplayProvider(tmp_path, env="test")


def test_missing_dir_is_config_error(tmp_path):
    with pytest.raises(ProviderConfigError):
        ReplayProvider(tmp_path / "nope", env="test")


# -------------------------------------------------------------- replay


async def test_replays_on_any_date_and_shifts_segment_times():
    p = ReplayProvider(FIXTURES, env="test")
    day = future(50)
    q = FareQuery(legs=(FareQueryLeg(origin="DFW", destination="CDG", date=day, cabin=B),))
    opts = await p.search(q)
    assert [str(o.price) for o in opts] == ["5638.50", "6120.00"]
    assert opts[0].slices[0].segments[0].departure_at.date() == day


async def test_unmatched_query_is_empty_not_error():
    p = ReplayProvider(FIXTURES, env="test")
    q = FareQuery(legs=(FareQueryLeg(origin="JFK", destination="LHR", date=future(), cabin=B),))
    assert await p.search(q) == []


async def test_write_fixture_roundtrip(tmp_path):
    q = FareQuery(
        legs=(
            FareQueryLeg(origin="JFK", destination="LHR", date=future(10), cabin=B),
            FareQueryLeg(origin="LHR", destination="JFK", date=future(14), role=LegRole.FAKE_RETURN),
        )
    )
    opt = make_option("1234.50", ("JFK", "LHR", B, LegRole.MAIN), ("LHR", "JFK", Cabin.ECONOMY, LegRole.FAKE_RETURN))
    write_fixture(tmp_path / "x.json", q, [opt], description="test")
    assert json.loads((tmp_path / "x.json").read_text())["match"]["legs"][1]["offsetDays"] == 4
    later = FareQuery(legs=tuple(leg.model_copy(update={"date": leg.date + dt.timedelta(days=7)}) for leg in q.legs))
    [got] = await ReplayProvider(tmp_path, env="test").search(later)
    assert str(got.price) == "1234.50"


# ---------------------------------------------- generator + replay end-to-end


async def test_full_64_plan_against_fixtures():
    svc = SearchService(ReplayProvider(FIXTURES, env="test"), planner=HypothesisGenerator())
    resp = await svc.run(dfw_cdg())
    m = resp.meta
    assert m.hypotheses_total == 64
    assert (m.hypotheses_succeeded, m.hypotheses_failed, m.hypotheses_skipped) == (3, 1, 0)
    assert m.hypotheses_empty == 60
    assert m.rejected_by_cabin_guard == 1  # вариант 990 с economy на flown-плече
    assert m.errors[0].code == "upstream_error"

    assert str(resp.baseline.price) == "5638.50"
    assert [(str(r.price), r.hack_type.value) for r in resp.results] == [
        ("2474.09", "fake_return"),
        ("3120.00", "extra_leg"),
    ]
    top = resp.results[0]
    assert str(top.savings) == "3164.41" and top.savings_pct == pytest.approx(56.12)
    assert top.risk_level.value == "high"
    flown, unused = top.slices
    assert (flown.unused, flown.segments[0].cabin, flown.segments[0].booking_code) == (False, B, "Z")
    assert (unused.unused, unused.segments[0].cabin) == (True, Cabin.ECONOMY)
    assert any("риски аннуляции" in w for w in resp.warnings)


def test_api_with_replay_provider():
    s = Settings(
        _env_file=None, env="test", provider="replay", replay_dir=str(FIXTURES), cors_origins=["http://localhost:5173"]
    )
    with TestClient(create_app(s)) as c:
        assert c.get("/health").json()["provider"] == "replay"
        body = {"origin": "DFW", "destination": "CDG", "departDate": future(30).isoformat(), "cabin": "BUSINESS"}
        data = c.post("/api/search", json=body).json()
    assert data["meta"]["hypothesesTotal"] == 64
    assert data["results"][0]["price"] == "2474.09"
    assert data["results"][0]["riskLevel"] == "high"
