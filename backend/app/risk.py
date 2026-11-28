"""Риски конструкций (E5 из код-ревью): показываются в API и UI без смягчений."""

from __future__ import annotations

from app.models import HackType, RiskLevel

_RISKS: dict[HackType, tuple[RiskLevel, list[str]]] = {
    HackType.STANDARD: (RiskLevel.NONE, []),
    HackType.EXTRA_LEG: (
        RiskLevel.HIGH,
        [
            "Последний сегмент не используется: перевозчик вправе аннулировать билет или потребовать доплату.",
            "Багаж регистрируется до конечного пункта билета: только ручная кладь.",
            "Возможна потеря миль и санкции к аккаунту в программе лояльности.",
        ],
    ),
    HackType.HIDDEN_CITY: (
        RiskLevel.HIGH,
        [
            "Пассажир выходит в пункте пересадки: нарушение договора перевозки большинства авиакомпаний.",
            "Только ручная кладь; при смене пересадки маршрут может измениться.",
        ],
    ),
    HackType.FAKE_RETURN: (
        RiskLevel.HIGH,
        [
            "Обратный сегмент не используется: перевозчик может аннулировать неиспользованную часть.",
            "Неявка на сегмент может повлечь штраф по правилам тарифа.",
        ],
    ),
    HackType.OPEN_JAW: (
        RiskLevel.MEDIUM,
        [
            "Разные пункты прилёта и вылета: проверьте правила тарифа и визовые требования.",
            "При сбое одного плеча перевозчик не обязан перебронировать остальные.",
        ],
    ),
    HackType.MULTI_CITY: (
        RiskLevel.MEDIUM,
        ["Сложный маршрут: проверьте правила тарифа и минимальное время стыковок."],
    ),
}

COMPLEX_ROUTE_WARNING = (
    "Результаты включают сложные конструкции (open-jaw, multi-city, неиспользуемые сегменты). "
    "Они дешевле, но несут риски аннуляции билета и доплат. Проверьте правила тарифа до покупки."
)


UNUSED_SEGMENT_REASON = "В билете есть неиспользуемые сегменты: при неявке перевозчик может аннулировать билет."


def risk_for(hack_type: HackType, *, has_unused: bool = False) -> tuple[RiskLevel, list[str]]:
    """Риск по типу конструкции; любой unused-сегмент поднимает риск до HIGH."""
    level, reasons = _RISKS[hack_type]
    reasons = list(reasons)
    if has_unused and level is not RiskLevel.HIGH:
        level = RiskLevel.HIGH
        reasons.insert(0, UNUSED_SEGMENT_REASON)
    return level, reasons
