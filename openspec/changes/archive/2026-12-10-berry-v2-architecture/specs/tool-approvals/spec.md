# tool-approvals Specification Delta

## REMOVED Requirements

### Requirement: Запрос approval на вызов тулза
**Reason**: Устаревший дубль Phase 3, противоречащий единой сущности подтверждений (`approvals`) и новой политике настраиваемого доверия (`tool-registry`).
**Migration**: Консолидировано в `openspec/specs/approvals/spec.md` и `openspec/specs/tool-registry/spec.md`.

### Requirement: Решение по запросу approval
**Reason**: Дублирует требование `Решение по подтверждению` в `approvals`.
**Migration**: Использовать единое требование `Решение по подтверждению` в `openspec/specs/approvals/spec.md`.

### Requirement: Срок ожидания и отмена хода
**Reason**: Жёстко фиксирует блокирующий polling и конфликт с `turn_timeout`; заменено durable suspend/resume в `agent-runtime` и `approvals`.
**Migration**: Использовать требования `Durable suspend и resume при ожидании человека` (`agent-runtime`) и `Срок ожидания приёмки` / `Единая сущность подтверждения` (`approvals`).

### Requirement: Список запросов approval
**Reason**: Требует непустые `session_id`/`turn_id`/`tool_call_id` для каждого элемента `GET /approvals`, что конфликтует с `plan_change` и безмодельными узлами `task_acceptance`.
**Migration**: Использовать требование `Общая очередь подтверждений` в `openspec/specs/approvals/spec.md`.

### Requirement: Содержимое событий approval
**Reason**: Дублирует требование `События подтверждений` в `approvals`.
**Migration**: Использовать `События подтверждений` в `openspec/specs/approvals/spec.md`.

### Requirement: Карточка approval в интерфейсе
**Reason**: Дублирует требования `agent-chat` и единой очереди подтверждений.
**Migration**: Использовать требования в `openspec/specs/approvals/spec.md`, `openspec/specs/agent-chat/spec.md` и `openspec/specs/office-shell/spec.md`.
