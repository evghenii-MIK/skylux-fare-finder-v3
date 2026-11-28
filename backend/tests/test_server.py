from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.errors import ProviderConfigError, RateLimitedError, UpstreamError
from app.models import Cabin, LegRole
from server import create_app
from tests.conftest import FakeProvider, future, make_option

NETLIFY = "https://skylux-finder.netlify.app"


def settings(**kw) -> Settings:
    base = {"env": "test", "cors_origins": [NETLIFY], "search_budget_sec": 5}
    base.update(kw)
    return Settings(_env_file=None, **base)


def client_with(handler=None, **kw) -> tuple[TestClient, FakeProvider]:
    provider = FakeProvider(handler)
    app = create_app(settings(**kw), provider_factory=lambda s, c: provider)
    return TestClient(app), provider


def body(**kw):
    b = {"origin": "dfw", "destination": "cdg", "departDate": future(30).isoformat(), "cabin": "BUSINESS"}
    b.update(kw)
    return b


async def ok_handler(q):
    return [make_option("5638.50", ("DFW", "CDG", Cabin.BUSINESS, LegRole.MAIN))]


def test_health():
    c, p = client_with()
    with c:
        r = c.get("/health")
    assert r.status_code == 200
    assert r.json()["provider"] == "fake" and r.json()["version"] == "3.0.0"
    assert p.closed  # lifespan закрыл провайдер


def test_search_ok_returns_camel_case_json():
    c, _ = client_with(ok_handler)
    with c:
        r = c.post("/api/search", json=body())
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["baseline"]["price"] == "5638.50"
    assert data["meta"]["hypothesesTotal"] == 64  # сервер использует генератор 64 сценариев
    assert data["request"]["origin"] == "DFW"
    assert "X-Request-ID" in r.headers


@pytest.mark.parametrize(
    "bad",
    [
        {"origin": "DF1"},
        {"departDate": "2020-01-01"},
        {"departDate": "not-a-date"},
        {"adults": 20},
        {"cabin": "SPACE"},
    ],
)
def test_validation_errors_are_422_with_code(bad):
    c, p = client_with(ok_handler)
    with c:
        r = c.post("/api/search", json=body(**bad))
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "validation_error"
    assert p.calls == []  # до провайдера не дошли


def test_upstream_error_is_502_and_never_success():
    async def boom(q):
        raise UpstreamError("bad gateway", provider="fake", upstream_status=500)

    c, _ = client_with(boom)
    with c:
        r = c.post("/api/search", json=body())
    assert r.status_code == 502
    payload = r.json()
    assert payload["error"]["code"] == "upstream_error"
    assert "results" not in payload and "success" not in payload


def test_rate_limited_is_503_with_retry_after():
    async def limited(q):
        raise RateLimitedError("slow", provider="fake", retry_after=12.2)

    c, _ = client_with(limited)
    with c:
        r = c.post("/api/search", json=body())
    assert r.status_code == 503
    assert r.headers["Retry-After"] == "13"


def test_provider_not_configured_is_503():
    async def not_conf(q):
        raise ProviderConfigError("no keys")

    c, _ = client_with(not_conf)
    with c:
        r = c.post("/api/search", json=body())
    assert r.status_code == 503 and r.json()["error"]["code"] == "provider_not_configured"


def test_unhandled_exception_is_500_without_internals():
    async def crash(q):
        raise RuntimeError("secret internal detail")

    provider = FakeProvider(crash)
    app = create_app(settings(), provider_factory=lambda s, c: provider)
    with TestClient(app, raise_server_exceptions=False) as c:
        r = c.post("/api/search", json=body())
    assert r.status_code == 500
    assert "secret" not in r.text


def test_cors_allows_netlify_origin_only():
    c, _ = client_with(ok_handler)
    headers = {"Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "content-type,x-api-key"}
    with c:
        good = c.options("/api/search", headers={"Origin": NETLIFY, **headers})
        evil = c.options("/api/search", headers={"Origin": "https://evil.example", **headers})
    assert good.status_code == 200
    assert good.headers["access-control-allow-origin"] == NETLIFY
    assert "access-control-allow-origin" not in evil.headers


def test_cors_rejects_wildcard_config():
    with pytest.raises(ValueError):
        settings(cors_origins=["*"])


def test_api_key_enforced_when_configured():
    c, _ = client_with(ok_handler, api_key="s3cret")
    with c:
        assert c.post("/api/search", json=body()).status_code == 401
        assert c.post("/api/search", json=body(), headers={"X-API-Key": "wrong"}).status_code == 401
        assert c.post("/api/search", json=body(), headers={"X-API-Key": "s3cret"}).status_code == 200
        assert c.get("/health").status_code == 200  # health без ключа


def test_prod_requires_api_key():
    with pytest.raises(ProviderConfigError):
        create_app(settings(env="production"), provider_factory=lambda s, c: FakeProvider())


def test_background_job_flow():
    c, _ = client_with(ok_handler)
    with c:
        r = c.post("/api/search/jobs", json=body())
        assert r.status_code == 202
        job_id = r.json()["jobId"]
        for _ in range(50):
            st = c.get(f"/api/search/jobs/{job_id}").json()
            if st["status"] != "running":
                break
            time.sleep(0.02)
        assert st["status"] == "done"
        assert st["result"]["baseline"]["price"] == "5638.50"
        assert c.get("/api/search/jobs/nope").status_code == 404


def test_background_job_failure_is_reported():
    async def boom(q):
        raise UpstreamError("bad", provider="fake")

    c, _ = client_with(boom)
    with c:
        job_id = c.post("/api/search/jobs", json=body()).json()["jobId"]
        for _ in range(50):
            st = c.get(f"/api/search/jobs/{job_id}").json()
            if st["status"] != "running":
                break
            time.sleep(0.02)
    assert st["status"] == "failed" and st["error"]["code"] == "upstream_error"
    assert st["result"] is None


def test_csv_export_is_sanitized():
    c, _ = client_with(ok_handler)
    with c:
        result = c.post("/api/search", json=body()).json()["baseline"]
        result["label"] = "=cmd|' /C calc'!A0"
        r = c.post("/api/export.csv", json={"results": [result]})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/csv")
    assert "'=cmd" in r.text


def test_frontend_served_only_in_local():
    local = create_app(settings(env="local"), provider_factory=lambda s, c: FakeProvider())
    with TestClient(local) as c:
        r = c.get("/")
        assert r.status_code == 200 and "SkyLux" in r.text
        assert c.get("/app.js").status_code == 200
        assert c.get("/health").json()["status"] == "ok"  # API не перекрыт статикой
    with TestClient(create_app(settings(env="test"), provider_factory=lambda s, c: FakeProvider())) as c:
        assert c.get("/").status_code == 404
