"""Абстракция источника тарифов.

Бизнес-логика (планировщик гипотез, Cabin Guard, сервис поиска) знает только
``FareProvider`` и модели из ``app.models``. Конкретный источник подключается
адаптером, поэтому замена источника не трогает остальной код.

Контракт ``search``:
* возвращает список ``FareOption`` (возможно пустой, если рейсов действительно нет);
* при любой проблеме источника бросает ``UpstreamError`` или подкласс,
  а НЕ возвращает пустой список (исправление R1);
* slices в ответе идут в том же порядке, что ``query.legs``.
"""

from __future__ import annotations

import logging
import time
from abc import ABC, abstractmethod

from app.models import FareOption, FareQuery

log = logging.getLogger(__name__)


class FareProvider(ABC):
    name: str = "abstract"

    @abstractmethod
    async def search(self, query: FareQuery) -> list[FareOption]:
        """Найти тарифы для multi-city запроса."""

    async def aclose(self) -> None:  # noqa: B027 - по умолчанию закрывать нечего
        """Освободить ресурсы. HTTP-клиент закрывает владелец (lifespan)."""

    @property
    def configured(self) -> bool:
        return True


class CachedFareProvider(FareProvider):
    """TTL-кеш поверх любого провайдера.

    Кешируются только успешные НЕпустые ответы (R2): исключение пролетает
    насквозь и в кеш не попадает, пустой список не запоминается.
    """

    def __init__(self, inner: FareProvider, ttl_sec: float, *, max_entries: int = 512) -> None:
        self._inner = inner
        self._ttl = ttl_sec
        self._max = max_entries
        self._store: dict[str, tuple[float, list[FareOption]]] = {}
        self.name = inner.name

    @property
    def configured(self) -> bool:
        return self._inner.configured

    async def search(self, query: FareQuery) -> list[FareOption]:
        key = query.cache_key()
        now = time.monotonic()
        hit = self._store.get(key)
        if hit is not None and hit[0] > now:
            return list(hit[1])

        options = await self._inner.search(query)  # ошибки не ловим специально
        if options and self._ttl > 0:
            if len(self._store) >= self._max:
                self._evict(now)
            self._store[key] = (now + self._ttl, list(options))
        return options

    def _evict(self, now: float) -> None:
        expired = [k for k, (exp, _) in self._store.items() if exp <= now]
        for k in expired:
            del self._store[k]
        while len(self._store) >= self._max:
            del self._store[next(iter(self._store))]  # самый старый

    async def aclose(self) -> None:
        await self._inner.aclose()
