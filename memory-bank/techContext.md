# Tech Context

## Стек (решён)

- Backend: Python 3.12, FastAPI, asyncio, uv; миграции Alembic.
- Frontend: React, TypeScript в strict-режиме, Vite, собственный design system.
- Хранилище: Postgres — состояние, event log и очередь в одной БД.
- Наблюдаемость: структурные логи, OpenTelemetry, Prometheus.
- Деплой: Docker Compose, миграции отдельным шагом.
- Песочница: контейнеры Docker, git worktree; режимы запуска `local_rootful`, `rootless`,
  `remote` и `proxy`.
- Воркер: пул активных ходов и отдельный пул ожидания; адрес метрик воркера отдельно от API.
- Обслуживание: бэкап и восстановление через CLI в контейнерах, без сетевого интерфейса.
- Релиз: статическая проверка миграций, сбор состояния предыдущего релиза, нагрузочный тест
  с зафиксированными порогами.

## Фактически в коде (проверено)

- `backend/pyproject.toml`: FastAPI, uvicorn, SQLAlchemy 2.0 (async), asyncpg, Alembic, pydantic-settings, argon2-cffi, structlog, prometheus-client, OpenTelemetry (SDK, инструментация FastAPI/SQLAlchemy/httpx, OTLP-экспортёр).
- Инструменты качества: ruff (line-length 100, target py312), mypy в strict-режиме с плагином pydantic, pytest с `asyncio_mode = "auto"`.
- Конфигурация приложения читается с префиксом `BERRY_`; редакция секретов встроена в логгер.
- `frontend/package.json`: React 19, react-router-dom 7, Vite 7, TypeScript 5.9, eslint 9, prettier 3, Playwright.
- `deploy/`: `compose.yaml` и `.env.example`.
- Phase 8 в коде: `backend/app/tools/sandbox/daemon.py` и `backend/app/tools/sandbox/driver.py`
  (режимы и выбор демона), `backend/app/worker/pool.py` (пул ожидания),
  `backend/app/worker/metrics_server.py` (метрики воркера),
  `backend/app/observability/backup_state.py` (состояние бэкапа между процессами),
  `backend/migrations/versions/0017_hardening.py`, `backend/scripts/backup_restore.py`,
  `backend/scripts/verify_install.py`, `backend/scripts/upgrade_check.py`,
  `backend/scripts/load_test.py`.
- Настройки Phase 8 в `backend/app/core/config.py`: `BERRY_SANDBOX_DOCKER_MODE`,
  `BERRY_SANDBOX_DOCKER_HOST`, `BERRY_SANDBOX_DOCKER_CERT_PATH`, `BERRY_SANDBOX_UID`,
  `BERRY_SANDBOX_GID`, `BERRY_AGENT_MAX_CONCURRENT_WAITING_TURNS`, `BERRY_WORKER_METRICS_HOST`,
  `BERRY_WORKER_METRICS_PORT`, `BERRY_BACKUP_STATE_PATH`.
- Алерты и сбор метрик: `deploy/prometheus/alerts.yml` и `deploy/prometheus/prometheus.yml`;
  документация фазы — `docs/INSTALL.md`, `docs/RELEASE.md`, `docs/OPERATIONS.md`.

## Окружение (проверено на машине разработки)

- `uv` 0.5.9; системный `python3` 3.9.6, поэтому Python 3.12 ставит uv.
- Node v26.10.0, npm 11.19.1, pnpm 12.16.1.
- Docker 28.5.1, git 2.39.5.
- `openspec` CLI 2.3.0; схема `spec-driven`, артефакты на русском.
- Локально нет `psql`: Postgres поднимается в Docker.
- В окружении установлены CLI-агенты `claude`, `codex`, `gemini`, `opencode`; проект их не использует как исполнителей.
- Ветка по умолчанию — `trunk`.

## Правила языка

- Артефакты OpenSpec и документация — на русском.
- Структурные заголовки OpenSpec и SHALL/MUST — на английском.
- Код и идентификаторы — на английском, комментарии и docstring — на русском.

## Инструменты проекта

- Проектные скилы: `.agents/skills/` (openspec-набор и `office-*`).
- Агенты рантайма: `office-backend`, `office-frontend`, `office-reviewer`; рабочая директория `/Users/formula/berry`.
