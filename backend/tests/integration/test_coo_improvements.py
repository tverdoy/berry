"""Интеграционные тесты предложений улучшения: создание, доказательства, отказы (D7, D13).

Проверяется, что предложение создаётся только по находкам своего проекта и своего
анализа, доказательства состоят из чисел и ссылок системы, а запись с текстовыми
полями в доказательствах отклоняется.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from app.agent.models import (
    SESSION_ACTIVE,
    SESSION_KIND_MAIN,
    TURN_RUNNING,
    AgentSession,
    AgentTurn,
)
from app.coo.contracts import (
    ANALYSIS_SUCCEEDED,
    CONSISTENCY_CURRENT,
    ERROR_IMP_ALREADY_OPEN,
    ERROR_INVALID_EVIDENCE,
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
from app.coo.improvements import CooConflictError, CooValidationError, create_improvement
from app.coo.models import CooAnalysis, CooFinding, Improvement
from app.core.config import get_settings
from app.events.models import Event
from app.identity.models import Project
from app.office.contracts import STEP_QUEUED, TASK_NEW
from app.office.models import Question, Task, TaskStep
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

WINDOW_START = datetime(2026, 12, 1, tzinfo=UTC)
WINDOW_END = datetime(2026, 12, 2, tzinfo=UTC)

TITLE = "Застревание задач на приёмке"
SUMMARY = "Сократить время ожидания приёмки"
PROBLEM = "Задачи долго ждут человека"

TASK_TITLE = "Текст задачи, который не должен попасть в доказательства"
TASK_DESCRIPTION = "Описание задачи с приватным текстом"
QUESTION_TEXT = "Текст вопроса человеку, который не должен попасть в доказательства"
HANDOFF_VALUE = "Значение payload handoff, которое не должно попасть в доказательства"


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
    observed_value: float = 120.0,
    baseline_value: float = 60.0,
    threshold: float = 90.0,
) -> CooFinding:
    """Находка правила детекции: числа без текстов."""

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
        observed_value=observed_value,
        baseline_value=baseline_value,
        threshold=threshold,
        evidence={},
        tentative=False,
    )
    db_session.add(finding)
    await db_session.flush()
    return finding


async def _private_texts(
    db_session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> None:
    """Задача, шаг с payload handoff и вопрос: в доказательствах им не место."""

    agent_session = AgentSession(
        workspace_id=workspace_id,
        project_id=project_id,
        title="Ход офиса",
        status=SESSION_ACTIVE,
        kind=SESSION_KIND_MAIN,
    )
    db_session.add(agent_session)
    await db_session.flush()
    turn = AgentTurn(session_id=agent_session.id, status=TURN_RUNNING)
    db_session.add(turn)
    await db_session.flush()
    task = Task(
        workspace_id=workspace_id,
        project_id=project_id,
        title=TASK_TITLE,
        description=TASK_DESCRIPTION,
        status=TASK_NEW,
    )
    db_session.add(task)
    await db_session.flush()
    step = TaskStep(
        task_id=task.id,
        seq=1,
        role_key="developer",
        status=STEP_QUEUED,
        session_id=agent_session.id,
        turn_id=turn.id,
        input_payload={"goal": HANDOFF_VALUE},
    )
    db_session.add(step)
    await db_session.flush()
    question = Question(
        workspace_id=workspace_id,
        project_id=project_id,
        task_id=task.id,
        step_id=step.id,
        session_id=agent_session.id,
        turn_id=turn.id,
        question=QUESTION_TEXT,
        expires_at=WINDOW_END + timedelta(days=1),
    )
    db_session.add(question)
    await db_session.flush()


async def _improvements(db_session: AsyncSession) -> list[Improvement]:
    """Все предложения проекта."""

    result = await db_session.execute(select(Improvement))
    return list(result.scalars().all())


async def test_improvement_is_created_with_evidence_and_event(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID, request_context: None
) -> None:
    """Предложение создаётся по находкам анализа, в журнале появляется `imp.created`."""

    analysis = await _analysis(db_session, workspace_id=workspace_id, project_id=project_id)
    finding = await _finding(
        db_session, workspace_id=workspace_id, project_id=project_id, analysis_id=analysis.id
    )
    await db_session.commit()

    improvement = await create_improvement(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        title=TITLE,
        summary=SUMMARY,
        problem=PROBLEM,
        finding_ids=[str(finding.id)],
    )
    await db_session.commit()

    assert improvement.status == IMP_PROPOSED
    assert improvement.severity == SEVERITY_WARNING
    assert improvement.finding_ids == [str(finding.id)]
    evidence = improvement.evidence
    assert evidence["findings_count"] == 1
    assert evidence["findings"][0]["observed_value"] == 120.0
    assert evidence["findings"][0]["finding_id"] == str(finding.id)
    assert evidence["base_seq"] == 4242
    assert evidence["consistency"] == CONSISTENCY_CURRENT
    assert evidence["window"]["start"] == analysis.window_start.isoformat()

    events = list(
        (await db_session.execute(select(Event).where(Event.type == IMP_CREATED))).scalars().all()
    )
    assert len(events) == 1
    payload = events[0].payload
    assert payload["entity_id"] == str(improvement.id)
    assert payload["findings_count"] == 1
    assert payload["severity"] == SEVERITY_WARNING
    assert payload["status"] == IMP_PROPOSED
    assert "title" not in payload
    assert "summary" not in payload
    assert "problem" not in payload


async def test_evidence_numbers_come_from_findings(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID, request_context: None
) -> None:
    """Числа доказательств — из находок: значения системы, а не переданные."""

    analysis = await _analysis(db_session, workspace_id=workspace_id, project_id=project_id)
    finding = await _finding(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        analysis_id=analysis.id,
        observed_value=321.0,
        baseline_value=100.0,
        threshold=250.0,
    )
    await db_session.commit()

    improvement = await create_improvement(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        title=TITLE,
        summary=SUMMARY,
        problem=PROBLEM,
        finding_ids=[str(finding.id)],
    )
    await db_session.commit()

    item = improvement.evidence["findings"][0]
    assert item["observed_value"] == 321.0
    assert item["baseline_value"] == 100.0
    assert item["threshold"] == 250.0


async def test_evidence_with_text_fields_is_rejected(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID, request_context: None
) -> None:
    """Запись с текстовыми полями в доказательствах отклоняется (D7)."""

    analysis = await _analysis(db_session, workspace_id=workspace_id, project_id=project_id)
    finding = await _finding(
        db_session, workspace_id=workspace_id, project_id=project_id, analysis_id=analysis.id
    )
    await db_session.commit()

    with pytest.raises(CooValidationError) as excinfo:
        await create_improvement(
            db_session,
            workspace_id=workspace_id,
            project_id=project_id,
            title=TITLE,
            summary=SUMMARY,
            problem=PROBLEM,
            finding_ids=[str(finding.id)],
            evidence={"summary": "Текст задачи"},
        )

    assert excinfo.value.coo_code == ERROR_INVALID_EVIDENCE
    assert await _improvements(db_session) == []


async def test_finding_of_another_project_is_rejected(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID, request_context: None
) -> None:
    """Находка чужого проекта отклоняется: модель получает `invalid_findings`."""

    other_project = Project(workspace_id=workspace_id, name="Другой", visibility="workspace")
    db_session.add(other_project)
    await db_session.flush()
    other_analysis = await _analysis(
        db_session, workspace_id=workspace_id, project_id=other_project.id
    )
    other_finding = await _finding(
        db_session,
        workspace_id=workspace_id,
        project_id=other_project.id,
        analysis_id=other_analysis.id,
    )
    await db_session.commit()

    with pytest.raises(CooValidationError) as excinfo:
        await create_improvement(
            db_session,
            workspace_id=workspace_id,
            project_id=project_id,
            title=TITLE,
            summary=SUMMARY,
            problem=PROBLEM,
            finding_ids=[str(other_finding.id)],
        )

    assert excinfo.value.coo_code == ERROR_INVALID_FINDINGS
    assert await _improvements(db_session) == []


async def test_finding_of_another_analysis_is_rejected(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID, request_context: None
) -> None:
    """Находки разных анализов отклоняются: `invalid_findings`."""

    first = await _analysis(db_session, workspace_id=workspace_id, project_id=project_id)
    second = await _analysis(
        db_session, workspace_id=workspace_id, project_id=project_id, offset_days=1
    )
    first_finding = await _finding(
        db_session, workspace_id=workspace_id, project_id=project_id, analysis_id=first.id
    )
    second_finding = await _finding(
        db_session, workspace_id=workspace_id, project_id=project_id, analysis_id=second.id
    )
    await db_session.commit()

    with pytest.raises(CooValidationError) as excinfo:
        await create_improvement(
            db_session,
            workspace_id=workspace_id,
            project_id=project_id,
            title=TITLE,
            summary=SUMMARY,
            problem=PROBLEM,
            finding_ids=[str(first_finding.id), str(second_finding.id)],
        )

    assert excinfo.value.coo_code == ERROR_INVALID_FINDINGS
    assert await _improvements(db_session) == []


async def test_too_many_findings_is_rejected(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Число находок сверх настроенного предела отклоняется (D13)."""

    analysis = await _analysis(db_session, workspace_id=workspace_id, project_id=project_id)
    findings = [
        await _finding(
            db_session, workspace_id=workspace_id, project_id=project_id, analysis_id=analysis.id
        )
        for _ in range(2)
    ]
    await db_session.commit()
    monkeypatch.setattr(
        "app.coo.improvements.get_settings",
        lambda: get_settings().model_copy(update={"coo_max_findings_per_imp": 1}),
    )

    with pytest.raises(CooValidationError) as excinfo:
        await create_improvement(
            db_session,
            workspace_id=workspace_id,
            project_id=project_id,
            title=TITLE,
            summary=SUMMARY,
            problem=PROBLEM,
            finding_ids=[str(item.id) for item in findings],
        )

    assert excinfo.value.coo_code == ERROR_TOO_MANY_FINDINGS
    assert await _improvements(db_session) == []


async def test_duplicate_open_topic_is_rejected(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID, request_context: None
) -> None:
    """По открытой теме второе предложение не создаётся (D7)."""

    analysis = await _analysis(db_session, workspace_id=workspace_id, project_id=project_id)
    finding = await _finding(
        db_session, workspace_id=workspace_id, project_id=project_id, analysis_id=analysis.id
    )
    await db_session.commit()
    await create_improvement(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        title=TITLE,
        summary=SUMMARY,
        problem=PROBLEM,
        finding_ids=[str(finding.id)],
    )
    await db_session.commit()

    with pytest.raises(CooConflictError) as excinfo:
        await create_improvement(
            db_session,
            workspace_id=workspace_id,
            project_id=project_id,
            title=TITLE,
            summary=SUMMARY,
            problem=PROBLEM,
            finding_ids=[str(finding.id)],
        )

    assert excinfo.value.coo_code == ERROR_IMP_ALREADY_OPEN
    await db_session.rollback()
    assert len(await _improvements(db_session)) == 1


async def test_evidence_has_no_task_question_and_handoff_texts(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID, request_context: None
) -> None:
    """Тексты задачи, вопроса и payload handoff в доказательствах не попадают (D7)."""

    await _private_texts(db_session, workspace_id=workspace_id, project_id=project_id)
    analysis = await _analysis(db_session, workspace_id=workspace_id, project_id=project_id)
    finding = await _finding(
        db_session, workspace_id=workspace_id, project_id=project_id, analysis_id=analysis.id
    )
    await db_session.commit()

    improvement = await create_improvement(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        title=TITLE,
        summary=SUMMARY,
        problem=PROBLEM,
        finding_ids=[str(finding.id)],
    )
    await db_session.commit()

    dumped = json.dumps(improvement.evidence, ensure_ascii=False)
    assert TASK_TITLE not in dumped
    assert TASK_DESCRIPTION not in dumped
    assert QUESTION_TEXT not in dumped
    assert HANDOFF_VALUE not in dumped
    assert SUMMARY not in dumped
    assert PROBLEM not in dumped
