"""Исполнитель шага задачи: сессия роли, ход шага, контекст из БД и итог хода (D3, D4).

Шаг исполняет роль в собственной сессии агента вида `role`: у каждого шага своя сессия,
поэтому роль не видит переписку других ролей, а контекст шага берётся из базы — задача,
входной handoff, артефакты задачи и ответы на её вопросы (D4).

Модуль импортирует `app.agent` (сессии и ходы) и не импортирует `app.tools.wiring` и
`app.identity`: сборку хода с реестром по набору роли делает слой тулзов, а права
проверяет policy-слой (D1).

Тексты задачи, значения payload handoff, содержимое артефактов и ответы в события, метрики,
логи и спаны не попадают: в журнал уходят идентификаторы, статусы, роли и коды (D11).
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from typing import Any

from opentelemetry.trace import Span
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.models import TURN_CANCELLED, TURN_SUCCEEDED, AgentSession, AgentTurn
from app.agent.sessions import create_role_session
from app.agent.turns import FINAL_STATUSES, send_message
from app.core.db import session_scope
from app.core.errors import NotFoundError
from app.observability.tracing import start_span
from app.office.artifacts import list_task_artifacts
from app.office.contracts import (
    APPROVAL_APPROVED,
    APPROVAL_KIND_TASK_ACCEPTANCE,
    QUESTION_ANSWERED,
    STEP_ACTIVE_STATUSES,
    STEP_QUEUED,
    STEP_SOURCE_AGENT,
    STEP_SOURCE_HUMAN,
    TASK_BLOCKED,
    TASK_FINAL_STATUSES,
)
from app.office.handoff import split_handoff_input
from app.office.models import Approval, Question, Task, TaskStep
from app.office.prompts import (
    ArtifactContext,
    HandoffInput,
    QuestionAnswer,
    build_role_system_prompt,
)
from app.office.roles import ROLE_CEO, RoleDefinition, get_role
from app.office.steps import (
    STEP_FINAL_STATUSES,
    cancel_step,
    finish_step_by_turn,
    mark_step_running,
)
from app.office.tasks import (
    OfficeConflictError,
    OfficeValidationError,
    change_task_status,
)

# Название задачи в промпте роли, когда задача недоступна: шаг без задачи — редкость.
DEFAULT_TASK_TITLE = "Задача офиса"

# Код причины отказа шага, когда ход отказал без кода: в шаге причина должна быть (D3).
TURN_FAILED_FALLBACK = "turn_failed"


@dataclass(frozen=True, slots=True)
class StepRun:
    """Запуск шага: шаг, его сессия роли и ход."""

    step: TaskStep
    agent_session: AgentSession
    turn: AgentTurn


async def start_step(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    step: TaskStep,
) -> StepRun:
    """Создаёт сессию роли и ход шага с сообщением-контекстом (D3, D4).

    Шаг получает сессию вида `role` с ролью, задачей и шагом, а ход создаётся
    `app.agent.turns.send_message`: сообщение, ход и задача в очереди `agent` появляются
    в транзакции вызывающего. Повторный вызов для шага с ходом ничего не создаёт.

    Ошибки: шаг не активен или задача в итоговом статусе — 409; неизвестная роль — 400;
    для роли, проекта и workspace не назначена модель — 409 `model_not_configured`
    (ошибка рантайма агента). Транзакцию фиксирует вызывающий: откат отменяет и сессию,
    и ход, и задачу в очереди.
    """

    if step.status not in STEP_ACTIVE_STATUSES:
        raise OfficeConflictError(f"Шаг в статусе {step.status}: ход не создаётся")
    existing = await _existing_run(session, step=step)
    if existing is not None:
        return existing

    task = await session.get(Task, step.task_id)
    if task is None:
        raise NotFoundError(f"Задача шага не найдена: {step.task_id}")
    if task.status in TASK_FINAL_STATUSES:
        raise OfficeConflictError(f"Задача в итоговом статусе {task.status}: шаг не запускается")
    role = get_role(step.role_key)
    if role is None:
        raise OfficeValidationError(f"Неизвестная роль офиса: {step.role_key}")

    agent_session = await create_role_session(
        session,
        workspace_id=workspace_id,
        project_id=task.project_id,
        role_key=step.role_key,
        task_id=task.id,
        step_id=step.id,
        title=f"{role.name}: шаг {step.seq}",
    )
    result = await send_message(
        session,
        agent_session=agent_session,
        content=build_step_message(task=task, step=step, role=role),
        client_message_id=f"office_step:{step.id}",
    )
    step.session_id = agent_session.id
    step.turn_id = result.turn.id
    await session.flush()
    return StepRun(step=step, agent_session=agent_session, turn=result.turn)


async def finish_step_turn(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    step: TaskStep,
    turn: AgentTurn,
) -> TaskStep:
    """Завершает шаг по итогу его хода (D3).

    Ход, завершённый успехом, даёт `succeeded`, если шаг передал задачу через handoff или
    приёмка задачи подтверждена человеком; иначе шаг отказывает с кодом `no_handoff`.
    Отказ хода переводит шаг в `failed` с кодом причины хода, отмена хода — в `cancelled`.
    Отказ и отмена шага переводят задачу в `blocked` с уведомлением участникам — задача
    осталась без активного шага и сама не продолжится.

    Шаг, уже закрытый handoff-ом или отменой задачи, не перезакрывается. Ход, который
    ещё выполняется, итога не имеет: шаг остаётся активным.
    """

    if step.status in STEP_FINAL_STATUSES:
        return step
    if turn.status not in FINAL_STATUSES:
        return step

    if turn.status == TURN_CANCELLED:
        return await _cancel_step_by_turn(session, workspace_id=workspace_id, step=step)

    succeeded = turn.status == TURN_SUCCEEDED
    return await finish_step_by_turn(
        session,
        workspace_id=workspace_id,
        step=step,
        turn_succeeded=succeeded,
        handoff_created=succeeded and await _handoff_created(session, step=step),
        acceptance_approved=succeeded and await _acceptance_approved(session, step=step),
        run_started=succeeded and await _run_started(session, step=step),
        error_code=turn.error_code or TURN_FAILED_FALLBACK,
    )


async def turn_system_prompt(session: AsyncSession, *, agent_session: AgentSession) -> str | None:
    """Системный промпт хода по его сессии: роль и контекст шага из БД (D4).

    Основная сессия проекта исполняется в роли ассистента без блока задачи. Сессия роли
    получает инструкцию роли, название и описание задачи, входной handoff, артефакты
    задачи и ответы на её вопросы. Неизвестная роль даёт None: ход берёт встроенный
    промпт ассистента.
    """

    if agent_session.role_key is None:
        return assistant_system_prompt()
    role = get_role(agent_session.role_key)
    if role is None:
        return None
    task = await session.get(Task, agent_session.task_id) if agent_session.task_id else None
    step = await session.get(TaskStep, agent_session.step_id) if agent_session.step_id else None
    return build_role_system_prompt(
        role=role,
        task_title=task.title if task is not None else DEFAULT_TASK_TITLE,
        task_description=task.description if task is not None else "",
        handoff=_handoff_input(step),
        artifacts=await _artifact_contexts(session, task=task),
        question_answers=await _question_answers(session, task=task),
    )


@contextmanager
def step_span(*, step: TaskStep) -> Iterator[Span]:
    """Спан `office.step`: идентификаторы задачи, шага, сессии и хода (D11).

    Тексты задачи, значения payload handoff и сообщения в атрибуты не попадают. Шаг без
    сессии и хода не пишет пустые атрибуты.
    """

    with start_span("office.step", attributes=_span_attributes(step)) as span:
        yield span


@asynccontextmanager
async def step_turn_span(*, turn_id: uuid.UUID) -> AsyncIterator[Span | None]:
    """Спан `office.step` вокруг исполнения хода шага в воркере (D11).

    Атрибуты читаются из БД до начала исполнения: ход без шага спана не создаёт и отдаёт
    None. Тексты задачи, значения payload handoff и сообщения в атрибуты не попадают.
    """

    async with session_scope() as session:
        step = await _step_of_turn(session, turn_id=turn_id)
        attributes = _span_attributes(step) if step is not None else None
    if attributes is None:
        yield None
        return
    with start_span("office.step", attributes=attributes) as span:
        yield span


async def start_step_turn(*, turn_id: uuid.UUID) -> None:
    """Переводит шаг хода в `running` перед исполнением хода (D3).

    Шаг не в `queued` не меняется: ход без шага и уже начатый шаг ничего не публикуют.
    """

    async with session_scope() as session:
        step = await _step_of_turn(session, turn_id=turn_id)
        if step is None or step.status != STEP_QUEUED:
            return
        task = await session.get(Task, step.task_id)
        if task is None:
            return
        await mark_step_running(session, workspace_id=task.workspace_id, step=step)


async def close_step_turn(*, turn_id: uuid.UUID) -> None:
    """Закрывает шаг по итогу его хода в воркере (D3).

    Ход, который ещё выполняется, итога не имеет: шаг остаётся активным, а закрыть его
    после потери исполнителя должна периодическая задача `office.recover` (D15).
    """

    async with session_scope() as session:
        step = await _step_of_turn(session, turn_id=turn_id)
        turn = await session.get(AgentTurn, turn_id)
        if step is None or turn is None:
            return
        task = await session.get(Task, step.task_id)
        if task is None:
            return
        await finish_step_turn(session, workspace_id=task.workspace_id, step=step, turn=turn)


def _span_attributes(step: TaskStep) -> dict[str, Any]:
    """Атрибуты спана шага: только идентификаторы, роль и номер шага (D11)."""

    attributes: dict[str, Any] = {
        "office.task_id": str(step.task_id),
        "office.step_id": str(step.id),
        "office.step_seq": step.seq,
        "office.role_key": step.role_key,
    }
    if step.session_id is not None:
        attributes["office.session_id"] = str(step.session_id)
    if step.turn_id is not None:
        attributes["office.turn_id"] = str(step.turn_id)
    return attributes


async def _step_of_turn(session: AsyncSession, *, turn_id: uuid.UUID) -> TaskStep | None:
    """Шаг, которому принадлежит ход: у хода основной сессии шага нет."""

    result = await session.execute(select(TaskStep).where(TaskStep.turn_id == turn_id).limit(1))
    return result.scalars().first()


def assistant_system_prompt() -> str:
    """Системный промпт основной сессии проекта: роль ассистента без блока задачи (D4)."""

    role = get_role(ROLE_CEO)
    if role is None:  # pragma: no cover - каталог ролей всегда содержит ассистента
        raise ValueError("Роль ассистента отсутствует в каталоге ролей")
    return build_role_system_prompt(role=role, task_title=None)


def build_step_message(*, task: Task, step: TaskStep, role: RoleDefinition) -> str:
    """Сообщение-контекст шага: номер шага, роль, источник и способ завершения (D4).

    Тексты задачи и значения payload handoff в сообщение не попадают: они уже в системном
    промпте хода, а история сессии шага должна содержать только контекст шага.
    """

    lines = [
        f"Шаг {step.seq} задачи.",
        f"Роль шага: {role.name}.",
    ]
    if step.from_role:
        lines.append(f"Задача передана ролью: {step.from_role}.")
    if step.source == STEP_SOURCE_HUMAN:
        lines.append("Шаг запущен человеком.")
    lines.append(
        "Выполни шаг и заверши его передачей задачи через handoff "
        "либо запросом приёмки, если у роли есть право на приёмку."
    )
    return "\n".join(lines)


async def _existing_run(session: AsyncSession, *, step: TaskStep) -> StepRun | None:
    """Ход шага, если он уже создан: повторный запуск ничего не создаёт."""

    if step.turn_id is None or step.session_id is None:
        return None
    turn = await session.get(AgentTurn, step.turn_id)
    agent_session = await session.get(AgentSession, step.session_id)
    if turn is None or agent_session is None:
        return None
    return StepRun(step=step, agent_session=agent_session, turn=turn)


async def _cancel_step_by_turn(
    session: AsyncSession, *, workspace_id: uuid.UUID, step: TaskStep
) -> TaskStep:
    """Отменённый ход закрывает шаг отменой; задача без активного шага блокируется."""

    finished = await cancel_step(session, workspace_id=workspace_id, step=step)
    task = await session.get(Task, step.task_id)
    if task is not None and task.status not in TASK_FINAL_STATUSES:
        await change_task_status(
            session, workspace_id=workspace_id, task=task, new_status=TASK_BLOCKED
        )
    return finished


async def _handoff_created(session: AsyncSession, *, step: TaskStep) -> bool:
    """Передал ли шаг задачу дальше: следующий шаг создан от роли этого шага (D3)."""

    result = await session.execute(
        select(TaskStep.id)
        .where(
            TaskStep.task_id == step.task_id,
            TaskStep.seq == step.seq + 1,
            TaskStep.from_role == step.role_key,
            TaskStep.source == STEP_SOURCE_AGENT,
        )
        .limit(1)
    )
    return result.scalar_one_or_none() is not None


async def _acceptance_approved(session: AsyncSession, *, step: TaskStep) -> bool:
    """Подтверждена ли приёмка задачи, запрошенная в этом шаге (D6)."""

    result = await session.execute(
        select(Approval.id)
        .where(
            Approval.step_id == step.id,
            Approval.kind == APPROVAL_KIND_TASK_ACCEPTANCE,
            Approval.status == APPROVAL_APPROVED,
        )
        .limit(1)
    )
    return result.scalar_one_or_none() is not None


async def _run_started(session: AsyncSession, *, step: TaskStep) -> bool:
    """Шаг запустил прогон workflow: задача остаётся в работе (office-runner).

    Прогон ищется по таблицам движка: офис не импортирует слой движка (D1). Шаг
    попытки прогона движок ведёт сам, поэтому он прогоном не считается.
    """

    if step.attempt_id is not None:
        return False
    result = await session.execute(
        text(
            "SELECT run.id FROM workflow_runs AS run "
            "WHERE run.task_id = :task_id AND run.finished_at IS NULL LIMIT 1"
        ),
        {"task_id": step.task_id},
    )
    return result.scalar_one_or_none() is not None


def _handoff_input(step: TaskStep | None) -> HandoffInput | None:
    """Входной handoff шага: отправитель, получатель, сводка и payload (D3, D4).

    Шаг попытки прогона несёт входной payload ноды без отправителя: payload попадает
    в промпт, а отправитель пуст (D8).
    """

    if step is None:
        return None
    summary, payload = split_handoff_input(step.input_payload)
    if not step.from_role and not payload:
        return None
    return HandoffInput(
        from_role=step.from_role or "",
        to_role=step.role_key,
        summary=summary,
        payload=payload,
    )


async def _artifact_contexts(session: AsyncSession, *, task: Task | None) -> list[ArtifactContext]:
    """Артефакты задачи в порядке появления: вид, название, содержимое или ссылка (D9)."""

    if task is None:
        return []
    artifacts = await list_task_artifacts(session, workspace_id=task.workspace_id, task_id=task.id)
    return [
        ArtifactContext(kind=item.kind, title=item.title, content=item.content, url=item.url)
        for item in artifacts
    ]


async def _question_answers(session: AsyncSession, *, task: Task | None) -> list[QuestionAnswer]:
    """Ответы человека на вопросы задачи: вопрос и ответ (D5)."""

    if task is None:
        return []
    result = await session.execute(
        select(Question)
        .where(Question.task_id == task.id, Question.status == QUESTION_ANSWERED)
        .order_by(Question.asked_at)
    )
    return [
        QuestionAnswer(question=item.question, answer=item.answer or "")
        for item in result.scalars().all()
    ]
