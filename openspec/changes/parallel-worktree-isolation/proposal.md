# Proposal

## Why

При одновременной разработке нескольких фич в разных агентских сессиях репозитория `berry` существующий базовый скрипт `scripts/ai/worktree.py` изолирует только git-ветку и имена БД, но не разводит порты, Docker Compose-проекты, конфиги Vite/Playwright, зависимости и запись в корневое рабочее дерево. В результате параллельные сессии сталкиваются на портах `5433`/`8000`/`5173`, перезаписывают контейнеры общего стека `name: berry`, тратят время на ручную переустановку `.venv`/`node_modules` и случайно редактируют файлы соседней сессии в корне репозитория.

## What Changes

- **Автоматическое выделение уникального профиля worktree (`scripts/ai/worktree.py`):** при создании worktree без явного `--port-offset` автоматически подбирается свободный сдвиг портов (с учётом занятых TCP-портов на `127.0.0.1` и уже зарезервированных портов других `.worktrees/*/.env`), а в `.env` worktree записываются уникальный `COMPOSE_PROJECT_NAME`, полный набор смещённых портов (Postgres, API, worker metrics, frontend dev/preview, fake-provider, fake-git-host, fake-mcp), согласованные `BERRY_CORS_ORIGINS`, `BERRY_API_URL`, `BERRY_E2E_BASE_URL`, `BERRY_E2E_FRONTEND_PORT`, `POSTGRES_DB`, `BERRY_SANDBOX_ROOT` и `BERRY_SANDBOX_EGRESS_NETWORK`.
- **Чистота корневого дерева при создании и удалении worktree:** `memory-bank/streams/<slug>.md` создаётся строго внутри нового worktree, не оставляя неотслеживаемых файлов в корневом рабочем дереве; `worktree.py list` отображает привязанный Compose-проект и порты; `worktree.py rm` дополнительно останавливает и удаляет Compose-стек worktree (если он поднимался).
- **Изоляция Docker Compose, `Makefile`, Vite и Playwright:** параметризация `name` и всех host-портов в `deploy/compose.yaml`, `deploy/compose.base.yaml` и `deploy/compose.dev.yaml` (с сохранением прежних значений по умолчанию и без влияния на `deploy/compose.prod.yaml`); исправление передачи `BERRY_DATABASE_URL` в dev-контейнеры через `POSTGRES_DB`; чтение worktree `.env` в `Makefile` (`up`, `down`, `eval`, `eval-db`, `e2e`, `e2e-reset`), `frontend/vite.config.ts`, `frontend/playwright.config.ts` и `frontend/e2e/global-setup.ts` (без утечки секретов в браузерный бандл или логи).
- **Быстрый бутстрап зависимостей в новом worktree:** автоматическая подготовка изолированных `backend/.venv` (`uv sync --frozen --offline` с откатом на обычный `uv sync --frozen`) и `frontend/node_modules` (`pnpm install --frozen-lockfile --prefer-offline`) из локального кэша с поддержкой флага `--no-bootstrap` и мягкой деградацией при отсутствии инструментов.
- **Защита корневого рабочего дерева от параллельного редактирования:** механизм локальной блокировки корня `.git/berry-primary-tree.lock` (`worktree.py lock` / `unlock`), расширение `PreToolUse`-гарда `scripts/ai/guard_command.py` (для `.agents/hooks.json` и `.minimax/hooks.json`) предупреждением/подтверждением или блокировкой записи и мутирующих git-операций в корневое дерево при активной блокировке либо наличии параллельных worktree (с явным override и без помех для одиночной работы), а также компактное отображение портов worktree и статуса блокировки корня в `SessionStart`-сводке `scripts/ai/session_brief.py`.

## Capabilities

### New Capabilities

<!-- Нет: все изменения развивают существующий контур разработки `agent-dev-harness`. -->

### Modified Capabilities

- `agent-dev-harness`: расширение требований к автоматизации параллельных `git worktree` (автоподбор портов, изоляция Compose/Makefile/Vite/Playwright, чистая работа со stream-карточками, быстрый бутстрап зависимостей) и к жизненным хукам `SessionStart`/`PreToolUse` (защита корневого рабочего дерева от параллельного редактирования и отображение параметров изоляции).

## Impact

- **Скрипты ИИ-харнеса и хуки:** `scripts/ai/worktree.py`, `scripts/ai/guard_command.py`, `scripts/ai/session_brief.py`, `.agents/hooks.json`, `.minimax/hooks.json`.
- **Локальная инфраструктура и сборка:** `deploy/compose.base.yaml`, `deploy/compose.yaml`, `deploy/compose.dev.yaml`, `Makefile`, `deploy/.env.example`.
- **Клиентские конфиги разработки и e2e:** `frontend/vite.config.ts`, `frontend/playwright.config.ts`, `frontend/e2e/global-setup.ts`.
- **Тесты и документация:** `backend/tests/unit/test_ai_worktree.py`, `backend/tests/unit/test_ai_guard_command.py`, `backend/tests/unit/test_ai_session_brief.py`, `backend/tests/unit/test_scenario_ci.py`, unit-тест конфигурации Vite, `docs/DEVELOPMENT.md`, `docs/AI_HARNESS.md`, `frontend/e2e/README.md`, `AGENTS.md`.
- **Границы области:** изменения касаются исключительно контура локальной разработки самого репозитория `berry` и не меняют продуктовый runtime API/воркера/веб-интерфейса и production Compose-топологию.
