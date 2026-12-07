# Event log

Append-only журнал доменных событий — источник истины для аудита, проекций интерфейса,
метрик COO и восстановления состояния после сбоев. Требования — в
`openspec/specs/event-log/spec.md` (после архивации change), решение — D3 в `design.md`.

## Схема события

Таблица `events`.

| Поле | Тип | Обязательность | Назначение |
|---|---|---|---|
| `id` | uuid | да | идентификатор записи |
| `seq` | bigint identity | да | монотонный порядковый номер публикации |
| `occurred_at` | timestamptz | да | время публикации в UTC |
| `workspace_id` | uuid | да, кроме глобальных типов доступа | граница tenancy |
| `actor_type` | text | да | `user`, `agent` или `system` |
| `actor_id` | text | нет | идентификатор субъекта |
| `type` | text | да | тип события `<domain>.<action>` |
| `schema_version` | int | да | версия схемы payload |
| `correlation_id` | text | да | связь с запросом, логами и трейсом |
| `idempotency_key` | text | да | ключ идемпотентности операции |
| `retention_class` | text | да | `default`, `audit` или `metrics` |
| `payload` | jsonb | да | валидный JSON по схеме типа |
| `created_at` | timestamptz | да | время вставки строки |

Индексы: уникальный `(workspace_id, idempotency_key)` с `NULLS NOT DISTINCT`,
`(workspace_id, seq)`, `(workspace_id, type, seq)`, `occurred_at`, `correlation_id`,
`(retention_class, occurred_at)` и выражение
`(payload->>'entity_type', payload->>'entity_id', seq)` для истории сущности.

## Правила публикации

1. **Реестр типов.** Тип и версия схемы регистрируются в `app/events/registry.py`
   (`EventDefinition`: модель payload, версия, правило workspace, класс хранения).
   Незарегистрированный тип или неизвестная версия отклоняются.
2. **Валидация payload.** Payload проверяется pydantic-моделью типа. Невалидный payload
   отклоняет публикацию целиком — частичное событие в журнал не попадает.
3. **Одна транзакция.** `publish(session, ...)` вставляет событие в транзакции вызывающего:
   откат доменной операции откатывает и событие.
4. **Идемпотентность.** Повторная публикация с тем же `(workspace_id, idempotency_key)`
   не создаёт запись и возвращает первую запись с её идентификатором. Если payload повтора
   отличается, результат помечается `payload_mismatch` — это сигнал об ошибке вызывающего.
5. **Субъект и корреляция.** `actor` и `correlation_id` берутся из контекста выполнения
   (`app/core/context.py`). Публикация вне контекста отклоняется.
6. **Секреты.** Payload проходит через `app/core/redaction.py` до вставки: пароли, токены,
   ключи провайдеров и приватные ключи маскируются.
7. **Порядок.** `seq` назначается под `pg_advisory_xact_lock`, поэтому порядок `seq` совпадает
   с порядком коммитов. Это даёт точную гарантию «без потерь и дублей» для подписки.
8. **Публикация — последняя операция.** Обработчик делает доменную операцию, затем публикует
   событие: так окно удержания блокировки минимально.

Пример:

```python
async with session_scope() as session:
    project = Project(id=uuid.uuid4(), workspace_id=workspace_id, name=name)
    session.add(project)
    await session.flush()
    await publish(
        session,
        event_type="office.project_created",
        payload={"entity_type": "project", "entity_id": str(project.id), "name": name},
        idempotency_key=f"project:{project.id}:created",
        workspace_id=workspace_id,
    )
```

## Типы событий

Источник истины по типам — реестр: `registered_types()` и `global_types()`.
Правила именования и эволюции:

- тип называется `<domain>.<action>`;
- изменение payload существующего типа — это новая `schema_version`; история не переписывается;
- для событий сущности payload содержит `entity_type` и `entity_id`;
- `workspace_scope: "optional"` разрешает публикацию без workspace. Таких типов фиксированный
  список — глобальные типы доступа: вход, выход, неудачная попытка входа, отзыв сессии,
  выпуск и отзыв personal access token;
- `retention_class: "audit"` — события аудита доступа, срок хранения не меньше 365 дней.

### Актуальные типы Phase 1

| Тип | Класс хранения | Workspace | Описание |
|---|---|---|---|
| `identity.login_succeeded` | `audit` | optional | Успешный вход |
| `identity.login_failed` | `audit` | optional | Неудачная попытка входа |
| `identity.login_blocked` | `audit` | optional | Временная блокировка попыток входа |
| `identity.logout` | `audit` | optional | Выход пользователя |
| `identity.session_revoked` | `audit` | optional | Отзыв сессии |
| `identity.token_issued` | `audit` | optional | Выпуск personal access token |
| `identity.token_revoked` | `audit` | optional | Отзыв personal access token |
| `identity.access_denied` | `audit` | optional | Отказ в доступе |
| `identity.bootstrap_completed` | `audit` | required | Создание первого пользователя установки |
| `identity.invite_issued` | `audit` | required | Выпуск приглашения |
| `identity.invite_revoked` | `audit` | required | Отзыв приглашения |
| `identity.invite_accepted` | `audit` | required | Принятие приглашения |
| `identity.role_changed` | `audit` | required | Изменение роли участника |
| `identity.membership_removed` | `audit` | required | Удаление участника из workspace |
| `workspace.created` | `default` | required | Создание workspace |
| `workspace.updated` | `default` | required | Изменение workspace |
| `workspace.deleted` | `default` | required | Удаление workspace |
| `project.created` | `default` | required | Создание проекта |
| `project.updated` | `default` | required | Изменение проекта |
| `project.deleted` | `default` | required | Удаление проекта |

Таблица соответствует реестру `app/identity/events.py`; расхождение ловит тест
`tests/unit/test_event_log_doc.py`.

### Актуальные типы Phase 2

| Тип | Класс хранения | Workspace | Описание |
|---|---|---|---|
| `provider.created` | `audit` | required | Создание провайдера моделей |
| `provider.updated` | `audit` | required | Изменение провайдера моделей |
| `provider.deleted` | `audit` | required | Удаление провайдера моделей |
| `provider.model_created` | `audit` | required | Добавление модели провайдера |
| `provider.model_updated` | `audit` | required | Изменение модели провайдера |
| `provider.model_deleted` | `audit` | required | Удаление модели провайдера |
| `model.assignment_updated` | `audit` | required | Изменение назначения моделей |
| `agent.session_created` | `default` | required | Создание сессии агента |
| `agent.session_archived` | `default` | required | Архивирование сессии агента |
| `agent.message_added` | `default` | required | Добавление сообщения в сессию агента |
| `agent.turn_started` | `default` | required | Начало хода агента |
| `agent.turn_completed` | `default` | required | Успешное завершение хода агента |
| `agent.turn_failed` | `default` | required | Отказ хода агента |
| `agent.turn_cancelled` | `default` | required | Отмена хода агента |
| `agent.context_compacted` | `default` | required | Сжатие истории сессии в summary |
| `agent.usage_recorded` | `default` | required | Учёт токенов и стоимости вызова модели |

Таблица соответствует реестру `app/agent/events.py`; вместе с типами Phase 1 её проверяет
тот же тест `tests/unit/test_event_log_doc.py`.

События провайдеров и назначений не содержат значение ключа: в журнал попадают только
идентификаторы, названия, адрес, флаги и перечень изменённых полей. Событие назначения с
областью `role` содержит `role_key` — идентификатор роли, а не секрет.

События рантайма не содержат текст сообщений и название сессии: в журнал попадают
идентификаторы, роль, порядковый номер, модель, токены, стоимость, код причины и длина
текста. Текст сообщений остаётся состоянием в `agent_messages`, а не записью журнала.

### Актуальные типы Phase 3

| Тип | Класс хранения | Workspace | Описание |
|---|---|---|---|
| `tool.call_started` | `default` | required | Начало вызова тулза |
| `tool.call_completed` | `default` | required | Завершение вызова тулза |
| `tool.policy_updated` | `audit` | required | Изменение политики тулзов проекта |
| `sandbox.run_started` | `default` | required | Запуск песочницы хода |
| `sandbox.run_stopped` | `default` | required | Остановка песочницы хода |
| `sandbox.run_failed` | `default` | required | Отказ песочницы хода |
| `repository.configured` | `audit` | required | Настройка репозитория проекта |
| `repository.updated` | `audit` | required | Изменение репозитория проекта |
| `repository.removed` | `audit` | required | Удаление репозитория проекта |
| `git.pull_request_opened` | `audit` | required | Открытие pull request |
| `mcp.server_created` | `audit` | required | Создание MCP-сервера проекта |
| `mcp.server_updated` | `audit` | required | Изменение MCP-сервера проекта |
| `mcp.server_deleted` | `audit` | required | Удаление MCP-сервера проекта |
| `subagent.started` | `default` | required | Запуск саб-агента |
| `subagent.completed` | `default` | required | Завершение саб-агента |

Таблица соответствует реестру `app/tools/events.py`; её проверяет тест
`tests/unit/test_event_log_doc.py`.

#### Payload типов Phase 3

Все поля payload Phase 3 — идентификаторы, имена, статусы, длительности, длины и коды
причин. Аргументы и результаты вызовов, текст задания саб-агента, значения токенов
репозитория, заголовков и переменных окружения MCP в журнал не попадают: они лежат в
таблицах состояния (`agent_tool_calls`, `approvals`, `project_repositories`,
`mcp_servers`) или в зашифрованном виде.

| Тип | Поля payload |
|---|---|
| `tool.call_started` | `entity_type` (`tool_call`), `entity_id`, `session_id`, `turn_id`, `name`, `kind`, `iteration`, `position` |
| `tool.call_completed` | `entity_type`, `entity_id`, `session_id`, `turn_id`, `name`, `kind`, `status`, `duration_ms`, `result_length`, `error_code` |
| `tool.policy_updated` | `entity_type` (`project_tool_policy`), `entity_id`, `project_id`, `tool_name`, `mode`, `previous_mode` |
| `sandbox.run_started` (v1) | `entity_type` (`sandbox_run`), `entity_id`, `session_id`, `turn_id`, `image`, `branch` |
| `sandbox.run_started` (v2) | `entity_type` (`sandbox_run`), `entity_id`, `session_id`, `turn_id`, `image`, `branch`, `docker_mode` |
| `sandbox.run_stopped` | `entity_type`, `entity_id`, `session_id`, `turn_id`, `status`, `duration_ms`, `reason` |
| `sandbox.run_failed` | `entity_type`, `entity_id`, `session_id`, `turn_id`, `error_code` |
| `repository.configured` | `entity_type` (`project_repository`), `entity_id`, `project_id`, `provider`, `url`, `default_branch` |
| `repository.updated` | `entity_type`, `entity_id`, `project_id`, `provider`, `url`, `default_branch`, `changed_fields` |
| `repository.removed` | `entity_type`, `entity_id`, `project_id` |
| `git.pull_request_opened` | `entity_type` (`pull_request`), `entity_id`, `project_id`, `session_id`, `turn_id`, `provider`, `repository`, `number`, `url`, `title_length`, `head_branch`, `base_branch` |
| `mcp.server_created`, `mcp.server_updated` | `entity_type` (`mcp_server`), `entity_id`, `project_id`, `name`, `transport`, `enabled`, `requires_approval`, `timeout_seconds`, `changed_fields` |
| `mcp.server_deleted` | `entity_type`, `entity_id`, `project_id`, `name` |
| `subagent.started` | `entity_type` (`agent_session`), `entity_id`, `session_id`, `turn_id`, `task_length` |
| `subagent.completed` | `entity_type`, `entity_id`, `session_id`, `turn_id`, `status`, `duration_ms`, `result_length`, `error_code` |

#### Ключи идемпотентности типов Phase 3

Ключ идемпотентности строится по идентификатору операции, поэтому повторная публикация
того же состояния не создаёт вторую запись. Операции, которые могут повторяться для одной
сущности (изменение политики тулзов, репозитория и MCP-сервера), содержат уникальный
идентификатор изменения `{change_id}` (uuid4): без него второе изменение той же сущности
совпало бы с первым ключом, и журнал потерял бы последующие изменения.

| Операция | Ключ идемпотентности |
|---|---|
| Начало и завершение вызова тулза | `tool_call:{tool_call_id}:started`, `tool_call:{tool_call_id}:completed` |
| Изменение политики тулзов | `tool_policy:{policy_id}:updated:{change_id}` |
| Запуск, остановка и отказ песочницы | `sandbox_run:{sandbox_run_id}:started`, `sandbox_run:{sandbox_run_id}:stopped`, `sandbox_run:{sandbox_run_id}:failed` |
| Настройка, изменение и удаление репозитория | `repository:{repository_id}:configured`, `repository:{repository_id}:updated:{change_id}`, `repository:{repository_id}:removed` |
| Открытие pull request | `pull_request:{pull_request_id}:opened` |
| Создание, изменение и удаление MCP-сервера | `mcp_server:{server_id}:created`, `mcp_server:{server_id}:updated:{change_id}`, `mcp_server:{server_id}:deleted` |
| Запуск и завершение саб-агента | `subagent:{subagent_session_id}:started`, `subagent:{subagent_session_id}:completed` |

### Версии схемы событий Phase 8

Изменение payload существующего типа — это новая `schema_version`: прежняя версия остаётся
зарегистрированной, а ранее опубликованные события не переписываются.

| Тип | Версия | Изменение |
|---|---|---|
| `sandbox.run_started` | 2 | добавлено поле `docker_mode` — режим запуска демона песочницы |

`sandbox.run_started` версии 2 публикуется для новых запусков песочницы. Версия 1 остаётся
в журнале без поля `docker_mode` и читается как записанная: по версии схемы выбирается модель
payload. В событие попадает только имя режима (`local_rootful`, `rootless`, `remote`, `proxy`) —
адрес демона с учётными данными в журнал не пишется.

### Актуальные типы Phase 4

| Тип | Класс хранения | Workspace | Описание |
|---|---|---|---|
| `task.created` | `default` | required | Создание задачи проекта |
| `task.status_changed` | `default` | required | Переход статуса задачи |
| `task.comment_added` | `default` | required | Комментарий к задаче |
| `task.cancelled` | `default` | required | Отмена задачи человеком |
| `task.step_started` | `default` | required | Запуск шага задачи |
| `task.step_finished` | `default` | required | Завершение шага задачи |
| `task.step_resumed` | `default` | required | Возврат шага в работу после ожидания человека |
| `task.step_status_changed` | `default` | required | Смена статуса активного шага: старт хода и ожидание человека |
| `handoff.created` | `default` | required | Передача задачи другой роли |
| `question.asked` | `default` | required | Вопрос роли человеку |
| `question.answered` | `default` | required | Ответ человека на вопрос роли |
| `question.expired` | `default` | required | Истечение срока ожидания ответа |
| `question.cancelled` | `default` | required | Отмена вопроса |
| `approval.requested` | `audit` | required | Запрос подтверждения |
| `approval.approved` | `audit` | required | Подтверждение |
| `approval.denied` | `audit` | required | Отклонение |
| `approval.expired` | `audit` | required | Истечение срока ожидания подтверждения |
| `approval.cancelled` | `audit` | required | Отмена подтверждения |
| `artifact.created` | `default` | required | Создание артефакта задачи |
| `notification.created` | `default` | required | Уведомление участнику |

Таблица соответствует реестру `app/office/events.py`; вместе с типами Phase 1–3 её проверяет
тест `tests/unit/test_event_log_doc.py`.

Подтверждения вызовов тулзов, приёмка задач и смена версии плана — одна семья
`approval.*`: вид подтверждения (`kind`: `tool_call`, `task_acceptance` или `plan_change`)
обязателен, а `tool_call_id` и `tool_name` у приёмки и смены версии отсутствуют. У
подтверждения версии плана публикуются `run_id` и `plan_version_id`, а сессии и хода может
не быть: его может создать человек. Проект подтверждения выводится из сессии или задачи.
Типы `tool.approval_*` больше не публикуются.

#### Payload типов Phase 4

Модели payload офиса запрещают лишние поля, поэтому публикация с текстом отклоняется целиком.
В журнал попадают идентификаторы, статусы, роли, сроки, длительности и длины.

| Тип | Поля payload |
|---|---|
| `task.created` | `entity_type` (`task`), `entity_id`, `workspace_id`, `project_id`, `status`, `created_by`, `title_length` |
| `task.status_changed` | `entity_type`, `entity_id`, `workspace_id`, `project_id`, `previous_status`, `status`, `current_role` |
| `task.comment_added` | `entity_type` (`task_comment`), `entity_id`, `workspace_id`, `project_id`, `task_id`, `author_id`, `content_length` |
| `task.cancelled` | `entity_type`, `entity_id`, `workspace_id`, `project_id`, `previous_status`, `status`, `cancelled_by` |
| `task.step_started` | `entity_type` (`task_step`), `entity_id`, `workspace_id`, `project_id`, `task_id`, `seq`, `role_key`, `from_role`, `source` |
| `task.step_finished` | `entity_type`, `entity_id`, `workspace_id`, `project_id`, `task_id`, `seq`, `role_key`, `status`, `error_code`, `duration_ms` |
| `task.step_resumed` | `entity_type` (`task_step`), `entity_id`, `workspace_id`, `project_id`, `task_id`, `seq`, `role_key`, `previous_status`, `status` |
| `task.step_status_changed` | `entity_type` (`task_step`), `entity_id`, `workspace_id`, `project_id`, `task_id`, `seq`, `role_key`, `previous_status`, `status`, `reason` |
| `handoff.created` | `entity_type` (`handoff`), `entity_id`, `workspace_id`, `project_id`, `task_id`, `from_step_id`, `to_step_id`, `from_role`, `to_role`, `payload_size` |
| `question.asked` | `entity_type` (`question`), `entity_id`, `workspace_id`, `project_id`, `task_id`, `step_id`, `session_id`, `turn_id`, `status`, `expires_at` |
| `question.answered` | `entity_type`, `entity_id`, `workspace_id`, `project_id`, `task_id`, `step_id`, `session_id`, `turn_id`, `status`, `answered_by`, `answer_length` |
| `question.expired`, `question.cancelled` | `entity_type`, `entity_id`, `workspace_id`, `project_id`, `task_id`, `step_id`, `session_id`, `turn_id`, `status` |
| `approval.requested` | `entity_type` (`approval`), `entity_id`, `kind`, `workspace_id`, `project_id`, `session_id`, `turn_id`, `tool_call_id`, `tool_name`, `task_id`, `step_id`, `run_id`, `plan_version_id`, `status`, `expires_at` |
| `approval.approved`, `approval.denied`, `approval.expired`, `approval.cancelled` | `entity_type`, `entity_id`, `kind`, `workspace_id`, `project_id`, `session_id`, `turn_id`, `tool_call_id`, `tool_name`, `task_id`, `step_id`, `run_id`, `plan_version_id`, `status`, `decided_by`, `comment_length` |
| `artifact.created` | `entity_type` (`artifact`), `entity_id`, `workspace_id`, `task_id`, `step_id`, `kind`, `content_length` |
| `notification.created` | `entity_type` (`notification`), `entity_id`, `workspace_id`, `user_id`, `kind`, `task_id`, `question_id`, `approval_id`, `imp_id` |

Тексты названия и описания задачи, комментария, вопроса, ответа, описание результата приёмки,
значения payload handoff и содержимое артефактов в журнал не попадают: вместо них публикуются
длины и размеры (`title_length`, `content_length`, `answer_length`, `comment_length`,
`payload_size`).

#### Ключи идемпотентности типов Phase 4

| Операция | Ключ идемпотентности |
|---|---|
| Запрос подтверждения и его решение | `approval:{approval_id}:requested`, `approval:{approval_id}:approved`, `approval:{approval_id}:denied`, `approval:{approval_id}:expired`, `approval:{approval_id}:cancelled` |

Ключи остальных операций офиса задаются вместе с сервисами задач, шагов, handoff, вопросов,
артефактов и уведомлений и описываются здесь по мере их появления.

### Актуальные типы Phase 5

| Тип | Класс хранения | Workspace | Описание |
|---|---|---|---|
| `workflow.plan_created` | `default` | required | Создание плана задачи |
| `workflow.version_created` | `default` | required | Создание версии плана |
| `workflow.version_approved` | `audit` | required | Подтверждение новой версии плана человеком |
| `workflow.version_rejected` | `audit` | required | Отклонение новой версии плана человеком |
| `workflow.run_started` | `default` | required | Запуск прогона плана |
| `workflow.run_finished` | `default` | required | Завершение прогона |
| `workflow.run_cancelled` | `default` | required | Отмена прогона |
| `workflow.attempt_started` | `default` | required | Создание попытки ноды |
| `workflow.attempt_finished` | `default` | required | Завершение попытки ноды |
| `workflow.budget_changed` | `audit` | required | Изменение бюджета прогона человеком |
| `workflow.budget_exhausted` | `default` | required | Исчерпание бюджета прогона |
| `workflow.limits_reached` | `default` | required | Достижение лимита итераций или rework |

Таблица соответствует реестру `app/workflow/events.py`; вместе с типами Phase 1–4 её проверяет
тест `tests/unit/test_event_log_doc.py`.

#### Payload типов Phase 5

Модели payload движка запрещают лишние поля, поэтому публикация с содержимым отклоняется
целиком. В журнал попадают идентификаторы, статусы, коды, счётчики и суммы.

| Тип | Поля payload |
|---|---|
| `workflow.plan_created` | `entity_type` (`workflow_plan`), `entity_id`, `workspace_id`, `project_id`, `task_id` |
| `workflow.version_created` | `entity_type` (`workflow_version`), `entity_id`, `workspace_id`, `project_id`, `task_id`, `plan_id`, `version`, `status`, `node_count`, `edge_count`, `created_by_step_id`, `created_by_user_id`, `approval_id` |
| `workflow.version_approved`, `workflow.version_rejected` | `entity_type`, `entity_id`, `workspace_id`, `project_id`, `task_id`, `plan_id`, `version`, `status`, `approval_id`, `decided_by`, `previous_version_id` |
| `workflow.run_started` | `entity_type` (`workflow_run`), `entity_id`, `workspace_id`, `project_id`, `task_id`, `run_id`, `plan_id`, `version_id`, `status`, `start_node_key`, `limits` |
| `workflow.run_finished` | `entity_type`, `entity_id`, `workspace_id`, `project_id`, `task_id`, `run_id`, `plan_id`, `version_id`, `status`, `error_code`, `iterations`, `rework_count`, `spent_cost_usd`, `spent_tokens` |
| `workflow.run_cancelled` | `entity_type`, `entity_id`, `workspace_id`, `project_id`, `task_id`, `run_id`, `plan_id`, `version_id`, `status`, `cancelled_by`, `iterations`, `rework_count` |
| `workflow.attempt_started` | `entity_type` (`node_attempt`), `entity_id`, `workspace_id`, `project_id`, `task_id`, `run_id`, `node_key`, `node_type`, `role_key`, `attempt_number`, `status`, `payload_size` |
| `workflow.attempt_finished` | `entity_type`, `entity_id`, `workspace_id`, `project_id`, `task_id`, `run_id`, `node_key`, `node_type`, `attempt_number`, `status`, `outcome`, `error_code`, `duration_ms`, `payload_size` |
| `workflow.budget_changed` | `entity_type` (`workflow_run`), `entity_id`, `workspace_id`, `project_id`, `task_id`, `previous_limits`, `limits`, `spent_cost_usd`, `spent_tokens`, `changed_by` |
| `workflow.budget_exhausted` | `entity_type`, `entity_id`, `workspace_id`, `project_id`, `task_id`, `reason`, `spent_cost_usd`, `spent_tokens`, `limits` |
| `workflow.limits_reached` | `entity_type`, `entity_id`, `workspace_id`, `project_id`, `task_id`, `reason`, `iterations`, `rework_count`, `limits` |

Содержимое нод плана, значения payload попыток и описания изменений плана в журнал не попадают:
вместо них публикуются размеры (`node_count`, `edge_count`, `payload_size`).

### Актуальные типы Phase 7

| Тип | Класс хранения | Workspace | Описание |
|---|---|---|---|
| `coo.analysis_started` | `default` | required | Запуск анализа проекта |
| `coo.analysis_finished` | `metrics` | required | Завершение анализа проекта |
| `coo.finding_detected` | `default` | required | Находка правила детекции |
| `imp.created` | `default` | required | Предложение улучшения создано |
| `imp.decided` | `audit` | required | Решение человека по предложению улучшения |
| `imp.converted` | `audit` | required | Предложение улучшения превращено в задачу |

Таблица соответствует реестру `app/coo/events.py`; вместе с типами Phase 1–5 её проверяет
тест `tests/unit/test_event_log_doc.py`.

#### Payload типов Phase 7

Модели payload слоя COO запрещают лишние поля, поэтому публикация с текстом отклоняется
целиком. В журнал попадают идентификаторы, виды, статусы, коды, числа, окно, `base_seq`
и `consistency`.

| Тип | Поля payload |
|---|---|
| `coo.analysis_started` | `entity_type` (`coo_analysis`), `entity_id`, `workspace_id`, `project_id`, `window_start`, `window_end`, `trigger` |
| `coo.analysis_finished` | `entity_type`, `entity_id`, `workspace_id`, `project_id`, `window_start`, `window_end`, `status`, `trigger`, `findings_count`, `consistency`, `base_seq` |
| `coo.finding_detected` | `entity_type` (`coo_finding`), `entity_id`, `workspace_id`, `project_id`, `analysis_id`, `kind`, `severity`, `subject_type`, `subject_id`, `task_id`, `run_id`, `metric_key`, `observed_value`, `baseline_value`, `threshold`, `tentative` |
| `imp.created` | `entity_type` (`improvement`), `entity_id`, `workspace_id`, `project_id`, `analysis_id`, `status`, `severity`, `findings_count`, `consistency`, `base_seq`, `title_length` |
| `imp.decided` | `entity_type`, `entity_id`, `workspace_id`, `project_id`, `status`, `decision`, `decided_by`, `comment_length` |
| `imp.converted` | `entity_type`, `entity_id`, `workspace_id`, `project_id`, `status`, `result_task_id` |

Тексты названия, сводки и описания проблемы IMP, комментарий решения, названия задач и тексты
вопросов в журнал не попадают: вместо них публикуются длины (`title_length`, `comment_length`).

## Чтение и подписка

- `read_range(session, scope=..., types=..., since=..., until=..., after_seq=..., limit=...)` —
  события области в порядке публикации.
- `read_entity_history(...)` — упорядоченная история изменений сущности.
- `find_by_correlation_id(...)` — все события одного запроса.
- `subscribe(session_factory, scope=..., after_seq=...)` — подписка с продолжением от
  последнего полученного `seq`. Переподключение передаёт `after_seq` (или идентификатор
  последнего события через `resolve_seq`) и получает все последующие события без дублей.
- HTTP: `GET /api/events` (диапазон и тип), `GET /api/events/stream` (подписка SSE),
  `GET /api/events/entities/{entity_type}/{entity_id}` (история изменений сущности),
  `GET /api/workspaces/{id}/activity` (счётчики из проекции).
- `EventScope` задаёт область: `workspace_ids`, `include_all_global` (владельцы установки)
  и `global_actor_ids` (сам субъект). Пустая область не отдаёт ничего. Проверка прав
  участника выполняется в policy-слое до формирования области.

### Поток поверхностей (Phase 6)

Поток поверхностей — существующий маршрут `GET /api/events/stream`, а не новый тип
событий и не второй канал (D2, D3). Новых типов событий Phase 6 не заводит: поток
доставляет существующие типы журнала — `task.status_changed`, `task.step_resumed`,
`question.asked`, `question.answered`, `approval.requested`, `approval.approved`,
`approval.denied`, `approval.expired`, `artifact.created`, `notification.created`,
а вместе с движком воркфлоу — и типы `workflow.*`.

- Сужение до проекта: параметр `project_id`. Событие принадлежит проекту, если его
  payload содержит этот проект или если `task_id` события указывает на задачу проекта;
  принадлежность разрешается одним запросом к журналу.
- Персональная раздача: `notification.created` доставляется только получателю —
  уведомление личное, а не проектное.
- Курсор: `after_seq` и заголовок `Last-Event-ID`; `after_seq=0` — чтение с начала,
  курсор за пределами журнала начинает чтение с начала, без ошибки.
- Heartbeat: при отсутствии событий в поток уходит комментарий keep-alive, соединение
  остаётся открытым.
- Право: `events.read` с областью токена `events:read`; отказ — 403 с событием
  `identity.access_denied`, чужой workspace — 404.
- Payload доставленного события не меняется: в нём только идентификаторы, статусы, коды,
  счётчики, суммы и длины. Тексты задач, комментариев, вопросов, ответов, значения
  payload handoff и содержимое артефактов в поток, логи, метрики и спаны не попадают.
- Доставка измеряется метрикой `surface_stream_events_total{type}` и спаном
  `surface.stream`; payload события в метрики и спаны не попадает.

## Проекции

Проекция — read-модель, построенная из журнала (`app/events/projections.py`).

- Контракт: `apply(event)`, `reset()`, `snapshot()`, `restore(state)`.
- `catch_up` применяет события после контрольной точки; `rebuild(use_snapshot=False)`
  пересобирает проекцию с начала журнала.
- Пока журнал целостен, пересборка с начала даёт состояние, идентичное постепенному применению.
- `projection_freshness(session, projection)` сравнивает контрольную точку с головой журнала;
  чтение отстающей проекции помечается `consistency: eventual` и содержит `lag_events`.
- Перед удалением событий политикой удержания каждая активная проекция снимает снапшот;
  после удержания пересборка идёт от снапшота (`rebuild(use_snapshot=True)`).

## Политика удержания

`apply_retention(session, now=..., retention_days=..., audit_retention_days=..., metrics_retention_days=..., projections=...)`:

- события класса `default` удаляются старше `BERRY_EVENT_RETENTION_DAYS` (по умолчанию 90 дней);
- события класса `audit` — старше `BERRY_AUDIT_RETENTION_DAYS` (по умолчанию 365 дней);
- события класса `metrics` — старше `BERRY_COO_EVENT_RETENTION_DAYS` (по умолчанию 365 дней):
  из них строится проекция метрик COO, поэтому у них свой срок, независимый от класса `default`;
- удаляются только события с `seq` не выше минимального `base_seq` снапшотов активных проекций:
  события, которые нужны проекциям для пересборки, не удаляются;
- удаление выполняется в режиме `SET LOCAL berry.retention = 'on'`.

## Append-only на уровне БД

Триггер `events_append_only` (миграции `0002_event_log`, `0003_event_log_retention_delete`):

- `UPDATE` отклоняется всегда;
- `DELETE` отклоняется, если в транзакции не включён режим удержания.

Режим включается только политикой удержания на время её транзакции.

## Соответствие тестам

| Правило | Тест |
|---|---|
| Валидное событие сохраняется со всеми полями | `tests/integration/test_event_log_publish.py::test_publish_persists_all_required_fields` |
| Невалидный payload, неизвестный тип и версия отклоняются | `tests/unit/test_events_registry.py` |
| Доменное событие без workspace отклоняется | `tests/unit/test_events_registry.py::test_domain_event_requires_workspace` |
| Глобальное событие доступа публикуется без workspace | `tests/integration/test_event_log_publish.py::test_global_access_event_is_published_without_workspace` |
| Откат транзакции откатывает событие | `tests/integration/test_event_log_publish.py::test_rollback_drops_event` |
| Повторная публикация возвращает первую запись | `tests/integration/test_event_log_publish.py::test_repeated_publish_returns_first_event` |
| Ключ идемпотентности ограничен workspace | `tests/integration/test_event_log_publish.py::test_same_key_in_another_workspace_creates_new_event` |
| Секреты маскируются в payload | `tests/integration/test_event_log_publish.py::test_secrets_are_redacted_in_payload` |
| `seq` монотонен | `tests/integration/test_event_log_publish.py::test_seq_is_monotonic_in_publication_order` |
| UPDATE и DELETE отклоняются БД | `tests/integration/test_event_log_append_only.py` |
| Чтение по диапазону и типу | `tests/integration/test_event_log_read.py::test_read_range_filters_by_type_and_time` |
| Изоляция по workspace и глобальные события | `tests/integration/test_event_log_read.py::test_scope_isolates_workspaces`, `::test_global_events_are_visible_to_subject_and_owners` |
| Подписка с resume без потерь и дублей | `tests/integration/test_event_log_read.py::test_subscription_resumes_without_loss_or_duplicates` |
| История сущности упорядочена | `tests/integration/test_event_log_read.py::test_entity_history_is_ordered` |
| Пересборка проекции идентична постепенному применению | `tests/integration/test_event_log_projections.py::test_incremental_application_matches_rebuild` |
| Снапшот восстанавливает состояние | `tests/integration/test_event_log_projections.py::test_snapshot_round_trip_restores_state` |
| Удержание: сроки и класс аудита | `tests/integration/test_event_log_retention.py::test_retention_deletes_expired_and_keeps_audit` |
| Удержание не ломает проекции | `tests/integration/test_event_log_retention.py::test_retention_protects_events_required_by_projections` |
| Отзыв сессии публикуется глобальным событием без workspace | `tests/integration/test_identity_session_events.py::test_viewer_cannot_read_session_revocation_events` |
| История сущности через API упорядочена | `tests/integration/test_event_log_api_reads.py::test_entity_history_returns_ordered_events` |
| Отставшая проекция помечается eventual | `tests/integration/test_event_log_api_reads.py::test_activity_marks_stale_projection_as_eventual` |
| Журнал остаётся append-only после удержания | `tests/integration/test_event_log_retention.py::test_journal_stays_append_only_after_retention` |
| Типы Phase 3 зарегистрированы и описаны в документе | `tests/unit/test_tools_events.py::test_every_phase3_type_is_registered`, `tests/unit/test_event_log_doc.py` |
| Payload Phase 3 не содержит аргументов, результатов и секретов | `tests/unit/test_tools_events.py::test_arguments_results_and_secrets_do_not_reach_the_journal` |
| Повторная публикация события Phase 3 не создаёт дубль | `tests/integration/test_tools_events.py::test_repeated_publish_creates_no_duplicate` |
| Типы Phase 4 зарегистрированы и описаны в документе | `tests/unit/test_office_events.py::test_every_office_type_is_registered`, `tests/unit/test_event_log_doc.py` |
| Payload офиса отклоняет тексты задачи, вопроса, ответа, описания результата и значения payload handoff | `tests/unit/test_office_events.py` |

Запуск: `cd backend && uv run pytest tests/unit tests/integration`.
