# Backend Rules (`backend/AGENTS.md`)

Правила серверного слоя `berry` (Python 3.12, FastAPI, async SQLAlchemy 2.0, Alembic, PostgreSQL). Дополняют корневой `AGENTS.md`.

## Границы пакетов `backend/app/` (контролируются `scripts/ai/check_arch.py`)

- `backend/app/core/` — конфиг (`BERRY_*`), контекст (`correlation_id`, `workspace_id`, `actor`), логирование, редакция секретов, криптография и сессия БД; **не импортирует** другие пакеты `app.*`.
- `backend/app/events/` — реестр и публикация событий журнала; импортирует только `app.core`.
- `backend/app/identity/` — аутентификация, сессии, приглашения, PAT и централизованный `backend/app/identity/policy.py`.
- Доменные и инфраструктурные пакеты (`agent`, `tools`, `office`, `workflow`, `coo`, `worker`, `observability`) **не импортируют** `app.api.routes`.
- `backend/app/api/routes/` — тонкие HTTP/SSE адаптеры: валидация схемы → `authorize(...)` через policy-слой → вызов сервиса → публикация события в той же транзакции → ответ.
- `backend/app/tools/sandbox/` (и контейнерный `sandbox_agent` в `v2`) — изолированное исполнение файловых, shell и git-операций внутри контейнера песочницы.

## Обязательные инварианты реализации

1. **Единый RBAC и `restricted`-проекты:** никогда не проверяйте `.role == ...` в роутах (`ARCH-BE-002`); вызывайте policy-слой с передачей `project_id` для проектных ресурсов и фильтруйте списки по видимым проектам.
2. **Транзакционный Event Log:** любое изменение доменного состояния публикует событие `<domain>.<action>` с `schema_version` и `idempotency_key` в той же транзакции БД (`ADR-0001`).
3. **Короткие 3-фазные транзакции воркера:** запрещено держать открытую транзакцию PostgreSQL во время вызовов LLM, Docker CLI, `Berry Egress Proxy` или внешнего HTTP. Схема работы: короткая tx захвата lease → внешний I/O вне tx → короткая tx фиксации результата.
4. **Асинхронный SQLAlchemy:** считывайте примитивные ID до `expire_all()` / выхода из транзакции; ожидаемые `IntegrityError` оборачивайте в `session.begin_nested()` (SAVEPOINT); пробы `/health/*` и `/metrics` не оборачиваются в `TransactionalRoute`.
5. **Zero-downtime миграции Alembic:** только expand/contract в `backend/migrations/versions/`; одна голова (`uv run alembic heads`), чистый `uv run alembic check` и рабочий откат `downgrade -1` → `upgrade head`.
6. **Гигиена кода:** только timezone-aware `datetime.now(UTC)` (никаких `datetime.utcnow`), `structlog` вместо `print(` (`ARCH-BE-003`), строгие типы `mypy app tests`, `ruff` (`line-length = 100`).

## Профильные скилы и проверки

- Перед работой активируй нужный скил: `office-backend`, `office-event-log`, `office-identity-access`, `office-sandbox-tools`, `office-agent-workflow`, `office-db-migrations`, `office-verification`.
- Новые настройки `BERRY_*`, права `Action` и события отражай в `docs/DEVELOPMENT.md`, `docs/ACCESS.md` и `docs/EVENT_LOG.md` (проверяется `cd backend && uv run python scripts/check_docs.py`).
- Локальная проверка из `backend/`: `uv run ruff check . && uv run ruff format --check . && uv run mypy app tests && uv run pytest tests/unit`.
