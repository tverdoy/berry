# Spec Delta

## MODIFIED Requirements

### Requirement: Handoff как тулз
System SHALL исполнять тулз `handoff` с аргументами `to_role`, `payload`, `summary` и `outcome`: вне прогона он MUST создавать следующий шаг задачи для роли-получателя и возвращать модели идентификатор шага и роль, а в прогоне MUST записывать исход и payload в текущую попытку ноды и возвращать ключ следующей ноды; один шаг MUST создавать не более одного handoff.

#### Scenario: Успешный handoff
- **WHEN** модель роли вызывает `handoff` с разрешённой ролью и валидным payload
- **THEN** создаётся следующий шаг задачи для роли-получателя, публикуется событие `handoff.created`, а модель получает идентификатор шага

#### Scenario: Повторный handoff в шаге
- **WHEN** шаг уже создал handoff и модель вызывает `handoff` ещё раз
- **THEN** модель получает результат с ошибкой `handoff_already_done`, а второй шаг не создаётся

#### Scenario: Задача занята
- **WHEN** у задачи есть активный шаг другой роли
- **THEN** модель получает результат с ошибкой `task_busy`, а шаг не создаётся

#### Scenario: Handoff в прогоне
- **WHEN** модель роли вызывает `handoff` с исходом `success` в прогоне
- **THEN** исход и payload записываются в текущую попытку ноды, модель получает ключ следующей ноды, а шаг следующей ноды создаёт движок

### Requirement: Коды ошибок handoff
System MUST возвращать модели результат с ошибкой и фиксированным кодом: `handoff_not_allowed`, `invalid_handoff_payload`, `handoff_already_done`, `task_busy`, `step_limit_reached`, `handoff_not_in_plan`, `outcome_required`; код MUST сохраняться в записи вызова тулза.

#### Scenario: Код ошибки handoff
- **WHEN** вызов `handoff` завершается ошибкой
- **THEN** результат содержит код ошибки, а запись вызова сохраняет его

#### Scenario: Код ошибки плана
- **WHEN** вызов `handoff` в прогоне отклонён планом
- **THEN** результат содержит код `handoff_not_in_plan` или `outcome_required`, а запись вызова сохраняет его

## ADDED Requirements

### Requirement: Handoff по плану
System MUST проверять handoff в прогоне по плану: исход MUST быть `success`, `rework` или `failure`, а ребро с этим условием из текущей ноды MUST существовать; если ребро ведёт в ноду `agent`, `to_role` MUST совпадать с её ролью, а payload MUST проходить схему контракта получателя; если ребро ведёт в ноду без модели (`human_approval`, `gate`, `question`), роль получателя MUST NOT проверяться, а payload MUST сохраняться как переданный объект.

#### Scenario: Ребро найдено
- **WHEN** модель вызывает `handoff` с исходом `rework`, а ребро `rework` ведёт в ноду с ролью `developer`
- **THEN** исход и payload записываются в попытку, а модель получает ключ ноды `developer`

#### Scenario: Передача в ноду приёмки
- **WHEN** модель вызывает `handoff` с исходом `success`, а ребро `success` ведёт в ноду `human_approval`
- **THEN** исход и payload записываются в попытку, а модель получает ключ ноды `human_approval`

#### Scenario: Ребра нет
- **WHEN** ребра с таким условием в плане нет или ребро ведёт в ноду `agent` с другой ролью
- **THEN** модель получает ошибку `handoff_not_in_plan`, а исход не записывается

#### Scenario: Исход не указан
- **WHEN** модель вызывает `handoff` в прогоне без `outcome`
- **THEN** модель получает ошибку `outcome_required`, а исход не записывается

#### Scenario: Payload не по схеме
- **WHEN** payload не проходит схему контракта получателя
- **THEN** модель получает ошибку `invalid_handoff_payload`, а исход не записывается

### Requirement: Исход попытки ноды
System MUST определять исход попытки ноды `agent` по handoff (`success`, `rework` или `failure`), а при завершении хода без handoff — считать исход `failure` с кодом `no_handoff`.

#### Scenario: Исход по handoff
- **WHEN** ход попытки создал handoff с исходом `success`
- **THEN** попытка завершается `succeeded` с исходом `success`

#### Scenario: Ход без handoff
- **WHEN** ход попытки завершился без handoff
- **THEN** попытка завершается `failed` с кодом `no_handoff`, а прогон следует ребру `failure`

#### Scenario: Отказ хода
- **WHEN** ход попытки завершился отказом
- **THEN** попытка завершается `failed` с кодом причины хода, а прогон следует ребру `failure`
