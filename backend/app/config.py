"""Настройки из переменных окружения (префикс SKYLUX_). Секреты только из env."""

from __future__ import annotations

from functools import lru_cache
from typing import Annotated, Literal

from pydantic import AliasChoices, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SKYLUX_", env_file=".env", extra="ignore", populate_by_name=True)

    # ENVIRONMENT (или SKYLUX_ENV): local | dev | test | production.
    # ReplayProvider работает только в local/test, в production обязателен API-ключ.
    env: Literal["local", "dev", "test", "production"] = Field(
        "local", validation_alias=AliasChoices("ENVIRONMENT", "SKYLUX_ENV")
    )
    log_level: str = "INFO"

    # CORS: точные origin фронтенда на Netlify, через запятую.
    # Пример: https://skylux-finder.netlify.app,https://finder.example.com
    cors_origins: Annotated[list[str], NoDecode] = Field(default_factory=lambda: ["http://localhost:5173", "http://127.0.0.1:8080"])
    # Необязательный regex для deploy-preview Netlify, например
    # ^https://deploy-preview-\d+--skylux-finder\.netlify\.app$
    cors_origin_regex: str | None = None

    # Простая защита внутреннего B2B API: общий ключ в заголовке X-API-Key.
    # В prod обязателен (проверяется при старте).
    api_key: SecretStr | None = None

   # Провайдер тарифов: "amadeus" (официальный API, по умолчанию), 
   # "replay" (только local/test) или "matrix" (только local/test, требует itamx).
    provider: str = "amadeus"
    replay_dir: str = "tests/fixtures/replay"
    amadeus_base_url: str = "https://test.api.amadeus.com"
    amadeus_client_id: SecretStr | None = None
    amadeus_client_secret: SecretStr | None = None

    # Транспорт (P1, P2, P5 и R5 из код-ревью)
    http_connect_timeout_sec: float = 5.0
    http_read_timeout_sec: float = 40.0
    max_concurrency: int = Field(4, ge=1, le=32)
    rate_limit_per_sec: float = Field(5.0, gt=0)
    rate_limit_burst: int = Field(5, ge=1)
    retry_attempts: int = Field(3, ge=1, le=6)
    retry_base_delay_sec: float = Field(0.5, ge=0)
    retry_max_delay_sec: float = Field(8.0, ge=0)
    retry_after_cap_sec: float = Field(30.0, ge=0)

    # Поиск
    baseline_timeout_sec: float = 60.0
    search_budget_sec: float = Field(300.0, gt=0)
    max_results: int = Field(60, ge=1, le=500)
    hypothesis_limit: int = Field(64, ge=1, le=200)
    # Кеш только для успешных непустых ответов (R2). 0 = выключен.
    cache_ttl_sec: float = Field(0.0, ge=0)

    @field_validator("env", mode="before")
    @classmethod
    def _norm_env(cls, value: object) -> object:
        if isinstance(value, str):
            v = value.strip().lower()
            return {"prod": "production"}.get(v, v)
        return value

    @property
    def is_production(self) -> bool:
        return self.env == "production"

    @field_validator("cors_origins", mode="before")
    @classmethod
    def _split_origins(cls, value: object) -> object:
        if isinstance(value, str):
            return [o.strip().rstrip("/") for o in value.split(",") if o.strip()]
        return value

    @field_validator("cors_origins")
    @classmethod
    def _no_wildcard(cls, value: list[str]) -> list[str]:
        if "*" in value:
            raise ValueError("CORS '*' запрещён: перечислите домены Netlify явно")
        return value


@lru_cache
def get_settings() -> Settings:
    return Settings()
