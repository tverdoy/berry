# Backend Rules (`backend/AGENTS.md`)

Правила серверного слоя `berry` (Rust 2024, Cargo workspace, Tokio, Axum 0.8, SQLx 0.8, PostgreSQL 16). Дополняют корневой `AGENTS.md`.

## Границы Cargo-крейтов `backend/crates/` (контролируются `rustc` и `scripts/ai/check_arch.py`)

- `backend/crates/berry-core/` — конфиг (`BERRY_*`), контекст (`correlation_id`, `workspace_id`, `actor`), логирование, редакция секретов, AES-256-GCM и пул БД с SQL-миграциями; **не зависит** от других крейтов `berry-*`.
- `backend/crates/berry-events/` — реестр и публикация событий журнала; зависит только от `berry-core`.
- `backend/crates/berry-identity/` — аутентификация, сессии, приглашения, PAT и централизованный `backend/crates/berry-identity/src/policy.rs`.
- Доменные и инфраструктурные крейты (`berry-agent`, `berry-tools`, `berry-office`, `berry-workflow`, `berry-coo`, `berry-worker`, `berry-observability`) **не зависят** от `berry-api`; `berry-office`, `berry-workflow` и `berry-coo` **не зависят** от `berry-identity`.
- `backend/crates/berry-api/src/routes/` — тонкие HTTP/SSE адаптеры: валидация через `ApiJson`/`ApiQuery`/`ApiPath` → `berry_identity::policy::authorize(...)` → доменный сервис + событие в одной транзакции → `tx.commit()` до отправки ответа.
- `backend/crates/berry-sandbox-agent/` — независимый статический Rust-агент песочницы без внутренних зависимостей workspace.

## Обязательные инварианты реализации

1. **Единый RBAC и `restricted`-проекты:** никогда не проверяйте `.role == ...` в роутах (`ARCH-BE-002`); вызывайте `berry_identity::policy` с передачей `project_id` для проектных ресурсов и фильтруйте списки через `visible_project_ids`.
2. **Транзакционный Event Log:** любое изменение доменного состояния публикует событие `<domain>.<action>` с `schema_version` и `idempotency_key` в той же транзакции БД (`ADR-0001`).
3. **Короткие 3-фазные транзакции воркера:** запрещено держать открытую транзакцию PostgreSQL во время вызовов LLM, Docker CLI, `Berry Egress Proxy` или внешнего HTTP. Схема работы: короткая tx захвата lease → внешний I/O вне tx → короткая tx фиксации результата.
4. **Безопасность SQLx и `xid8`:** используйте runtime-проверяемые `sqlx::query*` (без `query!`), для `xid8` применяйте явные касты `txid::text::bigint`, не используйте `.unwrap()`/`.expect()` в runtime-путях (`ARCH-BE-003`).
5. **SQL-миграции (`backend/sql_migrations/`):** только zero-downtime expand/contract; идемпотентный накат через `berry migrate` как на чистую БД, так и поверх `0028_v2_ops_backup_runs`.
6. **Гигиена кода:** структурный `tracing` (никаких `println!`/`dbg!` в библиотечных крейтах), строгий `cargo clippy --workspace --all-targets -- -D warnings` и `cargo fmt --check`.

## Профильные скилы и проверки

- Перед работой активируй нужный скил: `office-backend`, `office-event-log`, `office-identity-access`, `office-sandbox-tools`, `office-agent-workflow`, `office-db-migrations`, `office-verification`.
- Новые настройки `BERRY_*`, права `Action` и события отражай в `docs/DEVELOPMENT.md`, `docs/ACCESS.md` и `docs/EVENT_LOG.md` (проверяется `make check-ai`).
- Локальная проверка из `backend/`: `cargo fmt --check && cargo clippy --workspace --all-targets -- -D warnings && cargo test --workspace --lib`.
