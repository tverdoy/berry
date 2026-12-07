# Design

## Context

См. `proposal.md` — Why. Что важно для подхода:

- В `trunk` есть identity, event log, observability, agent runtime (сессии, ходы, поток SSE, провайдеры) и слой тулзов (каталог, политика проекта, исполнитель, подтверждения в `tool_approvals`, песочница, git, MCP, саб-агенты).
- Ход исполняется в воркере; `app/tools/wiring.py` собирает реестр и исполнитель хода, `app/agent/runtime.py` получает их параметрами `execute_turn`. Системный промпт сейчас встроенный (`build_system_prompt`).
- Подтверждение тулза — durable wait внутри хода: исполнитель опрашивает статус, проверяет отмену хода и срок. Ожидание занимает слот воркера.
- Назначение моделей — только workspace и project (`model_assignments`); события валидируются реестром `app/events/registry.py`; права — `app/identity/policy.py`; `docs/ACCESS.md` сверяется тестом с policy и событиями аудита.
- Решения D11 и D13 Phase 1 фиксируют сущности офиса и split-screen; D12 относит план workflow, node attempts и бюджеты к Phase 5.
- Ветка `feat/office-core` растёт из `chore/archive-office-tools-sandbox`: главные спеки Phase 3 есть только там.

## Goals / Non-Goals

**Goals:**

- Слой `app/office/` владеет задачами, ролями, handoff, шагами, вопросами, подтверждениями, артефактами и уведомлениями; офис не вызывает модели.
- Шаг задачи исполняется существующим рантаймом: сессия роли, ход, тулзы, песочница, поток.
- Ожидание человека — явное состояние задачи и шага; ничего не висит молча.
- Единая сущность подтверждений с видами без второго пути записи.
- Задел под Phase 5: шаг задачи уже выглядит как node attempt.

**Non-Goals:**

- План workflow, каталог типов нод, node attempts с lease и бюджетами, версионирование (Phase 5).
- Пауза хода с освобождением слота воркера и возобновлением по сигналу (Phase 8).
- Редактирование ролей, кастомные роли, очереди вопросов и апрувов как поверхности, просмотр spec, diff и PR (Phase 6).
- COO и метрики по журналу (Phase 7); уведомления по email.

## Decisions

### D1. Границы слоёв и направление зависимостей

Новый пакет `app/office/` с нейтральным модулем `app/office/contracts.py` (статусы, виды подтверждений, `RoleContext`) без импортов слоёв.

- `app.office` → `app.agent` (сессии, ходы, сообщения, поток) и `app.tools.contracts`; офис не вызывает модели.
- `app.agent` не импортирует `app.office`: системный промпт и набор тулзов роли приходят в `execute_turn` из сборки хода, как реестр и фабрика исполнителя.
- `app.tools` → `app.office`: `wiring.py` загружает контекст роли по `agent_sessions.role_key` и фильтрует реестр; `executor.py` и git-сервис ходят в `app.office.approvals` и `app.office.artifacts`.

Почему: офис — владелец подтверждений и ролей по `docs/ARCHITECTURE.md`; цикл `office → agent → tools → office` разрывается на контрактах.

Альтернативы: оставить подтверждения в `app/tools` и добавить второй вид — два пути записи, две очереди и две карточки; офис напрямую импортирует `app.agent.runtime` — цикл импортов.

### D2. Роли: каталог в коде, в данных — только назначение модели

`app/office/roles.py` описывает шесть встроенных ролей: ключ, имя, назначение, системный промпт, набор тулзов, признак доступа к MCP, цели handoff со схемами payload (pydantic-модели, из которых берётся JSON Schema) и признак права на приёмку. Таблицы ролей нет; редактирование и кастомные роли — Phase 6.

Наборы тулзов:

| Роль | Тулзы | MCP | Handoff |
|---|---|---|---|
| `ceo` | `task_create`, `task_comment`, `handoff`, `artifact_list`, `open_surface` | нет | `team_lead` |
| `team_lead` | `task_comment`, `handoff`, `ask_human`, `artifact_create`, `artifact_list`, `open_surface` | нет | `analyst`, `developer`, `tester` |
| `analyst` | `task_comment`, `ask_human`, `handoff`, `artifact_create`, `artifact_list`, `fs_read`, `fs_list`, `fs_search`, `open_surface` | нет | `developer`, `team_lead` |
| `developer` | `task_comment`, `ask_human`, `handoff`, `artifact_create`, `artifact_list`, `fs_*`, `shell_exec`, `git_*`, `subagent_spawn`, `open_surface` | да | `tester`, `analyst` |
| `tester` | `task_comment`, `ask_human`, `handoff`, `request_acceptance`, `artifact_create`, `artifact_list`, `fs_*`, `shell_exec`, `git_status`, `git_diff`, `git_log`, `open_surface` | да | `developer`, `team_lead` |
| `coo` | `task_comment`, `artifact_create`, `artifact_list`, `open_surface` | нет | нет |

Почему: каталог тулзов уже задан кодом, роли — такой же каталог; данные ролей в Phase 4 не нужны, а UI настройки ролей — Phase 6.

Альтернативы: таблица ролей с сидированием на проект — миграция и CRUD без интерфейса; свободный handoff в любую роль — теряется контракт.

### D3. Шаг задачи — заготовка node attempt

`task_steps` хранит `task_id`, `seq`, `role_key`, статус, `session_id`, `turn_id`, `from_role`, `source` (`agent` или `human`), `input_payload`, `error_code` и времена. Частичный уникальный индекс не даёт создать второй активный шаг задачи. Отдельной таблицы handoff нет: вход следующего шага — `input_payload` и `from_role`, событие `handoff.created` публикуется при `source = agent`.

Шаг завершается по итогу хода: с handoff или принятой приёмкой — `succeeded`; без них — `failed` с кодом `no_handoff`; при отказе хода — `failed` с его кодом. Отказ шага переводит задачу в `blocked` и создаёт уведомление. Число шагов ограничено `BERRY_OFFICE_MAX_STEPS_PER_TASK`.

Почему: Phase 5 заменит выбор следующей роли планом, а шаг станет node attempt; поля шага уже совпадают с попыткой.

Альтернативы: фиксированный пайплайн — D12 Phase 1 отверг его; handoff без записи шага — теряются история и лимит.

### D4. Сессия на шаг, контекст из БД

На каждый шаг создаётся сессия `agent_sessions` вида `role` с `role_key`, `task_id` и `step_id`; ход создаётся `app.agent.turns.send_message` с сообщением-контекстом шага. Системный промпт хода собирает `app/office/prompts.py`: инструкция роли, название и описание задачи, входной handoff, артефакты задачи и ответы на её вопросы. Основные сессии проекта исполняются в роли `ceo`.

Почему: контекст не теряется между handoff, потому что лежит в БД; роли не видят переписку друг друга.

Альтернативы: одна сессия на задачу со сменой системного промпта — контекст ролей смешивается; сессия на пару (задача, роль) — роль видит сообщения прошлых шагов.

### D5. Ожидание человека — опрос внутри хода

`ask_human` и `request_acceptance` создают запись и ждут ответа так же, как подтверждение тулза: опрос раз в настроенный интервал, проверка отмены хода, срок как минимум из настройки и дедлайна хода. Пока ждём, шаг в `waiting_human`, задача в `blocked_on_human` или `awaiting_acceptance`. Истечение срока вопроса завершает ход отказом `question_timeout`, шаг — отказом, задачу — `blocked`.

Деталь реализации: истёкший срок ожидания — не ошибка тулза, а отказ хода. Контракт слоя тулзов получает `TurnFatalToolError` с подклассами `ApprovalExpired` (код причины хода `approval_expired`, код записи вызова `approval_timeout`) и `QuestionExpired` (код причины и записи `question_timeout`); исполнитель записывает вызов как неуспешный с `call_error_code` и поднимает ошибку дальше, рантайм переводит ход в `failed` с её кодом. Отмена хода при ожидании — `ToolCancelled`.

Общая основа тулзов офиса — `app/office/tools/base.py`: своя транзакция на вызов, контекст шага по сессии хода (роль, задача, шаг; сессия без `role_key` исполняется в роли `ceo`), выбор задачи из шага или аргумента `task_id`, доменный код офиса в результате вызова.

Ограничение: ожидание занимает слот воркера, как и подтверждение тулза; выделенный пул — Phase 8.

Альтернативы: пауза хода с освобождением слота и возобновлением по сигналу — требует сериализации состояния хода, это Phase 5 и 8; приёмка отдельным шагом без ожидания в ходе — роль не видит решение в том же ходе.

### D6. Единая сущность подтверждений

Миграция переименовывает `tool_approvals` в `approvals`, добавляет `kind`, `task_id`, `step_id` и `summary`, делает `tool_call_id` необязательным и заменяет уникальное ограничение частичным индексом; существующие строки получают `kind = 'tool_call'`. Сервис переезжает в `app/office/approvals.py`; `app/tools/executor.py` и `app/worker/handlers.py` ходят туда.

События: новая семья `approval.requested`, `approval.approved`, `approval.denied`, `approval.expired`, `approval.cancelled` с полем `kind`; типы `tool.approval_*` снимаются с публикации и удаляются из реестра — чтение журнала типы не валидирует, исторические записи остаются. Метрики `agent_approvals_total` и `agent_approval_wait_seconds` заменяются на `office_approvals_total{kind,result}` и `office_approval_wait_seconds{kind}`. События потока `approval_requested` и `approval_resolved` получают `kind`.

Почему: одна очередь, одно право, одна карточка; Phase 6 и 7 считают ожидание человека по одной сущности.

Альтернативы: отдельная таблица приёмки и общий список — два пути записи и событий.

### D7. Handoff и приёмка как тулзы с контрактом

Тулзы офиса: `task_create`, `task_comment`, `handoff`, `ask_human`, `request_acceptance`, `artifact_create`, `artifact_list`, `open_surface`. Один handoff на шаг; handoff из сессии ассистента разрешён только для задачи без активного шага. Приёмка: подтверждение переводит задачу в `done`, отклонение возвращает модели `acceptance_denied` с комментарием, задача возвращается в `in_progress`, ход продолжается.

Почему: переход состояния — тулз с типизированным payload, а не текст в ответе модели (D11 Phase 1).

Альтернативы: handoff отдельным шагом workflow — это Phase 5.

### D8. Назначение модели на роль

`model_assignments` получает `scope = 'role'` и `role_key`; `resolve_chain` идёт по цепочке роль → проект → workspace. API: `GET` и `PUT /projects/{project_id}/roles/{role_key}/assignment` с правом `provider.manage`.

Почему: архитектура фиксирует назначение на уровне роли; без него все роли работают на одной модели.

Альтернативы: модель в каталоге ролей — не настраивается пользователем.

### D9. Артефакты и pull request

`artifacts` хранит вид, название, содержимое или адрес, метаданные, задачу и шаг. Тулзы `artifact_create` и `artifact_list` доступны по набору роли. Сервис git-тулзов получает сервис артефактов в `ToolServices` и создаёт артефакт вида `pull_request` в той же транзакции, что и запись PR, если ход принадлежит шагу задачи.

Почему: PR — главный результат Developer и Tester; Phase 6 покажет diff и PR из артефактов.

Альтернативы: собирать PR в артефакты после завершения шага — задержка и гонка.

### D10. Уведомления

Таблица `notifications` хранит вид, получателя, задачу, связанный вопрос или подтверждение, время создания и прочтения. Получатели — участники проекта с правом на действие: вопрос — `question.answer`, приёмка — `approval.decide`, блокировка и завершение — `task.write`. Отметка прочтения — личное состояние, события не публикует. В шапке счётчик обновляется опросом API раз в 30 секунд, выбор уведомления открывает поверхность задачи.

Почему: «ничего не висит молча»; email в продукте нет.

Альтернативы: поток SSE для уведомлений — инфраструктура стриминга поверхностей появится в Phase 6.

### D11. События и наблюдаемость

Типы событий: `task.created`, `task.status_changed`, `task.comment_added`, `task.cancelled`, `task.step_started`, `task.step_finished`, `task.step_resumed`, `task.step_status_changed`, `handoff.created`, `question.asked`, `question.answered`, `question.expired`, `question.cancelled`, `approval.*`, `artifact.created`, `notification.created`. Тексты задач, вопросов, ответов, payload handoff и содержимое артефактов в события не попадают. Префиксы `task.` и `approval.` не пересекаются с тестовыми типами `board.task_created` и `office.project_created` из `backend/tests/conftest.py`.

Метрики: `office_tasks_total{result}`, `office_task_steps_total{role,result}`, `office_step_duration_seconds{role}`, `office_questions_total{result}`, `office_question_wait_seconds`, `office_approvals_total{kind,result}`, `office_approval_wait_seconds{kind}`, `office_artifacts_total{kind}`; span `office.step`.

Почему: Phase 7 считает cycle time, rework и ожидание человека по журналу.

### D12. Права и области

Новые действия: `task.read`, `task.write` (существующее `task.create` остаётся), `question.read`, `question.answer`, `role.read`, `artifact.read`, `notification.read`, `notification.write`. Области токенов: `tasks:read`, `tasks:write`, `questions:read`, `questions:write`, `roles:read`, `artifacts:read`, `notifications:read`, `notifications:write`. Приёмка решается существующим `approval.decide`.

### D13. API

Маршруты: `GET` и `POST /projects/{project_id}/tasks`, `GET /tasks/{task_id}`, `POST /tasks/{task_id}/comments`, `POST /tasks/{task_id}/cancel`, `POST /tasks/{task_id}/steps`, `GET /projects/{project_id}/questions`, `POST /questions/{question_id}/answer`, `GET /approvals` с фильтрами статуса, вида и проекта, `POST /approvals/{approval_id}/decide`, `GET /tasks/{task_id}/artifacts`, `GET /artifacts/{artifact_id}`, `GET /projects/{project_id}/roles`, `GET` и `PUT /projects/{project_id}/roles/{role_key}/assignment`, `GET /notifications`, `GET /notifications/unread-count`, `POST /notifications/{notification_id}/read`, `POST /notifications/read-all`.

Обработчики тонкие: `authorize` до операции, CSRF на изменяющих запросах, `TransactionalRoute`.

### D14. Frontend

`src/app/layout/OfficeLayout.tsx` — две панели; `src/assistant/` становится панелью; `src/surfaces/router.tsx` выбирает поверхность по маршруту; новые `src/surfaces/board/` и `src/surfaces/task/`; существующий `ProjectToolsPage` рендерится как поверхность `tools`; уведомления — в `AppLayout`.

Маршруты: `/workspaces/:workspaceId/projects/:projectId/board`, `/…/tasks/:taskId`, `/…/tools`; `/…/assistant` перенаправляет на доску. Поверхность задачи подписывается на поток сессии шага существующим клиентом.

### D15. Восстановление и периодические задачи

`office.recover` раз в минуту переводит в итоговое состояние шаги, чей ход уже завершён или потерял исполнителя, а шаг остался активным. `sandbox.cleanup` продолжает отменять открытые вызовы и подтверждения потерянных ходов.

### D16. Фиктивный провайдер, eval и e2e

`backend/scripts/fake_provider.py` получает сценарии офисных тулзов. Eval-набор дополняется сценариями: ассистент создаёт задачу и делает handoff, аналитик задаёт вопрос, тестировщик запрашивает приёмку. E2E покрывает split-screen, создание задачи ассистентом, вопрос и ответ, приёмку и доску со статусом `done`.

## Модель данных

- `tasks`: `id`, `workspace_id`, `project_id`, `title`, `description`, `status`, `current_role`, `created_by`, `created_at`, `updated_at`.
- `task_steps`: `id`, `task_id`, `seq`, `role_key`, `status`, `session_id`, `turn_id`, `from_role`, `source`, `input_payload`, `error_code`, `started_at`, `finished_at`, `created_at`; частичный уникальный индекс по `task_id` для активных шагов.
- `task_comments`: `id`, `task_id`, `author_id`, `content`, `created_at`.
- `questions`: `id`, `workspace_id`, `project_id`, `task_id`, `step_id`, `session_id`, `turn_id`, `question`, `context`, `status`, `answer`, `answered_by`, `asked_at`, `expires_at`, `answered_at`; частичный уникальный индекс по `step_id` для ожидающих вопросов.
- `artifacts`: `id`, `workspace_id`, `task_id`, `step_id`, `kind`, `title`, `content`, `url`, `metadata`, `created_at`.
- `notifications`: `id`, `workspace_id`, `user_id`, `kind`, `task_id`, `question_id`, `approval_id`, `created_at`, `read_at`.
- `approvals` (переименованная `tool_approvals`): `kind`, `task_id`, `step_id`, `summary`; `tool_call_id` необязателен, уникален частичным индексом.
- `agent_sessions`: вид `role`, `role_key`, `task_id`, `step_id`.
- `model_assignments`: `scope = 'role'`, `role_key`; частичные уникальные индексы по (workspace, role) и (project, role).

## Модули

```
app/office/
  contracts.py     статусы, виды подтверждений, RoleContext
  models.py        таблицы офиса
  events.py        типы событий офиса
  roles.py         каталог ролей и контракты handoff
  prompts.py       системный промпт роли и контекст шага
  tasks.py         задачи, статусы, комментарии, чтение карточки
  steps.py         шаги задачи, запуск, завершение, лимит
  handoff.py       проверка payload, создание следующего шага
  questions.py     вопрос, ожидание, ответ, срок
  approvals.py     единые подтверждения: создание, решение, ожидание
  artifacts.py     артефакты задачи
  notifications.py уведомления
  runner.py        запуск шага: сессия роли и ход
  recover.py       периодическое восстановление шагов
  tools/           тулзы офиса поверх контракта app/tools
app/tools/         реестр по роли, исполнитель через app.office.approvals
app/agent/         сессия роли, контекст роли в ходе, события потока офиса
```

## Risks / Trade-offs

- Ожидание человека занимает слот воркера → длинные вопросы и приёмки блокируют пул; срок ожидания ограничен дедлайном хода, выделенный пул — Phase 8.
- Миграция подтверждений затрагивает проверенный код Phase 3 → регрессионные тесты подтверждений тулзов, `alembic downgrade` и `alembic check`.
- Шаг без handoff и приёмки блокирует задачу → уведомление и запуск шага человеком.
- Модель может зациклиться handoff'ами → лимит шагов на задачу.
- Снятие типов `tool.approval_*` → исторические события остаются в журнале и не валидируются при чтении; проекции их не используют.
- Ветка Phase 4 растёт из ветки архива Phase 3 → после мерджа архива в `trunk` ветку нужно перебазировать.
- Поток сессии шага видит участник проекта → текст вопроса и ответа попадает в поток, как комментарий подтверждения.

## Migration Plan

1. `0010_office_core`: таблицы офиса, столбцы `agent_sessions` и `model_assignments`.
2. `0011_approvals`: переименование `tool_approvals`, новые столбцы и индексы.
3. Откат: `alembic downgrade -1` дважды; данные подтверждений и их статусы сохраняются.
4. Приложение: регистрация событий офиса, обработчик `office.recover`, метрики офиса.

## Open Questions

- Открывать ли поверхности уровня workspace (провайдеры, участники) в правой панели — сейчас они остаются отдельными страницами; вернуться в Phase 6.
- Переводить ли уведомления на поток SSE — решить вместе с потоком поверхностей в Phase 6.
- Срок хранения `notification.created` в журнале — настроить при пересмотре удержания в Phase 8.
