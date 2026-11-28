from __future__ import annotations

import pytest

from app.cabin_guard import check_cabin
from app.errors import UpstreamError
from app.export import results_to_csv, sanitize_cell
from app.models import Cabin, FareQuery, FareQueryLeg, HackType, LegRole, RiskLevel, SearchResult
from app.providers.base import CachedFareProvider
from app.ratelimit import AsyncRateLimiter
from tests.conftest import FakeProvider, future, make_option

M, F, E = LegRole.MAIN, LegRole.FAKE_RETURN, LegRole.EXTRA
B, Y = Cabin.BUSINESS, Cabin.ECONOMY


# ------------------------------------------------------------ rate limiter


async def test_token_bucket_throttles_after_burst(recording_sleep):
    rl = AsyncRateLimiter(rate=2, burst=2, clock=recording_sleep.clock, sleep=recording_sleep)
    for _ in range(3):
        await rl.acquire()
    assert recording_sleep.delays == [pytest.approx(0.5)]


async def test_pause_blocks_everyone(recording_sleep):
    rl = AsyncRateLimiter(rate=100, burst=10, clock=recording_sleep.clock, sleep=recording_sleep)
    rl.pause(5)
    await rl.acquire()
    assert recording_sleep.delays[0] == pytest.approx(5)


# ------------------------------------------------------------------ cache


def _query() -> FareQuery:
    return FareQuery(legs=(FareQueryLeg(origin="DFW", destination="CDG", date=future(), cabin=B),))


async def test_cache_does_not_store_errors_or_empty_results():
    calls = {"n": 0}

    async def handler(q):
        calls["n"] += 1
        if calls["n"] == 1:
            raise UpstreamError("boom", provider="fake")
        if calls["n"] == 2:
            return []
        return [make_option("100", ("DFW", "CDG", B, M))]

    cached = CachedFareProvider(FakeProvider(handler), ttl_sec=60)
    with pytest.raises(UpstreamError):
        await cached.search(_query())
    assert await cached.search(_query()) == []
    first = await cached.search(_query())
    second = await cached.search(_query())
    assert first == second and len(first) == 1
    assert calls["n"] == 3  # 4-й вызов взят из кеша


# ------------------------------------------------------------ cabin guard


def test_guard_accepts_flown_business_with_unused_economy():
    opt = make_option("2474.09", ("DFW", "CDG", B, M), ("BCN", "JFK", Y, F))
    assert check_cabin(opt, B).ok


def test_guard_rejects_flown_segment_in_wrong_cabin():
    opt = make_option("900", ("DFW", "CDG", Y, M))
    verdict = check_cabin(opt, B)
    assert not verdict.ok and "ECONOMY" in (verdict.reason or "")


def test_guard_rejects_unknown_cabin_on_flown_segment():
    assert not check_cabin(make_option("900", ("DFW", "CDG", None, M)), B).ok


def test_guard_ignores_unknown_cabin_on_unused_segment():
    assert check_cabin(make_option("900", ("DFW", "CDG", B, M), ("CDG", "FCO", None, E)), B).ok


# ------------------------------------------------------------------- CSV


@pytest.mark.parametrize("value", ["=1+1", "+cmd", "-2+3", "@SUM(A1)", "\t=x", "\r=x"])
def test_sanitize_formula_cells(value):
    assert sanitize_cell(value) == "'" + value


@pytest.mark.parametrize("value", ["DFW-CDG", "Прямой тариф", -12.5, 0, None])
def test_sanitize_leaves_safe_values(value):
    assert sanitize_cell(value) == value


def test_csv_export_escapes_injected_label():
    opt = make_option("100", ("DFW", "CDG", B, M))
    r = SearchResult(
        rank=1,
        hypothesis_id="h1",
        hack_type=HackType.STANDARD,
        label='=HYPERLINK("http://evil","x")',
        price=opt.price,
        currency="USD",
        risk_level=RiskLevel.NONE,
        slices=opt.slices,
    )
    text = results_to_csv([r])
    assert "'=HYPERLINK" in text
    assert "\r\n=HYPERLINK" not in text and ",=HYPERLINK" not in text
