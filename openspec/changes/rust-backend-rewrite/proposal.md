# Proposal

## Why

Первый прототип серверной части `berry` (~69 тыс. строк на Python / FastAPI / SQLAlchemy / Alembic + Go-агент песочницы) доказал архитектуру v2, но несёт накладные расходы интерпретатора Python: холодный старт занимает секунды, резидентная память (RSS) каждого процесса `api`/`worker`/`egress-proxy` достигает сотен мегабайт, GIL и Python-сериализация ограничивают пропускную способность SSE и параллельных фоновых задач, а Docker-образы требуют тяжёлого Python-рантайма и отдельного Go-тулчейна. Полный перенос серверной части на Rust даёт мгновенный старт (< 100 мс), минимальный расход памяти (< 64 МиБ RSS в покое), строгие границы слоёв на этапе компиляции Cargo и единый нативный бинарник для дальнейшего промышленного развития продукта.

## What Changes

- **BREAKING**: Полная замена Python-сервера (`backend/app/`, `backend/migrations/`, `backend/pyproject.toml`, `backend/uv.lock`, `backend/tests/`, `backend/evals/`, `backend/scripts/`) и Go-модуля (`backend/sandbox_agent/`) на единый Rust Cargo Workspace в `backend/`.
- Введение единого нативного бинарника `berry` с подкомандами `api`, `worker`, `egress-proxy`, `migrate`, `crypto rewrap`, `eval`, `fake-provider`, `fake-git-host`, `fake-mcp`, а также статического бинарника `berry-sandbox-agent` на Rust.
- Разбиение серверной логики на 14 Cargo-крейтов с ацикличным графом зависимостей (`berry-core` → `berry-observability` → `berry-events` → `berry-identity` / `berry-worker` → `berry-agent` / `berry-tools` → `berry-office` → `berry-workflow` → `berry-coo` → `berry-api` → `berry-bin`, плюс изолированные `berry-sandbox-agent` и `berry-fake-servers`).
- Замена Alembic на встроенный идемпотентный раннер SQL-миграций (`berry migrate`), совместимый как с чистым развёртыванием PostgreSQL 16, так и с обновлением существующих баз данных (ревизия `0028_v2_ops_backup_runs`).
- Сохранение полной совместимости с существующим React-фронтендом (`frontend/`), форматом секретов AES-256-GCM (`v2`/`v1`), хэшами паролей Argon2id, куками `berry_session`/`berry_csrf`, форматом PAT `ber_pat_`, схемой PostgreSQL 16 и протоколами SSE (`/api/events/stream`, `/agent-sessions/{id}/stream`), с мягким устранением накопленных расхождений API-алиасов (`playbook_id`/`playbook_slug`, `content`/`content_text`, `/agent-profiles`).
- Обновление многоэтапного `backend/Dockerfile`, `deploy/compose*.yaml`, `Makefile`, `scripts/ai/check_arch.py`, `scripts/ai/worktree.py`, документации и `docs/adr/0006-rust-backend-workspace-architecture.md`.

## Capabilities

### New Capabilities
- `rust-backend-runtime`: Серверный рантайм `berry` на Rust (Cargo workspace, единый бинарник `berry`, встроенные SQL-миграции, статический `berry-sandbox-agent`, нативный `egress-proxy`, полная совместимость с БД, шифрованием и фронтендом, целевые показатели старта и RSS).

### Modified Capabilities
- `production-ops-and-verification`: Перевод сборки Docker-образов, контроля миграций и пирамиды верификации на нативный Rust-стек (`cargo test`, `cargo clippy`, `cargo fmt`, `berry migrate`, `berry eval`) без Python-рантайма в образах `api`/`worker`/`egress-proxy`.
- `agent-dev-harness`: Расширение статического архитектурного линтера `scripts/ai/check_arch.py` и `make check-ai` проверкой границ Cargo-крейтов и отсутствия обхода RBAC policy-слоя в Rust-роутах `berry-api`.

## Impact

- **Серверный код (`backend/`):** полный переход на Rust 2024/1.85+ (`Cargo.toml`, `backend/crates/*`, `backend/sql_migrations/`), удаление Python-приложения и Go-агента песочницы после прохождения полной верификации.
- **Фронтенд (`frontend/`):** сохраняет 100% работоспособность без ломающих изменений; дополнительно устраняются выявленные дрейфы контрактов через обратную совместимость алиасов на сервере.
- **Инфраструктура и CI:** обновление `backend/Dockerfile`, `deploy/compose*.yaml`, `Makefile`, `scripts/ai/check_arch.py`, `scripts/ai/worktree.py`, `backend/AGENTS.md` и `docs/*.md`.
- **Данные и безопасность:** нулевая потеря данных; все существующие таблицы PostgreSQL 16, партиции `events`, секреты AES-256-GCM и хэши Argon2id полностью совместимы.
