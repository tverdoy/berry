# Workflow Engine (v2)

Единый durable DAG-движок задач `backend/crates/berry-workflow/`: шаблоны плейбуков (`PlaybookTemplate`),
версионируемые планы (`WorkflowPlan`, `WorkflowVersion`), прогоны (`ExecutionRun`),
исполнения узлов (`NodeExecution`), граф-осознанный `handoff`, живые заметки `steering`,
бюджет, лимиты и единый цикл восстановления `execution.recover`.

Нормативные требования — в `openspec/specs/` и дельтах change `berry-v2-architecture`
(D1, D3, D12). Движок не вызывает LLM напрямую: модельные узлы исполняются через
`Agent Runtime v2` (`backend/crates/berry-agent/src/runtime.rs:execute_turn`), а безмодельные и
детерминированные узлы обрабатываются напрямую движком (`backend/crates/berry-workflow/src/engine.rs`)
и песочницей.

## Модели данных и границы

| Таблица / модель | Назначение |
|---|---|
| `playbook_templates` (`PlaybookTemplate`) | встроенные и проектные шаблоны DAG-плейбуков (`quick_fix`, `feature_delivery`, `parallel_fullstack`, `code_review`) |
| `workflow_plans` (`WorkflowPlan`) | план задачи (не более одного на задачу) |
| `workflow_versions` (`WorkflowVersion`) | неизменяемые версии определения графа (`active`, `pending_approval`, `superseded`, `rejected`, `expired`) |
| `execution_runs` (`ExecutionRun`) | прогон плана задачи с `version_id`, `playbook_slug`, `waiting_nodes_count`, `spent_cost_usd`, `spent_tokens`, `limits` |
| `node_executions` (`NodeExecution`) | единица исполнения узла DAG (`plan_version_id`, `visit_seq`, `retry_seq`, `fanout_group_id`, `parent_execution_id`, `git_branch`, `head_commit_sha`, lease, outcome) |
| `node_steering_notes` (`NodeSteeringNote`) | живые направляющие сообщения человека в активный узел (инъектируются между итерациями хода) |

У задачи не более одного активного `ExecutionRun` (`running` или `waiting_human`) — защита
в сервисе и частичным уникальным индексом. У плана не более одной `active` версии.

## Каталог типов узлов (8 типов)

Каталог определён в `backend/crates/berry-workflow/src/contracts.rs`:

| Тип | Ключевые поля | Поведение |
|---|---|---|
| `agent` | `role`, `instructions?`, `output_schema?` | создаёт `AgentSession(kind='role', node_execution_id=...)` и `AgentTurn`, исполняется в `execution.run_node` |
| `gate` | `checks` (`artifact_exists`, `artifact_count_min`) | детерминированная проверка артефактов без LLM и без lease |
| `command_gate` | `commands[]`, `timeout_seconds?` | прогон команд в песочнице без LLM; если `shell_exec = disabled` в политиках проекта — отказ `command_gate_forbidden`; при сбое сохраняет `report`-артефакт с усечённым и отредактированным выводом |
| `question` | `question`, `context?` | безмодельный узел: создаёт `Question(session_id=None, turn_id=None, node_execution_id=...)` и переводит узел в `waiting_human` |
| `human_approval` | `summary?` | безмодельный узел: создаёт `Approval(kind='task_acceptance', session_id=None, turn_id=None)` и переводит узел в `waiting_human` |
| `parallel_fanout` | `branches[]` | порождает параллельные узлы веток с общим `fanout_group_id` и изолированными git-ветками `berry/task-<id>/branch-<key>-<group>` |
| `join` | `mode` (`all_succeeded` \| `fail_fast`), `fanout_key?` | агрегирует ветки строго одного `fanout_group_id` с приоритетом `failure > rework > success`; в `fail_fast` немедленно отменяет соседние активные ветки, их ходы, вопросы и подтверждения |
| `merge` | `strategy?` | объединяет ветки `join` через `git merge-tree --write-tree` (без checkout рабочей копии); при чистом слиянии — `success` с новым SHA, при конфликте — `conflict` со списком конфликтующих файлов |

### Условия переходов (5 условий)

Рёбра плана поддерживают условия `success`, `rework`, `failure`, `human_reject` и `conflict`.
Из одного узла выходит не более одного ребра на каждое условие — маршрутизация полностью
детерминирована.

### Валидация плана и опциональность `human_approval`

Чистая валидация `backend/crates/berry-workflow/src/validation.rs` проверяет граф до сохранения и возвращает
структурированные ошибки с точными путями `loc` (например, `["nodes", 1, "role"]`,
`["edges", 0, "to_key"]`):

- наличие и уникальность ключей узлов, валидность профилей агентов из реестра проекта;
- корректность `parallel_fanout` / `join` / `merge` (минимум 2 ветки, существование узлов);
- отсутствие циклов без возвратного ребра (`rework`, `human_reject`, `conflict`);
- достижимость терминального завершения из каждого узла: **`human_approval` опционален** —
  плейбуки вроде `quick_fix` и `code_review` завершаются автоматически, когда терминальный
  узел без исходящего ребра `success` завершается с `outcome = "success"`;
- лимиты плана не превышают глобальные настройки (`limit_above_default`), число узлов ≤
  `BERRY_WORKFLOW_MAX_NODES`.

## Шаблоны плейбуков (`PlaybookTemplate`)

Встроенный стартовый набор (`backend/crates/berry-workflow/src/playbooks.rs`):

- **`quick_fix`**: `engineer` → `reviewer` → `human_approval` (с петлями `rework` и `human_reject`).
- **`feature_delivery`**: `planner` → `engineer` → `reviewer` → `qa_e2e` → `human_approval` (с петлями `rework` и `human_reject`).
- **`parallel_fullstack`**: `planner` → `parallel_fanout` (`backend`, `frontend`) → `join` (`fail_fast`) → `merge` (с ребром `conflict`) → `reviewer` → `human_approval`.
- **`code_review`**: `reviewer` → терминальное завершение без `human_approval`.

CRUD-маршруты плейбуков:

```
GET    /api/projects/{project_id}/playbooks        # право workflow.read
POST   /api/projects/{project_id}/playbooks        # право role.manage (owner/admin)
PUT    /api/projects/{project_id}/playbooks/{slug} # право role.manage
DELETE /api/projects/{project_id}/playbooks/{slug} # право role.manage
```

## Горячая замена плана (`plan_change`)

Сохранение новой версии во время активного прогона создаёт `WorkflowVersion(status='pending_approval')`
и `Approval(kind='plan_change')`.

- Перед одобрением и при сохранении выполняется `validate_plan_change()`: если новая версия
  удаляет или несовместимо меняет тип/роль уже активного узла (`queued`/`running`/`waiting_human`),
  возвращается `409` с кодом `plan_change_conflicts_with_active_nodes`.
- При `approve` в одной транзакции под `FOR UPDATE` прежняя версия переходит в `superseded`,
  новая — в `active`, `ExecutionRun.version_id` атомарно обновляется, и публикуется
  `workflow.plan_version_activated`.
- При истечении срока подтверждения (в `POST /approvals/{id}/decide` или в `execution.recover`)
  версия переходит в статус **`expired`** (а не `rejected`) с публикацией `workflow.version_expired`.

## Задачи воркера и единый цикл восстановления

| Задача | Очередь | Назначение |
|---|---|---|
| `execution.tick` | `workflow` | продвижение DAG под `FOR UPDATE` на `ExecutionRun`: финализация, ретраи, `fanout`/`join`, выбор рёбер, пересчёт статуса прогона и задачи |
| `execution.run_node` | `agent` | исполнение модельного `agent`, `command_gate` или `merge` под lease и heartbeat; любое неперехваченное исключение переводится в `failed` с постановкой `execution.tick` |
| `execution.cancel_run` | `workflow` | отмена активных узлов, ходов, ожиданий и самого прогона |
| `execution.recover` | `default` | периодический цикл раз в 30 секунд: истёкшие lease (`executor_lost`) и дедлайны (`node_timeout`), завершённые ходы, просроченные `Question`/`Approval`/`plan_change` → `expired`, утерянные тики |

> Для плавного обновления на старых очередях сохранены алиасы обработчиков `workflow.advance`,
> `workflow.node`, `workflow.cancel_run` и `workflow.recover`.

Статус прогона и задачи пересчитывается детерминированно (`recompute_run_and_task_status`)
по всем активным узлам (включая параллельные ветки): `waiting_nodes_count` отражает число
узлов в `waiting_human`; если есть открытая `task_acceptance`, задача получает
`awaiting_acceptance`, иначе при любом ожидании человека — `blocked_on_human`, иначе `in_progress`.

## Визиты, ретраи, бюджет и лимиты

- **Разделение `visit_seq` и `retry_seq`**: повторный вход в узел по ребру `rework`/`human_reject`
  увеличивает `visit_seq` (с `retry_seq = 0`), а транзиентный ретрай после сбоя увеличивает
  `retry_seq` внутри того же `visit_seq`. Повторный rework после `parallel_fanout` создаёт
  новый `fanout_group_id`, полностью изолируя новый цикл от старых веток.
- **Атомарный учёт расхода**: при каждой записи `AgentUsage` зарегистрированный в
  `backend/crates/berry-bin/src/wiring.rs` хук атомарно инкрементирует `ExecutionRun.spent_cost_usd` и `spent_tokens`.
- **Точная проверка `rework_limit_reached`**: лимит `max_rework` срабатывает **только** при
  переходе по возвратному ребру (`rework`, `human_reject`, `conflict`); если `rework_count == max_rework`
  и узел завершился `success`, переход `success` разрешён.
- **Проверка `max_iterations` и `circuit_breaker` на ретраях**: лимит итераций, бюджет и
  circuit breaker проверяются на каждом создании `NodeExecution`, включая транзиентные ретраи,
  и оцениваются до `no_route`, чтобы истинная причина сбоя не маскировалась.
- **Снятие потолков бюджета (`PUT /api/tasks/{task_id}/workflow/budget`)**: передача `null`
  или превышение глобального потолка настройки разрешены только `owner`/`admin`; попытка
  `member` снять потолок возвращает `403`.

## Граф-осознанный `handoff` и live `steering`

### Handoff (`backend/crates/berry-workflow/src/tools.rs`)

- **Динамическая схема `ToolSpec`**: строится из активного `WorkflowVersion` текущего узла —
  `outcome.enum` содержит только допустимые исходы узла, а при наличии `node.output_schema`
  JSON-схема поля `details` инъектируется напрямую в параметры тулза.
- **Универсальный конверт**: `{outcome, summary, artifacts, git_ref, details}`. Поле
  `to_role` необязательно и не требуется для переходов в безролевые узлы (`command_gate`,
  `human_approval`, `question`, `join`, `merge`) и терминальные узлы.
- **Защита от повторного вызова**: строка `NodeExecution` блокируется `FOR UPDATE`; второй
  вызов `handoff` в том же узле возвращает `handoff_already_done`, не перезаписывая исход.
- **Валидация `output_schema`**: через `jsonschema` Draft 2020-12 с возвратом `invalid_handoff_payload`
  и точными путями `loc` каждого проблемного поля.

### Live `steering` (`backend/crates/berry-workflow/src/steering.rs`)

Участник может отправить направляющее сообщение в активный модельный узел без отмены прогона:

```
POST /api/tasks/{task_id}/workflow/steering   # право workflow.write + CSRF
{ "content": "Используй кеш Redis вместо локального dict", "node_execution_id": "<optional>" }

GET  /api/tasks/{task_id}/workflow/steering   # право workflow.read
```

Заметка сохраняется в `node_steering_notes`, публикует событие `workflow.steering_sent`
(только метаданные и `content_length`) и доставляется через хук `pop_steering_notes`
(`backend/crates/berry-agent/src/tool_contract.rs`) в `Agent Runtime v2` перед следующей итерацией
LLM с отметкой `delivered_at`.

## Основные маршруты workflow

```
GET  /api/tasks/{task_id}/workflow
POST /api/tasks/{task_id}/workflow/versions
GET  /api/tasks/{task_id}/workflow/run
POST /api/tasks/{task_id}/workflow/restart
PUT  /api/tasks/{task_id}/workflow/budget
GET  /api/tasks/{task_id}/workflow/steering
POST /api/tasks/{task_id}/workflow/steering
```

События движка: `workflow.plan_created`, `workflow.version_created`, `workflow.version_approved`,
`workflow.version_rejected`, `workflow.version_expired`, `workflow.plan_version_activated`,
`workflow.run_started`, `workflow.run_finished`, `workflow.run_cancelled`,
`workflow.node_started`, `workflow.node_finished`, `workflow.steering_sent`,
`workflow.budget_changed`, `workflow.budget_exhausted`, `workflow.limits_reached`.
В журнал, метрики и спаны попадают только идентификаторы, статусы, коды, счётчики и суммы.
