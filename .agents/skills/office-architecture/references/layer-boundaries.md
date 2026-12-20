# Границы слоёв и матрица зависимостей berry

Полный архитектурный справочник — `docs/ARCHITECTURE.md`, механический контроль — `scripts/ai/check_arch.py`.

## Серверные Cargo-крейты (`backend/crates/`)

| Крейт | Ответственность | Что запрещено (`rustc` / `check_arch.py`) |
| :--- | :--- | :--- |
| `backend/crates/berry-core/` | Конфиг `BERRY_*`, контекст, логирование, редакция секретов, AES-256-GCM, пул БД и раннер миграций | Зависеть от любых других крейтов `berry-*` (`ARCH-BE-001`) |
| `backend/crates/berry-events/` | Реестр типов событий, single-CTE публикация, партиционированный журнал, `LISTEN/NOTIFY` fanout и идемпотентность | Зависеть от любых крейтов `berry-*`, кроме `berry-core` (`ARCH-BE-001`) |
| `backend/crates/berry-identity/` | Auth, Argon2id, сессии/CSRF, приглашения, PAT `ber_pat_`, `is_superadmin`, `policy.rs` | Зависеть от `berry-api` |
| `backend/crates/berry-observability/` | Метрики Prometheus (раздельно `api`/`worker`), `/proc` RSS/CPU/FD, буфер спанов, состояние бэкапов | Зависеть от `berry-api` |
| `backend/crates/berry-tools/` | Контракты и каталог тулзов, политики доверия, драйвер песочницы (`sandbox/`), `Berry Egress Proxy`, Git, MCP | Выполнять файловые операции рабочей копии на хосте воркера; зависеть от `berry-api` |
| `backend/crates/berry-sandbox-agent/` | Статический Rust-агент внутри контейнера песочницы (`fs_*`, `glob`, `grep`, `shell`, локальный `git`) | Зависеть от любых крейтов `berry-*` и секретов основного сервера (`ARCH-BE-001`) |
| `backend/crates/berry-agent/` | Сессии, структурированный транскрипт, адаптеры LLM (OpenAI/Anthropic SSE), компактизация, саб-агенты | Держать транзакцию БД открытой во время стриминга LLM; зависеть от `berry-api` |
| `backend/crates/berry-workflow/` | Единый DAG-движок (`WorkflowPlan`, `ExecutionRun`, `NodeExecution`, `command_gate`, `handoff`) | Зависеть от `berry-api` или `berry-identity`; писать системные промпты ролей вне профилей |
| `backend/crates/berry-office/` | Задачи доски, профили/плейбуки, вопросы, единые подтверждения, артефакты, уведомления, реестр поверхностей | Зависеть от `berry-api` или `berry-identity`; вызывать LLM в обход `berry-agent` / `berry-workflow` |
| `backend/crates/berry-coo/` | Операционные наблюдения `coo_observations`, SQL p50/p90, детектор аномалий, диагностический анализ и IMP | Зависеть от `berry-api` или `berry-identity`; считать метрики в обход событий/наблюдений |
| `backend/crates/berry-worker/` | 3-очередной `SKIP LOCKED` воркер с fenced lease, heartbeat, DLQ, `periodic_schedules` и `:9000` metrics | Удерживать соединение БД во время внешнего I/O; зависеть от `berry-api` |
| `backend/crates/berry-api/src/routes/` | Тонкие Axum 0.8 HTTP/SSE обработчики, `ApiJson`/`ApiQuery`/`ApiPath`, валидация входных DTO | Проверять `.role ==` напрямую в обход `berry-identity/src/policy.rs` (`ARCH-BE-002`); содержать бизнес-логику |
| `backend/crates/berry-bin/` и `backend/crates/berry-fake-servers/` | Единый CLI-бинарник `berry` (композиционный корень, `eval`) и нативные mock-серверы (`fake-provider`, `fake-git-host`, `fake-mcp`) | Импортировать `berry-bin` из библиотечных крейтов |

## Клиентские пакеты (`frontend/src/`)

| Пакет | Ответственность | Что запрещено (`check_arch.py`) |
| :--- | :--- | :--- |
| `frontend/src/design/` | Токены (`tokens.css`, `patterns.css`), шрифты, базовые UI-примитивы | Зависеть от доменных поверхностей `surfaces/*` |
| `frontend/src/app/` | Глобальный `app-shell`, боковая навигация, `⌘K`, тосты, хоткеи, `ErrorBoundary` | Дублировать состояние сервера вне потока/кэша запросов |
| `frontend/src/assistant/` | Панель ассистента проекта, стриминг хода, карточки ожиданий и `SurfaceLinkCard` | Рендерить полные экраны поверхностей внутри ленты чата |
| `frontend/src/surfaces/<name>/` | Независимые поверхности правой панели по реестру `frontend/src/surfaces/registry.ts` | Импортировать код из соседней поверхности `frontend/src/surfaces/<other>/` (`ARCH-FE-001`) |
| `frontend/src/features/` и `frontend/src/api/` | Общие доменные модели, клиент API/SSE с `AbortController`, общие хуки | Хранить токены, ключи и секреты в `localStorage` / `sessionStorage` (`ARCH-FE-002`) |
