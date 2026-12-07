"""Тулз `imp_create`: создание предложения из хода и запрет для чужих ролей (D13).

Вызовы идут через настоящий исполнитель хода и реестр, собранный для проверяемой роли:
проверяется и результат для модели, и запись вызова с доменным кодом ошибки.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from app.agent.models import TURN_QUEUED, AgentTurn
from app.agent.sessions import create_role_session
from app.coo.contracts import (
    ANALYSIS_SUCCEEDED,
    CONSISTENCY_CURRENT,
    ERROR_INVALID_FINDINGS,
    ERROR_TOO_MANY_FINDINGS,
    FINDING_KIND_STUCK,
    FINDING_OPEN,
    IMP_PROPOSED,
    METRIC_CYCLE_TIME,
    SEVERITY_WARNING,
    SUBJECT_TASK,
    TRIGGER_PERIODIC,
)
from app.coo.events import IMP_CREATED
from app.coo.models import CooAnalysis, CooFinding, Improvement
from app.coo.tools.imp_create import ImpCreateTool
from app.core.config import Settings, get_settings
from app.office.roles import ROLE_CEO, ROLE_COO, get_role
from app.office.steps import create_step
from app.office.tasks import create_task
from app.tools.contracts import (
    TOOL_CALL_FAILED,
    TOOL_CALL_SUCCEEDED,
    TOOL_MODE_DISABLED,
    ToolCallRequest,
    ToolOutcome,
    TurnToolScope,
)
from app.tools.executor import TurnToolExecutor
from app.tools.models import AgentToolCall, ProjectToolPolicy
from app.tools.registry import TurnToolRegistry, build_registry
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.agent_helpers import read_journal

WINDOW_START = datetime(2026, 12, 1, tzinfo=UTC)
WINDOW_END = datetime(2026, 12, 2, tzinfo=UTC)

TITLE = "Застревание задач на приёмке"
SUMMARY = "Сократить время ожидания приёмки"
PROBLEM = "Задачи долго ждут человека"

ERROR_TOOL_NOT_FOUND = "tool_not_found"
ERROR_TOOL_DISABLED = "tool_disabled"
ERROR_INVALID_ARGUMENTS = "invalid_arguments"


def _settings_with_limit(limit: int) -> Settings:
    """Настройки с пределом находок на одно предложение (D13)."""

    return get_settings().model_copy(update={"coo_max_findings_per_imp": limit})


async def _analysis(
    db_session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    offset_days: int = 0,
) -> CooAnalysis:
    """Анализ проекта за закрытое окно."""

    analysis = CooAnalysis(
        workspace_id=workspace_id,
        project_id=project_id,
        window_start=WINDOW_START + timedelta(days=offset_days),
        window_end=WINDOW_END + timedelta(days=offset_days),
        status=ANALYSIS_SUCCEEDED,
        findings_count=1,
        consistency=CONSISTENCY_CURRENT,
        base_seq=4242,
        trigger=TRIGGER_PERIODIC,
        started_at=WINDOW_END + timedelta(days=offset_days),
        finished_at=WINDOW_END + timedelta(days=offset_days, minutes=5),
    )
    db_session.add(analysis)
    await db_session.flush()
    return analysis


async def _finding(
    db_session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    analysis_id: uuid.UUID,
) -> CooFinding:
    """Находка правила детекции."""

    finding = CooFinding(
        workspace_id=workspace_id,
        project_id=project_id,
        analysis_id=analysis_id,
        kind=FINDING_KIND_STUCK,
        severity=SEVERITY_WARNING,
        status=FINDING_OPEN,
        subject_type=SUBJECT_TASK,
        subject_id=str(uuid.uuid4()),
        task_id=None,
        run_id=None,
        metric_key=METRIC_CYCLE_TIME,
        observed_value=120.0,
        baseline_value=60.0,
        threshold=90.0,
        evidence={},
        tentative=False,
    )
    db_session.add(finding)
    await db_session.flush()
    return finding


async def _coo_turn(
    db_session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> tuple[uuid.UUID, uuid.UUID]:
    """Сессия роли COO и её ход: так устроен ход COO (D12)."""

    task = await create_task(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        title="Задача офиса",
        description="Описание задачи офиса",
    )
    step = await create_step(db_session, workspace_id=workspace_id, task=task, role_key=ROLE_COO)
    role_session = await create_role_session(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        role_key=ROLE_COO,
        task_id=task.id,
        step_id=step.id,
    )
    turn = AgentTurn(session_id=role_session.id, status=TURN_QUEUED, attempts=[])
    db_session.add(turn)
    await db_session.flush()
    await db_session.commit()
    return role_session.id, turn.id


async def _registry(
    db_session: AsyncSession,
    *,
    project_id: uuid.UUID,
    role_key: str,
) -> TurnToolRegistry:
    """Реестр хода для роли: набор тулзов роли ограничивает реестр (D2)."""

    role = get_role(role_key)
    assert role is not None
    return await build_registry(
        db_session,
        project_id=project_id,
        builtins={"imp_create": ImpCreateTool()},
        role=role.to_context(),
    )


async def _call(
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    session_id: uuid.UUID,
    turn_id: uuid.UUID,
    registry: TurnToolRegistry,
    arguments: dict[str, object],
) -> ToolOutcome:
    """Вызов тулза через настоящий исполнитель хода."""

    executor = TurnToolExecutor(
        scope=TurnToolScope(
            workspace_id=workspace_id,
            project_id=project_id,
            session_id=session_id,
            turn_id=turn_id,
            registry=registry,
        )
    )
    try:
        return await executor.execute(
            ToolCallRequest(
                name="imp_create",
                arguments=arguments,
                iteration=1,
                position=1,
                call_id=f"call_{uuid.uuid4().hex}",
            )
        )
    finally:
        await executor.aclose()


async def _calls(db_session: AsyncSession, *, session_id: uuid.UUID) -> list[AgentToolCall]:
    """Записи вызовов тулзов сессии."""

    db_session.expire_all()
    result = await db_session.execute(
        select(AgentToolCall)
        .where(AgentToolCall.session_id == session_id)
        .order_by(AgentToolCall.seq)
    )
    return list(result.scalars().all())


async def _improvements(db_session: AsyncSession) -> list[Improvement]:
    """Все предложения проекта."""

    db_session.expire_all()
    result = await db_session.execute(select(Improvement))
    return list(result.scalars().all())


async def test_tool_creates_improvement_during_turn(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID, request_context: None
) -> None:
    """Тулз создаёт предложение по находкам, в журнале появляется `imp.created`."""

    analysis = await _analysis(db_session, workspace_id=workspace_id, project_id=project_id)
    finding = await _finding(
        db_session, workspace_id=workspace_id, project_id=project_id, analysis_id=analysis.id
    )
    await db_session.commit()
    session_id, turn_id = await _coo_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    registry = await _registry(db_session, project_id=project_id, role_key=ROLE_COO)

    outcome = await _call(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=session_id,
        turn_id=turn_id,
        registry=registry,
        arguments={
            "title": TITLE,
            "summary": SUMMARY,
            "problem": PROBLEM,
            "finding_ids": [str(finding.id)],
        },
    )

    assert outcome.status == TOOL_CALL_SUCCEEDED
    assert outcome.is_error is False
    payload = json.loads(outcome.content)
    assert payload["status"] == IMP_PROPOSED
    assert payload["findings_count"] == 1
    improvement = await db_session.get(Improvement, uuid.UUID(payload["imp_id"]))
    assert improvement is not None
    assert improvement.status == IMP_PROPOSED
    assert improvement.finding_ids == [str(finding.id)]
    assert improvement.evidence["findings"][0]["observed_value"] == 120.0
    assert improvement.evidence["base_seq"] == 4242
    events = await read_journal(db_session, event_type=IMP_CREATED)
    assert len(events) == 1


async def test_tool_is_unknown_for_role_without_it(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID, request_context: None
) -> None:
    """У роли без `imp_create` вызов не исполняется: `tool_not_found` (D2, D13)."""

    analysis = await _analysis(db_session, workspace_id=workspace_id, project_id=project_id)
    finding = await _finding(
        db_session, workspace_id=workspace_id, project_id=project_id, analysis_id=analysis.id
    )
    await db_session.commit()
    session_id, turn_id = await _coo_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    registry = await _registry(db_session, project_id=project_id, role_key=ROLE_CEO)
    assert registry.get("imp_create") is None

    outcome = await _call(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=session_id,
        turn_id=turn_id,
        registry=registry,
        arguments={
            "title": TITLE,
            "summary": SUMMARY,
            "problem": PROBLEM,
            "finding_ids": [str(finding.id)],
        },
    )

    assert outcome.error_code == ERROR_TOOL_NOT_FOUND
    assert await _improvements(db_session) == []
    calls = await _calls(db_session, session_id=session_id)
    assert calls[-1].status == TOOL_CALL_FAILED
    assert calls[-1].error_code == ERROR_TOOL_NOT_FOUND


async def test_disabled_tool_is_rejected_by_project_policy(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID, request_context: None
) -> None:
    """Политика проекта отключает тулз: вызов даёт `tool_disabled` (D13)."""

    analysis = await _analysis(db_session, workspace_id=workspace_id, project_id=project_id)
    finding = await _finding(
        db_session, workspace_id=workspace_id, project_id=project_id, analysis_id=analysis.id
    )
    db_session.add(
        ProjectToolPolicy(project_id=project_id, tool_name="imp_create", mode=TOOL_MODE_DISABLED)
    )
    await db_session.commit()
    session_id, turn_id = await _coo_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    registry = await _registry(db_session, project_id=project_id, role_key=ROLE_COO)

    outcome = await _call(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=session_id,
        turn_id=turn_id,
        registry=registry,
        arguments={
            "title": TITLE,
            "summary": SUMMARY,
            "problem": PROBLEM,
            "finding_ids": [str(finding.id)],
        },
    )

    assert outcome.error_code == ERROR_TOOL_DISABLED
    assert await _improvements(db_session) == []
    calls = await _calls(db_session, session_id=session_id)
    assert calls[-1].error_code == ERROR_TOOL_DISABLED


async def test_model_cannot_substitute_numbers(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID, request_context: None
) -> None:
    """Модель не может передать числа: лишний аргумент не проходит схему (D13)."""

    analysis = await _analysis(db_session, workspace_id=workspace_id, project_id=project_id)
    finding = await _finding(
        db_session, workspace_id=workspace_id, project_id=project_id, analysis_id=analysis.id
    )
    await db_session.commit()
    session_id, turn_id = await _coo_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    registry = await _registry(db_session, project_id=project_id, role_key=ROLE_COO)

    outcome = await _call(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=session_id,
        turn_id=turn_id,
        registry=registry,
        arguments={
            "title": TITLE,
            "summary": SUMMARY,
            "problem": PROBLEM,
            "finding_ids": [str(finding.id)],
            "observed_value": 999.0,
        },
    )

    assert outcome.error_code == ERROR_INVALID_ARGUMENTS
    assert await _improvements(db_session) == []


async def test_tool_reports_invalid_findings(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID, request_context: None
) -> None:
    """Находка чужого проекта: модель получает доменный код `invalid_findings` (D13)."""

    analysis = await _analysis(db_session, workspace_id=workspace_id, project_id=project_id)
    await _finding(
        db_session, workspace_id=workspace_id, project_id=project_id, analysis_id=analysis.id
    )
    await db_session.commit()
    session_id, turn_id = await _coo_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    registry = await _registry(db_session, project_id=project_id, role_key=ROLE_COO)

    outcome = await _call(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=session_id,
        turn_id=turn_id,
        registry=registry,
        arguments={
            "title": TITLE,
            "summary": SUMMARY,
            "problem": PROBLEM,
            "finding_ids": [str(uuid.uuid4())],
        },
    )

    assert outcome.is_error is True
    assert outcome.error_code == ERROR_INVALID_FINDINGS
    assert await _improvements(db_session) == []


async def test_tool_reports_too_many_findings(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Превышение предела находок: модель получает `too_many_findings` (D13)."""

    analysis = await _analysis(db_session, workspace_id=workspace_id, project_id=project_id)
    findings = [
        await _finding(
            db_session, workspace_id=workspace_id, project_id=project_id, analysis_id=analysis.id
        )
        for _ in range(2)
    ]
    await db_session.commit()
    session_id, turn_id = await _coo_turn(
        db_session, workspace_id=workspace_id, project_id=project_id
    )
    registry = await _registry(db_session, project_id=project_id, role_key=ROLE_COO)
    monkeypatch.setattr(
        "app.coo.improvements.get_settings",
        lambda: _settings_with_limit(1),
    )

    outcome = await _call(
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=session_id,
        turn_id=turn_id,
        registry=registry,
        arguments={
            "title": TITLE,
            "summary": SUMMARY,
            "problem": PROBLEM,
            "finding_ids": [str(item.id) for item in findings],
        },
    )

    assert outcome.is_error is True
    assert outcome.error_code == ERROR_TOO_MANY_FINDINGS
    assert await _improvements(db_session) == []
