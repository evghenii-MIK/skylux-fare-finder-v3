"""SkyLux Fare Finder v3.0: FastAPI backend.

Запуск локально:  uvicorn server:app --reload --port 8080
Render:           uvicorn server:app --host 0.0.0.0 --port $PORT
"""

from __future__ import annotations

import logging
import secrets
import time
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

import httpx
from fastapi import Depends, FastAPI, Header, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from app.config import Settings, get_settings
from app.errors import ProviderConfigError, SkyLuxError, UpstreamError
from app.export import results_to_csv
from app.hypothesis_generator import HypothesisGenerator, PlanConfig
from app.jobs import JobStore
from app.models import ApiModel, SearchRequest, SearchResponse, SearchResult
from app.providers import build_provider
from app.providers.base import FareProvider
from app.providers.http import build_http_client
from app.providers.replay import ensure_replay_allowed
from app.search_service import SearchService

VERSION = "3.0.0"
FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"
log = logging.getLogger("skylux")

ProviderFactory = Callable[[Settings, httpx.AsyncClient], FareProvider]


class ExportRequest(ApiModel):
    results: list[SearchResult]


def create_app(
    settings: Settings | None = None,
    *,
    provider_factory: ProviderFactory = build_provider,
    http_transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    settings = settings or get_settings()
    logging.basicConfig(level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s %(message)s")

    if settings.provider.lower() == "replay":
        ensure_replay_allowed(settings.env)  # падаем сразу, до старта сервера
    if settings.is_production and settings.api_key is None:
        raise ProviderConfigError("SKYLUX_API_KEY обязателен в production")

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # P1: ОДИН AsyncClient на процесс, переиспользуется всеми запросами.
        client = build_http_client(
            connect_timeout=settings.http_connect_timeout_sec,
            read_timeout=settings.http_read_timeout_sec,
            max_connections=settings.max_concurrency * 2,
            transport=http_transport,
        )
        provider = provider_factory(settings, client)
        app.state.http_client = client
        app.state.provider = provider
        app.state.service = SearchService(
            provider,
            planner=HypothesisGenerator(config=PlanConfig(limit=settings.hypothesis_limit)),
            baseline_timeout_sec=settings.baseline_timeout_sec,
            budget_sec=settings.search_budget_sec,
            max_results=settings.max_results,
        )
        app.state.jobs = JobStore()
        log.info("SkyLux %s started, provider=%s configured=%s", VERSION, provider.name, provider.configured)
        try:
            yield
        finally:
            await app.state.jobs.shutdown()
            await provider.aclose()
            await client.aclose()

    app = FastAPI(title="SkyLux Fare Finder", version=VERSION, lifespan=lifespan)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_origin_regex=settings.cors_origin_regex,
        allow_credentials=False,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Content-Type", "X-API-Key", "X-Request-ID"],
        expose_headers=["X-Request-ID", "Content-Disposition"],
        max_age=600,
    )

    @app.middleware("http")
    async def request_context(request: Request, call_next):  # type: ignore[no-untyped-def]
        rid = request.headers.get("X-Request-ID") or uuid.uuid4().hex[:12]
        rid = rid[:64]
        started = time.perf_counter()
        response = await call_next(request)
        response.headers["X-Request-ID"] = rid
        log.info(
            "%s %s -> %d %.0fms rid=%s",
            request.method,
            request.url.path,
            response.status_code,
            (time.perf_counter() - started) * 1000,
            rid,
        )
        return response

    # ------------------------------------------------------------ errors

    @app.exception_handler(SkyLuxError)
    async def skylux_error(_: Request, exc: SkyLuxError) -> JSONResponse:
        if isinstance(exc, UpstreamError):
            log.warning("upstream error %s provider=%s status=%s", exc.code, exc.provider, exc.upstream_status)
        else:
            log.warning("app error %s: %s", exc.code, exc.message)
        headers = {}
        retry_after = getattr(exc, "retry_after", None)
        if retry_after:
            headers["Retry-After"] = str(int(retry_after + 0.999))
        return JSONResponse({"error": exc.to_dict()}, status_code=exc.http_status, headers=headers)

    @app.exception_handler(RequestValidationError)
    async def validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        details = [
            {"loc": [str(p) for p in e.get("loc", ())], "msg": str(e.get("msg", ""))} for e in exc.errors()
        ]
        return JSONResponse(
            {"error": {"code": "validation_error", "message": "Некорректные параметры запроса", "details": details}},
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )

    @app.exception_handler(Exception)
    async def unhandled(_: Request, exc: Exception) -> JSONResponse:
        log.exception("unhandled error", exc_info=exc)
        return JSONResponse(
            {"error": {"code": "internal_error", "message": "Внутренняя ошибка сервера"}},
            status_code=500,
        )

    # -------------------------------------------------------------- auth

    async def require_api_key(x_api_key: Annotated[str | None, Header()] = None) -> None:
        expected = settings.api_key
        if expected is None:
            return
        if x_api_key is None or not secrets.compare_digest(x_api_key, expected.get_secret_value()):
            raise _Unauthorized("неверный или отсутствующий X-API-Key")

    auth = [Depends(require_api_key)]

    # ---------------------------------------------------------- routes

    @app.get("/health")
    async def health(request: Request) -> dict[str, object]:
        provider: FareProvider = request.app.state.provider
        return {
            "status": "ok",
            "version": VERSION,
            "provider": provider.name,
            "providerConfigured": provider.configured,
            "environment": settings.env,
            "hypothesisLimit": settings.hypothesis_limit,
        }

    @app.post("/api/search", response_model=SearchResponse, dependencies=auth)
    async def search(req: SearchRequest, request: Request) -> SearchResponse:
        service: SearchService = request.app.state.service
        return await service.run(req)

    @app.post("/api/search/jobs", status_code=status.HTTP_202_ACCEPTED, dependencies=auth)
    async def start_job(req: SearchRequest, request: Request) -> dict[str, object]:
        service: SearchService = request.app.state.service
        jobs: JobStore = request.app.state.jobs

        async def run(progress):  # type: ignore[no-untyped-def]
            resp = await service.run(req, progress)
            return resp.model_dump(mode="json", by_alias=True)

        job = jobs.start(run)
        return {"jobId": job.id, "statusUrl": f"/api/search/jobs/{job.id}"}

    @app.get("/api/search/jobs/{job_id}", dependencies=auth)
    async def job_status(job_id: str, request: Request) -> dict[str, object]:
        job = request.app.state.jobs.get(job_id)
        if job is None:
            raise _NotFound("задача не найдена или устарела")
        return job.public()

    @app.post("/api/export.csv", dependencies=auth)
    async def export_csv(body: ExportRequest) -> Response:
        csv_text = results_to_csv(body.results)
        # BOM, чтобы Excel корректно открыл кириллицу
        return Response(
            content="﻿" + csv_text,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="skylux-results.csv"'},
        )

    # Локальная разработка: отдаём фронтенд с того же origin (http://127.0.0.1:8080/).
    # В production фронтенд живёт на Netlify, бэкенд его не раздаёт.
    if settings.env == "local" and FRONTEND_DIR.is_dir():
        app.mount("/", StaticFiles(directory=FRONTEND_DIR, html=True), name="frontend")

    return app


class _Unauthorized(SkyLuxError):
    code = "unauthorized"
    http_status = 401


class _NotFound(SkyLuxError):
    code = "not_found"
    http_status = 404


# uvicorn server:app
app = create_app()
