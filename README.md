# SkyLux Fare Finder v3.0

Внутренний B2B-инструмент поиска тарифов дешевле прямого (ELR, fake return, open-jaw)
с честной маркировкой риска. Переписан с нуля по итогам код-ревью v2.

## Статус

| Шаг | Состояние |
|---|---|
| 1. Структура, исключения, модели с валидацией | готово |
| 2. `FareProvider` + HTTP-транспорт (один AsyncClient, Semaphore, rate limiter, tenacity, Retry-After) | готово |
| 3. Адаптер официального API (Amadeus Flight Offers Search) | готово, проверен только на моках |
| 4. `server.py` (FastAPI, CORS для Netlify, API-ключ, фоновые задачи, CSV-экспорт) | готово |
| 5. Cabin Guard, baseline-first, частичные результаты | готово |
| 6. Генератор 64 сценариев (ELR / fake return / open-jaw), `data/airports.json` | готово |
| 6a. `ReplayProvider` для local/test + фикстуры | готово |
| 7. Светлый UI для Netlify с Risk Warning | готово, проверен в Chromium на бэкенде с фикстурами |
| 8. Deep links на сайты авиакомпаний | следующий шаг |

## Что из код-ревью закрыто

| Пункт | Как |
|---|---|
| R1 | `parse_offers` бросает `UpstreamError` на `errors` внутри 200 и на битую структуру; API отдаёт 502/503/504, а не `success: true` |
| R2 | `CachedFareProvider` кеширует только успешные непустые ответы; по умолчанию кеш выключен |
| R3 | Иерархия `SkyLuxError → DomainValidationError / UpstreamError → UpstreamTimeoutError / UpstreamAuthError / RateLimitedError`, у каждой `code` и HTTP-статус, логирование |
| R4 | Упавшая гипотеза попадает в `meta.errors`, остальные результаты сохраняются |
| R5 | tenacity: 3 попытки, экспонента + jitter на 5xx/408/таймауты/сетевые сбои; 429 ждёт `Retry-After` и ставит на паузу общий лимитер |
| P1 | Один `httpx.AsyncClient` на процесс, создаётся в lifespan |
| P2, P3 | Общие `asyncio.Semaphore` и token bucket на весь процесс |
| P5 | `max_results` в запросе к провайдеру, без лишних данных |
| S1 | `X-API-Key` (обязателен при `SKYLUX_ENV=prod`), CORS только для перечисленных доменов, `*` запрещён |
| S2 | Pydantic: IATA `^[A-Z]{3}$`, ISO 4217, даты не в прошлом и не дальше 361 дня, пассажиры ≤ 9, младенцев ≤ взрослых |
| S6 | В сообщения об ошибках идут только code/title/detail, без тела ответа и токенов |
| S9 | CSV-экспорт экранирует ячейки, начинающиеся с `= + - @ \t \r` |
| E1–E4 | Внутренний API Matrix, подмена браузера, ротация ключей, обход капчи и прокси **не переносятся** |
| E5 | `riskLevel` + `riskReasons` на каждом результате, общий warning для сложных маршрутов |

## Структура

```
skylux-v3/
├── README.md
├── .gitignore
├── render.yaml                   # Render Blueprint (бэкенд)
├── .github/workflows/ci.yml      # ruff + pytest
├── backend/                      # Render
│   ├── server.py                 # FastAPI: роуты, CORS, ошибки, auth, lifespan
│   ├── app/
│   │   ├── config.py             # Settings из env (SKYLUX_*)
│   │   ├── errors.py             # иерархия исключений
│   │   ├── models.py             # Pydantic: запрос, FareQuery, FareOption, ответ
│   │   ├── ratelimit.py          # общий async token bucket с паузой
│   │   ├── providers/
│   │   │   ├── base.py           # FareProvider (ABC) + CachedFareProvider
│   │   │   ├── http.py           # HttpTransport: retries, Retry-After, semaphore
│   │   │   ├── amadeus.py        # адаптер Amadeus Flight Offers Search v2
│   │   │   ├── replay.py         # ReplayProvider: JSON-фикстуры, только ENVIRONMENT=local|test
│   │   │   └── __init__.py       # build_provider(settings, client)
│   │   ├── cabin_guard.py        # flown-сегменты строго в запрошенном cabin
│   │   ├── planner.py            # протокол планировщика, baseline
│   │   ├── hypothesis_generator.py # 64 сценария для one-way, RT-ветка
│   │   ├── geo.py                # аэропорты, near/far/other-country
│   │   ├── search_service.py     # baseline-first, параллельно, бюджет, дедуп, savings
│   │   ├── risk.py               # риски по типам конструкций
│   │   ├── jobs.py               # фоновые поиски в памяти
│   │   └── export.py             # CSV с защитой от инъекций
│   ├── data/airports.json        # 3 244 аэропорта (из ELR Finder)
│   ├── tests/                    # 127 юнит-тестов, только моки и фикстуры
│   │   └── fixtures/replay/      # MOCK-ответы для ReplayProvider
│   ├── pyproject.toml
│   ├── requirements.txt
│   ├── requirements-dev.txt
│   └── .env.example
└── frontend/                     # Netlify, без сборки
    ├── index.html                # форма, сводка, карточки, Risk Warning
    ├── i18n.js                   # тексты EN/RU (EN по умолчанию, выбор запоминается)
    ├── styles.css                # светлая тема
    ├── app.js                    # фоновый поиск + опрос, сортировка, экспорт CSV
    ├── config.js                 # apiBase (URL бэкенда на Render)
    └── netlify.toml              # CSP, noindex, security headers
```

## API

| Метод | Путь | Описание |
|---|---|---|
| GET | `/health` | статус, версия, провайдер, настроен ли он |
| POST | `/api/search` | синхронный поиск, `SearchResponse` |
| POST | `/api/search/jobs` | фоновый поиск, `202 {jobId, statusUrl}` |
| GET | `/api/search/jobs/{id}` | `status`, `completed/total`, `result` или `error` |
| POST | `/api/export.csv` | `{results:[...]}` → безопасный CSV |

Ошибки всегда в одном формате: `{"error": {"code": "...", "message": "...", ...}}`.

| Ситуация | HTTP | code |
|---|---|---|
| Некорректный вход | 422 | `validation_error` |
| Нет/неверный X-API-Key | 401 | `unauthorized` |
| Провайдер вернул ошибку | 502 | `upstream_error`, `upstream_auth_failed` |
| 429 у провайдера | 503 + `Retry-After` | `upstream_rate_limited` |
| Провайдер не настроен | 503 | `provider_not_configured` |
| Таймаут провайдера / baseline | 504 | `upstream_timeout` |

## Запуск

```bash
cd backend
python3.12 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
pytest                              # 127 passed
# без ключей, на фикстурах:
ENVIRONMENT=local SKYLUX_PROVIDER=replay uvicorn server:app --port 8080
cp .env.example .env                # вписать ключи
uvicorn server:app --reload --port 8080
```

Render: build `pip install -r requirements.txt`, start `uvicorn server:app --host 0.0.0.0 --port $PORT`,
один инстанс (фоновые задачи хранятся в памяти).

## Важно про ключ API на Netlify

Статический фронтенд не может хранить секрет: любой ключ в JS виден всем.
Поэтому `X-API-Key` пользователь вводит в UI (хранится в sessionStorage), а сам сайт
лучше закрыть паролем или SSO средствами Netlify.

## Фронтенд на Netlify

1. В `frontend/config.js` впишите URL бэкенда на Render, тот же URL поставьте в `connect-src` в `frontend/netlify.toml`.
2. На Render задайте `SKYLUX_CORS_ORIGINS=https://<ваш-сайт>.netlify.app`.
3. Netlify: Base directory `frontend`, build command пустой, publish `.`.
4. API-ключ пользователь вводит в «Настройках»; он хранится только в sessionStorage вкладки.

Локально всё на одном порту: `cd backend && ENVIRONMENT=local SKYLUX_PROVIDER=replay uvicorn server:app --port 8080`,
открыть http://127.0.0.1:8080/. При `ENVIRONMENT=local` FastAPI сам отдаёт папку `frontend/`; в production не отдаёт.

## Деплой и CI

* `render.yaml` — Render Blueprint для бэкенда (rootDir `backend`, health check `/health`, `ENVIRONMENT=production`).
  Секреты `SKYLUX_API_KEY`, `SKYLUX_AMADEUS_*`, `SKYLUX_CORS_ORIGINS` задаются в панели Render.
* `frontend/netlify.toml` — Netlify (Base directory `frontend`).
* `.github/workflows/ci.yml` — ruff + pytest на каждый push и PR.
