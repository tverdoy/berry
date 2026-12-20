---
name: office-agent-workflow
description: >-
  Правила реализации Agent Runtime v2 и единого DAG-движка Workflow в berry: структурированный
  транскрипт LLM, компактизация, durable suspend/resume (waiting_human), Playbooks, ExecutionRun
  и handoff. Используй при работе в backend/crates/berry-agent/, backend/crates/berry-workflow/ и backend/crates/berry-office/.
---

# Office Agent Runtime & Workflow DAG

## Inputs to collect
- Какой контур меняется: цикл хода `backend/crates/berry-agent/` (транскрипт, адаптеры провайдеров, саб-агенты) или оркестрация графа `backend/crates/berry-workflow/` (`WorkflowPlan`, `ExecutionRun`, `NodeExecution`, `handoff`).
- Влияет ли изменение на ожидание человека (`waiting_human`), бюджеты или стриминг хода.

## Procedure
1. Сверься со спеками `openspec/specs/{agent-runtime,subagents,handoff,questions,approvals}/spec.md`, дельтами `berry-v2-architecture` и памяткой [references/dag-and-transcript.md](references/dag-and-transcript.md).
2. Используй **единый DAG-движок** (`WorkflowPlan → ExecutionRun → NodeExecution`) для всех задач доски (от одноузлового `Quick Fix` до параллельного fan-out/fan-in с бесплатными узлами `command_gate`); не возвращай параллельный ad-hoc раннер `TaskStep`.
3. Реализуй ожидание человека (`ask_human`, `request_acceptance`, подтверждение `tool_call` и `human_approval`) только как **истинный durable suspend/resume**:
   - сохрани WIP песочницы в `refs/berry/wip/<turn_id>` и останови контейнер;
   - в одной атомарной транзакции создай сущность ожидания, переведи ход/узел в `waiting_human` и **полностью освободи слот воркера** (никаких циклов `tokio::time::sleep` polling в RAM!).
4. Храни структурированный транскрипт LLM с оригинальными `provider_call_id`, блоками `thinking` + `signature` и флагом `is_error`, валидируя инварианты пар `tool_use` / `tool_result` перед отправкой провайдеру (исключает `400` после отмены или mid-turn компактизации).
5. Батчируй события токенов стрима (`50–100` мс) вместо отдельной транзакции БД на каждый токен; сохраняй фактически ответившую модель из ответа шлюза рядом с запрошенной.
6. Для саб-агентов разделяй `child_turn_id` и `parent_turn_id`, агрегируй расход в родительскую сессию и отклоняй операции с `approval_required` кодом `subagent_approval_not_supported`.
7. В тулзе `handoff` формируй допустимые исходы динамически из исходящих рёбер активной версии графа и защищай от повторного вызова в одном узле.

## Output contract
- Воркер не держит открытых транзакций БД во время стриминга LLM и не блокирует слоты на `waiting_human`.
- Бюджеты (`spent_tokens`, `spent_cost_usd`) и раздельные счётчики `visit_seq` / `retry_seq` обновляются атомарно.
- Инварианты покрыты unit-тестами транскрипта/графа (`cargo test -p berry-agent -p berry-workflow`) и контрактными тестами на `berry fake-provider`.

## Failure handling
- Модель вернула битый JSON аргументов тулза или преждевременный EOF: верни структурированную ошибку тулза для самовосстановления в пределах лимита итераций либо переведи попытку в контролируемый retry/fallback по `Retry-After`.
