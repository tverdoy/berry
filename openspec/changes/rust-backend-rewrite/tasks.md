# Tasks

## 1. OpenSpec, ADR и каркас Cargo workspace

- [x] 1.1 Оформить `proposal.md`, дельта-спеки (`rust-backend-runtime`, `production-ops-and-verification`, `agent-dev-harness`), `design.md`, `tasks.md` и `docs/adr/0006-rust-backend-workspace-architecture.md`; проверить через `openspec validate rust-backend-rewrite --strict`.
- [x] 1.2 Создать корневой `backend/Cargo.toml` (workspace из 14 крейтов) и `backend/sql_migrations/0001_initial_schema.sql`; проверить сборку каркаса через `cargo check --workspace`.

## 2. Фундаментальные крейты (`core`, `observability`, `events`, `identity`, `worker`)

- [x] 2.1 Реализовать `berry-core` (конфиг `BERRY_*` + production-валидация, нормализация `DATABASE_URL`, пул PostgreSQL с таймаутами, встроенный раннер миграций, AES-256-GCM `v2`/`v1` + keyring + AAD, редакция секретов, `AppError`, `RequestContext`, JSON-логирование с кольцевым буфером) и покрыть unit-тестами (`cargo test -p berry-core`).
- [x] 2.2 Реализовать `berry-observability` (Prometheus-реестр с фильтрацией `api`/`worker`, `/proc` коллектор RSS/CPU/FD, буфер спанов, обновление метрик `ops_backup_runs`) и покрыть unit-тестами (`cargo test -p berry-observability`).
- [x] 2.3 Реализовать `berry-events` (реестр событий, lock-free single-CTE публикация + `event_idempotency`, 2-уровневое партиционирование, MVCC-курсор `(txid, seq)`, `LISTEN/NOTIFY` `EventFanout`, движок проекций + `workspace_activity`, `retention`) и проверить тестами (`cargo test -p berry-events`).
- [x] 2.4 Реализовать `berry-identity` (Argon2id, SHA-256 токены, сессии/куки/CSRF, приглашения, PAT `ber_pat_`, 3-корзинный rate limiter, bootstrap advisory lock, RBAC Policy + 43 скоупа + `restricted`-проекты + `is_superadmin` + аудит `identity.access_denied`) и проверить тестами (`cargo test -p berry-identity`).
- [x] 2.5 Реализовать `berry-worker` (очередь `jobs` `SKIP LOCKED` на 3 пула `default`/`workflow`/`agent`, 3-фазный захват/heartbeat/fenced финализация, `periodic_schedules`, `dead_letter`, очистка, HTTP-сервер метрик `:9000`, graceful `SIGTERM`) и проверить тестами (`cargo test -p berry-worker`).

## 3. Agent Runtime, Tools, Sandbox, Git, MCP и Egress Proxy

- [x] 3.1 Реализовать статический Rust-крейт `berry-sandbox-agent` (13 JSON-RPC операций по stdin/stdout, Linux `openat`/`O_NOFOLLOW`, `.git`-блокировка, fuzzy unified diff patch, `.gitignore`-совместимый `glob_files`, линейный `grep_search`, `shell_exec` с process group и head/tail буфером) и проверить тестами (`cargo test -p berry-sandbox-agent`).
- [x] 3.2 Реализовать `berry-agent` (провайдеры, модели, шифрованный ключ и прокси, SSRF-pinned HTTP/SOCKS5 транспорт, адаптеры OpenAI-compatible и Anthropic с потоковым SSE, fallback-цепочки, структурированный транскрипт и 2-слойная компактизация, цикл хода с durable `waiting_human`, отмена через `LISTEN turn_cancel`, usage/cost и саб-агенты) и проверить тестами (`cargo test -p berry-agent`).
- [x] 3.3 Реализовать `berry-tools` (каталог 34+ тулзов, `ProjectToolPolicy` + `command_rules`, реестр и исполнитель с JSON Schema Draft 2020-12, параллельными read-only батчами и spillover, Docker sandbox драйвер `local_rootful`/`rootless`/`remote`/`proxy` + окружения, клиент `berry-sandbox-agent`, bare git mirror/worktree/bundle/WIP, PR-провайдеры GitHub/GitLab/Gitea, MCP HTTP+stdio, нативный `Berry Egress Proxy`) и проверить тестами (`cargo test -p berry-tools`).

## 4. Доменные крейты (`office`, `workflow`, `coo`)

- [x] 4.1 Реализовать `berry-office` (задачи, шаги, комментарии, вопросы, единые подтверждения `tool_call`/`task_acceptance`/`plan_change`, артефакты и ревизии `spec`, уведомления, сводные очереди, канонические профили/алиасы/навыки, промпты, реестр 10 поверхностей и 8 тулзов офиса) и проверить тестами (`cargo test -p berry-office`).
- [x] 4.2 Реализовать `berry-workflow` (4 встроенных и кастомных плейбука, валидатор 8 типов DAG-нод, планы и live-версии с `plan_change`, `ExecutionRun`/`NodeExecution`, `command_gate`, `parallel_fanout`/`join`/`merge`, durable `waiting_human`, бюджеты/rework/circuit-breaker, steering-заметки, `execution.recover`, тулзы `workflow_plan` и `handoff`) и проверить тестами (`cargo test -p berry-workflow`).
- [x] 4.3 Реализовать `berry-coo` (проекция `coo_observations`, SQL p50/p90 метрики, детерминированный `health`, 2-уровневая детекция аномалий, находки, IMP/триаж/cooldown/конвертация/замкнутая оценка эффекта, периодический и ручной анализ, 6 COO-тулзов) и проверить тестами (`cargo test -p berry-coo`).

## 5. HTTP/SSE API, нативные mock-серверы и единый бинарник `berry`

- [x] 5.1 Реализовать `berry-api` на Axum 0.8 (middleware `X-Correlation-ID`, метрики, CORS, единый error-конверт, все 28 модулей маршрутов / 140 эндпоинтов, оба SSE-потока с `LISTEN/NOTIFY` и мгновенной ревокацией, вебхуки Git, обратные алиасы фронтенда) и проверить сборкой и тестами (`cargo test -p berry-api`).
- [x] 5.2 Реализовать `berry-fake-servers` (`fake-provider`, `fake-git-host`, `fake-mcp`) и `berry-bin` (единый CLI `berry` с подкомандами `api`, `worker`, `egress-proxy`, `migrate`, `crypto rewrap`, `eval`, `fake-*`) и проверить запуск всех подкоманд (`cargo test -p berry-bin`).

## 6. Интеграционная верификация, evals и бенчмарк

- [x] 6.1 Написать и прогнать интеграционные тесты против изолированной БД `berry_wt_rust_backend_rewrite`: миграции (чистая БД + апгрейд поверх `0028`), полный цикл auth/CSRF/PAT/RBAC/`restricted`, Event Log + SSE + проекции, Worker `SKIP LOCKED` + dead-letter, Agent + `fake-provider` + tool calls + durable `waiting_human`, Office + Workflow DAG + COO (`cargo test --workspace`).
- [x] 6.2 Прогнать встроенный `berry eval --provider fake` и зафиксировать замеры холодного старта и RSS памяти Rust-бинарника `berry api` / `berry worker` / `berry egress-proxy` в сравнении с Python-прототипом.

## 7. Переключение инфраструктуры, удаление Python-бэкенда и финальная приёмка

- [x] 7.1 Обновить `backend/Dockerfile`, `deploy/compose.base.yaml`, `deploy/compose.yaml`, `deploy/compose.prod.yaml`, `Makefile`, `scripts/ai/check_arch.py`, `scripts/ai/worktree.py`, `backend/AGENTS.md` и документацию (`docs/ARCHITECTURE.md`, `docs/DEVELOPMENT.md`, `docs/ACCESS.md`, `docs/EVENT_LOG.md`, `memory-bank/techContext.md`, `memory-bank/systemPatterns.md`, `memory-bank/streams/rust-backend-rewrite.md`).
- [x] 7.2 Удалить устаревший Python-бэкенд и Go-агент (`backend/app/`, `backend/migrations/`, `backend/pyproject.toml`, `backend/uv.lock`, `backend/sandbox_agent/`, `backend/tests/`, `backend/evals/`, `backend/scripts/`).
- [x] 7.3 Провести полный прогон проверок: `cargo fmt --check`, `cargo clippy --workspace --all-targets -- -D warnings`, `cargo test --workspace`, `make check-ai`, `cd frontend && pnpm build && pnpm test`, `openspec validate rust-backend-rewrite --strict`, а также независимое ревью и аудит безопасности.
