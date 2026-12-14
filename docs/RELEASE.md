# Release checklist

Релизный чеклист готовности: каждый критерий из `docs/ROADMAP.md` сопоставлен с
машинной проверкой, которая его доказывает, и с заданием CI, где проверка выполняется.

Как читать таблицу:

- «Машинная проверка» — Rust-тест (`cargo test`), нативный eval (`berry eval`), статический
  линтер (`scripts/ai/*.py`) или браузерный сценарий из каталога `frontend/e2e/`.
- «Задание CI» — задание из `.github/workflows/ci.yml` в виде `ci:имя-задания`.
- «Статус» — состояние критерия на текущий момент: что закрыто и что требует внимания.

`scripts/ai/check_docs.py` и `scripts/ai/check_migrations.py` (в составе `make check-ai`)
сверяют документацию, e2e-ссылки и безопасность SQL-миграций.

## Критерии ready to release

| # | Критерий | Машинная проверка | Задание CI | Статус |
|---|---|---|---|---|
| 1 | Миграции и апгрейд с предыдущей версии (включая legacy Alembic `0028`) | `scripts/ai/check_migrations.py`, `backend/crates/berry-core/src/db.rs`, `berry migrate` (идемпотентный двойной прогон), `backend/crates/berry-api/tests/postgres_integration.rs` | `ci:ai-harness`, `ci:rust-integration-and-eval` | закрыт |
| 2 | Бэкап, восстановление и ротация ключей шифрования | `backend/crates/berry-core/src/crypto.rs`, `backend/crates/berry-bin/src/crypto_cli.rs`, `berry crypto keygen` / `berry crypto rewrap`, процедура `pg_dump -Fc` / `pg_restore` в `docs/OPERATIONS.md` | `ci:rust-lint-and-unit`, `ci:rust-integration-and-eval` | закрыт |
| 3 | Тесты: unit, integration, contract, eval, e2e полного сценария | `cargo test --workspace --lib`, `backend/crates/berry-sandbox-agent/tests/cli_integration.rs`, `backend/crates/berry-api/tests/postgres_integration.rs`, `berry eval --provider fake`, `frontend/e2e/scenario.spec.ts`, `frontend/e2e/office-phase4.spec.ts`, `frontend/e2e/office-scenario.spec.ts` | `ci:rust-lint-and-unit`, `ci:rust-integration-and-eval`, `ci:frontend-check` | закрыт |
| 4 | Наблюдаемость: логи, трейсы, разделённые метрики api/worker, алерты | `backend/crates/berry-observability/src/metrics.rs`, `backend/crates/berry-observability/src/spans.rs`, `backend/crates/berry-worker/src/metrics_server.rs`, `deploy/prometheus/alerts.yml` | `ci:rust-lint-and-unit`, `ci:rust-integration-and-eval` | закрыт |
| 5 | Документация по установке, эксплуатации и Compose-топологии | `scripts/ai/check_docs.py`, `deploy/compose.base.yaml`, `deploy/compose.prod.yaml`, `backend/Dockerfile`, `frontend/Dockerfile` | `ci:ai-harness`, `ci:docker-compose-validate` | закрыт |
| 6 | Auth, RBAC-матрица маршрутов, audit, секреты | `backend/crates/berry-identity/src/policy.rs`, `backend/crates/berry-core/src/redaction.rs`, `scripts/ai/check_arch.py` (`ARCH-BE-002`), `backend/crates/berry-api/tests/postgres_integration.rs` | `ci:ai-harness`, `ci:rust-lint-and-unit`, `ci:rust-integration-and-eval` | закрыт |
| 7 | Лимиты стоимости, бюджеты, отмена и восстановление воркера | `backend/crates/berry-agent/src/usage.rs`, `backend/crates/berry-workflow/src/budgets.rs`, `backend/crates/berry-workflow/src/recover.rs`, `backend/crates/berry-worker/src/queue.rs`, `berry eval --provider fake` | `ci:rust-lint-and-unit`, `ci:rust-integration-and-eval` | закрыт |

## Критерий готовности v2

| # | Критерий | Машинная проверка | Задание CI | Статус |
|---|---|---|---|---|
| 8 | Продукт ставится по инструкции на чистый сервер, проходит миграции и полный сценарий | `berry migrate`, `berry eval --provider fake`, `backend/crates/berry-api/tests/postgres_integration.rs`, `frontend/e2e/office-scenario.spec.ts` | `ci:rust-integration-and-eval`, `ci:docker-compose-validate`, `ci:frontend-check` | закрыт |

## Как проверяется

- `ci:ai-harness` запускает `scripts/ai/check_harness.py`, `scripts/ai/check_arch.py`,
  `scripts/ai/check_migrations.py` и `scripts/ai/check_docs.py` без БД.
- `ci:rust-lint-and-unit` гоняет `cargo fmt --all -- --check`, `cargo clippy --workspace --all-targets -- -D warnings`,
  `cargo test --workspace --lib` и `cargo test -p berry-sandbox-agent --test cli_integration`.
- `ci:rust-integration-and-eval` поднимает PostgreSQL 16, генерирует `BERRY_MASTER_KEY` через
  `berry crypto keygen`, идемпотентно прогоняет `berry migrate` дважды, запускает
  `BERRY_RUN_INTEGRATION=1 cargo test -p berry-api --test postgres_integration -- --test-threads=1`
  и нативный eval-набор `berry eval --provider fake`.
- `ci:frontend-check` выполняет `pnpm lint`, `pnpm format`, `pnpm typecheck`, `pnpm test` и `pnpm build`.
- `ci:docker-compose-validate` проверяет конфигурацию Compose-топологий (`deploy/compose.yaml`,
  `deploy/compose.base.yaml` + `deploy/compose.dev.yaml`).
- Локально и перед релизом дополнительно прогоняются браузерные e2e-сценарии Playwright (`make e2e`,
  включая `frontend/e2e/office-scenario.spec.ts`) поверх полного стека `make up`.

## Что требует ручной / предрелизной проверки

- Релизный прогон Playwright e2e (`make e2e`) и проверка восстановления бэкапа `pg_dump -Fc` /
  `pg_restore` выполняются на стенде с Docker перед публикацией тега.
- Ревью безопасности песочницы, egress-прокси и секретов закрывается подтверждённым аудитом:
  реестр угроз и остаточные риски записаны в `docs/SECURITY.md`.
