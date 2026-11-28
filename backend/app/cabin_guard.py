"""Cabin Guard: каждый flown-сегмент обязан быть в запрошенном классе.

Unused-сегменты (extra leg, fake return, hidden city) могут быть любыми.
Сегмент с неизвестным классом считается нарушением: если провайдер не
сообщил cabin, мы не можем обещать пользователю Business.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.models import Cabin, FareOption


@dataclass(frozen=True, slots=True)
class GuardVerdict:
    ok: bool
    reason: str | None = None


def check_cabin(option: FareOption, requested: Cabin) -> GuardVerdict:
    for s_idx, sl in enumerate(option.slices):
        if sl.unused:
            continue
        for seg in sl.segments:
            if seg.cabin is None:
                return GuardVerdict(False, f"slice {s_idx}: {seg.origin}-{seg.destination} без cabin")
            if seg.cabin is not requested:
                return GuardVerdict(
                    False,
                    f"slice {s_idx}: {seg.origin}-{seg.destination} {seg.cabin.value} != {requested.value}",
                )
    return GuardVerdict(True)
