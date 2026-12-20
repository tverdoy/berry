# System Patterns

## Маршрутизация источников истины (SSoT)

- **Что система обязана делать (поведение):** `openspec/specs/<capability>/spec.md` и дельта-спеки активного change в `openspec/changes/<change>/specs/`.
- **Почему выбрана архитектура (инварианты):** `docs/ARCHITECTURE.md` и реестр `docs/adr/`.
- **Справочники подсистем и эксплуатации:** `docs/{DEVELOPMENT,ACCESS,EVENT_LOG,AGENT_RUNTIME,TOOLS,OFFICE,WORKFLOW,SURFACES,COO,SECURITY,OPERATIONS,INSTALL,RELEASE,AI_HARNESS}.md`.
- **Пошаговые процедуры разработки по слоям:** `.agents/skills/office-*/SKILL.md`.
- **Боевые грабли и нетривиальные баги:** `memory-bank/lessons.md`.

## Индекс действующих ADR (`docs/adr/`)

- `docs/adr/0001-postgres-ssot-and-transactional-event-log.md` — PostgreSQL как единственный SSoT, транзакционный event log с MVCC-курсором `(txid, seq)`, партиции retention и 3-фазные короткие транзакции воркера.
- `docs/adr/0002-policy-layer-rbac-and-secret-redaction.md` — централизованный policy-слой (`is_superadmin` vs `Role::Owner`, `restricted`-проекты, PAT scopes), AES-256-GCM и редакция секретов.
- `docs/adr/0003-container-sandbox-and-git-bundle-boundary.md` — контейнерная песочница (`berry-sandbox-agent`), обмен через `git bundle`, durable `waiting_human`, `Berry Egress Proxy` и `stdio` MCP.
- `docs/adr/0004-split-screen-surfaces-and-workspace-sse.md` — `100dvh` кокпит, изолированные поверхности `frontend/src/surfaces/<name>/`, единый SSE + React Query, токены `frontend/src/design/` и запрет секретов в `localStorage`.
- `docs/adr/0005-four-tier-ai-context-and-memory-bank.md` — 4-уровневый ИИ-контекст, шардированный `memory-bank/streams/<slug>.md`, хуки `--project-only`, гейт `make check-ai` и изоляция `git worktree` + БД.
- `docs/adr/0006-rust-backend-workspace-architecture.md` — серверный рантайм на Rust 2024 (14 Cargo-крейтов в `backend/crates/`, единый бинарник `berry`, `berry-sandbox-agent`, SQL-раннер `berry migrate`).

## Граф серверных и клиентских слоёв

`frontend (app-shell + assistant + surfaces)` → `backend/crates/berry-api/` (Axum 0.8 + `PgTransaction` до ответа) → `berry-identity/src/policy.rs` (RBAC + аудит) → домены (`berry-office`, `berry-workflow`, `berry-agent`, `berry-tools`, `berry-coo`) → `berry-events` + `berry-core` + PostgreSQL; фоновое исполнение — `berry-worker` + `berry-sandbox-agent`.

Направление зависимостей контролируется компилятором `rustc` и `scripts/ai/check_arch.py` (`make check-ai`).

## Сквозные инварианты

1. Никаких бизнес-правил и прямых проверок `.role ==` в HTTP-маршрутах (`ARCH-BE-002`).
2. Каждое доменное изменение публикует событие с `idempotency_key` в той же транзакции БД.
3. Никакого внешнего сетевого/контейнерного I/O внутри открытой транзакции PostgreSQL.
4. Секреты не попадают в логи, промпты, трейсы, аргументы тулзов, события и ответы API.
5. Схема БД меняется только обратно совместимыми SQL-миграциями `backend/sql_migrations/` (expand/contract, `berry migrate`).
