# Tech Context

## Технологический стек

- **Backend (`backend/`):** Rust 2024 (Cargo workspace `backend/Cargo.toml`, 14 крейтов в `backend/crates/`), Tokio, Axum 0.8, SQLx 0.8 (`rustls`), встроенный SQL-раннер `berry migrate` (`backend/sql_migrations/`), `argon2`, `aes-gcm` (`v2`/`v1`), `reqwest 0.12` (SSRF-pinned + SOCKS5), `tracing`, `jsonschema`, `clap`. Качество: `cargo fmt --check`, `cargo clippy --workspace --all-targets -- -D warnings`, `cargo test`.
- **Sandbox (`backend/crates/berry-tools/src/sandbox/`, `backend/crates/berry-sandbox-agent/`):** статический Rust-агент внутри Docker-контейнера песочницы (13 JSON-RPC операций, `openat`/`O_NOFOLLOW`), обмен через `git bundle` и нативный `Berry Egress Proxy` (`berry egress-proxy`).
- **Frontend (`frontend/`):** React 19, TypeScript 5.9 (`strict`), Vite 7, React Router 7, `@tanstack/react-query`, `@xyflow/react`, `@dagrejs/dagre`, дизайн-система в `frontend/src/design/` (Dither / Tactical Editorial + LiquidGL), ESLint 9, Prettier 3, Vitest + MSW, Playwright e2e.
- **Хранилище и инфраструктура (`deploy/`):** PostgreSQL 16 (порт `5433` на хосте в dev-compose), Docker Compose, Prometheus rules (`deploy/prometheus/`).
- **Спецификации и ИИ-харнес:** OpenSpec CLI (`spec-driven`), каскадные `AGENTS.md`, проектные субагенты `.agents/agents/` и скилы `.agents/skills/` (синхронизируются через `scripts/sync_harnesses.py --project-only`), проверки `scripts/ai/*`.

## Матрица баз данных PostgreSQL (локальная разработка)

| База данных | Назначение | Кто управляет |
| :--- | :--- | :--- |
| `berry` | Основная dev-база для `make up` и `make e2e` (`e2e-reset` делает `TRUNCATE`) | `Makefile` / `deploy/compose.yaml` |
| `berry_eval` | Отдельная база для `make eval` (`berry eval --provider fake`), не конфликтует с API/воркером | `make eval-db` |
| `BERRY_DATABASE_URL` | Целевая изолированная БД для `make test-integration` (`backend/crates/berry-api/tests/postgres_integration.rs`) | `Makefile` / `worktree.py` |
| `berry_wt_<slug>` и `berry_eval_wt_<slug>` | Изолированные базы параллельного `git worktree` (`.worktrees/<slug>`) | `scripts/ai/worktree.py` (`make worktree-new` / `worktree-rm`) |

## Особенности среды разработки

- Сервер собирается в два нативных бинарника: единый `berry` (`api`, `worker`, `egress-proxy`, `migrate`, `crypto`, `eval`, `fake-*`) и `berry-sandbox-agent`; скрипты хуков в `scripts/` и `scripts/ai/` пишутся на Python stdlib (`3.9+`) без сторонних зависимостей.
- На хосте может не быть локальных `psql` / `pg_dump`: команды к Postgres выполняются через контейнер (`docker compose exec -T postgres psql ...`).
- Конфигурация приложения читает переменные с префиксом `BERRY_` (справочник — `deploy/.env.example` и `backend/crates/berry-core/src/config.rs`, проверяется `scripts/ai/check_docs.py`).
- Защищённая ветка интеграции — `trunk`.

## Языковой контракт

- Документация, артефакты OpenSpec, комментарии и docstring — на русском.
- Структурные заголовки OpenSpec и ключевые слова `SHALL` / `MUST` — на английском.
- Код, идентификаторы, типы событий и имена прав — на английском.
