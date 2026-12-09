# System Patterns

## Маршрутизация источников истины (SSoT)

- **Что система обязана делать (поведение):** `openspec/specs/<capability>/spec.md` и дельта-спеки активного change в `openspec/changes/<change>/specs/`.
- **Почему выбрана архитектура (инварианты):** `docs/ARCHITECTURE.md` и реестр `docs/adr/`.
- **Справочники подсистем и эксплуатации:** `docs/{DEVELOPMENT,ACCESS,EVENT_LOG,AGENT_RUNTIME,TOOLS,OFFICE,WORKFLOW,SURFACES,COO,SECURITY,OPERATIONS,INSTALL,RELEASE,AI_HARNESS}.md`.
- **Пошаговые процедуры разработки по слоям:** `.agents/skills/office-*/SKILL.md`.
- **Боевые грабли и нетривиальные баги:** `memory-bank/lessons.md`.

## Индекс действующих ADR (`docs/adr/`)

- `docs/adr/0001-postgres-ssot-and-transactional-event-log.md` — PostgreSQL как единственный SSoT, транзакционный event log с MVCC-курсором `(txid, seq)`, партиции retention и 3-фазные короткие транзакции воркера.
- `docs/adr/0002-policy-layer-rbac-and-secret-redaction.md` — централизованный policy-слой (`is_superadmin` vs `Role.OWNER`, `restricted`-проекты, PAT scopes), envelope-шифрование AES-256-GCM и сквозная редакция секретов.
- `docs/adr/0003-container-sandbox-and-git-bundle-boundary.md` — исполнение файловых/git-тулзов внутри контейнера песочницы, обмен через `git bundle`, durable `waiting_human` (`refs/berry/wip/<turn_id>`), `Berry Egress Proxy` и отдельные контейнеры `stdio` MCP.
- `docs/adr/0004-split-screen-surfaces-and-workspace-sse.md` — двухпанельный `100dvh` кокпит, изолированные поверхности `frontend/src/surfaces/<name>/`, единый `WorkspaceStreamProvider` + React Query, дизайн-токены `frontend/src/design/` и запрет секретов в `localStorage`.
- `docs/adr/0005-four-tier-ai-context-and-memory-bank.md` — 4-уровневая архитектура контекста, шардированный `memory-bank/streams/<slug>.md`, хуки `--project-only`, гейт `make check-ai` и изоляция параллельных `git worktree` + БД.

## Граф серверных и клиентских слоёв

`frontend (app-shell + assistant + isolated surfaces)` → `backend/app/api` (тонкие роуты + `TransactionalRoute`) → `identity/policy` (RBAC + аудит отказов) → доменные слои (`office`, `workflow`, `agent`, `tools`, `coo`) → `events` + PostgreSQL; фоновое исполнение — `worker` + `sandbox_agent`.

Направление зависимостей механически контролируется скриптом `scripts/ai/check_arch.py` (`make check-ai`).

## Сквозные инварианты

1. Никаких бизнес-правил и прямых проверок `.role` в HTTP-маршрутах.
2. Каждое доменное изменение публикует событие с `idempotency_key` в той же транзакции БД.
3. Никакого внешнего сетевого/контейнерного I/O внутри открытой транзакции PostgreSQL.
4. Секреты не попадают в логи, промпты, трейсы, аргументы тулзов, события и ответы API.
5. Схема БД меняется только обратно совместимыми миграциями Alembic (expand/contract) с рабочим `downgrade`.
