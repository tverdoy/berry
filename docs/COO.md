# Engineering Ops (COO) v2

Слой Engineering Ops / COO (`backend/crates/berry-coo/`): точная телеметрия разработки с первого дня на таблице фактов `coo_observations`, детерминированный монитор здоровья доски без LLM и диагностический ретроспективный агент с замкнутым циклом проверки эффекта внедрённых улучшений (IMP).

Нормативная спецификация: `openspec/changes/berry-v2-architecture/specs/engineering-ops/spec.md` (после архивации — `openspec/specs/engineering-ops/spec.md`), решение `D12`.

## Таблица фактов `coo_observations` и проекция

Проекция `coo_metrics` идемпотентно (`ON CONFLICT (event_seq, kind) DO NOTHING`) проецирует события классов `metrics` и `audit` в `coo_observations` (без текстов задач, вопросов и секретов):

| Метрика | Источники событий | Разрезы | Расчёт |
|---|---|---|---|
| `cycle_time` | `workflow.node_finished` (`active_duration_ms`) | `node_type`, `node_key`, `model_id` | точные `percentile_cont(0.5/0.9)`, секунды |
| `step_cycle_time` | `workflow.node_finished`, `task.step_finished` | `role_key`, `node_key` | точные `percentile_cont(0.5/0.9)`, секунды |
| `rework_rate` | `workflow.node_finished.outcome` (`rework`/`human_reject`) | проект, `role_key`, `node_key` | доля без учёта отмен (`cancelled`) |
| `human_wait` | `question.{answered,expired}`, `approval.{approved,denied,expired}` | `question`, `task_acceptance`, `plan_change` | точные `p50`/`p90`, включая истёкшие ожидания |
| `task_cost` | `workflow.run_finished`, `agent.usage_recorded` | задача, `model_id` | полная стоимость в USD без деления по полуночи и без удвоения при рестартах |
| `failure_reason` | `workflow.node_finished.error_code` (без `cancelled`) | `error_code`, `role_key`, `node_key` | каждый отказ ровно один раз; отмены идут отдельно в `run_cancelled` |

- Снапшот проекции хранит только водяной знак (`watermark_only: true`, `(last_txid, last_seq)`) без сериализации строк в JSONB (исключает OOM).
- Отставание `lag_events` считается строго по релевантным типам событий целевого `project_id` без шума чужих workspace. При `lag_events > BERRY_COO_MAX_LAG_EVENTS` ответ помечается `consistency: eventual`, а генерация новых IMP блокируется (`projection_lagged`).

## Детерминированный монитор здоровья доски без LLM

`GET /projects/{project_id}/coo/health` вычисляет операционные застревания на лету без запуска LLM и без одноразовых записей находок:
- **Застрявшие задачи** (`stalled_tasks`): активные задачи без реального прогресса дольше `BERRY_COO_STUCK_TASK_SECONDS` (`task.comment_added` и события `coo.*`/`imp.*` не сбрасывают таймер).
- **Застрявшие прогоны** (`stalled_runs`): только `ExecutionRun.status == 'running'` без прогресса дольше `BERRY_COO_STUCK_RUN_SECONDS`; статус `waiting_human` сознательно исключён.
- **Просроченный триаж IMP** (`stalled_imp_triage`): предложения в статусе `proposed` старше `BERRY_COO_IMP_TRIAGE_TIMEOUT_SECONDS` без автоматического отклонения.
- **Просроченные ожидания человека и lease** (`expired_human_waits`, `expired_leases`).

## Двухуровневая детекция аномалий

1. **Уровень 1 (с 1-го дня, абсолютные пороги):** кластеры ошибок (`BERRY_COO_ABS_FAILURE_MIN_COUNT` + `BERRY_COO_FAILURE_SHARE`), высокий rework (`BERRY_COO_ABS_REWORK_SHARE`), всплеск стоимости выше `BERRY_COO_ABS_TASK_COST_USD` и пола `BERRY_COO_MIN_COST_FLOOR_USD`, превышение SLA ожидания человека (`BERRY_COO_ABS_HUMAN_WAIT_SECONDS`).
2. **Уровень 2 (7д против 28д):** требует `>= BERRY_COO_MIN_SAMPLES` в **обоих** окнах, применяет множители `BERRY_COO_CYCLE_TIME_FACTOR` (1.5x), `BERRY_COO_HUMAN_WAIT_FACTOR` (2.0x), `BERRY_COO_COST_FACTOR` (3.0x) и долларовый пол.
3. Частичный уникальный индекс `uq_coo_findings_open WHERE status = 'open'` включает `dimension` (`error_code`/`role_key`/`node_type`), поэтому закрытая находка (`converted`/`dismissed`) не подавляет повторное возникновение аномалии.

## Диагностический агент и замкнутый цикл IMP

- Периодический `coo.analyze` ставит отдельные per-project задачи `coo.analyze_project` без глобальной блокировки.
- Статус `CooAnalysis` остаётся `running` до фактического завершения хода агента (`succeeded`/`failed`).
- Роль Engineering Ops получает 5 read-only диагностических тулзов (с редакцией секретов): `coo_query_metrics`, `coo_list_incident_samples`, `coo_list_improvements`, `coo_read_profile_config`, `coo_read_workflow_plan`.
- `imp_create` проверяет `analysis_id`, отставание проекции (`projection_lagged`) и `cooldown_until` по `dedup_key` (`imp_cooldown_active`).
- `decide_improvement` и `convert_improvement` работают атомарно под `SELECT ... FOR UPDATE`, отдают точные коды HTTP 409 (`imp_already_decided`, `imp_already_converted`, `imp_not_accepted`), сохраняют `problem` и `proposed_change` в созданной задаче, переводят связанные `CooFinding` в `converted`/`dismissed` и после закрытия задачи (`done`) проверяют эффект (`improved`, `no_change`, `regressed`, `insufficient_data`).

## API

- `GET /projects/{project_id}/coo/metrics` (`coo.read`, `coo:read`) — метрики за скользящее окно (`days`, `metric_key`, `dimension`, `role_key`, `node_key`, `model_id`, `error_code`).
- `GET /projects/{project_id}/coo/health` (`coo.read`, `coo:read`) — детерминированный монитор здоровья доски.
- `GET /projects/{project_id}/coo/findings` (`coo.read`, `coo:read`) — находки детекции с `dimension`.
- `POST /projects/{project_id}/coo/analysis` (`coo.run` — `owner`/`admin`, `coo:write`, CSRF) — ручной запуск анализа.
- `GET/POST /improvements*` (`imp.read`, `imp.triage` — `owner`/`admin`, `imp:read`/`imp:write`) — список, карточка с `category`/`proposed_change`/`impact_status`, триаж и конвертация.
