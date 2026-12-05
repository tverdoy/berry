# AGENTS.md

berry — командный сервер-оркестратор ИИ-агентов: доска задач, роли, dynamic workflow, human-in-the-loop, COO. Идёт реализация Phase 1: каркас backend и frontend уже есть, требования ядра зафиксированы в OpenSpec.

## Текущее состояние

- Каркас Phase 1 в работе: `backend/` (FastAPI, `app/core`, `app/api`, `app/observability`, `app/worker`, миграции Alembic, `tests/`), `frontend/` (Vite, React, `src/app`, `src/design`), `deploy/` (Docker Compose).
- Ещё нет: `app/events`, `app/identity`, `app/domain`, `docs/DEVELOPMENT.md`, `docs/OPERATIONS.md`, `docs/EVENT_LOG.md`, `docs/ACCESS.md`.
- Change Phase 0-1 архивирован: `openspec/changes/archive/2026-12-05-office-foundation/`; требования — в `openspec/specs/`. План фаз: `docs/ROADMAP.md`. Архитектура: `docs/ARCHITECTURE.md`. Рабочая память: `memory-bank/`.

## Команды

Backend (из `backend/`):

- Зависимости: `uv sync`
- Миграции: `uv run alembic upgrade head`
- API: `uv run uvicorn app.main:app --reload`
- Воркер: `uv run python -m app.worker`
- Тесты: `uv run pytest`
- Линт и типы: `uv run ruff check`, `uv run mypy app`

Frontend (из `frontend/`):

- Зависимости: `pnpm install`
- Dev: `pnpm dev`
- Сборка: `pnpm build`
- Типы: `pnpm typecheck`
- Линт и формат: `pnpm lint`, `pnpm format`
- E2E: `pnpm test:e2e`

OpenSpec (из корня):

- Состояние проекта: `openspec list --json`
- Статус change: `openspec status --change <change> --json`
- Валидация: `openspec validate --specs --strict` (спеки), `openspec validate <change> --strict` (change)
- Инструкции по реализации: `openspec instructions apply --change <change> --json`

## Структура репозитория

- `backend/` — FastAPI-приложение: `app/core` (конфиг, контекст, логирование, редакция секретов, БД), `app/api`, `app/observability`, `app/worker`, `migrations`, `tests`
- `frontend/` — React-приложение: `src/app`, `src/design` (дизайн-токены)
- `deploy/` — Docker Compose и пример переменных окружения
- `.agents/skills/` — проектные скилы: openspec-набор и `office-*`
- `docs/` — долговременная документация: roadmap и архитектура
- `memory-bank/` — рабочая память проекта для агентов
- `openspec/` — требования (`specs/`) и изменения (`changes/`)

## Порядок работы

1. Перед изменением прочитай `memory-bank/activeContext.md`, затем релевантный spec.
2. Требования меняются только через OpenSpec change; детали реализации — в `design.md` и `tasks.md` этого change.
3. Артефакты OpenSpec и документация пишутся на русском; структурные заголовки и SHALL/MUST — на английском.
4. Код и идентификаторы — на английском, комментарии и docstring — на русском.
5. Проектные скилы `office-*` в `.agents/skills/` описывают правила работы по слоям.

## Соглашения по коду

- Backend: Python 3.12, FastAPI, SQLAlchemy 2.0 (async), Alembic; ruff (line-length 100) и mypy в strict-режиме; structlog, OpenTelemetry, Prometheus.
- Frontend: React, TypeScript в strict-режиме, Vite; eslint и prettier.
- Права проверяются только через policy-слой, не в обработчиках.
- Любое доменное изменение публикуется событием в той же транзакции.
- Секреты не попадают в логи, промпты, трейсы и события.

## Тесты

- Backend: `backend/tests/unit` и `backend/tests/integration` (pytest, asyncio_mode=auto).
- Frontend: e2e на Playwright (`pnpm test:e2e`).
- Каждое новое поведение закрывается тестом; изменение без зелёных проверок не принимается.

## Git и PR

- Работа идёт в feature-ветке от `trunk`; прямой пуш в `trunk` запрещён.
- Conventional commits: `feat:`, `fix:`, `docs:`, `refactor:`, `test:`, `chore:`.
- Агенты проекта могут сами коммитить, пушить в свою ветку и открывать PR.
- Мердж в `trunk` — только после подтверждения человека.

## Безопасность

- Секреты не коммитятся: `.env` в `.gitignore`, пример — `deploy/.env.example`.
- Код агента исполняется только в песочнице (контейнер плюс git worktree).
- Опасные операции требуют approval и попадают в audit.
