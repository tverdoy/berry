# Design: Полный перенос серверной части `berry` на Rust

## Context

Текущий бэкенд `berry` (~69 тыс. строк Python в `backend/app/` + Go-агент `backend/sandbox_agent/`) реализует полную архитектуру `v2` (32 OpenSpec-спецификации, 55 доменных таблиц PostgreSQL 16, 140 HTTP/SSE маршрутов, 34+ встроенных и динамических MCP-тулзов, 8 типов DAG-нод, 2-уровневый партиционированный Event Log с MVCC-курсорами, 3-очередной `SKIP LOCKED` воркер, контейнерную песочницу, Egress Proxy и Engineering Ops / COO). Перенос на Rust устраняет оверхед Python-интерпретатора, ускоряет старт в ~50x, снижает RSS в ~5–10x и делает архитектурные границы слоёв проверяемыми компилятором `rustc`.

## Goals / Non-Goals

**Goals:**
- Полная перепись всех серверных подсистем `berry` (API, Worker, Event Log, Identity/RBAC, Agent Runtime, Tools, Sandbox + `berry-sandbox-agent`, Git Delivery, MCP, Egress Proxy, Office Core, Workflow DAG Engine, COO, Fake-серверы, CLI и Eval) на Rust в едином Cargo workspace (`backend/`).
- 100% совместимость с существующей схемой PostgreSQL 16, шифрованием AES-256-GCM (`v2`/`v1`), Argon2id, куками `berry_session`/`berry_csrf`, PAT `ber_pat_` и React-кокпитом (`frontend/`).
- Единый нативный бинарник `berry` + статический бинарник `berry-sandbox-agent` на Rust.
- Холодный старт < 100 мс, RSS < 64 МиБ в покое, ноль предупреждений `cargo clippy -- -D warnings`.
- Полное удаление Python-приложения (`backend/app/`, `backend/migrations/`, `backend/pyproject.toml`, `backend/uv.lock`, `backend/sandbox_agent/`) и перевод `Dockerfile`, `compose*.yaml`, `Makefile` и `scripts/ai/*` на Rust.

**Non-Goals:**
- Переписывание React/TypeScript фронтенда (`frontend/`) или изменение визуальной дизайн-системы.
- Изменение PostgreSQL как единого источника истины (ADR-0001 сохраняется полностью).
- Введение сторонних брокеров (Kafka/Redis) — сохраняется самодостаточный self-hosted стек на PostgreSQL + Docker.

## Decisions

### D1. Граф Cargo-крейтов в `backend/crates/` (компиляционная изоляция слоёв)

Вместо Python-пакетов с проверкой через AST-скрипт границы слоёв жёстко фиксируются зависимостями Cargo workspace (`resolver = "2"`, Rust edition `2024`):

```text
berry-core (leaf: config, db pool, Xid8, AES-256-GCM v2/v1, redaction, AppError, RequestContext, logging ring buffer)
   ▲
   ├── berry-observability (Prometheus role-filtered metrics, Linux /proc RSS/CPU/FD collector, span ring buffer, ops_backup_runs)
   ├── berry-events (EventRegistry, single-CTE publish + idempotency, 2-level partitions, MVCC cursor, LISTEN/NOTIFY fanout, projections, retention)
   ├── berry-identity (Argon2id, SHA-256 tokens, sessions/CSRF, invites, PAT ber_pat_, 3-bucket rate limit, bootstrap, RBAC Policy + 43 scopes)
   ├── berry-worker (3-queue SKIP LOCKED default/workflow/agent, 3-phase fenced lease/heartbeat, periodic_schedules, dead-letter, :9000 metrics)
   ├── berry-agent (ModelProvider/ProviderModel, SSRF-pinned HTTP/SOCKS5 client, OpenAI & Anthropic streaming adapters, SSE parser, fallback chain, structured transcript + 2-layer compaction, durable waiting_human, subagents)
   ├── berry-tools (ToolCatalog, ToolPolicy + command_rules, ToolRegistry, ToolExecutor, Docker sandbox driver, sandbox_agent JSON-RPC client, bare git mirror/bundle/WIP, GitHub/GitLab/Gitea PRs, MCP HTTP+stdio, Berry Egress Proxy)
   ├── berry-office (Tasks, steps, comments, questions, unified approvals, artifacts & revisions, notifications, queues, profiles/roles/skills, prompts, surfaces registry, 8 office tools)
   ├── berry-workflow (Playbooks, 8-node DAG validator, plans/versions, ExecutionRun/NodeExecution, parallel fanout/join/merge, command_gate, durable waiting_human, budgets/rework/breaker, steering, recovery, workflow tools)
   ├── berry-coo (coo_observations projection, SQL p50/p90 metrics, live board health, 2-tier detection, findings, IMP lifecycle/cooldown/triage/impact, analysis + 6 COO tools)
   ├── berry-api (Axum 0.8 HTTP/SSE server, RequestContext/Correlation-ID/CORS/metrics middleware, 140 endpoints across 28 modules, SSE streams, webhooks)
   ├── berry-fake-servers (Axum native fake-provider :8001, fake-git-host :8002, fake-mcp :8003)
   └── berry-bin (clap CLI binary `berry`: api | worker | egress-proxy | migrate | crypto | eval | fake-provider | fake-git-host | fake-mcp)

berry-sandbox-agent (standalone crate, minimal deps, builds tiny static Linux binary for containers)
```

Ни один нижний или доменный крейт не может зависеть от `berry-api`. Циклические зависимости (`office <-> workflow`, `office <-> coo`) исключены через трейты/хуки, связываемые в композиционном слое `berry-bin` / `berry-api`.

### D2. Выбор технологического стека Rust

| Подсистема | Крейт | Обоснование |
| :--- | :--- | :--- |
| Async runtime | `tokio` (`full`) | Промышленный стандарт, нативный `tokio::signal`, `tokio::process`, `tokio::net` для Egress Proxy и воркера |
| HTTP / SSE | `axum 0.8`, `tower`, `tower-http` (`cors`, `trace`) | Эргономичные экстракторы, встроенный `Sse<Stream>`, нулевой оверхед на маршрутизацию |
| PostgreSQL | `sqlx 0.8` (`runtime-tokio`, `tls-rustls`, `postgres`, `uuid`, `chrono`, `json`, `rust_decimal`, `migrate`) | Нативный async драйвер с `PgListener` (`LISTEN/NOTIFY`), пулом с `after_connect` (таймауты `statement_timeout`, `lock_timeout`, `idle_in_transaction_session_timeout`) и динамическими запросами без обязательного offline-кэша на этапе разработки |
| Криптография | `aes-gcm`, `argon2`, `sha2`, `hmac`, `rand`, `base64`, `hex`, `subtle` | 100% битовая совместимость с AES-256-GCM envelope `v2`/`v1`, Argon2id (`t=3, m=65536, p=4`), SHA-256 токенами, constant-time CSRF/HMAC |
| HTTP-клиент & SSRF | `reqwest 0.12` (`rustls-tls`, `stream`, `json`, `socks`), `hickory-resolver` / `tokio::net::lookup_host` | DNS-pinning через `reqwest::ClientBuilder::resolve_to_addrs` + `redirect::Policy::none()` + `no_proxy()` гарантирует защиту от SSRF и DNS-rebinding; поддержка HTTP/HTTPS/SOCKS5 прокси |
| Валидация & Регексы | `serde`, `serde_json`, `jsonschema`, `regex` | JSON Schema Draft 2020-12 для аргументов тулзов и `output_schema`; `regex` гарантирует линейное время (ReDoS-safe) для редакции секретов, `command_rules` и `grep_search` |
| Наблюдаемость | `tracing`, `tracing-subscriber` (`json`), `prometheus` / custom text encoder | Структурный JSON-лог с кастомным слоем редакции секретов и кольцевым буфером 5000 записей; точный Prometheus text exposition формат с разделением метрик `api` и `worker` |
| CLI | `clap` (`derive`) | Единый мульти-подкомандный интерфейс `berry` |

### D3. Совместимость БД и встроенный раннер миграций (`berry migrate`)

- `BERRY_DATABASE_URL` автоматически нормализуется: префикс `postgresql+asyncpg://` прозрачно преобразуется в `postgresql://` для полной совместимости с существующими `.env` и `deploy/compose*.yaml`.
- Встроенная базовая миграция `backend/sql_migrations/0001_initial_schema.sql` воспроизводит точную схему PostgreSQL 16 (все 55 таблиц, индексы, `events` 2-уровневое партиционирование `LIST(retention_class) -> RANGE(occurred_at)`, функцию и триггер `events_append_only`, ограничения `CHECK`, `fillfactor`).
- `berry migrate` берёт advisory lock (`pg_advisory_lock`), создаёт таблицу `berry_schema_migrations(version TEXT PRIMARY KEY, description TEXT, applied_at TIMESTAMPTZ)` и:
  - если БД уже мигрирована Alembic до `0028_v2_ops_backup_runs` — проверяет наличие ключевых таблиц и идемпотентно регистрирует базовую ревизию `0001_initial_schema` без пересоздания данных;
  - если БД пустая — накатывает `0001_initial_schema.sql` + создаёт актуальные месячные партиции `events_<class>_YYYY_MM` (`months_back=1..months_ahead=3`) + синхронизирует `alembic_version` для плавной совместимости;
  - последующие инкрементальные миграции (`0002_*.sql`, ...) применяются строго по порядку в транзакциях (или без транзакции при директиве `-- no-transaction` для `CONCURRENTLY`).
- `GET /health/ready` проверяет `SELECT 1` и совпадение последней версии в `berry_schema_migrations` (или `alembic_version == 0028_v2_ops_backup_runs`) с ожидаемой головой.

### D4. Транзакционная модель API и 3-фазный воркер

- **API**: мутирующие HTTP-хэндлеры открывают `PgTransaction` (`pool.begin().await`), выполняют `authorize(...)`, доменную запись и `events::publish(...)` в **одной** транзакции, и вызывают `tx.commit().await` строго **до** возврата HTTP-ответа (эквивалент `TransactionalRoute`). SSE-маршруты и внешние I/O проверки (`/check`, `/environment/build`) используют короткие запросы из пула и не держат транзакцию открытой во время сетевого I/O.
- **Worker**: три независимых цикла Tokio (`default`, `workflow`, `agent`) с семафорами конкурентности, 3-фазным `SKIP LOCKED` захватом, фоновым `tokio::spawn` heartbeat + `CancellationToken` при потере lease (`rowcount == 0` или 3 сбоя подряд), fenced финализацией `WHERE id = $1 AND status = 'running' AND lease_owner = $2`, таблицей `periodic_schedules` и отдельным минимальным HTTP-сервером метрик на `:9000`.

### D5. Сохранение и выравнивание REST/SSE контракта

Сохраняются все 140 маршрутов под `/api` (плюс `/health/live`, `/health/ready`, `/metrics`), `snake_case`, формат ошибок `{"error": {"code", "message", "details", "correlation_id"}}` (включая HTTP 400 на ошибки валидации JSON/query), заголовок `X-Correlation-ID`, заголовок `X-Berry-Head-Cursor`, куки `berry_session` (HttpOnly) / `berry_csrf`, заголовок `X-CSRF-Token`, и оба SSE-потока.
Дополнительно на сервере поддержаны обратные алиасы для выявленных расхождений фронтенда:
- `POST /api/projects/{id}/tasks`: принимает `playbook_slug` (основное) и `playbook_id` (алиас).
- `PATCH /api/artifacts/{id}`: принимает `content` (основное) и `content_text` (алиас).
- `GET /api/projects/{id}/agent-profiles`: алиас на `GET /api/projects/{id}/roles`.
- `GET /api/projects/{id}/environments`: алиас на список сред проекта.

### D6. Стратегия поэтапного переноса и вырезания Python

1. Во время реализации Rust Cargo workspace (`backend/Cargo.toml`, `backend/crates/`, `backend/sql_migrations/`) создаётся рядом с `backend/app/` в изолированном worktree `.worktrees/rust-backend-rewrite` (ветка `feat/rust-backend-rewrite`) — это позволяет сверяться с эталонным поведением и провести прямой замер производительности Python vs Rust.
2. После прохождения unit-тестов, Postgres integration-тестов, eval-сценариев и сравнения производительности legacy Python-приложение (`backend/app/`, `backend/migrations/`, `backend/pyproject.toml`, `backend/uv.lock`, `backend/sandbox_agent/`, `backend/tests/`, `backend/evals/`, `backend/scripts/`) удаляется, а `Dockerfile`, `deploy/compose*.yaml`, `Makefile`, `scripts/ai/*` и документация переключаются полностью на Rust.

## Risks / Trade-offs

- **Объём кодовой базы (~69k LoC Python → Rust):** митигация — разбиение на 14 небольших, независимо компилируемых и тестируемых крейтов с параллельной реализацией и немедленными unit/integration тестами на каждом слое.
- **Время компиляции Rust:** митигация — 32 ядра CPU, workspace-зависимости, разбиение на крейты (инкрементальная пересборка отдельного крейта занимает 1–3 секунды), multi-stage `Dockerfile` с кэшированием зависимостей.
- **Совместимость `xid8` в `sqlx`:** PostgreSQL `xid8` не имеет встроенного `sqlx::Type` — решается кастомным newtype `Xid8(pub u64)` / явным `CAST(txid::text AS BIGINT)` / `txid::text::bigint` и `pg_current_xact_id()::text::bigint` в SQL-запросах (безопасно вплоть до 2^63, полностью детерминировано и без зависимости от binary OID).
- **Docker-интеграция в песочнице:** сохраняется вызов `docker` CLI через `tokio::process::Command` (единообразно для `local_rootful`, `rootless`, `remote` с TLS, `proxy`) + нативный Rust `berry-sandbox-agent` — нулевой риск несовместимости с rootless/TLS демонами.
