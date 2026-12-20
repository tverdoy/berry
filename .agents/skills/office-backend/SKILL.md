---
name: office-backend
description: >-
  Правила реализации серверного кода berry (Rust 2024, Cargo workspace, Tokio, Axum 0.8, SQLx 0.8, воркер).
  Используй при добавлении и правке HTTP-маршрутов, доменных сервисов, фоновых задач и конфигураций.
  Для событий дополнительно смотри office-event-log, для прав — office-identity-access,
  для миграций — office-db-migrations, для песочницы — office-sandbox-tools.
---

# Office Backend

## Inputs to collect
- Какое требование `openspec/specs/` (или дельта-спеки активного change) и какой ADR в `docs/adr/` реализуются.
- Какие права `Action`, доменные события и настройки `BERRY_*` затрагиваются.

## Procedure
1. Прочитай `backend/AGENTS.md`, релевантные записи в `memory-bank/lessons.md` и требование спеки.
2. Держи маршрут в `backend/crates/berry-api/src/routes/` тонким: валидация `ApiJson`/`ApiQuery`/`ApiPath` → `authorize(...)` через `backend/crates/berry-identity/src/policy.rs` (с `project_id` на проектных ресурсах) → вызов доменного сервиса → публикация события в той же транзакции → `tx.commit().await` до ответа.
   Причина: бизнес-логика в роутах недоступна воркеру и обходит аудит; прямые проверки `.role ==` блокируются `scripts/ai/check_arch.py` (`ARCH-BE-002`).
3. Мутирующие маршруты коммитят `PgTransaction` строго до отправки ответа, а пробы `/health/live`, `/health/ready` и `/metrics` не оборачиваются в транзакцию и возвращают `503` при отказе БД.
4. В SQLx используй runtime-проверяемые `sqlx::query` / `sqlx::query_as` / `sqlx::query_scalar` (без `query!`), явные касты для `xid8` (`txid::text::bigint`), SAVEPOINT (`tx.begin().await`) вокруг ожидаемых конфликтов уникальности и никаких `.unwrap()`/`.expect()` в runtime-путях.
5. В фоновых задачах `backend/crates/berry-worker/` соблюдай 3-фазный цикл: короткая транзакция захвата lease → внешний I/O (LLM, Docker, HTTP) **вне транзакции** → короткая транзакция записи результата и события.
6. Получай секреты только через сервисный слой с расшифровкой на лету, никогда не возвращай их в API и пиши логи через `tracing` с `correlation_id` и `workspace_id` (никаких `println!`/`dbg!` в библиотечных крейтах — `ARCH-BE-003`).
7. При добавлении настройки `BERRY_*` в `backend/crates/berry-core/src/config.rs` добавь пример в `deploy/.env.example` и описание в `docs/DEVELOPMENT.md`.

## Output contract
- Код размещён в профильном крейте `backend/crates/`, `python3 scripts/ai/check_arch.py` проходит без ошибок.
- Стиль и линтеры чистые: `cd backend && cargo fmt --all -- --check && cargo clippy --workspace --all-targets -- -D warnings`.
- Поведение покрыто unit/integration тестами (`make test-unit`, `make test-integration`, включая негативные кейсы прав и идемпотентности), `python3 scripts/ai/check_docs.py` зелёный.

## Failure handling
- Требуется новый внешний крейт в `backend/Cargo.toml`: сначала зафиксируй выбор в `design.md` активного OpenSpec change, не редактируй зависимости попутно.
- Ломается обратная совместимость контракта API/события: введи новую версию схемы или переходный период по спеке.
