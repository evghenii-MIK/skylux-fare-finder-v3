"""Иерархия исключений SkyLux (исправляет R1/R3 из код-ревью).

Правило: ошибка внешнего сервиса НИКОГДА не превращается в «успех, 0 рейсов».
Каждое исключение несёт машинный ``code`` и HTTP-статус, который отдаёт API.
"""

from __future__ import annotations


class SkyLuxError(Exception):
    """Базовое исключение приложения."""

    code: str = "internal_error"
    http_status: int = 500

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code

    def to_dict(self) -> dict[str, object]:
        return {"code": self.code, "message": self.message}


class DomainValidationError(SkyLuxError):
    """Бизнес-валидация, которую нельзя выразить схемой Pydantic."""

    code = "validation_error"
    http_status = 422


# Короткий алиас, как просили в ТЗ. Не путать с pydantic.ValidationError.
ValidationError = DomainValidationError


class ProviderConfigError(SkyLuxError):
    """Провайдер не настроен (нет ключей, неизвестное имя провайдера)."""

    code = "provider_not_configured"
    http_status = 503


class UpstreamError(SkyLuxError):
    """Внешний источник тарифов вернул ошибку или некорректный ответ.

    ``retryable`` решает, будет ли транспорт повторять запрос.
    """

    code = "upstream_error"
    http_status = 502

    def __init__(
        self,
        message: str,
        *,
        provider: str,
        upstream_status: int | None = None,
        upstream_code: str | None = None,
        retryable: bool = False,
        code: str | None = None,
    ) -> None:
        super().__init__(message, code=code)
        self.provider = provider
        self.upstream_status = upstream_status
        self.upstream_code = upstream_code
        self.retryable = retryable

    def to_dict(self) -> dict[str, object]:
        data = super().to_dict()
        data["provider"] = self.provider
        if self.upstream_status is not None:
            data["upstreamStatus"] = self.upstream_status
        if self.upstream_code is not None:
            data["upstreamCode"] = self.upstream_code
        return data


class UpstreamTimeoutError(UpstreamError):
    code = "upstream_timeout"
    http_status = 504

    def __init__(self, message: str, *, provider: str) -> None:
        super().__init__(message, provider=provider, retryable=True)


class UpstreamAuthError(UpstreamError):
    """Ключ провайдера отклонён. Повторять бессмысленно."""

    code = "upstream_auth_failed"
    http_status = 502

    def __init__(self, message: str, *, provider: str, upstream_status: int | None = None) -> None:
        super().__init__(message, provider=provider, upstream_status=upstream_status, retryable=False)


class RateLimitedError(UpstreamError):
    """Провайдер вернул 429. ``retry_after`` в секундах, если он прислал заголовок."""

    code = "upstream_rate_limited"
    http_status = 503

    def __init__(self, message: str, *, provider: str, retry_after: float | None = None) -> None:
        super().__init__(message, provider=provider, upstream_status=429, retryable=True)
        self.retry_after = retry_after

    def to_dict(self) -> dict[str, object]:
        data = super().to_dict()
        if self.retry_after is not None:
            data["retryAfterSec"] = self.retry_after
        return data


class SearchBudgetExceeded(SkyLuxError):
    code = "search_budget_exceeded"
    http_status = 504
