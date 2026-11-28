"""Оркестрация поиска: baseline-first, затем гипотезы параллельно, частичные результаты.

* Baseline падает -> весь запрос падает с типизированной ошибкой (никакого success с нулём).
* Гипотеза падает -> ошибка попадает в ``meta.errors``, остальные результаты сохраняются (R4).
* Общий бюджет времени: незавершённые гипотезы отменяются и считаются ``skipped``.
* Параллелизм ограничивает транспорт провайдера (общий Semaphore + rate limiter).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from app.cabin_guard import check_cabin
from app.errors import SkyLuxError, UpstreamError, UpstreamTimeoutError
from app.models import (
    FareOption,
    HackType,
    Hypothesis,
    HypothesisError,
    SearchMeta,
    SearchRequest,
    SearchResponse,
    SearchResult,
)
from app.planner import BaselinePlanner, HypothesisPlanner
from app.providers.base import FareProvider
from app.risk import COMPLEX_ROUTE_WARNING, risk_for

log = logging.getLogger(__name__)


@dataclass(slots=True)
class Progress:
    completed: int
    total: int
    current: str | None = None


ProgressCallback = Callable[[Progress], None]


@dataclass(slots=True)
class _Outcome:
    hypothesis: Hypothesis
    options: list[FareOption]


class SearchService:
    def __init__(
        self,
        provider: FareProvider,
        *,
        planner: HypothesisPlanner | None = None,
        baseline_timeout_sec: float = 60.0,
        budget_sec: float = 300.0,
        max_results: int = 60,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._provider = provider
        self._planner = planner or BaselinePlanner()
        self._baseline_timeout = baseline_timeout_sec
        self._budget = budget_sec
        self._max_results = max_results
        self._clock = clock

    async def run(self, req: SearchRequest, progress: ProgressCallback | None = None) -> SearchResponse:
        started = self._clock()
        plan = self._planner.plan(req)
        if not plan or not plan[0].is_baseline:
            raise SkyLuxError("planner must put the baseline hypothesis first")
        baseline_h, others = plan[0], plan[1:]
        meta = SearchMeta(provider=self._provider.name, hypotheses_total=len(plan))
        done = 0

        def tick(current: str | None) -> None:
            if progress is not None:
                progress(Progress(completed=done, total=len(plan), current=current))

        tick(baseline_h.id)
        baseline_options = await self._run_baseline(baseline_h)
        done += 1
        meta.hypotheses_succeeded += 1 if baseline_options else 0
        meta.hypotheses_empty += 0 if baseline_options else 1
        tick(None)

        outcomes: list[_Outcome] = [_Outcome(baseline_h, baseline_options)]
        if others:
            remaining = self._budget - (self._clock() - started)
            tasks: dict[asyncio.Task[list[FareOption]], Hypothesis] = {
                asyncio.create_task(self._provider.search(h.query), name=h.id): h for h in others
            }

            def on_done(task: asyncio.Task[list[FareOption]]) -> None:
                nonlocal done
                if not task.cancelled():
                    done += 1
                    tick(tasks[task].id)

            for t in tasks:
                t.add_done_callback(on_done)

            finished, pending = await asyncio.wait(tasks, timeout=max(0.0, remaining))
            for t in pending:
                t.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            meta.hypotheses_skipped = len(pending)

            for t in finished:
                h = tasks[t]
                exc = t.exception()
                if exc is None:
                    opts = t.result()
                    outcomes.append(_Outcome(h, opts))
                    if opts:
                        meta.hypotheses_succeeded += 1
                    else:
                        meta.hypotheses_empty += 1
                    continue
                meta.hypotheses_failed += 1
                if isinstance(exc, SkyLuxError):
                    log.warning("hypothesis %s failed: %s %s", h.id, exc.code, exc.message)
                    meta.errors.append(HypothesisError(hypothesis_id=h.id, code=exc.code, message=exc.message))
                else:
                    log.error("hypothesis %s crashed", h.id, exc_info=exc)
                    meta.errors.append(
                        HypothesisError(hypothesis_id=h.id, code="internal_error", message="internal error")
                    )

        meta.elapsed_ms = int((self._clock() - started) * 1000)
        return self._assemble(req, outcomes, meta)

    async def _run_baseline(self, h: Hypothesis) -> list[FareOption]:
        """Baseline с отдельным таймаутом и одним повтором на пустой ответ."""
        for attempt in (1, 2):
            try:
                options = await asyncio.wait_for(self._provider.search(h.query), self._baseline_timeout)
            except TimeoutError as exc:
                raise UpstreamTimeoutError(
                    f"baseline не уложился в {self._baseline_timeout:.0f} с", provider=self._provider.name
                ) from exc
            except UpstreamError:
                log.warning("baseline failed, aborting search", exc_info=True)
                raise
            if options:
                return options
            log.info("baseline empty (attempt %d)", attempt)
        return []

    def _assemble(self, req: SearchRequest, outcomes: list[_Outcome], meta: SearchMeta) -> SearchResponse:
        best: dict[tuple[tuple[str, str, str, str], ...], tuple[Hypothesis, FareOption]] = {}
        baseline_pair: tuple[Hypothesis, FareOption] | None = None

        for out in outcomes:
            for opt in out.options:
                verdict = check_cabin(opt, req.cabin)
                if not verdict.ok:
                    meta.rejected_by_cabin_guard += 1
                    log.debug("cabin guard rejected %s: %s", out.hypothesis.id, verdict.reason)
                    continue
                if out.hypothesis.is_baseline:
                    if baseline_pair is None or opt.price < baseline_pair[1].price:
                        baseline_pair = (out.hypothesis, opt)
                    continue
                key = opt.itinerary_key()
                if key not in best or opt.price < best[key][1].price:
                    best[key] = (out.hypothesis, opt)

        warnings: list[str] = []
        baseline_price: Decimal | None = None
        baseline_result: SearchResult | None = None
        if baseline_pair is not None:
            baseline_price = baseline_pair[1].price
            baseline_result = _to_result(0, *baseline_pair, baseline_price=None)
        else:
            warnings.append(f"Прямой тариф в классе {req.cabin.value} не найден: экономию посчитать нельзя.")

        candidates = sorted(best.values(), key=lambda p: p[1].price)
        if baseline_price is not None:
            candidates = [p for p in candidates if p[1].price < baseline_price]
        candidates = candidates[: self._max_results]

        results = [_to_result(i, h, o, baseline_price=baseline_price) for i, (h, o) in enumerate(candidates, 1)]
        if any(r.hack_type is not HackType.STANDARD for r in results):
            warnings.append(COMPLEX_ROUTE_WARNING)

        return SearchResponse(request=req, baseline=baseline_result, results=results, warnings=warnings, meta=meta)


def _to_result(rank: int, h: Hypothesis, opt: FareOption, *, baseline_price: Decimal | None) -> SearchResult:
    level, reasons = risk_for(h.hack_type, has_unused=any(sl.unused for sl in opt.slices))
    savings = savings_pct = None
    if baseline_price is not None and baseline_price > 0:
        savings = (baseline_price - opt.price).quantize(Decimal("0.01"), ROUND_HALF_UP)
        savings_pct = float((savings / baseline_price * 100).quantize(Decimal("0.01"), ROUND_HALF_UP))
    return SearchResult(
        rank=rank,
        hypothesis_id=h.id,
        hack_type=h.hack_type,
        label=h.label,
        price=opt.price,
        currency=opt.currency,
        savings=savings,
        savings_pct=savings_pct,
        risk_level=level,
        risk_reasons=reasons,
        slices=opt.slices,
        booking_codes=[s.booking_code for sl in opt.slices for s in sl.segments if s.booking_code],
    )
