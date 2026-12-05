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
| `retention_class` | text | да | `default` или `audit` |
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
идентификаторы, названия, адрес, флаги и перечень изменённых полей.

События рантайма не содержат текст сообщений и название сессии: в журнал попадают
идентификаторы, роль, порядковый номер, модель, токены, стоимость, код причины и длина
текста. Текст сообщений остаётся состоянием в `agent_messages`, а не записью журнала.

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

`apply_retention(session, now=..., retention_days=..., audit_retention_days=..., projections=...)`:

- события класса `default` удаляются старше `BERRY_EVENT_RETENTION_DAYS` (по умолчанию 90 дней);
- события класса `audit` — старше `BERRY_AUDIT_RETENTION_DAYS` (по умолчанию 365 дней);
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

Запуск: `cd backend && uv run pytest tests/unit tests/integration`.
