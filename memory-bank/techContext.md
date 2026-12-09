# Tech Context

## Технологический стек

- **Backend (`backend/`):** Python 3.12 (`uv`), FastAPI, SQLAlchemy 2.0 (async) + `asyncpg`, Alembic, Pydantic v2 (`pydantic-settings`), `argon2-cffi`, `cryptography` (AES-256-GCM), `httpx`, `structlog`, `prometheus-client`, OpenTelemetry, `jsonschema`. Качество: `ruff` (`line-length = 100`), `mypy --strict`, `pytest` (`asyncio_mode = "auto"`).
- **Sandbox (`backend/app/tools/sandbox/`):** изолированное исполнение файловых, поисковых, shell и git-операций внутри Docker-контейнера песочницы (`sandbox_agent` + `Berry Egress Proxy` в архитектуре `v2`).
- **Frontend (`frontend/`):** React 19, TypeScript 5.9 (`strict`), Vite 7, React Router 7, дизайн-система в `frontend/src/design/` (Dither / Tactical Editorial), ESLint 9, Prettier 3, Playwright e2e (в потоке `v2` добавляются `@tanstack/react-query`, `@xyflow/react`, `@dagrejs/dagre`, Vitest + MSW).
- **Хранилище и инфраструктура (`deploy/`):** PostgreSQL (порт `5433` на хосте в dev-compose), Docker Compose, Prometheus rules (`deploy/prometheus/`).
- **Спецификации и ИИ-харнес:** OpenSpec CLI 2.3.0 (`spec-driven`), каскадные `AGENTS.md`, проектные субагенты `.agents/agents/` и скилы `.agents/skills/` (синхронизируются между Antigravity и MiniMax Code через `scripts/sync_harnesses.py --project-only`), проверки `scripts/ai/*`.

## Матрица баз данных PostgreSQL (локальная разработка)

| База данных | Назначение | Кто управляет |
| :--- | :--- | :--- |
| `berry` | Основная dev-база для `make up` и `make e2e` (`e2e-reset` делает `TRUNCATE`) | `Makefile` / `deploy/compose.yaml` |
| `berry_eval` | Отдельная база для `make eval`, не конфликтующая с запущенным API и воркером | `make eval-db` |
| `berry_test_<pid>` | Персональная база процесса `pytest tests/integration` | `backend/tests/conftest.py` |
| `berry_wt_<slug>` и `berry_eval_wt_<slug>` | Изолированные базы параллельного `git worktree` (`.worktrees/<slug>`) | `scripts/ai/worktree.py` (`make worktree-new` / `worktree-rm`) |

## Особенности среды разработки

- Системный `python3` на macOS может быть `3.9.x`, поэтому runtime и тесты `backend/` всегда запускаются через `uv run` (Python 3.12), а скрипты хуков в `scripts/` и `scripts/ai/` пишутся на stdlib с совместимостью Python `3.9+`.
- На хосте может не быть локальных `psql` / `pg_dump`: команды к Postgres выполняются через контейнер (`docker compose exec -T postgres psql ...`).
- Конфигурация приложения читает переменные с префиксом `BERRY_` (справочник — `deploy/.env.example` и `backend/app/core/config.py`, проверяется `backend/scripts/check_docs.py`).
- Защищённая ветка интеграции — `trunk`.

## Языковой контракт

- Документация, артефакты OpenSpec, комментарии и docstring — на русском.
- Структурные заголовки OpenSpec и ключевые слова `SHALL` / `MUST` — на английском.
- Код, идентификаторы, типы событий и имена прав — на английском.
