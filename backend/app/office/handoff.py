"""Передача задачи между ролями: проверка получателя, payload и создание шага (D3, D7).

Handoff — тулз с типизированным payload: контракт пары «отправитель, получатель» задаёт
JSON Schema payload, а вход следующего шага хранит его в `input_payload` (D3, D7).
Отдельной таблицы handoff нет: вход следующего шага — `input_payload` и `from_role`.

Порядок операций. Сначала проверка получателя и payload — до любой записи: нет контракта
получателя — `handoff_not_allowed`, payload не проходит схему — `invalid_handoff_payload`.
Затем закрывается текущий шаг (`finish_step`, статус `succeeded`) и создаётся следующий
(`create_step`): у задачи не больше одного активного шага, поэтому порядок закрытия
фиксирован. Handoff без `from_step` (из основной сессии проекта, отправитель — `ceo`)
ничего не закрывает, а `create_step` сам вернёт `task_busy`, если у задачи есть активный
шаг.

Модуль не импортирует `app.agent`, `app.tools` и `app.identity`: слой офиса не зависит от
слоя тулзов, а субъект действия приходит из контекста выполнения (D1).

Значения payload в события, метрики и спаны не попадают: в журнал уходит только размер
payload (D11).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from pydantic import ValidationError as PydanticValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.events.publisher import publish
from app.office.contracts import (
    ERROR_HANDOFF_ALREADY_DONE,
    ERROR_HANDOFF_NOT_ALLOWED,
    ERROR_INVALID_HANDOFF_PAYLOAD,
    ERROR_TASK_BUSY,
    STEP_SOURCE_AGENT,
    STEP_SUCCEEDED,
    TASK_FINAL_STATUSES,
)
from app.office.events import HANDOFF_CREATED as EVENT_HANDOFF_CREATED
from app.office.models import Task, TaskStep
from app.office.roles import handoff_contract
from app.office.steps import STEP_FINAL_STATUSES, create_step, finish_step
from app.office.tasks import OfficeConflictError, OfficeValidationError

# Зарезервированный ключ во входе следующего шага: в нём хранится сводка handoff.
# Ключ добавляется после проверки payload по контракту, поэтому лишние поля контракта
# он не ломает.
HANDOFF_SUMMARY_KEY = "__handoff_summary__"


@dataclass(frozen=True, slots=True)
class HandoffResult:
    """Итог передачи задачи: созданный шаг, роли и переданный payload.

    `payload` — нормализованный payload контракта без сводки: сводка лежит во входе
    шага под зарезервированным ключом `HANDOFF_SUMMARY_KEY`.
    """

    step: TaskStep
    from_role: str
    to_role: str
    from_step: TaskStep | None = None
    payload: dict[str, Any] = field(default_factory=dict)


def validate_handoff_payload(
    *,
    from_role: str,
    to_role: str,
    payload: Mapping[str, Any],
) -> dict[str, Any]:
    """Проверяет payload handoff по JSON Schema контракта получателя (D2, D7).

    Источник схемы — pydantic-модель контракта в `app/office/roles.py`: её JSON Schema
    и есть схема контракта, поэтому проверка идёт через ту же модель.

    Ошибки: нет контракта для пары ролей — `handoff_not_allowed` (400); payload не
    проходит схему — `invalid_handoff_payload` (400). Возвращает нормализованный
    payload: значения по умолчанию проставлены, лишние поля отброшены контрактом.
    """

    contract = handoff_contract(from_role, to_role)
    if contract is None:
        raise OfficeValidationError(
            f"Передача от роли {from_role} к роли {to_role} не разрешена",
            office_code=ERROR_HANDOFF_NOT_ALLOWED,
        )
    try:
        validated = contract.validate(payload)
    except PydanticValidationError as exc:
        raise OfficeValidationError(
            "Payload handoff не соответствует контракту получателя",
            office_code=ERROR_INVALID_HANDOFF_PAYLOAD,
            details={"errors": _schema_errors(exc)},
        ) from exc
    except (TypeError, ValueError) as exc:
        # Payload пришёл не объектом: разобрать его в поля контракта нельзя.
        raise OfficeValidationError(
            "Payload handoff должен быть объектом с полями контракта",
            office_code=ERROR_INVALID_HANDOFF_PAYLOAD,
        ) from exc
    return validated.model_dump()


def split_handoff_input(input_payload: Mapping[str, Any] | None) -> tuple[str, dict[str, Any]]:
    """Отделяет сводку handoff от payload во входе шага.

    Сводка лежит во входе шага под зарезервированным ключом `HANDOFF_SUMMARY_KEY`,
    остальное — payload handoff, проверенный по контракту получателя. Пустой вход даёт
    пустую сводку и пустой payload.
    """

    data = dict(input_payload or {})
    raw_summary = data.pop(HANDOFF_SUMMARY_KEY, "")
    summary = raw_summary if isinstance(raw_summary, str) else str(raw_summary)
    return summary, data


async def create_handoff(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    task: Task,
    from_role: str,
    to_role: str,
    payload: Mapping[str, Any],
    summary: str = "",
    from_step: TaskStep | None = None,
) -> HandoffResult:
    """Передаёт задачу другой роли: закрывает текущий шаг и создаёт следующий (D3, D7).

    Получатель проверяется по каталогу ролей, payload — по схеме контракта получателя,
    и только потом пишется состояние: следующий шаг создаётся с ролью получателя, вход
    шага хранит payload и сводку, а событие `handoff.created` публикуется в той же
    транзакции (D11).

    Ошибки (коды — из `app/office/contracts.py`, HTTP-код штатный: 400 или 409):

    | Ситуация | Ошибка | Код |
    |---|---|---|
    | нет контракта получателя | `OfficeValidationError` | `handoff_not_allowed` |
    | шаг переданной роли чужой | `OfficeValidationError` | `handoff_not_allowed` |
    | payload не проходит схему | `OfficeValidationError` | `invalid_handoff_payload` |
    | шаг уже в итоговом статусе | `OfficeConflictError` | `handoff_already_done` |
    | у задачи активный шаг другой роли | `OfficeConflictError` | `task_busy` |
    | задача в итоговом статусе | `OfficeConflictError` | `task_busy` |
    | достигнут лимит шагов | `OfficeConflictError` | `step_limit_reached` |

    Шаг уже в итоговом статусе — это и есть «handoff из шага уже сделан»: первый handoff
    закрывает шаг, поэтому второй вызов из того же шага получает `handoff_already_done`
    и второй шаг не создаёт (D7).

    Задача в итоговом статусе (`done`, `cancelled`) — 409 с кодом `task_busy`: из
    набора кодов handoff это единственный, который говорит модели, что задача не
    принимает шаги. Свой код у `create_step` в этом случае не задан.

    Транзакция остаётся открытой: вызывающий (слой тулзов, задача 3.4) обязан её
    зафиксировать. Иначе при `step_limit_reached` откат вернёт задачу из `blocked`:
    блокировку `create_step` делает в той же транзакции.
    """

    normalized = validate_handoff_payload(from_role=from_role, to_role=to_role, payload=payload)

    if task.status in TASK_FINAL_STATUSES:
        raise OfficeConflictError(
            f"Задача в итоговом статусе {task.status}: передача невозможна",
            office_code=ERROR_TASK_BUSY,
        )

    if from_step is not None:
        if from_step.task_id != task.id or from_step.role_key != from_role:
            raise OfficeValidationError(
                "Шаг передачи принадлежит другой задаче или другой роли",
                office_code=ERROR_HANDOFF_NOT_ALLOWED,
            )
        if from_step.status in STEP_FINAL_STATUSES:
            raise OfficeConflictError(
                f"Шаг уже в итоговом статусе {from_step.status}: handoff уже сделан",
                office_code=ERROR_HANDOFF_ALREADY_DONE,
            )
        await finish_step(
            session,
            workspace_id=workspace_id,
            step=from_step,
            status=STEP_SUCCEEDED,
        )

    input_payload = dict(normalized)
    input_payload[HANDOFF_SUMMARY_KEY] = summary.strip()

    step = await create_step(
        session,
        workspace_id=workspace_id,
        task=task,
        role_key=to_role,
        source=STEP_SOURCE_AGENT,
        from_role=from_role,
        input_payload=input_payload,
    )

    await publish(
        session,
        event_type=EVENT_HANDOFF_CREATED,
        payload={
            "entity_id": str(step.id),
            "workspace_id": str(workspace_id),
            "project_id": str(task.project_id),
            "task_id": str(task.id),
            "from_step_id": str(from_step.id) if from_step is not None else None,
            "to_step_id": str(step.id),
            "from_role": from_role,
            "to_role": to_role,
            "payload_size": _payload_size(normalized),
        },
        idempotency_key=f"handoff:{task.id}:{step.id}",
        workspace_id=workspace_id,
    )

    return HandoffResult(
        step=step,
        from_role=from_role,
        to_role=to_role,
        from_step=from_step,
        payload=normalized,
    )


def _payload_size(payload: Mapping[str, Any]) -> int:
    """Размер payload в байтах UTF-8: в журнал попадает только он (D11)."""

    return len(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8"))


def _schema_errors(error: PydanticValidationError) -> list[dict[str, Any]]:
    """Расхождения payload со схемой: путь к полю и сообщение, без значений payload."""

    return [
        {"loc": ".".join(str(part) for part in item["loc"]), "msg": item["msg"]}
        for item in error.errors()
    ]
