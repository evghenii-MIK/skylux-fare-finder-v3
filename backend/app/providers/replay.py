"""ReplayProvider: отдаёт заранее сохранённые ответы из JSON-файлов. Сеть не трогает.

Только для ENVIRONMENT=local или test: в любом другом окружении конструктор
бросает ``ProviderConfigError``, и приложение не стартует.

Формат файла фикстуры (см. tests/fixtures/replay/*.json):

    {
      "description": "что это и откуда (mock / Amadeus sandbox)",
      "recordedDepartDate": "2026-12-27",       # дата первого плеча при записи
      "match": {"legs": [{"origin": "DFW", "destination": "CDG", "role": "main",
                          "cabin": "BUSINESS", "offsetDays": 0}, ...],
                "currency": "USD"},
      "options": [ <FareOption в JSON> ]        # или "error": {"status": 503, "message": "..."}
    }

Запрос сопоставляется по маршруту, ролям, cabin и СМЕЩЕНИЮ дат от первого плеча,
поэтому запись на одну дату проигрывается на любую другую; время сегментов
сдвигается на ту же разницу.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
from pathlib import Path
from typing import Any

from app.errors import ProviderConfigError, RateLimitedError, UpstreamError
from app.models import FareOption, FareQuery, FareSegment
from app.providers.base import FareProvider

log = logging.getLogger(__name__)

ALLOWED_ENVS = frozenset({"local", "test"})

Signature = tuple[str, tuple[tuple[str, str, str, str | None, int], ...]]


def ensure_replay_allowed(env: str) -> None:
    if env not in ALLOWED_ENVS:
        raise ProviderConfigError(
            f"ReplayProvider разрешён только при ENVIRONMENT=local|test, сейчас {env!r}",
            code="replay_not_allowed",
        )


def signature_of(query: FareQuery) -> Signature:
    first = query.legs[0].date
    return (
        query.currency,
        tuple(
            (
                leg.origin,
                leg.destination,
                leg.role.value,
                leg.cabin.value if leg.cabin else None,
                (leg.date - first).days,
            )
            for leg in query.legs
        ),
    )


def _signature_from_match(match: dict[str, Any]) -> Signature:
    legs = tuple(
        (
            str(leg["origin"]).upper(),
            str(leg["destination"]).upper(),
            str(leg.get("role", "main")),
            (str(leg["cabin"]).upper() if leg.get("cabin") else None),
            int(leg.get("offsetDays", 0)),
        )
        for leg in match["legs"]
    )
    return (str(match.get("currency", "USD")).upper(), legs)


class _Fixture:
    def __init__(self, path: Path, raw: dict[str, Any]) -> None:
        self.path = path
        self.recorded = dt.date.fromisoformat(raw["recordedDepartDate"])
        self.options = [FareOption.model_validate(o) for o in raw.get("options", [])]
        self.error: dict[str, Any] | None = raw.get("error")


class ReplayProvider(FareProvider):
    name = "replay"

    def __init__(self, fixtures_dir: str | Path, *, env: str) -> None:
        ensure_replay_allowed(env)
        self._dir = Path(fixtures_dir)
        if not self._dir.is_dir():
            raise ProviderConfigError(f"папка фикстур не найдена: {self._dir}")
        self._fixtures: dict[Signature, _Fixture] = {}
        for path in sorted(self._dir.glob("*.json")):
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                sig = _signature_from_match(raw["match"])
                fixture = _Fixture(path, raw)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                # Битая фикстура — ошибка конфигурации, а не «пустой ответ».
                raise ProviderConfigError(f"битая фикстура {path.name}: {exc}") from exc
            if sig in self._fixtures:
                raise ProviderConfigError(f"дубль фикстуры: {path.name} и {self._fixtures[sig].path.name}")
            self._fixtures[sig] = fixture
        log.info("replay: loaded %d fixtures from %s", len(self._fixtures), self._dir)

    @property
    def fixture_count(self) -> int:
        return len(self._fixtures)

    async def search(self, query: FareQuery) -> list[FareOption]:
        fx = self._fixtures.get(signature_of(query))
        if fx is None:
            log.debug("replay: no fixture for %s", signature_of(query))
            return []  # записи нет = рейсов нет; это не ошибка источника
        if fx.error is not None:
            status = int(fx.error.get("status", 502))
            message = str(fx.error.get("message", "recorded upstream error"))
            if status == 429:
                raise RateLimitedError(message, provider=self.name, retry_after=fx.error.get("retryAfter"))
            raise UpstreamError(message, provider=self.name, upstream_status=status)
        shift = query.legs[0].date - fx.recorded
        return [_shift(o, shift) for o in fx.options]


def _shift(option: FareOption, delta: dt.timedelta) -> FareOption:
    if not delta:
        return option.model_copy(deep=True)

    def seg(s: FareSegment) -> FareSegment:
        return s.model_copy(
            update={
                "departure_at": s.departure_at + delta if s.departure_at else None,
                "arrival_at": s.arrival_at + delta if s.arrival_at else None,
            }
        )

    slices = [sl.model_copy(update={"segments": [seg(s) for s in sl.segments]}) for sl in option.slices]
    return option.model_copy(update={"slices": slices})


def write_fixture(path: Path, query: FareQuery, options: list[FareOption], *, description: str) -> None:
    """Сохранить ответ (например, из песочницы Amadeus) как фикстуру для replay."""
    currency, legs = signature_of(query)
    payload = {
        "description": description,
        "recordedDepartDate": query.legs[0].date.isoformat(),
        "match": {
            "currency": currency,
            "legs": [
                {"origin": o, "destination": d, "role": r, "cabin": c, "offsetDays": off} for o, d, r, c, off in legs
            ],
        },
        "options": [o.model_dump(mode="json", by_alias=True) for o in options],
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
