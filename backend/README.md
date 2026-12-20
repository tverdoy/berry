# berry-backend (Rust)

Нативный серверный Cargo workspace `berry` (Rust / Tokio / Axum 0.8 / SQLx 0.8 / PostgreSQL 16).
Единый бинарник `berry` (`api`, `worker`, `egress-proxy`, `migrate`, `crypto`, `eval`, `fake-*`)
и статический контейнерный агент `berry-sandbox-agent`.

## Быстрый старт

```bash
cargo build --release --bin berry --bin berry-sandbox-agent
./target/release/berry migrate
./target/release/berry api
./target/release/berry worker
```

Полное описание окружения — в `docs/DEVELOPMENT.md`, эксплуатации — в `docs/OPERATIONS.md`.

## Структура Cargo Workspace (`crates/`)

| Крейт | Назначение |
|---|---|
| `berry-core` | конфиг (`BERRY_*`), контекст, AES-256-GCM (`v2`/`v1`), редакция секретов, пул БД и раннер SQL-миграций |
| `berry-observability` | метрики Prometheus (`api`/`worker`), `/proc` RSS/CPU/FD, буфер спанов, `ops_backup_runs` |
| `berry-events` | lock-free single-CTE Event Log, 2-уровневые партиции, MVCC-курсор `(txid, seq)`, `LISTEN/NOTIFY` fanout, проекции, retention |
| `berry-identity` | Argon2id, сессии/куки/CSRF, приглашения, PAT `ber_pat_`, 3-корзинный rate limiter, централизованный RBAC policy-слой |
| `berry-worker` | 3-очередной `SKIP LOCKED` воркер (`default`/`workflow`/`agent`), fenced lease/heartbeat, `periodic_schedules`, `:9000` metrics |
| `berry-agent` | провайдеры, SSRF-pinned HTTP/SOCKS5 клиент, OpenAI/Anthropic SSE, транскрипт + 2-слойная компактизация, durable `waiting_human`, саб-агенты |
| `berry-tools` | каталог 20+ тулзов, `ProjectToolPolicy` + `command_rules`, исполнитель, Docker sandbox, git mirror/bundle/PRs, MCP HTTP+stdio, `Berry Egress Proxy` |
| `berry-office` | задачи, шаги, вопросы, единые подтверждения, артефакты/ревизии, уведомления, очереди, профили/навыки, поверхности, 8 тулзов офиса |
| `berry-workflow` | плейбуки, 8-нодовый валидатор и движок DAG (`parallel_fanout`/`join`/`merge`/`command_gate`), бюджеты, steering, recovery |
| `berry-coo` | проекция `coo_observations`, SQL p50/p90 метрики, live health, 2-уровневая детекция, находки, IMP/триаж/impact, 6 тулзов COO |
| `berry-api` | Axum 0.8 HTTP/SSE сервер (28 модулей / 142 маршрута), middleware `X-Correlation-ID`, вебхуки |
| `berry-fake-servers` | нативные mock-серверы (`fake-provider`, `fake-git-host`, `fake-mcp`) |
| `berry-bin` | единый CLI-бинарник `berry` и композиционный корень всех хуков/воркеров/eval |
| `berry-sandbox-agent` | статический контейнерный агент (13 JSON-RPC операций, Linux `openat`/`O_NOFOLLOW`, `-pgid` exec) |
