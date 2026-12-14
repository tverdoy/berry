# Development

Как поднять окружение berry с чистой машины и что где лежит в репозитории.

## Требования

| Инструмент | Версия | Примечание |
|---|---|---|
| Rust (`rustc` + `cargo`) | 1.85+ (edition 2024) | сборка backend, `rustfmt`, `clippy`; в Docker используется `rust:1.88-slim-bookworm` |
| Python | 3.12+ | только для скриптов ИИ-контура (`scripts/ai/*.py`) |
| Node.js | 22+ | для фронтенда и e2e |
| pnpm | 12.x | пакетный менеджер фронтенда |
| Docker + Docker Compose | v2 | Postgres, API, воркер и песочницы в контейнерах |
| make | 3.81+ | обёртка над командами |

Проверка: `rustc --version`, `cargo --version`, `node --version`, `pnpm --version`, `docker compose version`, `make --version`.

Минимальная версия компилятора зафиксирована в `backend/Cargo.toml` (`rust-version = "1.85"`, `edition = "2024"`).

## Быстрый старт

```bash
git clone <url-репозитория> berry
cd berry

make install                 # cargo fetch + pnpm install
make up                      # Postgres, миграции, API, воркер
curl localhost:8000/health/ready
```

`make up` дожидается, пока сервисы станут healthy (таймаут 300 секунд), поэтому проверка readiness
сразу после команды корректна. Состояние сервисов: `make ps`.

Ожидаемый ответ readiness:

```json
{"status": "ready", "checks": {"database": "ok", "migrations": "ok"}, "revision": "0001_initial_schema"}
```

Фронтенд в режиме разработки запускается отдельно:

```bash
cd frontend && pnpm dev      # http://localhost:5173, проксирует /api и /health на :8000
```

## Вариант для локальной разработки backend на хосте

API и воркер запускаются на хосте через `cargo`, в контейнере остаётся только Postgres:

```bash
docker compose -f deploy/compose.yaml up -d postgres   # Postgres на localhost:5433
cd backend
cargo run --bin berry -- migrate                       # применить встроенные SQL-миграции
cargo run --bin berry -- api                           # API на :8000
cargo run --bin berry -- worker                        # воркер (в другом терминале)
```

После релизной сборки (`make build`) те же подкоманды доступны напрямую через бинарник `berry`:
`berry migrate`, `berry api`, `berry worker`, `berry egress-proxy`, `berry eval`, `berry crypto`.

## Порты

| Сервис | Порт на хосте (по умолчанию) | Переменная переопределения |
|---|---|---|
| Postgres | 5433 | `BERRY_POSTGRES_PORT` |
| API | 8000 | `BERRY_API_PORT` |
| Фиктивный провайдер | 8001 | `BERRY_FAKE_PROVIDER_PORT` |
| Фиктивный git-хост | 8002 | `BERRY_FAKE_GIT_HOST_PORT` |
| Фиктивный MCP | 8003 | `BERRY_FAKE_MCP_PORT` |
| Frontend dev (Vite) | 5173 | `BERRY_FRONTEND_PORT` (`BERRY_E2E_FRONTEND_PORT` приоритетнее) |
| Frontend preview (Vite) | 4173 | `BERRY_FRONTEND_PREVIEW_PORT` |
| Метрики воркера | 9000 | `BERRY_WORKER_METRICS_PORT` |

Postgres публикуется на 5433, чтобы не конфликтовать с локальными установками на 5432.
Для параллельной разработки нескольких веток используйте `make worktree-new TASK=<slug>`: скрипт
автоматически подбирает свободный сдвиг портов (шаг 10), задаёт уникальный `COMPOSE_PROJECT_NAME`,
`POSTGRES_DB`, `BERRY_CORS_ORIGINS`, `BERRY_API_URL`, `BERRY_E2E_BASE_URL` и разворачивает
изолированное окружение (включая `frontend/node_modules` и отдельный `.env`). `Makefile`, `deploy/compose.yaml`,
`frontend/vite.config.ts` и Playwright подхватывают эти настройки из `.env` текущего worktree
с приоритетом переменных shell.

## Структура репозитория

```
backend/
  Cargo.toml                 конфигурация Cargo workspace (Rust 2024)
  crates/
    berry-core/              конфиг BERRY_*, БД (sqlx), миграции, криптография v2, редакция секретов
    berry-observability/     трассировка, метрики Prometheus, спаны
    berry-events/            публикация и чтение event log, партиции, проекции, политика удержания
    berry-identity/          пользователи, сессии, приглашения, RBAC policy, personal access tokens
    berry-worker/            очередь фоновых задач (`SKIP LOCKED`), воркер и `/metrics`
    berry-agent/             рантайм агента v2, провайдеры, стриминг, компактизация
    berry-tools/             песочница, git-доставка, MCP, Berry Egress Proxy
    berry-office/            задачи, роли, вопросы, артефакты, очереди, поверхности
    berry-workflow/          единый DAG-движок Workflow, планы, плейбуки, бюджеты
    berry-coo/               Engineering Ops (COO): проекция метрик, детектор, IMP
    berry-api/               HTTP/SSE-обработчики Axum, middleware, Postgres integration-тесты
    berry-fake-servers/      фиктивные OpenAI-провайдер, git-хост и MCP-сервер
    berry-bin/               единый бинарник `berry` (api, worker, migrate, crypto, eval, fake-*)
    berry-sandbox-agent/     статический агент исполнения внутри контейнера песочницы
  sql_migrations/            встроенные SQL-миграции PostgreSQL 16 (`0001_initial_schema.sql`, ...)
  Dockerfile                 многоэтапный образ (`api`, `egress-proxy`, `worker`)
frontend/
  src/
    app/                     каркас приложения и роутинг
    assistant/               клиентский ассистент и стриминг
    surfaces/                изолированные поверхности кокпита
    design/                  дизайн-токены и базовые стили
    features/                экраны: вход, приглашения, workspaces, участники, токены
    api/                     клиент API
  e2e/                       браузерные тесты Playwright
deploy/
  compose.yaml               dev-стек (Postgres, миграции, API, воркер, egress-proxy, fake-*)
  compose.base.yaml          базовая топология production/dev
  compose.prod.yaml          production-оверлей (`--profile rootless` / `--profile remote`)
  .env.example               шаблон переменных окружения
scripts/ai/                  гейты ИИ-харнеса, границ крейтов, SQL-миграций и документации
docs/                        документация проекта
openspec/                    спецификации и изменения OpenSpec
Makefile                     команды разработки
```

## Команды make

| Команда | Что делает |
|---|---|
| `make install` | `cargo fetch` + `pnpm install` |
| `make lint` | `cargo fmt --check`, `cargo clippy --workspace --all-targets -- -D warnings`, eslint, prettier, tsc |
| `make format` | `cargo fmt --all` и `pnpm format:write` |
| `make test-unit` | быстрые Rust unit-тесты без БД (`cargo test --workspace --lib` + `berry-sandbox-agent`) |
| `make test-integration` | Postgres integration-тесты (`berry-api --test postgres_integration`, нужен Postgres) |
| `make eval` | нативный Rust eval-набор рантайма агента (`berry eval --provider fake`) |
| `make build` | релизная сборка `berry` и `berry-sandbox-agent` + production-сборка frontend |
| `make up` / `make down` | поднять / остановить локальное окружение |
| `make logs` / `make ps` | логи и состояние сервисов |
| `make migrate` | применить встроенные SQL-миграции через `berry migrate` |
| `make e2e` | браузерные e2e-тесты (сначала очищают dev-БД, затем Playwright) |
| `make check-ai` | проверить ИИ-харнес, границы Cargo-крейтов, безопасность SQL-миграций и документацию |

## Переменные окружения

Все переменные читаются с префиксом `BERRY_`. Шаблон — `deploy/.env.example`;
скопируйте его в `.env` в корне репозитория и при необходимости измените.

Команды `make` передают корневой `.env` в Compose (`--env-file`): сам Compose читает `.env`
из каталога compose-файла. При прямом вызове `docker compose -f deploy/compose.yaml ...`
переменные берутся из `deploy/.env` или из окружения shell.

| Переменная | Значение по умолчанию | Назначение |
|---|---|---|
| `BERRY_ENVIRONMENT` | `development` | `development`, `test`, `production` |
| `BERRY_LOG_FORMAT` | `json` | `json` или `console` |
| `BERRY_LOG_LEVEL` | `INFO` | уровень логирования |
| `BERRY_DATABASE_URL` | `postgresql://berry:berry@localhost:5433/berry` | подключение к Postgres (префикс `postgresql+asyncpg://` нормализуется автоматически) |
| `BERRY_RETENTION_DATABASE_URL` | — | отдельное подключение к Postgres с ролью `berry_retention` для `DETACH PARTITION CONCURRENTLY` / `DROP TABLE` в retention-задаче (при отсутствии используется `BERRY_DATABASE_URL`) |
| `BERRY_TEST_DATABASE_URL` | `postgresql://berry:berry@localhost:5433/berry_test` | тестовая БД для integration-тестов и локального прогона |
| `BERRY_API_HOST` / `BERRY_API_PORT` | `0.0.0.0` / `8000` | адрес API |
| `BERRY_CORS_ORIGINS` | `["http://localhost:5173"]` | разрешённые источники |
| `BERRY_SESSION_COOKIE_SECURE` | `false` | `true` в production (HTTPS); в production проверяется при старте |
| `BERRY_TRUST_PROXY_HEADERS` | `false` | доверять `X-Forwarded-For` (только за обратным прокси) |
| `BERRY_OTEL_ENABLED` | `true` | трассировка OpenTelemetry |
| `BERRY_OTEL_EXPORTER_OTLP_ENDPOINT` | — | куда отправлять спаны |
| `BERRY_WORKER_ID` | `worker-1` | идентификатор воркера |
| `BERRY_WORKER_POLL_INTERVAL_SECONDS` | `0.5` | интервал опроса очереди воркером |
| `BERRY_WORKER_METRICS_HOST` / `BERRY_WORKER_METRICS_PORT` | `0.0.0.0` / `9000` | адрес, на котором воркер отдаёт метрики Prometheus: эндпоинт `/metrics` воркера |
| `BERRY_EVENT_RETENTION_DAYS` | `90` | срок хранения событий |
| `BERRY_AUDIT_RETENTION_DAYS` | `365` | срок хранения событий аудита |
| `BERRY_COO_EVENT_RETENTION_DAYS` | `365` | срок хранения событий класса `metrics`, из которых строится проекция метрик COO |
| `BERRY_COO_ANALYSIS_INTERVAL_SECONDS` | `900` | интервал периодического анализа проектов |
| `BERRY_COO_BASELINE_DAYS` | `14` | число закрытых суток базового окна для правил аномалий |
| `BERRY_COO_MAX_LAG_EVENTS` | `100` | отставание проекции метрик, при котором находка помечается предварительной, а IMP не создаётся |
| `BERRY_COO_MIN_SAMPLES` | `10` | минимальная выборка наблюдений, без которой правило аномалии не срабатывает |
| `BERRY_COO_STUCK_TASK_SECONDS` | `86400` | отсутствие событий задачи, после которого она считается застрявшей |
| `BERRY_COO_STUCK_RUN_SECONDS` | `7200` | отсутствие событий прогона, после которого он считается застрявшим |
| `BERRY_COO_HUMAN_WAIT_FACTOR` | `2.0` | во сколько раз медианное ожидание человека должно превышать базовую медиану |
| `BERRY_COO_REWORK_DELTA` | `0.15` | прирост доли rework относительно базовой доли, при котором срабатывает правило |
| `BERRY_COO_COST_FACTOR` | `3.0` | во сколько раз стоимость задачи должна превышать базовую медиану |
| `BERRY_COO_FAILURE_SHARE` | `0.4` | доля одного кода отказа среди всех отказов окна для кластера отказов |
| `BERRY_COO_MAX_FINDINGS_PER_IMP` | `10` | предел числа находок в одном предложении улучшения |
| `BERRY_COO_IMP_TRIAGE_TIMEOUT_SECONDS` | `259200` | срок ожидания решения по IMP; по истечении фиксируется находка о задержке триажа, IMP не отклоняется |
| `BERRY_MASTER_KEY` | — | мастер-ключ шифрования ключей провайдеров (32 байта в hex или base64); в production обязателен |
| `BERRY_AGENT_PROVIDER_TIMEOUT_SECONDS` | `60` | таймаут ожидания ответа провайдера модели |
| `BERRY_AGENT_TURN_TIMEOUT_SECONDS` | `600` | предельная длительность хода |
| `BERRY_AGENT_COMPACTION_THRESHOLD` | `0.8` | доля окна контекста модели, после которой история сжимается в summary |
| `BERRY_AGENT_COMPACTION_KEEP_MESSAGES` | `6` | сколько последних сообщений остаётся без сжатия |
| `BERRY_AGENT_STREAM_RETENTION_HOURS` | `24` | срок хранения событий потока сессии |
| `BERRY_AGENT_MAX_CONCURRENT_TURNS` | `4` | сколько ходов воркер исполняет одновременно |
| `BERRY_AGENT_ALLOW_PRIVATE_PROVIDER_URLS` | `false` | разрешить base URL провайдера в приватной, loopback и link-local сети; вместе с этим для таких адресов допускается HTTP (локальные Ollama, vLLM, фиктивный провайдер). Публичные адреса остаются только HTTPS; в production настройка запрещена |
| `BERRY_AGENT_MAX_TOOL_ITERATIONS` | `20` | предельное число итераций хода с вызовами тулзов; превышение завершает ход отказом `tool_iteration_limit` |
| `BERRY_AGENT_APPROVAL_TIMEOUT_SECONDS` | `600` | сколько ход ждёт решения человека по опасному вызову тулза |
| `BERRY_AGENT_APPROVAL_POLL_SECONDS` | `1` | интервал опроса состояния подтверждения внутри хода |
| `BERRY_AGENT_SUBAGENT_MAX_ITERATIONS` | `10` | предельное число итераций хода саб-агента |
| `BERRY_TOOL_RESULT_MAX_BYTES` | `65536` | предел размера результата тулза, который попадает в контекст модели |
| `BERRY_SANDBOX_ROOT` | `.berry-sandbox` | каталог рабочих копий песочницы; в compose — `/var/lib/berry/sandbox` |
| `BERRY_SANDBOX_HOST_ROOT` | — | путь к каталогу песочниц на хосте, если воркер исполняется в контейнере и каталог смонтирован |
| `BERRY_SANDBOX_IMAGE` | `mcr.microsoft.com/playwright:v1.50.1-noble` | образ песочницы; в CI и интеграционных тестах — `alpine:3.20` |
| `BERRY_SANDBOX_MEMORY` | `1g` | лимит памяти контейнера песочницы |
| `BERRY_SANDBOX_CPUS` | `1` | лимит CPU контейнера песочницы |
| `BERRY_SANDBOX_PIDS_LIMIT` | `256` | лимит числа процессов в контейнере песочницы |
| `BERRY_SANDBOX_EXEC_TIMEOUT_SECONDS` | `120` | таймаут команды в песочнице |
| `BERRY_SANDBOX_OUTPUT_MAX_BYTES` | `65536` | предел объёма вывода команды в песочнице |
| `BERRY_SANDBOX_MCP_UID` | `65534` | uid, от которого в песочнице работает stdio-сервер MCP: он не совпадает с uid кода агента |
| `BERRY_SANDBOX_UID` | — | uid процесса кода агента в контейнере песочницы: без него берётся владелец каталога песочниц (в типовой развёртке — root); в production значение 0 запрещено; задаётся вместе с `BERRY_SANDBOX_GID` |
| `BERRY_SANDBOX_GID` | — | gid процесса кода агента в контейнере песочницы: без него берётся владелец каталога песочниц (в типовой развёртке — root); в production значение 0 запрещено; задаётся вместе с `BERRY_SANDBOX_UID` |
| `BERRY_SANDBOX_ORPHAN_HOURS` | `6` | возраст осиротевшей песочницы, после которого её убирает периодическая задача |
| `BERRY_SANDBOX_DOCKER_MODE` | `local_rootful` | режим запуска демона песочницы: `local_rootful`, `rootless`, `remote` или `proxy`; в production допустимы только `rootless` и `remote` |
| `BERRY_SANDBOX_DOCKER_HOST` | — | адрес демона песочницы: путь сокета или `tcp`-адрес; без него берётся адрес режима (в `rootless` — пользовательский сокет) |
| `BERRY_SANDBOX_DOCKER_CERT_PATH` | — | каталог сертификатов TLS демона: `ca.pem`, `cert.pem` и `key.pem`; в `remote` проверка сертификата обязательна |
| `BERRY_AGENT_MAX_CONCURRENT_WAITING_TURNS` | `16` | предел ходов, ожидающих решения человека: они не занимают слот активного пула |
| `BERRY_DOCKER_GID` | `0` | gid группы сокета Docker, которую получает воркер в compose: воркер не root, а контейнеры песочницы запускает через демон; Docker Desktop — `0`, Linux — gid группы `docker` (`stat -c '%g' /var/run/docker.sock`) |
| `BERRY_GIT_API_BASE_URL` | `https://api.github.com` | базовый адрес API git-провайдера (для GitHub Enterprise — свой адрес) |
| `BERRY_GIT_AUTHOR_NAME` | `berry-agent` | имя автора коммитов агента |
| `BERRY_GIT_AUTHOR_EMAIL` | `berry-agent@localhost` | почта автора коммитов агента |
| `BERRY_GIT_ALLOW_LOCAL_REPOS` | `false` | разрешить локальные репозитории (только вне production) |
| `BERRY_MCP_TIMEOUT_SECONDS` | `30` | таймаут вызова MCP-сервера |
| `BERRY_MCP_RESULT_MAX_BYTES` | `65536` | предел размера результата MCP-вызова |
| `BERRY_OFFICE_MAX_STEPS_PER_TASK` | `20` | предельное число шагов задачи; попытка создать шаг сверх лимита даёт ошибку `step_limit_reached` и переводит задачу в `blocked` |
| `BERRY_OFFICE_QUESTION_TIMEOUT_SECONDS` | `600` | сколько ход ждёт ответа человека на вопрос роли; действует минимум из настройки и дедлайна хода |
| `BERRY_OFFICE_QUESTION_POLL_SECONDS` | `1` | интервал опроса ответа на вопрос внутри хода |
| `BERRY_OFFICE_ACCEPTANCE_TIMEOUT_SECONDS` | `3600` | сколько ход ждёт решения по приёмке задачи; действует минимум из настройки и дедлайна хода |
| `BERRY_WORKFLOW_BUDGET_COST_USD` | `5` | бюджет прогона по стоимости; план может только снизить его |
| `BERRY_WORKFLOW_BUDGET_TOKENS` | `2000000` | бюджет прогона по токенам; план может только снизить его |
| `BERRY_WORKFLOW_MAX_ITERATIONS` | `50` | предельное число попыток прогона; достижение лимита завершает прогон кодом `iteration_limit_reached` |
| `BERRY_WORKFLOW_MAX_REWORK` | `5` | предельное число переходов по рёбрам `rework` и `human_reject`; достижение лимита завершает прогон кодом `rework_limit_reached` |
| `BERRY_WORKFLOW_MAX_NODES` | `20` | предельное число нод плана; превышение отклоняет план проблемой `plan_too_large` |
| `BERRY_WORKFLOW_NODE_TIMEOUT_SECONDS` | `1800` | срок попытки ноды; истечение завершает попытку кодом `node_timeout` |
| `BERRY_WORKFLOW_LEASE_SECONDS` | `60` | срок lease попытки ноды; истёкший lease означает потерю исполнителя (`executor_lost`) |
| `BERRY_WORKFLOW_HEARTBEAT_SECONDS` | `15` | интервал продления lease работающей попытки |
| `BERRY_WORKFLOW_MAX_ATTEMPTS` | `3` | предельное число попыток ноды по умолчанию; нода может задать меньше |
| `BERRY_WORKFLOW_BREAKER_THRESHOLD` | `3` | сколько одинаковых кодов отказа подряд открывают circuit breaker (`circuit_breaker_open`) |
| `BERRY_WORKFLOW_PLAN_APPROVAL_TIMEOUT_SECONDS` | `3600` | срок ожидания решения по новой версии плана; истечение переводит версию в `rejected` |
| `BERRY_SURFACE_ARTIFACT_MAX_BYTES` | `65536` | предел размера содержимого артефакта, который отдаёт поверхность артефактов; большее содержимое обрезается, а ответ сообщает полный размер и признак усечения |
| `BERRY_SURFACE_QUEUE_LIMIT` | `100` | сколько записей очереди человека (вопросы и подтверждения) отдаёт один ответ очереди |
| `BERRY_DB_COMMAND_TIMEOUT_SECONDS` | `30.0` | таймаут получения соединения и выполнения команды пула PostgreSQL (`sqlx`, секунды) |
| `BERRY_DB_STATEMENT_TIMEOUT_MS` | `30000` | защитный `statement_timeout` PostgreSQL на соединении (мс) |
| `BERRY_DB_LOCK_TIMEOUT_MS` | `5000` | защитный `lock_timeout` PostgreSQL (мс) |
| `BERRY_DB_IDLE_IN_TRANSACTION_TIMEOUT_MS` | `15000` | защитный `idle_in_transaction_session_timeout` PostgreSQL (мс) |
| `BERRY_DB_POOL_RECYCLE_SECONDS` | `1800` | время пересоздания соединений пула БД (секунды) |
| `BERRY_TRUSTED_PROXY_HOPS` | `1` | число доверенных обратных прокси при разборе `X-Forwarded-For` |
| `BERRY_LOGIN_IP_RATE_LIMIT_ATTEMPTS` | `20` | лимит попыток входа с одного IP в окне rate limit |
| `BERRY_LOGIN_USER_RATE_LIMIT_ATTEMPTS` | `10` | лимит попыток входа на одного пользователя до блокировки |
| `BERRY_PAT_MAX_TTL_SECONDS` | `31536000` | максимальный срок жизни personal access token (секунды, 1 год) |
| `BERRY_MASTER_KEYS` | — | набор мастер-ключей шифрования в формате `kid1:key1,kid2:key2` для бесшовной ротации секретов |
| `BERRY_WORKER_DEFAULT_CONCURRENCY` | `2` | число параллельных слотов очереди `default` в воркере |
| `BERRY_WORKER_WORKFLOW_CONCURRENCY` | `4` | число параллельных слотов очереди `workflow` в воркере |
| `BERRY_WORKER_JOB_RETENTION_DAYS` | `7` | срок хранения завершённых задач `jobs` до батчевой очистки (сутки) |
| `BERRY_WORKER_SHUTDOWN_TIMEOUT_SECONDS` | `30.0` | таймаут graceful drain воркера при `SIGTERM` (секунды) |
| `BERRY_AGENT_PROVIDER_CONNECT_TIMEOUT_SECONDS` | `10.0` | таймаут TCP/TLS-подключения к провайдеру модели (секунды) |
| `BERRY_AGENT_PROVIDER_WRITE_TIMEOUT_SECONDS` | `30.0` | таймаут отправки запроса провайдеру модели (секунды) |
| `BERRY_AGENT_PROVIDER_MAX_RETRIES` | `2` | число повторных попыток при временных сбоях провайдера модели |
| `BERRY_AGENT_STREAM_BATCH_MS` | `75` | окно батчинга токенов потока агента в БД и SSE (мс) |
| `BERRY_AGENT_SUBAGENT_TIMEOUT_SECONDS` | `180.0` | таймаут выполнения саб-агента (секунды) |
| `BERRY_SANDBOX_AGENT_BIN_DIR` | — | каталог статических бинарников `berry-sandbox-agent` (multi-arch) |
| `BERRY_SANDBOX_DISK_QUOTA_MB` | `4096` | лимит дискового пространства рабочей копии песочницы (МБ) |
| `BERRY_SANDBOX_TMPFS_SIZE_MB` | `256` | размер временной файловой системы `/tmp` в песочнице (МБ) |
| `BERRY_SANDBOX_NOFILE_LIMIT` | `1024` | ограничение `ulimit -n` открытых файловых дескрипторов в песочнице |
| `BERRY_SANDBOX_EGRESS_NETWORK` | `berry-egress-net` | `--internal` Docker-сеть контролируемого выхода через `egress-proxy` |
| `BERRY_SANDBOX_EGRESS_PROXY_URL` | — | URL `Berry Egress Proxy` для безопасного скачивания зависимостей из песочницы |
| `BERRY_EGRESS_PROXY_POLICY_SECRET` | — | выделенный HMAC-секрет аутентификации per-request политики доменов `Berry Egress Proxy` (также принимается псевдоним `BERRY_SANDBOX_EGRESS_PROXY_POLICY_SECRET`); обязателен в `production` при заданном `BERRY_SANDBOX_EGRESS_PROXY_URL` и при запуске `berry egress-proxy` |
| `BERRY_EGRESS_PROXY_REQUIRE_POLICY_AUTH` | `true` при заданном секрете | требовать валидную HMAC-политику `Proxy-Authorization` на каждом запросе к `egress-proxy`; в `production` отключение запрещено |
| `BERRY_GIT_MAX_BUNDLE_BYTES` | `268435456` | максимальный размер git bundle при передаче изменений из песочницы (256 МБ) |
| `BERRY_COO_WINDOW_DAYS` | `7` | скользящее окно анализа метрик COO по умолчанию (сутки) |
| `BERRY_COO_CYCLE_TIME_FACTOR` | `1.5` | коэффициент роста `cycle_time` к базовому окну для детекции деградации |
| `BERRY_COO_MIN_COST_FLOOR_USD` | `0.5` | минимальный порог стоимости задачи (USD), ниже которого всплеск не срабатывает |
| `BERRY_COO_ABS_MIN_SAMPLES` | `4` | минимальная выборка наблюдений для абсолютных правил первого уровня COO |
| `BERRY_COO_ABS_REWORK_SHARE` | `0.5` | абсолютный порог доли доработок (rework) без базового окна |
| `BERRY_COO_ABS_HUMAN_WAIT_SECONDS` | `14400` | абсолютный порог ожидания человека (секунды, 4 часа) |
| `BERRY_COO_ABS_TASK_COST_USD` | `5.0` | абсолютный порог стоимости задачи (USD) |
| `BERRY_COO_ABS_FAILURE_MIN_COUNT` | `3` | минимальное число отказов одного кода для абсолютной детекции кластера |
| `BERRY_COO_IMP_REJECTION_COOLDOWN_DAYS` | `14` | период охлаждения (сутки) после отклонения IMP с тем же `dedup_key` |
| `BERRY_COO_IMPACT_WINDOW_DAYS` | `7` | окно (сутки) оценки эффекта после закрытия результирующей задачи IMP |

Приоритет источников: переменные окружения выше `.env`; из двух файлов (`backend/.env` и `.env` в корне)
приоритет у корневого.

В production API и воркер не стартуют, если `BERRY_SESSION_COOKIE_SECURE=false`,
`BERRY_DATABASE_URL` использует пароль по умолчанию или не задан `BERRY_MASTER_KEY`:
конфигурация проверяется при запуске. Заданный мастер-ключ проверяется на формат в любом
окружении: 32 байта в hex или base64 (url-safe). В production также запрещены
`BERRY_GIT_ALLOW_LOCAL_REPOS=true` (адрес репозитория задаёт пользователь, а чтение с хоста
выполняет сервер), `BERRY_AGENT_ALLOW_PRIVATE_PROVIDER_URLS=true` (настройка открывает
доступ к приватным адресам, включая MCP-серверы проекта) и нулевые `BERRY_SANDBOX_UID`
или `BERRY_SANDBOX_GID`: код агента в песочнице не должен работать от root. В production пара
`BERRY_SANDBOX_UID` и `BERRY_SANDBOX_GID` обязательна: без неё uid кода агента берётся у
владельца каталога песочниц, а в контейнерном воркере это root. При заданном
`BERRY_SANDBOX_EGRESS_PROXY_URL` в production обязателен выделенный секрет
`BERRY_EGRESS_PROXY_POLICY_SECRET` (он же обязателен для сервиса `berry egress-proxy`, который
изолирован от `BERRY_MASTER_KEY` и работает с принудительным `BERRY_EGRESS_PROXY_REQUIRE_POLICY_AUTH=true`).

uid и gid кода агента в песочнице (`BERRY_SANDBOX_UID` и `BERRY_SANDBOX_GID`) задаются
вместе: если задана только одна настройка, конфигурация отклоняется при старте в любом
окружении. Иначе uid остался бы явным, а gid молча взялся бы у владельца каталога
песочниц.

В compose воркер монтирует сокет Docker и получает группу сокета через `BERRY_DOCKER_GID`.
Каталог песочниц перед стартом воркера готовит сервис `sandbox-init`: демон создаёт его от
root, а писать в него должен uid кода агента.

Образ воркера содержит `git` и CLI `docker` (пакет `docker-cli`): без них песочница и
git-тулзы недоступны — сокет без клиента контейнер не запускает.

Мастер-ключ шифрует ключи провайдеров моделей, MCP-секреты и git-токены: у каждого секрета
свой ключ данных (AES-256-GCM с контекстным AAD), зашифрованный активным мастер-ключом.
Бесшовная ротация мастер-ключей выполняется через `BERRY_MASTER_KEYS` и команду `berry crypto rewrap`
(генерация нового ключа — `berry crypto keygen`).

## Миграции

```bash
make migrate                              # применить встроенные SQL-миграции через `berry migrate`
cd backend && cargo run --bin berry -- migrate
python3 scripts/ai/check_migrations.py    # статическая проверка безопасности SQL-миграций
```

Миграции хранятся в `backend/sql_migrations/` (`0001_initial_schema.sql`, `0002_*.sql`, ...) и
применяются отдельным шагом до запуска API и воркеров (сервис `migrate` в Compose под
advisory lock). Схема эволюционирует по zero-downtime правилам expand/contract: разрушительные
и тяжёлые по блокировкам операции (`DROP COLUMN`, `RENAME COLUMN`, `SET NOT NULL` без
предварительного `CHECK ... NOT VALID` + `VALIDATE CONSTRAINT`, `CREATE INDEX` без `CONCURRENTLY`
на существующих непартиционированных таблицах) статически блокируются `scripts/ai/check_migrations.py`
(входит в `make check-ai`). Readiness проверяет, что версия схемы в `berry_schema_migrations`
(или совместимая legacy-ревизия `alembic_version`) совпадает с ожидаемой.

## Тесты

```bash
make test-unit           # быстрые Rust unit-тесты без БД (`cargo test --workspace --lib`)
make test-integration    # Postgres integration-тесты (нужен Postgres: make up или docker compose up -d postgres)
make e2e                 # браузерные тесты: сначала очищают данные dev-БД, затем Playwright
```

Первый запуск e2e требует браузер: `cd frontend && pnpm exec playwright install chromium`.

Сценарии чата агента и провайдеров работают на фиктивном провайдере из compose (`berry fake-provider`). Перед
прогоном нужны сервис `fake-provider` и `BERRY_MASTER_KEY` в корневом `.env`: без мастер-ключа API
не создаёт провайдеров и не отправляет сообщения. Адрес фиктивного провайдера для
сценариев задаёт `BERRY_E2E_FAKE_PROVIDER_URL` (по умолчанию `http://fake-provider:8001/v1` —
адрес внутри сети compose).
Сценарии идут последовательно против общей dev-БД и начинаются с пустой установки, поэтому
`make e2e` сначала вызывает `make e2e-reset`. В CI база чистая, сброс не нужен; локально его
можно выполнить и из Playwright: `BERRY_E2E_RESET_DB=1 pnpm test:e2e`.

Полный сценарий офиса «задача от CEO до приёмки» — отдельная браузерная спека
`frontend/e2e/office-scenario.spec.ts`. Она запускается поверх поднятого `make up` стека
(с `fake-provider`, `fake-git-host` и `fake-mcp`):

```bash
make up
make e2e-reset
cd frontend && pnpm exec playwright test e2e/office-scenario.spec.ts
```

Unit-тесты (`make test-unit`) полностью изолированы от PostgreSQL и запускаются за секунды.
Integration-тесты (`make test-integration`) выполняют `BERRY_RUN_INTEGRATION=1 cargo test -p berry-api --test postgres_integration -- --test-threads=1`
против PostgreSQL (по умолчанию `BERRY_DATABASE_URL`, локально `postgresql://berry:berry@localhost:5433/berry`
или выделенная тестовая БД `BERRY_TEST_DATABASE_URL`). Для отдельной тестовой БД передайте её адрес явно:

```bash
BERRY_DATABASE_URL=postgresql://berry:berry@localhost:5433/berry_test make test-integration
```

## Фиктивный провайдер и eval-набор

Фиктивный провайдер (`berry-fake-servers`, подкоманда `berry fake-provider`) — OpenAI-совместимый
сервер без ключей: e2e-сценарии, eval-набор и ручная проверка не зависят от внешнего API.

```bash
cd backend
cargo run --bin berry -- fake-provider --port 8001 --api-key fake-key
```

Сервер отвечает на `GET /v1/models` (проверка подключения) и `POST /v1/chat/completions`
(поток и обычный вызов). Текст детерминирован: одинаковый запрос даёт одинаковый ответ.
Отказы, задержки и вызов тулза задаются именем модели или меткой в последнем сообщении
пользователя; метка приоритетнее имени модели.

| Имя модели или метка | Поведение |
|---|---|
| `fake-gpt` | потоковый ответ из нескольких фрагментов |
| `fake-slow` | пауза 30 секунд перед ответом: ход остаётся активным, пока сценарий проверяет состояние шага |
| `fake-fail-auth`, `[fail:auth]` | 401: неверный ключ |
| `fake-fail-rate-limited`, `[fail:rate_limited]` | 429 |
| `fake-fail-unavailable`, `[fail:unavailable]` | 503 |
| `fake-fail-bad-request`, `[fail:bad_request]` | 400 |
| `fake-fail-context`, `[fail:context]` | 400 с `context_length_exceeded` |
| `fake-fail-protocol`, `[fail:protocol]` | кадр потока без JSON |
| `fake-fail-after-first-chunk`, `[fail:after_first_chunk]` | отказ после первого фрагмента |
| `fake-tool-call`, `[tool-call]` | вызов тулза вместо текста |
| `[delay:<секунды>]` | пауза перед ответом |
| `[chunks:<n>]` | число фрагментов потока |
| `[cached:<n>]` | кэшированные токены в usage |
| `[office:<имя>]` | готовый сценарий офисного тулза: `task_create`, `handoff`, `handoff_analyst`, `handoff_developer`, `handoff_tester`, `handoff_analyst_developer`, `handoff_developer_tester`, `developer_work`, `ask_human`, `request_acceptance`, `artifact_create`, `open_surface`, `open_surface_workflow`, `open_surface_artifact`, `open_surface_questions`, `open_surface_approvals`, `coo_imp_create`, `workflow_plan` и handoff с исходом `handoff_<отправитель>_<получатель>_<исход>` |
| `[office:<имя> {json}]` | тот же сценарий с переопределением аргументов |
| `fake-office-<сценарий>` | сценарий офисных тулзов по имени модели: ход шага задачи без меток в сообщении |

Сценарии `handoff_analyst`, `handoff_developer` и `handoff_tester` рассчитаны на отправителя
`team_lead`: payload соответствует контракту получателя.

Сценарии `open_surface_*` открывают поверхности проекта: `open_surface` — доску,
`open_surface_workflow` — граф воркфлоу задачи, `open_surface_artifact` — артефакт задачи,
`open_surface_questions` и `open_surface_approvals` — очереди человека. Идентификаторы задачи и
артефакта фиктивный провайдер не знает, поэтому они передаются переопределением в метке:
`[office:open_surface_workflow {"params": {"task_id": "<идентификатор>"}}]`. Поле `params`
переопределяется целиком, а очереди человека параметров не требуют. Неизвестная поверхность
остаётся отказом тулза: `invalid_surface` без события потока.

Сценарии прогона добавлены отдельно: `workflow_plan` и handoff с исходом
(`success`, `rework`, `failure`). Имена — `handoff_<отправитель>_<получатель>_<исход>`, например
`handoff_analyst_developer_success`: payload соответствует контракту получателя пары
«отправитель → получатель», а исход работы объявляет модель. В отличие от сценариев
`handoff_developer` и `handoff_tester` (отправитель `team_lead`) они рассчитаны на роли
исполнителей: `analyst`, `developer` и `tester`. Модели прогона:

| Имя модели | Сценарий |
|---|---|
| `fake-office-workflow-plan` | один вызов тулза `workflow_plan` с планом прогона (роль `team_lead`) |
| `fake-office-handoff-developer-success` | handoff получателю `developer`, исход `success` (отправитель `analyst`) |
| `fake-office-handoff-tester-success` | handoff получателю `tester`, исход `success` (отправитель `developer`) |
| `fake-office-handoff-developer-rework` | handoff получателю `developer`, исход `rework` (отправитель `tester`) |
| `fake-office-handoff-team-lead-success` | handoff получателю `team_lead`, исход `success` (отправитель `tester`) |

Сообщение шага задачи собирает офис, поэтому меток в нём нет. Ход без меток берёт сценарий по
имени модели: `fake-office-handoff-analyst`, `fake-office-handoff-developer`,
`fake-office-handoff-tester`, `fake-office-analyst-developer` (аналитик передаёт задачу
разработчику), `fake-office-developer-pr` (работа разработчика: запись файла, коммит, pull
request и передача тестировщику), `fake-office-ask-human`,
`fake-office-request-acceptance` и `fake-office-ask-then-accept` (вопрос человеку, затем
приёмка задачи в одном ходе). Модель с таким именем назначается на роль проекта, и шаг этой
роли идёт по сценарию.

Ключ авторизации задаётся `--api-key` (по умолчанию `fake-key`): без него сервер отвечает 401.
Адрес `http://127.0.0.1:8001/v1` приватный, поэтому для провайдера с таким base URL нужен
`BERRY_AGENT_ALLOW_PRIVATE_PROVIDER_URLS=true`.

Eval-набор проверяет инварианты рантайма на настоящем адаптере: текст сообщения равен
конкатенации фрагментов потока, токены и стоимость записаны, fallback до первого фрагмента,
отказ после первого фрагмента, исчерпанная цепочка, отмена, таймаут провайдера, сжатие
истории и отсутствие ключей в событиях.

Офисные сценарии набора идут по пути воркера: ассистент создаёт задачу и передаёт её роли
через handoff, ассистент открывает граф задачи по deep-link после планирования (планом здесь
служит созданная задача: сценарии движка воркфлоу идут отдельным набором) и очереди человека,
аналитик задаёт
вопрос человеку и продолжает ход после ответа, тестировщик запрашивает приёмку, а подтверждение
закрывает задачу и шаг.

Сценарии прогона проверяют движок workflow: план из шага руководителя команды запускает прогон
(analyst → developer → tester → приёмка), тестировщик возвращает задачу по ребру `rework`, а отказ
провайдера повторяет ноду и уводит прогон по ребру `failure`. В eval нет воркера: задачи движка
(`workflow.advance` и `workflow.node`) исполняет сам набор.

```bash
make eval        # фиктивный провайдер поднимается внутри прогона (`berry eval --provider fake`)
cd backend && cargo run --bin berry -- eval --provider fake --case stream_matches_message   # один сценарий
```

Нужны Postgres (`make up` или `docker compose up -d postgres`), применённые миграции и
`BERRY_MASTER_KEY`. Каждый сценарий создаёт свой workspace и удаляет его после прогона.
Код возврата 1, если хотя бы один сценарий не прошёл. В CI набор прогоняется на фиктивном
провайдере отдельным шагом.

Запуск на реальном провайдере:

```bash
cd backend
BERRY_EVAL_BASE_URL=https://api.example.com/v1 \
BERRY_EVAL_API_KEY=<ключ> \
BERRY_EVAL_MODEL=<идентификатор модели> \
cargo run --bin berry -- eval --provider real
```

| Переменная | Назначение |
|---|---|
| `BERRY_EVAL_BASE_URL` | base URL провайдера |
| `BERRY_EVAL_API_KEY` | ключ провайдера; в вывод прогона не попадает |
| `BERRY_EVAL_MODEL` | идентификатор модели |
| `BERRY_EVAL_PROVIDER_TYPE` | `openai_compatible` (по умолчанию) или `anthropic` |
| `BERRY_EVAL_FALLBACK_MODEL` | модель для сценариев с цепочкой; по умолчанию не задаётся |

Сценарии с управляемыми отказами зависят от фиктивного провайдера и на реальном API
пропускаются.

## Линтеры и типы

```bash
make lint      # проверка
make format    # автоисправление и форматирование
```

Backend: `cargo fmt --all -- --check` и `cargo clippy --workspace --all-targets -- -D warnings`. Frontend: eslint, prettier, tsc.

## Частые проблемы

- **Порт 5433 или 8000 занят.** Поменяйте левую часть маппинга портов в `deploy/compose.yaml` или задайте `BERRY_POSTGRES_PORT` / `BERRY_API_PORT`.
- **`pnpm install` падает с `ERR_PNPM_IGNORED_BUILDS`.** pnpm 12 требует явного разрешения build-скриптов:
  список разрешённых пакетов хранится в `frontend/pnpm-workspace.yaml` (`allowBuilds`).
- **Локальный `cargo` не найден в `PATH`.** Добавьте `~/.cargo/bin` в `PATH` (`export PATH="$HOME/.cargo/bin:$PATH"`). В Docker бинарники `berry` и `berry-sandbox-agent` собираются в `rust:1.88-slim-bookworm` с `--locked` (см. `backend/Dockerfile`).
- **Readiness отвечает 503 с `migrations: outdated`.** Примените миграции: `make migrate`.
- **Старые контейнеры мешают.** `make down` останавливает стек; `docker compose -f deploy/compose.yaml down -v`
  дополнительно удаляет данные Postgres.

## Дополнительные настройки окружения (`backend/crates/berry-core/src/config.rs`)

| Переменная окружения | По умолчанию | Назначение |
|---|---|---|
| `BERRY_DB_POOL_SIZE` | `10` | Базовый размер пула соединений PostgreSQL (`sqlx`) |
| `BERRY_DB_MAX_OVERFLOW` | `10` | Допустимое расширение пула соединений PostgreSQL (`sqlx`) |
| `BERRY_DB_ECHO` | `false` | Отладочный вывод SQL-запросов |
| `BERRY_SESSION_COOKIE_NAME` | `berry_session` | Имя `httpOnly` cookie пользовательской сессии |
| `BERRY_CSRF_COOKIE_NAME` | `berry_csrf` | Имя cookie CSRF-токена |
| `BERRY_SESSION_TTL_SECONDS` | `1209600` | Время жизни пользовательской сессии (14 суток) |
| `BERRY_LOGIN_RATE_LIMIT_ATTEMPTS` | `5` | Лимит неудачных попыток входа за окно |
| `BERRY_LOGIN_RATE_LIMIT_WINDOW_SECONDS` | `300` | Окно подсчёта попыток входа (с) |
| `BERRY_LOGIN_LOCKOUT_SECONDS` | `900` | Длительность блокировки входа при превышении порога (с) |
| `BERRY_INVITE_TTL_SECONDS` | `259200` | Срок действия приглашения в workspace (72 часа) |
| `BERRY_PAT_DEFAULT_TTL_SECONDS` | `7776000` | Срок действия PAT по умолчанию (90 суток) |
| `BERRY_WORKER_LEASE_SECONDS` | `60` | Время аренды (`lease`) фоновой задачи воркером (с) |
| `BERRY_WORKER_HEARTBEAT_SECONDS` | `15.0` | Интервал продления `heartbeat` активной задачи (с) |
| `BERRY_WORKER_RETRY_BACKOFF_SECONDS` | `5` | Базовая задержка перед повтором упавшей задачи (с) |
| `BERRY_OTEL_SERVICE_NAME` | `berry-api` | Имя сервиса в экспортируемых спанах OpenTelemetry |
| `BERRY_BACKUP_STATE_PATH` | не задано | Путь к файлу состояния последнего бэкапа для метрик `/metrics` |
