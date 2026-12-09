# Operations

Эксплуатация и наблюдаемость berry: логи, трассировка, метрики, health и readiness,
диагностика инцидентов, резервное копирование и пороги производительности.

## Состав стека

| Сервис | Роль | Порт на хосте |
|---|---|---|
| `postgres` | состояние, event log, очередь (`berry_app`/`berry_retention`) | 5433 |
| `migrate` | применение миграций отдельным шагом | — |
| `api` | REST + SSE, аутентификация, RBAC, разделённый реестр `/metrics` | 8000 |
| `worker` | фоновые задачи, проекции, агентный рантайм, `/metrics` на `9000` | — |
| `frontend` | production Nginx (`frontend/Dockerfile`, блокирует внешний `/metrics`) | 80/443 |
| `egress-proxy` | контролируемый egress песочниц в `--internal` сети | — |

В production стек запускается файлами `deploy/compose.base.yaml` + `deploy/compose.prod.yaml`
с профилем `--profile rootless` или `--profile remote`. Статус проверок бэкап/рестор
фиксируется в таблице `ops_backup_runs` и экспортируется в метрики Prometheus без чтения
файлов `0600` между контейнерами.

```bash
make up       # сборка и запуск; команда ждёт, пока сервисы станут healthy
make ps       # состояние сервисов
make logs     # логи всех сервисов
make down     # остановка
```

Миграции применяются сервисом `migrate` до запуска API и воркера. Вручную: `make migrate`.

## Health и readiness

| Эндпоинт | Успех | Неуспех |
|---|---|---|
| `GET /health/live` | 200 `{"status":"ok"}` | — |
| `GET /health/ready` | 200 `{"status":"ready","checks":{"database":"ok","migrations":"ok"},"revision":"..."}` | 503 `{"status":"not_ready","checks":{...}}` |

Readiness проверяет доступность БД (`SELECT 1`) и совпадение применённой ревизии Alembic с head.
При недоступной БД readiness отвечает 503, а liveness остаётся успешной. Пока readiness неуспешен,
трафик на API подавать нельзя.

```bash
curl -s localhost:8000/health/live
curl -s localhost:8000/health/ready
```

## Обратный прокси и источник запроса

Источник запроса (`source` в событиях входа и ключ rate limit) берётся из адреса соединения.
Заголовок `X-Forwarded-For` учитывается только при `BERRY_TRUST_PROXY_HEADERS=true`: включайте
его, только если API стоит за прокси, который переписывает заголовок и не пропускает клиентов
напрямую. Иначе любой клиент подменил бы источник и обошёл блокировку входа.

## Логи

- Формат: JSON (`BERRY_LOG_FORMAT=json`, по умолчанию) или `console` для локальной разработки.
- Уровень: `BERRY_LOG_LEVEL` (`INFO` по умолчанию).
- Каждая запись содержит: `timestamp` (UTC), `level`, `logger`, `event`, `correlation_id`,
  `workspace_id`, `actor_type`, `actor_id`, `trace_id` и поля конкретного события.
- Секреты (пароли, токены, ключи провайдеров, cookie, приватные ключи) маскируются до записи:
  и в вывод, и в буфер диагностики.

Пример записи:

```json
{"timestamp": "2026-12-04T20:15:54.789538Z", "level": "info", "logger": "app.api.middleware",
 "event": "http.request", "method": "POST", "path": "/api/workspaces/.../projects", "status": 201,
 "duration_ms": 12.4, "correlation_id": "0f2c...", "workspace_id": "9b1e...", "actor_type": "user",
 "actor_id": "5a7d...", "trace_id": "8f3a..."}
```

Поиск по correlation_id:

```bash
docker compose -f deploy/compose.yaml logs api | grep "<correlation_id>"
```

## Трассировка

- Инструментированы: HTTP-запросы (`FastAPIInstrumentor`), SQL-запросы (`SQLAlchemyInstrumentor`),
  внешние вызовы (`HTTPXClientInstrumentor`), фоновые задачи (спан `job <type>`).
- На каждый вызов модели создаётся span `model.call` внутри span задачи: атрибуты — тип
  провайдера, идентификатор модели, токены, стоимость и результат. Текст сообщений, ключи
  и идентификаторы пользователей в атрибуты не попадают.
- Переменные: `BERRY_OTEL_ENABLED`, `BERRY_OTEL_SERVICE_NAME`, `BERRY_OTEL_EXPORTER_OTLP_ENDPOINT`.
- Контекст трассировки передаётся в фоновую задачу через `jobs.traceparent`: span задачи —
  дочерний к span запроса, поэтому запрос и его задача видны в одном трейсе.
- Спаны складываются в буфер процесса (2000 последних) для диагностики.
- Нативная телеметрия FastAPI отключена намеренно: она несовместима с `opentelemetry-api 1.46`
  (вызов `_logs.get_logger` с позиционными аргументами) и дублировала бы явную инструментацию.

## Метрики

`GET /metrics` отдаёт метрики в формате Prometheus. Эндпоинт не аутентифицирован — публикуйте
его только во внутренней сети.

| Серия | Метки | Что показывает |
|---|---|---|
| `http_requests_total` | `method`, `path`, `status` | число запросов |
| `http_request_duration_seconds` | `method`, `path` | латентность запросов |
| `http_errors_total` | `method`, `path`, `status` | ответы 5xx |
| `background_jobs_total` | `type`, `result` | завершённые фоновые задачи (`success`, `retry`, `failure`, `dead_letter`) |
| `background_job_duration_seconds` | `type` | длительность фоновых задач |
| `worker_dead_letter_jobs_total` | `type` | задачи, переведённые в `dead_letter` после исчерпания попыток |
| `agent_model_calls_total` | `provider_type`, `model`, `result` | вызовы моделей (`success`, `error`) |
| `agent_model_call_duration_seconds` | `provider_type`, `model` | длительность вызова модели |
| `agent_tokens_total` | `provider_type`, `model`, `direction` | токены вызовов (`input`, `output`, `cached`) |
| `agent_cost_total` | `provider_type`, `model`, `currency` | стоимость вызовов моделей |
| `agent_turns_total` | `result` | завершённые ходы агента (`succeeded`, `failed`, `cancelled`) |
| `agent_turn_duration_seconds` | — | длительность хода агента |
| `agent_fallbacks_total` | `provider_type`, `model` | переходы на следующую модель цепочки |
| `agent_tool_calls_total` | `tool`, `kind`, `result` | вызовы тулзов агента (`success`, `error`) |
| `agent_tool_call_duration_seconds` | `tool`, `kind` | длительность вызова тулза |
| `office_approvals_total` | `kind`, `result` | решения по подтверждениям: вид `tool_call` или `task_acceptance`, результат `approved`, `denied`, `expired`, `cancelled` |
| `office_approval_wait_seconds` | `kind` | сколько ход ждал решения человека |
| `sandbox_runs_total` | `result` | запуски песочницы (`success`, `error`, `orphaned`) |
| `sandbox_run_duration_seconds` | — | длительность работы песочницы |
| `sandbox_exec_total` | `result` | команды в песочнице (`success`, `error`, `timeout`) |
| `sandbox_exec_duration_seconds` | — | длительность команды в песочнице |
| `mcp_calls_total` | `transport`, `result` | вызовы MCP-серверов (`http`, `stdio`) |
| `mcp_call_duration_seconds` | `transport` | длительность вызова MCP-сервера |
| `agent_subagents_total` | `result` | порождённые саб-агенты (`success`, `error`, `cancelled`) |
| `git_pull_requests_total` | `result` | открытые pull request'ы (`success`, `error`) |
| `office_tasks_total` | `result` | задачи офиса по результату (`done`, `cancelled`, `blocked`) |
| `office_task_steps_total` | `role`, `result` | шаги задач по роли и результату (`succeeded`, `failed`, `cancelled`) |
| `office_step_duration_seconds` | `role` | длительность шага задачи |
| `office_questions_total` | `result` | вопросы ролей человеку по результату (`answered`, `expired`, `cancelled`) |
| `office_question_wait_seconds` | — | сколько ход ждал ответа человека на вопрос |
| `office_artifacts_total` | `kind` | артефакты задач по виду (`spec`, `report`, `diff`, `pull_request`, `link`, `file`) |
| `workflow_runs_total` | `result` | прогоны планов по результату (`completed`, `failed`, `cancelled`) |
| `workflow_node_attempts_total` | `node_type`, `result` | попытки нод по типу и результату (`succeeded`, `failed`, `cancelled`) |
| `workflow_node_duration_seconds` | `node_type` | длительность попытки ноды |
| `workflow_rework_total` | `node_key` | переходы по рёбрам `rework` и `human_reject` |
| `workflow_budget_exhausted_total` | `reason` | остановки прогона из-за бюджета или лимита (`budget_exhausted`, `iteration_limit_reached`, `rework_limit_reached`, `circuit_breaker_open`) |
| `worker_active_turns` | — | активные ходы воркера: занятые слоты активного пула |
| `worker_waiting_turns` | — | ходы, ожидающие подтверждения, вопроса или приёмки |
| `worker_waiting_pool_saturated_total` | — | насыщения пула ожидания: ход остался в активном пуле |
| `worker_turn_wait_seconds` | `kind` | сколько ход ждал человека: `approval`, `question`, `acceptance` |
| `worker_job_pickup_delay_seconds` | `queue` | задержка взятия задачи воркером |
| `sandbox_daemon_reachable` | — | достижимость демона песочницы: 1 — доступен |
| `sandbox_daemon_info` | `mode` | режим запуска демона песочницы |
| `db_migrations_pending` | — | неприменённые ревизии миграций |
| `backup_last_success_timestamp_seconds` | — | время последнего успешного бэкапа |
| `backup_last_duration_seconds` | — | длительность последнего бэкапа |
| `restore_check_failures_total` | — | число неуспешных проверок восстановления (из файла состояния) |
| `restore_check_last_success_timestamp_seconds` | — | время последней успешной проверки восстановления |
| `coo_analyses_total` | `result` | анализы проектов по результату (`succeeded`, `failed`) |
| `coo_analyses_total` | `result` | анализы проектов по результату (`succeeded`, `reused`: анализ того же окна уже был) |
| `coo_findings_total` | `kind`, `severity` | находки правил детекции по виду и серьёзности |
| `coo_improvements_total` | `status` | предложения улучшения по статусу (`proposed`, `accepted`, `rejected`, `converted`) |
| `coo_improvement_decision_seconds` | — | время от создания предложения улучшения до решения человека |
| `coo_analysis_duration_seconds` | — | длительность анализа проекта |
| `surface_stream_events_total` | `type` | события, доставленные в поток поверхностей, по типу доменного события |
| `surface_queue_items_total` | `kind`, `result` | записи очередей человека, показанные по виду записи и результату показа |
| `process_cpu_seconds_total` | `mode` | CPU-время процесса |
| `process_resident_memory_bytes` | — | пиковая резидентная память |
| `process_open_fds` | — | открытые дескрипторы |

Метки метрик рантайма — только тип провайдера и идентификатор модели: кардинальность
ограничена, а текст сообщений, ключи провайдеров и идентификаторы пользователей в метрики
и спаны не попадают.

Метки метрик поверхностей — только тип доменного события и вид записи очереди: payload
события в метрики, логи и спаны не попадает, поэтому по счётчику видно доставку, но не
содержимое события.

Метки метрик тулзов ограничены: метка `tool` — имя встроенного тулза либо служебные значения
`mcp` и `subagent`. Имена MCP-серверов и их тулзов в метрики не попадают, иначе кардинальность
серий росла бы без границ, а имена серверов проекта стали бы наблюдаемыми снаружи. Метка
`kind` различает встроенные тулзы (`builtin`), привязки MCP (`mcp`) и саб-агентов
(`subagent`). Содержимое файлов, вывод команд, аргументы вызовов и секреты в метрики, логи
и спаны не попадают.

Попытка ноды движка пишет span `workflow.node`: в атрибутах только тип ноды, её ключ и номер
попытки. Содержимое плана, значения payload попыток, сообщения и промпты в метрики, логи и
спаны не попадают.

Анализ COO пишет span `coo.analysis`: в атрибутах только проект и источник запуска
(`periodic` или `manual`). Содержимое метрик, находок и тексты предложений улучшения в
метрики, логи и спаны не попадают.

Примеры запросов:

```promql
rate(http_requests_total{status=~"5.."}[5m])
histogram_quantile(0.95, sum by (le, path) (rate(http_request_duration_seconds_bucket[5m])))
rate(background_jobs_total{result="failure"}[15m])
rate(agent_model_calls_total{result="error"}[5m])
```

## Алерты Prometheus

Правила поставляются вместе с продуктом: `deploy/prometheus/alerts.yml` — правила,
`deploy/prometheus/prometheus.yml` — сбор метрик. Каждое правило ссылается на метрику,
которую приложение экспортирует; сверка правил с реестром метрик проверяется тестом
`backend/tests/unit/test_alert_rules.py`: неизвестная метрика — падение теста с названием
правила и метрики.

| Правило | Признак | Порог |
|---|---|---|
| `SandboxDaemonUnavailable` | демон песочницы недоступен | `sandbox_daemon_reachable == 0` дольше 5 минут |
| `WorkerWaitingPoolSaturated` | пул ожидания насыщен | рост `worker_waiting_pool_saturated_total` за 15 минут |
| `WorkerJobPickupDelayed` | задержка взятия задачи | p95 `worker_job_pickup_delay_seconds` выше 60 секунд дольше 10 минут |
| `ApiErrorRatioHigh` | доля ошибок API | больше 5% ответов 5xx дольше 10 минут |
| `DatabaseMigrationsBehind` | отставание миграций | `db_migrations_pending > 0` дольше 10 минут |
| `BackupStale` | устаревший бэкап | последний успешный бэкап старше 24 часов |
| `RestoreCheckFailed` | неуспешная проверка восстановления | рост `restore_check_failures_total` за час |

Запуск Prometheus рядом с сервисами compose:

```bash
docker run --rm -p 9090:9090 \
  -v "$(pwd)/deploy/prometheus/prometheus.yml:/etc/prometheus/prometheus.yml:ro" \
  -v "$(pwd)/deploy/prometheus/alerts.yml:/etc/prometheus/alerts.yml:ro" \
  prom/prometheus
```

Метрики API собираются с `api:8000/metrics`, метрики воркера — с `worker:9000/metrics`:
воркер отдаёт их отдельным адресом (`BERRY_WORKER_METRICS_PORT`, по умолчанию 9000).
Эндпоинт не аутентифицирован — публикуйте его только во внутренней сети.

## Нагрузочные критерии

Нагрузочный прогон офиса (`backend/scripts/load_test.py`) проверяет профиль очереди под
нагрузкой: задачи создаются, ходы исполняются, вопросы и подтверждения отвечаются.

| Критерий | Порог |
|---|---|
| Задержка взятия задачи, p95 | не более 2 секунд |
| Доля ошибок ходов | не более 1% |
| Ожидания человека | вопросы и подтверждения закрыты, висящих ожиданий нет |

```bash
cd backend && uv run python scripts/load_test.py --profile office
```

Невыполнение порога — код выхода 1: прогон красный, а не предупреждение в отчёте.

## Диагностика по correlation_id

```bash
curl -s -b cookies.txt localhost:8000/api/diagnostics/<correlation_id>
```

Ответ содержит `logs`, `trace_ids`, `spans` и `events` одного запроса. Доступно только
владельцам установки (роль `owner` хотя бы в одном workspace).

Ограничение: буферы логов (5000 записей) и спанов (2000) живут в процессе API. При нескольких
процессах и для длительного хранения используйте внешнюю систему логов и трейсов
(`BERRY_OTEL_EXPORTER_OTLP_ENDPOINT` и сбор JSON-логов).

## Фоновые задачи и гигиена Postgres

- Воркер: `python -m app.worker`; очередь в Postgres (`SELECT ... FOR UPDATE SKIP LOCKED`),
  уникальный per-process `worker_id` (`{hostname}-{pid}-{rand8}`, если `BERRY_WORKER_ID` не задан),
  lease `BERRY_WORKER_LEASE_SECONDS` (60 с), heartbeat `BERRY_WORKER_HEARTBEAT_SECONDS` (15 с),
  до `max_attempts` попыток с backoff (`BERRY_WORKER_RETRY_BACKOFF_SECONDS`). Интервал опроса —
  `BERRY_WORKER_POLL_INTERVAL_SECONDS` (0.5 с).
- Трёхфазное исполнение задачи:
  1. `claim` в короткой транзакции с условием `attempts < max_attempts` (просроченные задачи с
     `attempts >= max_attempts` переводятся в `dead_letter`, инкрементируется
     `worker_dead_letter_jobs_total{type}`, и вызывается dead-letter хук финализации осиротевших
     `agent_turns` / `node_executions`).
  2. Изолированное выполнение обработчика: при ошибке БД сессия гарантированно откатывается
     (`rollback()`), а внешний HTTP/Docker/MCP I/O (`providers:check`, `mcp-servers:check`,
     `mcp.discover`, `sandbox.cleanup`, `sandbox.daemon_check`) выполняется вне транзакций БД.
  3. Fenced-финализация в свежей транзакции строго `WHERE id = :id AND lease_owner = :worker_id AND status = 'running'`
     — устаревший воркер после перехвата lease не может перезаписать статус задачи.
- Защищённый `_heartbeat_loop` продлевает `lease_expires_at` в `jobs` и `agent_turns` и немедленно
  отменяет выполняемую задачу при потере lease или 3 подряд ошибках БД.
- Раздельные квоты очередей в одном процессе: `default` (`BERRY_WORKER_DEFAULT_CONCURRENCY`, по
  умолчанию 2), `workflow` (`BERRY_WORKER_WORKFLOW_CONCURRENCY`, по умолчанию 4) и `agent`
  (`BERRY_AGENT_MAX_CONCURRENT_TURNS`, по умолчанию 4). У каждой задачи свой lease и heartbeat,
  поэтому долгий вызов модели не блокирует проекции, удержание и планировщик.
- Координированный планировщик на таблице `periodic_schedules` (`FOR UPDATE SKIP LOCKED` +
  `singleton=true`): при нескольких репликах воркера каждый тик ставит не более одной задачи без
  дублей. Расписание включает: `projection.catch_up` (5 с), `workflow.recover` (30 с),
  `office.recover` / `sandbox.daemon_check` / `worker.migration_check` (60 с),
  `git.sync_pr_status` (5 мин), `coo.analyze` (`BERRY_COO_ANALYSIS_INTERVAL_SECONDS`, по умолчанию
  15 мин), `event_log.apply_retention` / `identity.cleanup_attempts` / `jobs.cleanup` /
  `agent.cleanup_stream` / `sandbox.cleanup` (1 ч), `events.ensure_partitions` (24 ч).
- `jobs.cleanup` батчево (до 500 строк за транзакцию) удаляет завершённые задачи (`done`, `failed`,
  `dead_letter`) старше `BERRY_WORKER_JOB_RETENTION_DAYS` (14 дней); внешний ключ
  `agent_turns.job_id` настроен как `ON DELETE SET NULL`.
- `coo.analyze` разбирает закрытые сутки проектов и записывает корзины метрик: повторный
  запуск для того же окна переиспользует существующий анализ, поэтому метрика `coo_analyses_total`
  помечает такой случай результатом `reused`.
- `office.recover` закрывает шаги задач, чей ход уже завершён или потерял исполнителя, а шаг
  остался активным: шаг переходит в итог по итогу хода, задача — в `blocked` с уведомлением
  участникам. Шаг с живым исполнителем, шаг без хода и шаг в итоговом состоянии не трогаются.
- `workflow.recover` возвращает прогон к жизни после падения воркера или потери сигнала:
  попытка с истёкшим lease переходит в `failed` с кодом `executor_lost`, попытка с истёкшим
  сроком ноды — с кодом `node_timeout`, попытка с завершённым ходом закрывается по итогу хода,
  прогон без активной попытки и без задачи `workflow.advance` снова получает эту задачу, а
  истёкшие вопросы и подтверждения нод без модели закрываются по сроку. Выбор ребра, ретраи и
  лимиты остаются за движком: периодическая задача только закрывает зависшие записи и
  доставляет сигнал, поэтому повторный прогон безопасен.
- `sandbox.cleanup` убирает песочницы, оставшиеся после падения воркера, вне транзакции БД:
  контейнеры с меткой `berry.sandbox=true` и рабочие копии записей, чей ход завершён или старше
  `BERRY_SANDBOX_ORPHAN_HOURS` (6 ч); открытые вызовы тулзов и запросы approval таких ходов
  переводятся в `cancelled`, ветка песочницы остаётся в зеркале репозитория.
- Падение воркера: просроченный lease освобождает задачу для повторного взятия (если
  `attempts < max_attempts`) либо переводит её в `dead_letter` с запуском хука очистки, события не
  теряются; проекции догоняют журнал. Ход, который исполнял упавший воркер, переходит в
  `failed` с кодом `worker_interrupted`, а уже полученный текст сохраняется как частичный
  ответ.
- Остановка (`SIGTERM`/`SIGINT`): все циклы (`default`, `workflow`, `agent`) прекращают брать
  новые задачи и дожидаются текущих не дольше `BERRY_WORKER_SHUTDOWN_TIMEOUT_SECONDS` (30 с),
  после чего оставшиеся задачи отменяются и возвращаются в очередь по истечении lease.
- Защитные таймауты и гигиена Postgres (`app/core/db.py`): `pool_recycle`
  (`BERRY_DB_POOL_RECYCLE_SECONDS`, 1800 с), `command_timeout`
  (`BERRY_DB_COMMAND_TIMEOUT_SECONDS`, 60 с), серверные `statement_timeout`
  (`BERRY_DB_STATEMENT_TIMEOUT_MS`, 30000 мс), `lock_timeout` (`BERRY_DB_LOCK_TIMEOUT_MS`,
  5000 мс) и `idle_in_transaction_session_timeout` (`BERRY_DB_IDLE_IN_TRANSACTION_TIMEOUT_MS`,
  30000 мс). Для HOT-обновлений `agent_sessions` и `personal_access_tokens` задан `fillfactor=80`,
  а индексы горячих путей (`jobs`, `agent_turns`, `tasks`, `notifications`, `approvals`,
  `questions`) создаются без блокировки записи через `CREATE INDEX CONCURRENTLY`.

## Политика удержания event log

- `BERRY_EVENT_RETENTION_DAYS` (90) — события класса `default`.
- `BERRY_AUDIT_RETENTION_DAYS` (365) — события класса `audit`.
- `BERRY_COO_EVENT_RETENTION_DAYS` (365) — события класса `metrics`: из них строится
  проекция метрик COO, поэтому срок у них свой, независимый от класса `default`.
- Перед удалением активные проекции снимают снапшоты; удаляются только события не выше
  минимального `base_seq` снапшотов, поэтому пересборка проекций не ломается.

Ручной запуск:

```bash
docker compose -f deploy/compose.yaml exec -T api python -c "
import asyncio
from app.core.db import session_scope
from app.events.retention import apply_retention

async def main() -> None:
    async with session_scope() as session:
        print(await apply_retention(session))

asyncio.run(main())
"
```

## API инструментов проекта (Phase 3)

Все маршруты Phase 3 живут под префиксом `/api/workspaces/{workspace_id}/projects/{project_id}`:

| Метод | Путь | Назначение |
|---|---|---|
| `GET` | `/api/workspaces/{workspace_id}/projects/{project_id}/tools` | каталог тулзов с эффективным режимом |
| `PUT` | `/api/workspaces/{workspace_id}/projects/{project_id}/tools/{tool_name}` | режим тулза в проекте |

| `GET` | `/api/workspaces/{workspace_id}/projects/{project_id}/repository` | настройки репозитория проекта |
| `PUT` | `/api/workspaces/{workspace_id}/projects/{project_id}/repository` | изменение настроек репозитория |
| `DELETE` | `/api/workspaces/{workspace_id}/projects/{project_id}/repository` | удаление настроек репозитория |
| `GET` | `/api/workspaces/{workspace_id}/projects/{project_id}/mcp-servers` | MCP-серверы проекта |
| `POST` | `/api/workspaces/{workspace_id}/projects/{project_id}/mcp-servers` | новый MCP-сервер |
| `PATCH` | `/api/workspaces/{workspace_id}/projects/{project_id}/mcp-servers/{id}` | изменение MCP-сервера |
| `DELETE` | `/api/workspaces/{workspace_id}/projects/{project_id}/mcp-servers/{id}` | удаление MCP-сервера |
| `POST` | `/api/workspaces/{workspace_id}/projects/{project_id}/mcp-servers/{id}/check` | проверка подключения |
| `GET` | `/api/workspaces/{workspace_id}/projects/{project_id}/agent-sessions/{session_id}/tool-calls` | вызовы тулзов сессии |
| `GET` | `/api/workspaces/{workspace_id}/projects/{project_id}/agent-sessions/{session_id}/sandbox` | последняя песочница сессии |
| `GET` | `/api/workspaces/{workspace_id}/projects/{project_id}/pull-requests` | открытые pull request'ы агента |

Права проверяются через policy-слой до доменной операции: чтение каталога тулзов, настроек
репозитория и списка MCP-серверов доступно всем ролям, изменение политики, изменение
настроек репозитория и управление MCP-серверами — только `owner` и `admin`. Изменяющие
запросы требуют CSRF-токен.

## Очередь подтверждений (Phase 4)

Подтверждение — единая сущность с видами `tool_call` и `task_acceptance`. Очередь общая для
workspace участника, а пути заданы без префикса workspace: workspace и проект подтверждения
берутся из его сессии.

| Метод | Путь | Назначение |
|---|---|---|
| `GET` | `/api/approvals` | очередь подтверждений: фильтры `status` (по умолчанию `pending`), `kind`, `project_id`, `limit` |
| `POST` | `/api/approvals/{approval_id}/decide` | решение по подтверждению любого вида: `decision` и `comment` |

Чтение очереди требует область токена `approvals:read`, решение — право `approval.decide`
(`owner` и `admin`); изменяющий запрос требует CSRF-токен. Чужой workspace и недоступный
проект не раскрываются: 404. Повторное решение и решение после истечения срока — 409.
Значения секретов (токен репозитория, заголовки и переменные MCP) API не возвращает ни одной
роли — только маску или имена. Подробности — в `docs/ACCESS.md`.

## Поток сессии агента

`GET /api/workspaces/{workspace_id}/projects/{project_id}/agent-sessions/{session_id}/stream`
отдаёт события хода по SSE: `turn_started`, `delta`, `turn_completed`, `turn_failed`,
`turn_cancelled`. Идентификатор кадра — `seq` события; клиент продолжает поток параметром
`after_seq` или заголовком `Last-Event-ID` и получает события без потерь и дублей.

- Право `agent_session.read` проверяется один раз при подключении, дальше поток читает
  события короткими сессиями и не удерживает соединение пула.
- При активном ходе поток опрашивает БД раз в 0.2 с, без хода — раз в секунду; раз в 15 с
  уходит комментарий keep-alive.
- События потока хранятся `BERRY_AGENT_STREAM_RETENTION_HOURS` (24 ч) и удаляются задачей
  `agent.cleanup_stream`. Сообщения сессии и итог хода при этом остаются.
- `agent_sessions.last_stream_seq` не уменьшается: если клиент переподключается с курсором,
  события до которого уже удалены, сервер отвечает 409 `stream_cursor_expired` — клиенту
  нужно перечитать историю сессии. Курсор `0` означает чтение с начала и устаревшим не
  считается.

## Обслуживание установки: только CLI и контейнеры

Операции обслуживания — бэкап, восстановление, обновление, проверка восстановления и
проверка готовности установки — выполняет оператор через CLI и контейнеры. Сетевого
интерфейса для них нет: в API нет ни одного маршрута бэкапа, восстановления или
обновления, и фаза не заводит новых прав, ролей и областей токенов.

| Операция | Команда | Где выполняется |
|---|---|---|
| Бэкап | `scripts/backup_restore.py backup` | на хосте или в контейнере с Postgres |
| Проверенное восстановление | `scripts/backup_restore.py restore` | на хосте |
| Проверка готовности установки | `scripts/verify_install.py` | на хосте |
| Проверка пути обновления | `scripts/upgrade_check.py` | на хосте |
| Миграции | `alembic upgrade head` | сервис `migrate` в compose |

Доступ к этим операциям даёт доступ к хосту и к контейнерам, а не роль в системе: прав на
операции обслуживания в `docs/ACCESS.md` нет. Это проверяется тестами
`backend/tests/unit/test_policy.py`, `backend/tests/unit/test_access_doc.py` и
`backend/tests/integration/test_api_security.py`.

## Поток поверхностей (Phase 6)

Поток поверхностей — существующий канал журнала событий `GET /api/events/stream`, а не
отдельный поток: он несёт доменные события, по которым поверхности интерфейса
перерисовываются.

| Метод | Путь | Назначение |
|---|---|---|
| `GET` | `/api/events/stream` | поток доменных событий журнала с сужением и resume |

Параметры: `workspace_id` (область событий), `project_id` (сужение до проекта),
`type` (список типов событий), `after_seq` (курсор). Заголовок `Last-Event-ID`
перекрывает `after_seq`. Курсор `0` читает журнал с начала; курсор за пределами
журнала тоже начинает чтение с начала, без ошибки.

- Право на поток — `events.read` с областью токена `events:read`; реестр поверхностей
  читается отдельно, правом `surface.read` (область `surfaces:read`).
- Право проверяется один раз при подключении, дальше поток читает события короткими
  сессиями и не удерживает соединение пула. Раз в 15 с уходит комментарий keep-alive.
- Сужение `project_id` отдаёт события проекта: проект указан в payload события либо
  событие относится к задаче проекта. События `notification.created` доставляются
  только своему получателю.
- Доставка измеряется метрикой `surface_stream_events_total{type}`; на каждое доставленное
  событие создаётся спан `surface.stream` с атрибутом типа события. Payload события в
  метрике, логах и спанах отсутствует.

```promql
rate(surface_stream_events_total[5m])
sum by (type) (rate(surface_stream_events_total[15m]))
```

## Метрики и предложения улучшения (Phase 7)

Слой COO отдаёт метрики проекта, находки правил детекции и предложения улучшения.

| Метод | Путь | Назначение |
|---|---|---|
| `GET` | `/api/projects/{project_id}/coo/metrics` | метрики проекта за окно закрытых суток: `days`, `metric_key`, `dimension` |
| `GET` | `/api/projects/{project_id}/coo/findings` | находки проекта: `kind`, `severity`, `status`, `limit`, `offset` |
| `POST` | `/api/projects/{project_id}/coo/analysis` | ручной запуск анализа проекта |
| `GET` | `/api/improvements` | предложения улучшения: `project_id`, `status`, `limit`, `offset` |
| `GET` | `/api/improvements/{imp_id}` | карточка предложения с доказательствами и находками |
| `POST` | `/api/improvements/{imp_id}/decision` | решение человека: `accepted` или `rejected`, комментарий |
| `POST` | `/api/improvements/{imp_id}/convert` | превращение принятого предложения в задачу доски |
| `GET` | `/api/tasks/{task_id}/improvements` | предложения задачи: исходное и созданное из него |

Права: чтение метрик и находок — `coo.read` (все роли), запуск анализа — `coo.run`
(`owner` и `admin`), чтение предложений — `imp.read` (все роли),
решение и превращение в задачу — `imp.triage` (`owner`, `admin` и `member`)
и `task.create`. Области токена: `coo:read`, `coo:write`, `imp:read`,
`imp:write`. Изменяющие запросы требуют CSRF-токен.

Чужой workspace и закрытый проект не раскрываются: 404. Список предложений без фильтра по
проекту ограничен видимыми участнику проектами. Ответ метрик помечается
`consistency: eventual` и содержит `lag_events` и `base_seq`,
если проекция отстаёт от журнала. Подробности — в `docs/COO.md`.

## Резервное копирование

Бэкап снимает процедура `backend/scripts/backup_restore.py`. Дамп делается в собственном
формате Postgres (`pg_dump -Fc`): файл создаётся с правами `0600`, каталог бэкапа — с
правами `0700`, целевой путь внутри репозитория запрещён (процедура завершается ненулевым
кодом и файл не создаётся).

```bash
# Дамп
cd backend && uv run python scripts/backup_restore.py backup --output /var/backups/berry/berry.dump
# Восстановление в чистую БД и сверка с исходной
cd backend && uv run python scripts/backup_restore.py restore \
  --backup /var/backups/berry/berry.dump \
  --source-database-url postgresql+asyncpg://berry:berry@localhost:5433/berry \
  --target-database-url postgresql+asyncpg://berry:berry@localhost:5433/berry_restore
```

Если утилит Postgres нет на хосте, указывается контейнер с сервером: `--pg-container berry-postgres-1`
или переменная `BERRY_PG_CONTAINER` — тогда утилиты выполняются через `docker exec`.

### Что попадает в бэкап

В дампе только база. Мастер-ключ шифрования секретов в дамп не входит: процедура ищет его
по байтам архива и по распакованному SQL и удаляет файл, если ключ найден. Значение ключа
в отчёт и в текст ошибки не попадает. Ключи провайдеров и токены репозиториев остаются в
дампе зашифрованными.

### Отдельное хранение мастер-ключа

Мастер-ключ хранится отдельно от бэкапа: в менеджере паролей или в хранилище секретов
хоста, файл с ключом — с правами `0600`, вне каталога бэкапов и вне репозитория. Копия
базы без ключа не даёт доступа к ключам провайдеров и токенам репозиториев.

### Порядок восстановления

1. Остановить запись: сервисы `api` и `worker`.
2. Восстановить дамп в чистую базу: `scripts/backup_restore.py restore` (процедура сама
   создаёт чистую базу, применяет к ней `alembic upgrade head` и сверяет счётчики
   состояния и контрольную сумму журнала событий с исходной базой).
3. Передать мастер-ключ в окружение: `BERRY_MASTER_KEY`. Без ключа секреты остаются
   зашифрованными, операция с ними завершается ошибкой `secret_decryption_failed`, а
   значение ключа в тексте ошибки не раскрывается.
4. Проверить готовность: `GET /health/ready` и `scripts/verify_install.py`.
5. Запустить запись и убедиться, что проекции догнали журнал.

### Регламент регулярной проверки восстановления

| Что | Как часто | Что делаем |
|---|---|---|
| Дамп | ежедневно | `scripts/backup_restore.py backup` в каталог вне репозитория |
| Проверка восстановления | не реже одного раза в месяц | `scripts/backup_restore.py restore` в чистую базу и сверка |
| Ротация копий | по политике оператора | старые дампы удаляются, актуальный и предыдущий хранятся |

Проверка восстановления идёт по расписанию cron или таймером systemd. Результат фиксируется
в метриках: `backup_last_success_timestamp_seconds` и `backup_last_duration_seconds` — после
успешного бэкапа, `restore_check_last_success_timestamp_seconds` — после успешной проверки
восстановления, `restore_check_failures_total` растёт при неудаче. Пропущенная проверка
поднимает алерт `BackupStale` (бэкап старше суток) или `RestoreCheckFailed` (рост счётчика
отказов).

Процедура выполняется отдельным процессом, поэтому метрики она не выставляет напрямую: она
пишет состояние в файл `BERRY_BACKUP_STATE_PATH`, а API и воркер читают его перед отдачей
`/metrics`. Без настройки метрики бэкапа остаются нулевыми, и алерты `BackupStale` и
`RestoreCheckFailed` не срабатывают никогда. В файле только числа: время последнего
успешного бэкапа, длительность операции, число отказов проверки восстановления и время
последней успешной проверки; файл создаётся с правами `0600`, секретов и путей в нём нет.
Каталог состояния должен быть доступен процедуре на запись, а API и воркеру — на чтение.

Перед деплоем делайте бэкап: миграции обратно совместимы (expand/contract), но состояние и
event log — единственный источник истины.

## Обновление установки и откат (Phase 8)

### Шаги CI-задания проверки апгрейда

Задание `upgrade-path` в `.github/workflows/ci.yml` повторяет путь «предыдущий релиз →
текущий» на снимке базы предыдущего релиза: состояние предыдущего релиза собирается его
миграциями и версионированной SQL-фикстурой `backend/tests/fixtures/previous_release/`,
затем применяются миграции текущего кода. Ключ шага в таблице — тот же, что в имени шага
CI-задания: расхождение ключей ломает сверку `tests/unit/test_upgrade_procedure.py`.

| Ключ шага | Что делаем |
|---|---|
| `previous-tag` | Найти предыдущий тег релиза. Без тега проверка пропускается с сообщением, а при подготовке релиза — падает |
| `skip` | Пропустить проверку с сообщением: предыдущего тега релиза нет |
| `release-required` | Упасть с ошибкой: предыдущего тега релиза нет, а сборка готовит релиз |
| `previous-state` | Собрать состояние предыдущего релиза: его миграции и версионированная SQL-фикстура |
| `upgrade-path` | Проверить путь обновления: статическая проверка миграций, `alembic upgrade head`, `alembic check`, сверка данных и полный e2e-сценарий на обновлённой базе |
| `report` | Сохранить отчёт проверки артефактом сборки |
| `scenario-log` | Сохранить журнал полного сценария артефактом сборки при падении |

Локально те же шаги выполняются одной командой:

```bash
cd backend && uv run python scripts/upgrade_check.py upgrade-path
```

Код возврата 1 означает расхождение: несовместимую миграцию, расхождение моделей и
миграций, потерю данных или упавший e2e-сценарий.

Полный e2e-сценарий запускается по требованию: `upgrade-path --require-e2e`. Его зовёт раннер
`backend/scripts/e2e_scenario.py`: он готовит владельца установки на обновлённой базе,
поднимает сервисы стека, которых нет, и прогоняет браузерный сценарий
`frontend/e2e/office-scenario.spec.ts`. Раннеру нужен Docker: код агента работает в
песочнице. Базу, миграции, зависимости фронтенда и браузер Playwright раннер готовит
сам, поэтому ручных шагов нет. Сборка требует сценарий всегда: задание `upgrade-path`
передаёт `--require-e2e` на каждой сборке с предыдущим тегом. Без требования шаг
сценария пропускается — так проверка апгрейда идёт без браузера.

### Порядок обновления оператора

| Шаг | Что делаем | Команда |
|---|---|---|
| `backup` | Сделать бэкап до обновления | `cd backend && uv run python scripts/backup_restore.py backup --output /var/backups/berry/berry.dump` |
| `current-version` | Проверить текущую версию и ревизию миграций: ревизия должна совпадать с релизом | `cd backend && uv run alembic current` |
| `stop-writes` | Остановить запись: API и воркеры | `docker compose -f deploy/compose.yaml stop api worker` |
| `apply-migrations` | Применить миграции отдельным шагом (тот же ключ `upgrade-path`, что и в CI) | `cd backend && uv run alembic upgrade head` |
| `start-services` | Запустить API и воркеров | `docker compose -f deploy/compose.yaml up -d api worker` |
| `readiness` | Проверить готовность сервисов и ревизию миграций | `GET /health/ready` и `cd backend && uv run alembic current` |
| `rollback` | Откат: восстановить базу из бэкапа и сверить данные со снимком до обновления | `cd backend && uv run python scripts/backup_restore.py restore` из раздела «Резервное копирование», затем сверка счётчиков состояния и журнала событий |

Откат выполняется восстановлением из бэкапа: миграции следуют expand/contract, поэтому
откат схемы командой `alembic downgrade` не отменяет уже записанные данные. Сверка после
восстановления — та же, что и в CI-задании: счётчики состояния и журнала событий должны
совпасть со снимком до обновления.

## Пороги производительности

| Что | Порог |
|---|---|
| Публикация событий | не менее 200 событий/с, p95 ≤ 50 мс |
| Чтение диапазона (1000 событий) | p95 ≤ 100 мс |
| Очередь: задержка взятия задачи | не более 2 с (порог применяется к p95) |
| Доля ошибок профиля офиса | не более 1 % |

Проверка:

```bash
cd backend && uv run python scripts/load_test.py --profile both
```

Скрипт — единая точка входа нагрузки. Профиль `journal` публикует события восемью
параллельными издателями и читает их диапазоном. Профиль `office` проводит параллельные
задачи через шаг роли с фиктивным провайдером, включая ожидание ответа человека и запрос
приёмки, и измеряет задержку взятия задачи из очереди и долю ошибок. Разгон — 2 минуты,
прогон — 10 минут (параметры `--warmup-seconds` и `--duration-seconds`). Скрипт печатает
измеренные значения, сравнивает их с порогами и удаляет свои события. Невыполнение порога —
код выхода 1 с перечнем расхождений. CI выполняет оба профиля и сохраняет отчёт артефактом
сборки (задание `load-test`).

## Ограничения, о которых стоит знать

- Поток SSE (`/api/events/stream`) работает через push-fanout (`EventFanout` поверх выделенного
  `LISTEN/NOTIFY`-соединения) и не удерживает соединение пула БД: чтение идёт короткими
  сессиями. Число одновременных подписчиков ограничено только памятью процесса. То же
  верно для потока сессии агента.
- Событие отказа в доступе публикуется отдельной транзакцией поверх lock-free MVCC-журнала
  (без глобальной advisory-блокировки). Правило для маршрутов остаётся прежним: `authorize`
  выполняется до любых мутаций и публикации доменных событий.
- Отзыв сессии участника публикуется глобальным событием без `workspace_id`: его видят
  суперадмины установки и субъект действия, участники workspace (включая viewer) — нет.
- CI сверяет модели и миграции (`alembic check`): расхождение ломает сборку.

## Типовые инциденты

| Симптом | Что проверить |
|---|---|
| `/health/ready` = 503 | `checks.database` (БД недоступна) или `checks.migrations` (отстала схема: `make migrate`) |
| Проекции отстают | `background_jobs_total{type="projection.catch_up"}`, логи воркера, `projection_checkpoints` |
| Песочницы не убираются | `background_jobs_total{type="sandbox.cleanup"}`, лог `sandbox.cleanup_job`, доступ воркера к Docker и каталогу песочниц |
| Много `identity.login_blocked` | перебор паролей: проверить источник, при необходимости усилить rate limit |
| Ошибки 5xx | `http_errors_total`, логи по `correlation_id`, `/api/diagnostics/<correlation_id>` |
| Очередь растёт / poison-pill | `background_jobs_total{result="retry"}`, `worker_dead_letter_jobs_total`, `last_error` в `jobs` (`status='dead_letter'`), состояние воркера |


## Типовые инциденты Phase 8

| Симптом | Что проверить | Что делать |
|---|---|---|
| Демон песочницы недоступен (`SandboxDaemonUnavailable`) | `sandbox_daemon_reachable`, `sandbox_daemon_info{mode}`, лог воркера `sandbox.daemon_check` | проверьте демон и режим доступа (`BERRY_SANDBOX_DOCKER_MODE`); до этого тулзы песочницы отвечают `sandbox_unavailable` |
| Пул ожидания насыщен (`WorkerWaitingPoolSaturated`) | `worker_waiting_pool_saturated_total`, `worker_waiting_turns`, `worker_turn_wait_seconds` | разберите очередь подтверждений; если люди отвечают долго, поднимите `BERRY_AGENT_MAX_CONCURRENT_WAITING_TURNS` |
| Бэкап отстал (`BackupStale`) | `backup_last_success_timestamp_seconds`, `backup_last_duration_seconds`, `restore_check_failures_total` | запустите бэкап вручную и проверьте восстановление в чистую базу; бэкап старше суток означает, что отката у установки нет |
| Апгрейд не удался (`DatabaseMigrationsBehind`) | `db_migrations_pending`, вывод `scripts/upgrade_check.py upgrade-path` | вернитесь на предыдущий релиз, сохранив состояние и event log, и разберитесь с миграциями до повторной попытки |
