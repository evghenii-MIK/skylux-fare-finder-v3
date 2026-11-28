"""CSV-экспорт с защитой от формульных инъекций (S9, OWASP CSV Injection)."""

from __future__ import annotations

import csv
import io
from collections.abc import Iterable

from app.models import SearchResult

_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r", "\n")

COLUMNS = [
    "rank",
    "hack_type",
    "risk_level",
    "price",
    "currency",
    "savings",
    "savings_pct",
    "flown_route",
    "unused_route",
    "cabins",
    "booking_codes",
    "label",
]


def sanitize_cell(value: object) -> object:
    """Строку, которую Excel/Sheets воспримет как формулу, экранируем апострофом.

    Числа (int/float/Decimal) пишем как есть: отрицательное число — не инъекция.
    """
    if isinstance(value, str) and value.startswith(_FORMULA_PREFIXES):
        return "'" + value
    return value


def _route(result: SearchResult, *, unused: bool) -> str:
    return " | ".join(
        "-".join([sl.segments[0].origin, *(s.destination for s in sl.segments)])
        for sl in result.slices
        if sl.unused is unused
    )


def results_to_csv(results: Iterable[SearchResult]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf, quoting=csv.QUOTE_MINIMAL, lineterminator="\r\n")
    writer.writerow(COLUMNS)
    for r in results:
        row = [
            r.rank,
            r.hack_type.value,
            r.risk_level.value,
            r.price,
            r.currency,
            r.savings if r.savings is not None else "",
            r.savings_pct if r.savings_pct is not None else "",
            _route(r, unused=False),
            _route(r, unused=True),
            " ".join(sorted({s.cabin.value for sl in r.slices for s in sl.segments if s.cabin})),
            " ".join(r.booking_codes),
            r.label,
        ]
        writer.writerow([sanitize_cell(c) for c in row])
    return buf.getvalue()
