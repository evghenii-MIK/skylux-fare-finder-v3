"""Генератор сценариев (порт v2.1: 64 по умолчанию) под нейтральный ``FareQuery``.

Отличие от v2: старый план опирался на возможности Matrix (несколько городов в
одном плече, routing/extension codes). Официальные API принимают одно
origin/destination на плечо, поэтому каждая гипотеза здесь — один точный
multi-city запрос, а класс задаётся по плечам: flown-плечи в запрошенном
cabin, unused-плечи без ограничения.

Состав для one-way O→D (значения из v2.1, все настраиваются через PlanConfig):

| Блок                      | Плечи                                         | Кол-во |
|---------------------------|-----------------------------------------------|-------:|
| Base                      | O→D                                           | 1      |
| ELR +2/+4/+7/+14          | O→D, D→X (unused)                             | 4      |
| Fake return +4/+7/+30/+45 | O→D, F→T (unused)                             | 4      |
| Combo step 1              | O→D, R1→R2 (unused), FAR→O (unused)           | 16     |
| Combo step 2              | то же, 6 far × 3 дня − дубль шага 1           | 17     |
| Open-jaw пары             | O→D, D→O (unused), A→B disconnected (unused)  | 12     |
| Return-from / to / date   | варьируем одно поле open-jaw                  | 3+5+2  |
| **Итого для DFW–CDG**     |                                               | **64** |

Дубли отбрасываются по ключу запроса, лимит обрезает хвост по приоритету.
Round trip: base RT, ELR после возвращения и open-jaw с реальным (flown) обратным плечом.
"""

from __future__ import annotations

import datetime as dt
import hashlib
from dataclasses import dataclass, field

from app.geo import REGION_PAIRS, AirportIndex, city_of, default_index
from app.models import (
    MAX_BOOKING_HORIZON_DAYS,
    Cabin,
    FareQuery,
    FareQueryLeg,
    HackType,
    Hypothesis,
    LegRole,
    SearchRequest,
    utc_today,
)
from app.planner import baseline_hypothesis, passengers_of


@dataclass(frozen=True)
class PlanConfig:
    limit: int = 64
    radius_miles: float = 2000
    near_count: int = 10
    far_count: int = 6
    elr_offsets: tuple[int, ...] = (2, 4, 7, 14)
    fake_offsets: tuple[int, ...] = (4, 7, 30, 45)
    combo_routes: int = 16
    combo_elr_offset: int = 2
    combo_return_days: tuple[int, ...] = (20, 30, 45)
    oj_pairs: int = 12
    oj_regions: tuple[str, ...] = ("la", "eu", "me", "as", "na")
    # первое значение — базовая дата возврата, остальные пробуются в блоке «дата»
    oj_return_days: tuple[int, ...] = (7, 14, 21)
    oj_elr_after_return: int = 2
    oj_return_from: int = 3
    oj_return_to: int = 5
    max_results_per_query: int = 10


@dataclass
class _Builder:
    req: SearchRequest
    cfg: PlanConfig
    items: list[Hypothesis] = field(default_factory=list)
    keys: set[str] = field(default_factory=set)
    horizon: dt.date = field(default_factory=lambda: utc_today() + dt.timedelta(days=MAX_BOOKING_HORIZON_DAYS))

    def leg(self, o: str, d: str, date: dt.date, role: LegRole) -> FareQueryLeg:
        return FareQueryLeg(
            origin=o, destination=d, date=date, role=role, cabin=self.req.cabin if role.flown else None
        )

    def add(self, hack: HackType, label: str, legs: list[tuple[str, str, dt.date, LegRole]]) -> None:
        if len(self.items) >= self.cfg.limit:
            return
        # Валидность: разные города в плече, даты по порядку и в пределах продаж.
        for i, (o, d, date, _) in enumerate(legs):
            if city_of(o) == city_of(d) or date > self.horizon:
                return
            if i and date < legs[i - 1][2]:
                return
        query = FareQuery(
            legs=tuple(self.leg(*x) for x in legs),
            passengers=passengers_of(self.req),
            currency=self.req.currency,
            max_stops=self.req.max_stops,
            max_results=self.cfg.max_results_per_query,
        )
        key = query.cache_key()
        if key in self.keys:
            return
        self.keys.add(key)
        hid = f"h{len(self.items):02d}-{hack.value}-{hashlib.sha1(key.encode()).hexdigest()[:6]}"
        self.items.append(Hypothesis(id=hid, hack_type=hack, label=label, query=query))


def _interleave(*lists: list[tuple[str, str]]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for i in range(max((len(x) for x in lists), default=0)):
        out.extend(x[i] for x in lists if i < len(x))
    return out


class HypothesisGenerator:
    """Реализует протокол ``HypothesisPlanner``. Первая гипотеза всегда baseline."""

    def __init__(self, index: AirportIndex | None = None, config: PlanConfig | None = None) -> None:
        self._idx = index or default_index()
        self._cfg = config or PlanConfig()

    @property
    def config(self) -> PlanConfig:
        return self._cfg

    def plan(self, req: SearchRequest) -> list[Hypothesis]:
        b = _Builder(req, self._cfg)
        base = baseline_hypothesis(req, max_results=self._cfg.max_results_per_query)
        b.items.append(base)
        b.keys.add(base.query.cache_key())
        if req.return_date is None:
            self._one_way(b)
        else:
            self._round_trip(b)
        return b.items

    # ------------------------------------------------------------ one-way

    def _one_way(self, b: _Builder) -> None:
        r, c, idx = b.req, self._cfg, self._idx
        orig, dest, day = r.origin, r.destination, r.depart_date
        plus = lambda n: day + dt.timedelta(days=n)  # noqa: E731
        near_d = idx.near(dest, c.near_count, c.radius_miles)
        near_o = idx.near(orig, c.near_count, c.radius_miles)
        far_d = idx.far(dest, c.far_count, c.radius_miles)
        main = (orig, dest, day, LegRole.MAIN)

        # ELR: после dest лишнее плечо в соседний город, каждое окно со своим городом.
        for i, k in enumerate(c.elr_offsets):
            if near_d:
                x = near_d[i % len(near_d)]
                b.add(HackType.EXTRA_LEG, f"ELR {dest}→{x} через {k} дн.", [main, (dest, x, plus(k), LegRole.EXTRA)])

        # Fake return: пары (откуда, куда) из dest/соседей dest в orig/соседей orig.
        pairs = [(f, t) for f in [dest, *near_d[:2]] for t in [orig, *near_o[:2]]]
        for i, k in enumerate(c.fake_offsets):
            f, t = pairs[i % len(pairs)]
            label = f"Fake return {f}→{t} через {k} дн."
            b.add(HackType.FAKE_RETURN, label, [main, (f, t, plus(k), LegRole.FAKE_RETURN)])

        # Combo (тип 3): ELR + fake return из дальнего хаба.
        routes = self._combo_routes(dest, near_d, far_d)
        far_set = {city_of(x) for x in far_d}
        days = [d for d in c.combo_return_days if d > c.combo_elr_offset]
        if routes and far_d and days:
            elr_day = plus(c.combo_elr_offset)

            def combo(step: int, a: str, z: str, far: str, dd: int) -> None:
                b.add(
                    HackType.FAKE_RETURN,
                    f"Шаг {step}: ELR {a}→{z}, fake return {far}→{orig} через {dd} дн.",
                    [main, (a, z, elr_day, LegRole.EXTRA), (far, orig, plus(dd), LegRole.FAKE_RETURN)],
                )

            for a, z in routes:
                combo(1, a, z, z if city_of(z) in far_set else far_d[0], days[0])
            # Шаг 2 статически берёт первый маршрут; адаптивный выбор по ценам шага 1 — следующий этап.
            a0, z0 = routes[0]
            for far in far_d:
                for dd in days:
                    z = far if city_of(z0) in far_set else z0
                    combo(2, a0, z, far, dd)

        # Open-jaw (тип 4): orig→dest, обратный dest'→orig' (unused), disconnected ELR в конце.
        regional = [REGION_PAIRS[g] for g in c.oj_regions if g in REGION_PAIRS]
        oj_pairs = _interleave(*regional)[: c.oj_pairs]
        ret_days = list(c.oj_return_days)
        if oj_pairs and ret_days:
            # Каждый блок меняет одно поле относительно базового open-jaw (dest→orig, первая пара, первая дата).
            ret_from = near_d[: c.oj_return_from]
            ret_to = near_o[:3]
            ret_to += [x for x in idx.other_country(orig, c.oj_return_to, c.radius_miles) if x not in ret_to]
            ret_to = ret_to[: c.oj_return_to]

            def oj(rf: str, rt: str, ret_day: int, pair: tuple[str, str], what: str) -> None:
                rd = plus(ret_day)
                b.add(
                    HackType.OPEN_JAW,
                    f"Open-jaw {what}: возврат {rf}→{rt} через {ret_day} дн., ELR {pair[0]}→{pair[1]}",
                    [
                        main,
                        (rf, rt, rd, LegRole.FAKE_RETURN),
                        (pair[0], pair[1], rd + dt.timedelta(days=c.oj_elr_after_return), LegRole.EXTRA),
                    ],
                )

            for p in oj_pairs:
                oj(dest, orig, ret_days[0], p, "пара")
            for rf in ret_from:
                oj(rf, orig, ret_days[0], oj_pairs[0], "откуда")
            for rt in ret_to:
                oj(dest, rt, ret_days[0], oj_pairs[0], "куда")
            for rd in ret_days[1:]:
                oj(dest, orig, rd, oj_pairs[0], "дата")

    def _combo_routes(self, dest: str, near: list[str], far: list[str]) -> list[tuple[str, str]]:
        """Хаб рядом с dest → соседи, dest → соседи, dest → дальние (как autoRoutes в ELR Finder)."""
        if not near:
            return []
        h = near[0]
        hub = [(h, x) for x in near[1:]]
        own = [(dest, x) for x in near]
        into = [(dest, x) for x in far]
        out: list[tuple[str, str]] = []
        for i in range(max(len(hub), len(own), len(into))):
            for r in (hub[2 * i] if 2 * i < len(hub) else None,
                      hub[2 * i + 1] if 2 * i + 1 < len(hub) else None,
                      own[i] if i < len(own) else None,
                      into[i] if i < len(into) else None):  # fmt: skip
                if r and r not in out and city_of(r[0]) != city_of(r[1]):
                    out.append(r)
        return out[: self._cfg.combo_routes]

    # --------------------------------------------------------- round trip

    def _round_trip(self, b: _Builder) -> None:
        r, c, idx = b.req, self._cfg, self._idx
        assert r.return_date is not None
        orig, dest, out_day, back_day = r.origin, r.destination, r.depart_date, r.return_date
        near_d = idx.near(dest, c.near_count, c.radius_miles)
        near_o = idx.near(orig, c.near_count, c.radius_miles)
        out_leg = (orig, dest, out_day, LegRole.MAIN)

        # ELR после возвращения: оба реальных плеча в запрошенном cabin.
        for i, k in enumerate(c.elr_offsets):
            if near_o:
                x = near_o[i % len(near_o)]
                b.add(
                    HackType.EXTRA_LEG,
                    f"RT + ELR {orig}→{x} через {k} дн. после возвращения",
                    [out_leg, (dest, orig, back_day, LegRole.MAIN),
                     (orig, x, back_day + dt.timedelta(days=k), LegRole.EXTRA)],
                )  # fmt: skip
        # Настоящий open-jaw: обратное плечо реально летим, поэтому оно тоже в cabin.
        for f in near_d[: c.oj_return_from]:
            b.add(HackType.OPEN_JAW, f"Open-jaw: обратно из {f}", [out_leg, (f, orig, back_day, LegRole.MAIN)])
        for t in near_o[: c.oj_return_to]:
            b.add(HackType.OPEN_JAW, f"Open-jaw: обратно в {t}", [out_leg, (dest, t, back_day, LegRole.MAIN)])


def requested_cabin_is_flown_only(h: Hypothesis, cabin: Cabin) -> bool:
    """Инвариант плана: cabin задан ровно на flown-плечах."""
    return all((leg.cabin is cabin) if leg.role.flown else (leg.cabin is None) for leg in h.query.legs)
