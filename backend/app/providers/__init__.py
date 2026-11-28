"""Фабрика провайдеров. Новый источник = новый адаптер + ветка здесь."""

from __future__ import annotations

import asyncio

import httpx

from app.config import Settings
from app.errors import ProviderConfigError
from app.providers.amadeus import AmadeusProvider, amadeus_error_parser
from app.providers.base import CachedFareProvider, FareProvider
from app.providers.http import HttpTransport, RetryPolicy
from app.providers.replay import ReplayProvider
from app.ratelimit import AsyncRateLimiter

__all__ = ["FareProvider", "CachedFareProvider", "ReplayProvider", "build_provider"]


def build_provider(settings: Settings, client: httpx.AsyncClient) -> FareProvider:
    """Создаёт провайдер поверх ОБЩЕГО клиента. Семафор и лимитер тоже одни на процесс."""
    semaphore = asyncio.Semaphore(settings.max_concurrency)
    limiter = AsyncRateLimiter(settings.rate_limit_per_sec, settings.rate_limit_burst)
    policy = RetryPolicy(
        attempts=settings.retry_attempts,
        base_delay=settings.retry_base_delay_sec,
        max_delay=settings.retry_max_delay_sec,
        retry_after_cap=settings.retry_after_cap_sec,
    )

    name = settings.provider.lower()
    provider: FareProvider
    if name == "amadeus":
        transport = HttpTransport(
            provider="amadeus",
            client=client,
            semaphore=semaphore,
            limiter=limiter,
            policy=policy,
            error_parser=amadeus_error_parser,
        )
        provider = AmadeusProvider(
            transport,
            base_url=settings.amadeus_base_url,
            client_id=settings.amadeus_client_id.get_secret_value() if settings.amadeus_client_id else None,
            client_secret=(
                settings.amadeus_client_secret.get_secret_value() if settings.amadeus_client_secret else None
            ),
        )
    elif name == "replay":
    provider = ReplayProvider(settings.replay_dir, env=settings.env)
elif name == "matrix":
    from app.providers.matrix import MatrixProvider
    provider = MatrixProvider(env=settings.env)
else:
    raise ProviderConfigError(f"неизвестный провайдер: {settings.provider!r}")

    if settings.cache_ttl_sec > 0:
        provider = CachedFareProvider(provider, settings.cache_ttl_sec)
    return provider
