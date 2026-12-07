# Operations

Эксплуатация и наблюдаемость berry: логи, трассировка, метрики, health и readiness,
диагностика инцидентов, резервное копирование и пороги производительности.

## Состав стека

| Сервис | Роль | Порт на хосте |
|---|---|---|
| `postgres` | состояние, event log, очередь | 5433 |
| `migrate` | применение миграций отдельным шагом | — |
| `api` | REST + SSE, аутентификация, RBAC | 8000 |
| `worker` | фоновые задачи и проекции | — |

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
| `background_jobs_total` | `type`, `result` | завершённые фоновые задачи (`success`, `retry`, `failure`) |
| `background_job_duration_seconds` | `type` | длительность фоновых задач |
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

## Диагностика по correlation_id

```bash
curl -s -b cookies.txt localhost:8000/api/diagnostics/<correlation_id>
```

Ответ содержит `logs`, `trace_ids`, `spans` и `events` одного запроса. Доступно только
владельцам установки (роль `owner` хотя бы в одном workspace).

Ограничение: буферы логов (5000 записей) и спанов (2000) живут в процессе API. При нескольких
процессах и для длительного хранения используйте внешнюю систему логов и трейсов
(`BERRY_OTEL_EXPORTER_OTLP_ENDPOINT` и сбор JSON-логов).

## Фоновые задачи

- Воркер: `python -m app.worker`; очередь в Postgres (`SELECT ... FOR UPDATE SKIP LOCKED`),
  lease 60 с, heartbeat 15 с, до 3 попыток с backoff. Интервал опроса —
  `BERRY_WORKER_POLL_INTERVAL_SECONDS` (0.5 с).
- Два цикла в одном процессе: очередь `default` обрабатывается последовательно, очередь
  `agent` — в ограниченном пуле задач asyncio по `BERRY_AGENT_MAX_CONCURRENT_TURNS` (4).
  У каждого хода свой lease и heartbeat, поэтому долгий вызов модели не задерживает ни
  другие ходы, ни проекции и удержание.
- Периодические задачи: `projection.catch_up` (каждые 5 с), `office.recover` (раз в минуту),
  `coo.analyze` (интервал `BERRY_COO_ANALYSIS_INTERVAL_SECONDS`, по умолчанию 15 минут),
  `event_log.apply_retention`, `agent.cleanup_stream` и `sandbox.cleanup` (раз в час).
- `coo.analyze` разбирает закрытые сутки проектов и записывает корзины метрик: повторный
  запуск для того же окна переиспользует существующий анализ, поэтому метрика `coo_analyses_total`
  помечает такой случай результатом `reused`.
- `office.recover` закрывает шаги задач, чей ход уже завершён или потерял исполнителя, а шаг
  остался активным: шаг переходит в итог по итогу хода, задача — в `blocked` с уведомлением
  участникам. Шаг с живым исполнителем, шаг без хода и шаг в итоговом состоянии не трогаются.
- `sandbox.cleanup` убирает песочницы, оставшиеся после падения воркера: контейнеры с меткой
  `berry.sandbox=true` и рабочие копии записей, чей ход завершён или старше
  `BERRY_SANDBOX_ORPHAN_HOURS` (6 ч); открытые вызовы тулзов и запросы approval таких ходов
  переводятся в `cancelled`, ветка песочницы остаётся в зеркале репозитория.
- Падение воркера: просроченный lease освобождает задачу для повторного взятия, события не
  теряются; проекции догоняют журнал. Ход, который исполнял упавший воркер, переходит в
  `failed` с кодом `worker_interrupted`, а уже полученный текст сохраняется как частичный
  ответ.
- Остановка: цикл `agent` дожидается ходов, которые уже выполняются; по истечении
  `BERRY_AGENT_TURN_TIMEOUT_SECONDS` оставшиеся отменяются, а их задачи вернутся в очередь
  после потери lease.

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

```bash
# Дамп
docker compose -f deploy/compose.yaml exec -T postgres pg_dump -U berry -d berry > backup.sql
# Восстановление в чистую БД
docker compose -f deploy/compose.yaml exec -T postgres createdb -U berry berry_restore
docker compose -f deploy/compose.yaml exec -T postgres psql -U berry -d berry_restore < backup.sql
```

Восстановление проверяется регулярно: после восстановления сверьте счётчики `events`, `users`,
`workspaces` и применённую ревизию миграций. Перед деплоем делайте бэкап: миграции обратно
совместимы (expand/contract), но состояние и event log — единственный источник истины.

## Пороги производительности

| Что | Порог |
|---|---|
| Публикация событий | не менее 200 событий/с, p95 ≤ 50 мс |
| Чтение диапазона (1000 событий) | p95 ≤ 100 мс |
| Очередь: задержка взятия задачи | не более 2 с |

Проверка:

```bash
cd backend && uv run python scripts/load_event_log.py
```

Скрипт публикует 800 событий восемью параллельными издателями, читает их диапазоном, печатает
пропускную способность и p95, сравнивает с порогами и удаляет свои события. Невыполнение порога —
код выхода 1.

## Ограничения, о которых стоит знать

- Поток SSE (`/api/events/stream`) не удерживает соединение пула БД: чтение идёт короткими
  сессиями. Число одновременных подписчиков ограничено только памятью процесса. То же
  верно для потока сессии агента.
- Событие отказа в доступе публикуется отдельной транзакцией с `lock_timeout = 2s`. Если
  маршрут опубликовал событие до проверки прав, аудит не дождётся блокировки журнала и
  запишет `audit.publish_failed` в лог. Правило для маршрутов: `authorize` до `publish`.
- Отзыв сессии участника публикуется глобальным событием без `workspace_id`: его видят
  владельцы установки и субъект действия, участники workspace (включая viewer) — нет.
- CI сверяет модели и миграции (`alembic check`): расхождение ломает сборку.

## Типовые инциденты

| Симптом | Что проверить |
|---|---|
| `/health/ready` = 503 | `checks.database` (БД недоступна) или `checks.migrations` (отстала схема: `make migrate`) |
| Проекции отстают | `background_jobs_total{type="projection.catch_up"}`, логи воркера, `projection_checkpoints` |
| Песочницы не убираются | `background_jobs_total{type="sandbox.cleanup"}`, лог `sandbox.cleanup_job`, доступ воркера к Docker и каталогу песочниц |
| Много `identity.login_blocked` | перебор паролей: проверить источник, при необходимости усилить rate limit |
| Ошибки 5xx | `http_errors_total`, логи по `correlation_id`, `/api/diagnostics/<correlation_id>` |
| Очередь растёт | `background_jobs_total{result="retry"}`, `last_error` в `jobs`, состояние воркера |
| `audit.publish_failed` в логах | маршрут опубликовал событие до проверки прав: перенесите `authorize` в начало обработчика |
