# Office (v2)

Слой офиса v2: задачи проекта, БД-реестр профилей агентов и навыков проекта, автоинъекция
проектного контекста, режимы основной сессии (`Coordinator` / `Direct Pair Mode`), артефакты
с ревизиями `spec`, durable-вопросы, единые подтверждения, очереди ожиданий, уведомления и
поверхности. Нормативные требования — в `openspec/specs/` и дельтах change
`berry-v2-architecture`, архитектурные решения — D1, D3 в `design.md`.

Крейт `backend/crates/berry-office/` не зависит от `berry-workflow`, `berry-coo` и `berry-identity`
(граница проверяется `scripts/ai/check_arch.py`; права проверяет policy-слой `berry-identity`, а
оркестрацией управляет `backend/crates/berry-workflow/`). Взаимодействие с оркестратором идёт через
узкий протокол сигналов `backend/crates/berry-office/src/workflow_signals.rs` и сборку зависимостей
в `backend/crates/berry-bin/src/wiring.rs`.

## Модули слоя

| Модуль | Ответственность |
|---|---|
| `backend/crates/berry-office/src/contracts.rs` | статусы задач/вопросов/подтверждений, виды артефактов, константы и типы событий офиса |
| `backend/crates/berry-office/src/models.rs` | `agent_profiles`, `project_skills`, `tasks`, `task_comments`, `questions`, `artifacts`, `artifact_revisions`, `approvals`, `notifications` |
| `backend/crates/berry-office/src/roles.rs` | стартовый комплект встроенных профилей, группы тулзов и алиасы ролей (`ceo` → `coordinator`) |
| `backend/crates/berry-office/src/profiles.rs` | БД-реестр `AgentProfile` и `ProjectSkill`, разрешение `project → workspace → builtin`, CRUD, автоинъекция `AGENTS.md`/`CLAUDE.md`/`.berry/rules.md` и сборка системного промпта (`build_system_prompt`) с редакцией секретов |
| `backend/crates/berry-office/src/tasks.rs` | задачи, статусы, комментарии, карточка с таймлайном `NodeExecution`, отмена |
| `backend/crates/berry-office/src/artifacts.rs` | артефакты задачи, строгая валидация URL (`http:`/`https:`), редактирование `spec` и ревизии |
| `backend/crates/berry-office/src/questions.rs` | вопросы человеку (без polling-циклов; durable suspend/resume и безмодельные узлы) |
| `backend/crates/berry-office/src/approvals.rs` | единые подтверждения (`tool_call`, `task_acceptance`, `plan_change`) с `FOR UPDATE` |
| `backend/crates/berry-office/src/queues.rs` | единая очередь ожиданий проекта (`LEFT OUTER JOIN agent_sessions`, поддержка `session_id IS NULL`) |
| `backend/crates/berry-office/src/notifications.rs` | уведомления участникам проекта с `project_id` в событиях |
| `backend/crates/berry-office/src/surfaces.rs` | построение URL поверхностей (`open_surface`, включая `settings` с `section`) |
| `backend/crates/berry-office/src/tools.rs` | `OfficeToolProvider` (`task_*`, `artifact_*`, `ask_human`, `request_acceptance`, `open_surface`) |
| `backend/crates/berry-office/src/workflow_signals.rs` | узкий протокол сигналов оркестратору без зависимости от `berry-workflow` |

> В v2 всё исполнение задач, графовый `handoff` и восстановление консолидированы
> в единый DAG-движок `backend/crates/berry-workflow/`.

## Профили агентов и навыки проекта

Вместо зашитого словаря ролей используется БД-реестр:

- **Стартовый комплект (`builtin`)**: `coordinator` (алиас `ceo`), `planner` (алиасы
  `team_lead`, `analyst`), `engineer` (алиас `developer`), `reviewer`, `qa_e2e` (алиас
  `tester`), `ops` (алиас `coo`).
- **Каскад разрешения**: проектное переопределение (`project_id = P`) → переопределение
  workspace (`project_id IS NULL`) → встроенный профиль.
- **Группы тулзов**: профиль задаёт `tool_groups` (например, `code_read`, `code_write`,
  `git_read`, `git_write`, `shell`, `tasks`, `artifacts`, `workflow`, `hitl`, `surfaces`)
  и опциональные явные `tool_names` + `allow_mcp` + `skill_ids`.
- **Навыки (`ProjectSkill`)**: переиспользуемые фрагменты инструкций (`slug`, `name`,
  `content`), привязываемые к профилям проекта и инъектируемые в системный промпт.
- **Контекст репозитория (`backend/crates/berry-office/src/profiles.rs`)**: из корневого рабочего дерева читаются
  `AGENTS.md`, `CLAUDE.md` и `.berry/rules.md` (с лимитом размера и обязательной редакцией
  секретов `redact_str`) и добавляются в промпт профиля.

### Маршруты профилей и навыков

```
GET    /api/projects/{project_id}/roles                       # право role.read
POST   /api/projects/{project_id}/roles                       # право role.manage (owner/admin)
PUT    /api/projects/{project_id}/roles/{role_key}            # право role.manage
DELETE /api/projects/{project_id}/roles/{role_key}            # право role.manage
GET    /api/projects/{project_id}/roles/{role_key}/assignment # право role.read
PUT    /api/projects/{project_id}/roles/{role_key}/assignment # право provider.manage

GET    /api/projects/{project_id}/skills                      # право role.read
POST   /api/projects/{project_id}/skills                      # право role.manage
PUT    /api/projects/{project_id}/skills/{slug}               # право role.manage
DELETE /api/projects/{project_id}/skills/{slug}               # право role.manage
```

Чтение каталога ролей и эффективных назначений моделей (`effective_models` с именами моделей
и провайдеров вместо голых UUID) доступно всем участникам проекта с правом `role.read`.

## Режимы основной сессии: Coordinator и Direct Pair Mode

Основная сессия проекта (`AgentSession`, `kind = "main"`) поддерживает два режима в колонке
`agent_sessions.assistant_mode`:

- **`coordinator`** (по умолчанию): ассистент управляет задачами, плейбуками, планами и
  передаёт работу профилям через DAG-прогон (`task_create`, `workflow_plan`, `open_surface`).
- **`pair`** (`Direct Pair Mode`): прямой парный режим работы с кодом в контейнерной песочнице из чата
  проекта с доступом к инструментам кодирования (`read_file`, `edit_file`, `apply_patch`,
  `shell_exec`, `git_*`) без обязательного создания задачи на доске.

Режим задаётся при создании сессии
(`POST /api/workspaces/{workspace_id}/projects/{project_id}/agent-sessions`) или
переключается на лету через
`PATCH /api/workspaces/{workspace_id}/projects/{project_id}/agent-sessions/{session_id}`.

## Задачи и отмена

Статусы задачи: `new`, `in_progress`, `blocked_on_human`, `awaiting_acceptance`, `blocked`,
`done`, `cancelled`. Финальные статусы — только `done` и `cancelled`.

- **Отмена задачи `blocked` разрешена**: если прогон задачи завершился отказом (`failed`,
  задача в `blocked`), участник может отменить задачу (`POST /api/tasks/{task_id}/cancel`) —
  задача переходит в `cancelled`, завершённый прогон остаётся нетронутым.
- Повторная отмена уже `cancelled` или завершённой (`done`) задачи возвращает `409`.
- Перезапуск прогона (`POST /api/tasks/{task_id}/workflow/restart`) для задачи в статусе
  `done` или `cancelled` запрещён (`409`).
- Карточка задачи (`GET /api/tasks/{task_id}`) строит таймлайн из `node_executions`,
  вопросов, подтверждений, артефактов и комментариев.

## Артефакты и редактирование `spec`

Виды артефактов: `spec`, `plan`, `diff`, `test_report`, `report`, `pull_request`, `link`.
Для внешних URL допускаются строго схемы `http:` и `https:`.

Для артефактов вида `spec` поддерживается редактирование человеком с версионированием:

```
PATCH /api/artifacts/{artifact_id}            # право artifact.write + CSRF
{ "content": "...", "title": "..." }

GET   /api/artifacts/{artifact_id}/revisions  # право artifact.read
```

- Каждая правка инкрементирует `artifacts.version`, сохраняет снимок в `artifact_revisions`
  (`version`, `content`, `edited_by`) и публикует `artifact.updated` (без текста содержимого).
- Попытка редактировать артефакт вида, отличного от `spec`, отклоняется с `409`.

## Durable HITL: вопросы, подтверждения и очереди

В v2 все polling-циклы (`wait_for_answer`, `wait_for_decision`, `_await_approval`) удалены:
воркер не удерживает слот в ожидании человека.

- **Внутри хода агента (`ask_human`, `request_acceptance`, `tool_call`)**: тулз возвращает
  сигнал приостановки в `Agent Runtime v2`, который фиксирует WIP-состояние песочницы,
  освобождает контейнер и атомарно создаёт запись `Question` / `Approval` и переводит
  `AgentTurn` в `waiting_human`. При ответе или решении ставится `agent.resume_turn`.
- **Безмодельные узлы DAG (`question`, `human_approval`)**: движок создаёт `Question` или
  `Approval` напрямую с `session_id = NULL`, `turn_id = NULL`, `execution_run_id` и
  `node_execution_id` — фиктивные ходы больше не создаются.
- **Очереди workspace (`backend/crates/berry-office/src/queues.rs`)**: объединяют вопросы, подтверждения
  (`tool_call`, `task_acceptance`, `plan_change`) через `LEFT OUTER JOIN agent_sessions`,
  поэтому безмодельные ожидания всегда видны в `GET /api/workspaces/{workspace_id}/queues`.
- **Уведомления и `task_id`**: подтверждения `tool_call` внутри узла задачи привязываются
  к `task_id` и `node_execution_id`, рассылая уведомления участникам с правом решения.
- **Просроченные ожидания**: `_expire()` фиксирует статус `expired` в БД до возврата `409`,
  а все переходы защищены `SELECT ... FOR UPDATE`.
- **Комментарий при отклонении приёмки**: `approval.comment` пробрасывается в `output_payload`
  узла `human_approval`, попадая во входной контекст следующего узла по ребру `human_reject`.

## Поверхности и `open_surface`

Тулз `open_surface` открывает поверхности кокпита (`board`, `task`, `workflow`, `artifacts`,
`queues`, `settings`, `coo`, `improvements`). Для поверхности `settings` поддерживается
необязательный параметр `section` (`general`, `roles`, `playbooks`, `tools`, `environments`,
`repository`, `members`), формирующий URL `/projects/{project_id}/settings?section=<section>`
без зависимости `berry-office` от `berry-coo`.
