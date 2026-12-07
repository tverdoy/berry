"""Запись находок COO: доказательства, дубль по правилу и событие в той же транзакции (D6, D16).

Проверяется, что находка хранит числа и идентификаторы, тексты задачи и вопроса в неё не
попадают, повторное срабатывание правила не создаёт вторую находку, а событие
`coo.finding_detected` публикуется в той же транзакции и откатывается вместе с ней.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from app.agent.models import (
    SESSION_ACTIVE,
    SESSION_KIND_ROLE,
    TURN_RUNNING,
    AgentSession,
    AgentTurn,
)
from app.coo.contracts import (
    CONSISTENCY_CURRENT,
    FINDING_KIND_STUCK,
    FINDING_OPEN,
    REASON_PROJECTION_LAGGED,
    SEVERITY_CRITICAL,
    SEVERITY_WARNING,
    SUBJECT_QUESTION,
    SUBJECT_TASK,
)
from app.coo.detection import DetectedFinding
from app.coo.findings import list_findings, record_finding
from app.coo.models import CooAnalysis, CooFinding
from app.core.errors import ValidationError
from app.office.contracts import QUESTION_PENDING, STEP_QUEUED, TASK_IN_PROGRESS
from app.office.models import Question, Task, TaskStep
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import read_events

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
TASK_TITLE = "Название задачи не попадает в находку"
QUESTION_TEXT = "Текст вопроса не попадает в находку"


async def _analysis(
    db_session: AsyncSession, *, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> CooAnalysis:
    analysis = CooAnalysis(
        workspace_id=workspace_id,
        project_id=project_id,
        window_start=NOW - timedelta(days=1),
        window_end=NOW,
        status="succeeded",
        findings_count=0,
        consistency=CONSISTENCY_CURRENT,
        trigger="manual",
        started_at=NOW,
        finished_at=NOW,
    )
    db_session.add(analysis)
    await db_session.flush()
    return analysis


async def _task(
    db_session: AsyncSession, *, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> Task:
    task = Task(
        workspace_id=workspace_id,
        project_id=project_id,
        title=TASK_TITLE,
        status=TASK_IN_PROGRESS,
    )
    db_session.add(task)
    await db_session.flush()
    return task


async def _question(
    db_session: AsyncSession, *, workspace_id: uuid.UUID, project_id: uuid.UUID, task_id: uuid.UUID
) -> Question:
    step = TaskStep(task_id=task_id, seq=1, role_key="developer", status=STEP_QUEUED)
    db_session.add(step)
    await db_session.flush()
    session = AgentSession(
        workspace_id=workspace_id,
        project_id=project_id,
        title="Сессия роли",
        status=SESSION_ACTIVE,
        kind=SESSION_KIND_ROLE,
        role_key="developer",
        task_id=task_id,
    )
    db_session.add(session)
    await db_session.flush()
    turn = AgentTurn(session_id=session.id, status=TURN_RUNNING)
    db_session.add(turn)
    await db_session.flush()
    question = Question(
        workspace_id=workspace_id,
        project_id=project_id,
        task_id=task_id,
        step_id=step.id,
        session_id=session.id,
        turn_id=turn.id,
        question=QUESTION_TEXT,
        status=QUESTION_PENDING,
        expires_at=NOW + timedelta(hours=2),
    )
    db_session.add(question)
    await db_session.flush()
    return question


def _stuck_detection(task_id: uuid.UUID) -> DetectedFinding:
    return DetectedFinding(
        kind=FINDING_KIND_STUCK,
        severity=SEVERITY_WARNING,
        subject_type=SUBJECT_TASK,
        subject_id=str(task_id),
        task_id=task_id,
        observed_value=10800.0,
        threshold=3600.0,
        evidence={
            "status": TASK_IN_PROGRESS,
            "idle_seconds": 10800.0,
            "limit_seconds": 3600.0,
        },
    )


async def test_finding_is_stored_with_evidence(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    analysis = await _analysis(db_session, workspace_id=workspace_id, project_id=project_id)
    task = await _task(db_session, workspace_id=workspace_id, project_id=project_id)

    recorded = await record_finding(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        analysis_id=analysis.id,
        detection=_stuck_detection(task.id),
    )

    assert recorded.created is True
    finding = recorded.finding
    assert finding.kind == FINDING_KIND_STUCK
    assert finding.severity == SEVERITY_WARNING
    assert finding.status == FINDING_OPEN
    assert finding.subject_type == SUBJECT_TASK
    assert finding.subject_id == str(task.id)
    assert finding.task_id == task.id
    assert finding.observed_value == pytest.approx(10800.0)
    assert finding.threshold == pytest.approx(3600.0)
    assert finding.tentative is False
    assert finding.evidence["status"] == TASK_IN_PROGRESS
    assert finding.evidence["idle_seconds"] == pytest.approx(10800.0)


async def test_finding_detected_event_is_published(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    analysis = await _analysis(db_session, workspace_id=workspace_id, project_id=project_id)
    task = await _task(db_session, workspace_id=workspace_id, project_id=project_id)
    recorded = await record_finding(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        analysis_id=analysis.id,
        detection=_stuck_detection(task.id),
    )
    await db_session.commit()

    events = await read_events(db_session, event_type="coo.finding_detected")

    assert len(events) == 1
    payload = events[0].payload
    assert payload["entity_id"] == str(recorded.finding.id)
    assert payload["workspace_id"] == str(workspace_id)
    assert payload["project_id"] == str(project_id)
    assert payload["analysis_id"] == str(analysis.id)
    assert payload["kind"] == FINDING_KIND_STUCK
    assert payload["severity"] == SEVERITY_WARNING
    assert payload["subject_type"] == SUBJECT_TASK
    assert payload["subject_id"] == str(task.id)
    assert payload["task_id"] == str(task.id)
    assert payload["metric_key"] is None
    assert payload["observed_value"] == pytest.approx(10800.0)
    assert payload["threshold"] == pytest.approx(3600.0)
    assert payload["tentative"] is False


async def test_duplicate_finding_is_not_created_twice(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    analysis = await _analysis(db_session, workspace_id=workspace_id, project_id=project_id)
    task = await _task(db_session, workspace_id=workspace_id, project_id=project_id)
    detection = _stuck_detection(task.id)

    first = await record_finding(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        analysis_id=analysis.id,
        detection=detection,
    )
    second = await record_finding(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        analysis_id=analysis.id,
        detection=detection,
    )
    await db_session.commit()

    assert first.created is True
    assert second.created is False
    assert second.finding.id == first.finding.id
    stored = list((await db_session.execute(select(CooFinding))).scalars().all())
    assert len(stored) == 1
    events = await read_events(db_session, event_type="coo.finding_detected")
    assert len(events) == 1


async def test_text_evidence_is_rejected(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    analysis = await _analysis(db_session, workspace_id=workspace_id, project_id=project_id)
    task = await _task(db_session, workspace_id=workspace_id, project_id=project_id)

    with pytest.raises(ValidationError):
        await record_finding(
            db_session,
            workspace_id=workspace_id,
            project_id=project_id,
            analysis_id=analysis.id,
            detection=_stuck_detection(task.id),
            evidence={"observed_value": TASK_TITLE},
        )

    await db_session.rollback()
    stored = list((await db_session.execute(select(CooFinding))).scalars().all())
    events = await read_events(db_session, event_type="coo.finding_detected")
    assert stored == []
    assert events == []


async def test_unknown_evidence_key_is_rejected(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    analysis = await _analysis(db_session, workspace_id=workspace_id, project_id=project_id)
    task = await _task(db_session, workspace_id=workspace_id, project_id=project_id)

    with pytest.raises(ValidationError):
        await record_finding(
            db_session,
            workspace_id=workspace_id,
            project_id=project_id,
            analysis_id=analysis.id,
            detection=_stuck_detection(task.id),
            evidence={"question": QUESTION_TEXT},
        )


async def test_finding_keeps_no_task_and_question_text(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    analysis = await _analysis(db_session, workspace_id=workspace_id, project_id=project_id)
    task = await _task(db_session, workspace_id=workspace_id, project_id=project_id)
    question = await _question(
        db_session, workspace_id=workspace_id, project_id=project_id, task_id=task.id
    )
    detection = DetectedFinding(
        kind=FINDING_KIND_STUCK,
        severity=SEVERITY_CRITICAL,
        subject_type=SUBJECT_QUESTION,
        subject_id=str(question.id),
        task_id=task.id,
        observed_value=7200.0,
        threshold=0.0,
        evidence={"status": QUESTION_PENDING, "overdue_seconds": 7200.0},
    )

    recorded = await record_finding(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        analysis_id=analysis.id,
        detection=detection,
    )
    await db_session.commit()

    evidence_text = json.dumps(recorded.finding.evidence, ensure_ascii=False)
    events = await read_events(db_session, event_type="coo.finding_detected")
    payload_text = json.dumps(events[0].payload, ensure_ascii=False)
    assert TASK_TITLE not in evidence_text
    assert QUESTION_TEXT not in evidence_text
    assert TASK_TITLE not in payload_text
    assert QUESTION_TEXT not in payload_text


async def test_tentative_finding_when_projection_lags(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    analysis = await _analysis(db_session, workspace_id=workspace_id, project_id=project_id)
    task = await _task(db_session, workspace_id=workspace_id, project_id=project_id)

    recorded = await record_finding(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        analysis_id=analysis.id,
        detection=_stuck_detection(task.id),
        consistency=CONSISTENCY_CURRENT,
        base_seq=42,
        lag_events=200,
        max_lag_events=100,
    )
    await db_session.commit()

    finding = recorded.finding
    assert finding.tentative is True
    assert finding.evidence["consistency"] == CONSISTENCY_CURRENT
    assert finding.evidence["rule"] == REASON_PROJECTION_LAGGED
    assert finding.evidence["base_seq"] == 42
    assert finding.evidence["lag_events"] == 200
    events = await read_events(db_session, event_type="coo.finding_detected")
    assert events[0].payload["tentative"] is True


async def test_no_event_when_transaction_rolls_back(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    analysis = await _analysis(db_session, workspace_id=workspace_id, project_id=project_id)
    task = await _task(db_session, workspace_id=workspace_id, project_id=project_id)
    await record_finding(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        analysis_id=analysis.id,
        detection=_stuck_detection(task.id),
    )

    await db_session.rollback()

    stored = list((await db_session.execute(select(CooFinding))).scalars().all())
    events = await read_events(db_session, event_type="coo.finding_detected")
    assert stored == []
    assert events == []


async def test_list_findings_filters_by_kind_and_severity(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    analysis = await _analysis(db_session, workspace_id=workspace_id, project_id=project_id)
    first_task = await _task(db_session, workspace_id=workspace_id, project_id=project_id)
    second_task = await _task(db_session, workspace_id=workspace_id, project_id=project_id)
    await record_finding(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        analysis_id=analysis.id,
        detection=_stuck_detection(first_task.id),
    )
    await record_finding(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        analysis_id=analysis.id,
        detection=DetectedFinding(
            kind=FINDING_KIND_STUCK,
            severity=SEVERITY_CRITICAL,
            subject_type=SUBJECT_TASK,
            subject_id=str(second_task.id),
            task_id=second_task.id,
            observed_value=7200.0,
            threshold=0.0,
            evidence={"status": QUESTION_PENDING},
        ),
    )
    await db_session.commit()

    everything = await list_findings(db_session, workspace_id=workspace_id, project_id=project_id)
    critical = await list_findings(
        db_session, workspace_id=workspace_id, project_id=project_id, severity=SEVERITY_CRITICAL
    )
    by_subject = await list_findings(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        status=FINDING_OPEN,
    )

    assert len(everything) == 2
    assert len(critical) == 1
    assert critical[0].task_id == second_task.id
    assert len(by_subject) == 2
