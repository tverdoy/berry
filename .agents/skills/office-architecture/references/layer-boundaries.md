# Границы слоёв и матрица зависимостей berry

Полный архитектурный справочник — `docs/ARCHITECTURE.md`, механический контроль — `scripts/ai/check_arch.py`.

## Серверные пакеты (`backend/`)

| Пакет | Ответственность | Что запрещено (`check_arch.py`) |
| :--- | :--- | :--- |
| `backend/app/core/` | Конфиг `BERRY_*`, контекст, логирование, редакция секретов, криптография, сессия БД | Импортировать любые другие пакеты `app.*` |
| `backend/app/events/` | Реестр типов событий, публикация, партиционированный журнал и идемпотентность | Импортировать что-либо из `app.*`, кроме `app.core` |
| `backend/app/identity/` | Auth, сессии, приглашения, PAT, `is_superadmin`, `policy.py` | Импортировать `app.api.routes` |
| `backend/app/observability/` | Метрики Prometheus (раздельно API/worker), OTel-трейсинг, состояние бэкапов | Импортировать `app.api.routes` |
| `backend/app/tools/` | Контракты и `ToolProvider`-плагины, политики доверия, драйвер песочницы, `Berry Egress Proxy`, Git, MCP | Выполнять файловые операции рабочей копии на хосте воркера; импортировать `app.api.routes` |
| `backend/app/tools/sandbox/` (`sandbox_agent` в `v2`) | Автономное исполнение внутри контейнера песочницы (`fs_*`, `glob`, `grep`, `shell`, локальный `git`) | Зависеть от ORM/FastAPI/секретов основного сервера |
| `backend/app/agent/` | Сессии, структурированный транскрипт, адаптеры LLM, компактизация, саб-агенты | Держать транзакцию БД открытой во время стриминга LLM |
| `backend/app/workflow/` | Единый DAG-движок (`WorkflowPlan`, `ExecutionRun`, `NodeExecution`, `command_gate`, `handoff`) | Писать системные промпты ролей вручную вне профилей |
| `backend/app/office/` | Задачи доски, профили/плейбуки, вопросы, единые подтверждения, артефакты, уведомления, реестр поверхностей | Прямые вызовы LLM в обход `agent` / `workflow` |
| `backend/app/coo/` | Операционные наблюдения `coo_observations`, детектор застреваний, диагностический анализ и IMP | Считать метрики из мутабельных таблиц в обход событий/наблюдений |
| `backend/app/worker/` | Очередь задач с fenced lease, heartbeat, DLQ и DB-расписанием `periodic_schedules` | Удерживать соединение БД во время внешнего I/O |
| `backend/app/api/routes/` | Тонкие HTTP и SSE обработчики, `TransactionalRoute`, валидация входных DTO | Проверять `.role` напрямую в обход `identity/policy.py`; содержать бизнес-логику |

## Клиентские пакеты (`frontend/src/`)

| Пакет | Ответственность | Что запрещено (`check_arch.py`) |
| :--- | :--- | :--- |
| `frontend/src/design/` | Токены (`tokens.css`, `patterns.css`), шрифты, базовые UI-примитивы | Зависеть от доменных поверхностей `surfaces/*` |
| `frontend/src/app/` | Глобальный `app-shell`, боковая навигация, `⌘K`, тосты, хоткеи, `ErrorBoundary` | Дублировать состояние сервера вне потока/кэша запросов |
| `frontend/src/assistant/` | Панель ассистента проекта, стриминг хода, карточки ожиданий и `SurfaceLinkCard` | Рендерить полные экраны поверхностей внутри ленты чата |
| `frontend/src/surfaces/<name>/` | Независимые поверхности правой панели по реестру `frontend/src/surfaces/registry.ts` | Импортировать код из соседней поверхности `frontend/src/surfaces/<other>/` (`ARCH-FE-001`) |
| `frontend/src/features/` и `frontend/src/api/` | Общие доменные модели, клиент API/SSE с `AbortController`, общие хуки | Хранить токены, ключи и секреты в `localStorage` / `sessionStorage` (`ARCH-FE-002`) |
