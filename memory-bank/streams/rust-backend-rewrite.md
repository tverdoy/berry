# Stream: `rust-backend-rewrite`

- **Ветка:** `feat/rust-backend-rewrite`
- **Worktree:** `.worktrees/rust-backend-rewrite`
- **OpenSpec change:** `openspec/changes/rust-backend-rewrite/` (`4/4` артефактов, `openspec validate --strict` PASS)
- **ADR:** `docs/adr/0006-rust-backend-workspace-architecture.md`

## Текущий статус

Полный перенос серверной части `berry` (~69k LoC Python + Go `sandbox_agent`) на Rust 2024 Cargo workspace завершён. Реализованы все 14 крейтов (`berry-core`, `berry-observability`, `berry-events`, `berry-identity`, `berry-worker`, `berry-agent`, `berry-tools`, `berry-office`, `berry-workflow`, `berry-coo`, `berry-api`, `berry-fake-servers`, `berry-bin`, `berry-sandbox-agent`); устаревший Python-бэкенд и Go-агент песочницы полностью удалены из репозитория.

## Зафиксированные метрики (Rust release vs Python prototype)

- **Холодный старт `api` (`/health/live`):** `12.2 ms` vs `2,484.4 ms` (**203.6× быстрее**).
- **Холодный старт `worker` (`/health/live`):** `8.3 ms` vs `1,822.7 ms` (**219.6× быстрее**).
- **RSS в покое:** `api` `16.5 MiB` (vs `128.9 MiB`, **7.8× меньше**), `worker` `14.0 MiB` (vs `110.0 MiB`, **7.9× меньше**), `egress-proxy` `8.9 MiB`.
- **`/health/ready` DB RPS (p95):** `540 req/s` (`1.95 ms`) vs `216 req/s` (`4.79 ms`, **2.5× быстрее**).
- **Бинарники:** `berry` (prod `--no-default-features`) `30 MiB`, статический musl `berry-sandbox-agent` `2.6 MiB` (проверен внутри `alpine:3.20 --network none --read-only`).

## Пройденные проверки и закрытие замечаний аудита

- **Unit-тесты (без БД):** 266+ lib + 11/11 `berry-bin` (default & `--no-default-features`) + 2/2 `berry-sandbox-agent` CLI.
- **Postgres integration (`berry_wt_rust_backend_rewrite`):** **10/10 PASS** (RBAC/CSRF/PAT/`restricted`, SSE push + live revocation на `/agent-sessions/{id}/stream`, durable `waiting_human` suspend/resume, реальный `SIGKILL` процесса `berry worker`, апгрейд с Alembic `0028` + `metrics` retention).
- **Нативный `berry eval --provider fake`:** **7/7 PASS** (1.8 с).
- **Линтеры и гейты:** `cargo fmt --all -- --check`, `cargo clippy --workspace --all-targets -- -D warnings`, `make check-ai` (`check_harness`, `check_arch`, `check_migrations`, `check_docs`), `frontend pnpm lint/format/typecheck/test/build`, `docker compose config`, 139/139 `/api/*` маршрутов в `ROUTE_SECURITY_MANIFEST` (+ 3 корневых `/health/*`, `/metrics`).
- **Закрыты все замечания `office-security` (P0-1..P0-2, P1-1..P1-7, P2-1..P2-6 + R2 Findings 1–3) и `office-reviewer` (F1–F10 + R2-B1/NB1–NB3).**
