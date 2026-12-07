"""Таблицы слоя COO: уникальность корзин, анализов и находок, приём уведомления imp_proposed."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from app.coo.models import CooAnalysis, CooFinding, CooMetricBucket, Improvement
from app.identity.models import User
from app.office.models import Notification, Task
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

BUCKET_START = datetime(2026, 12, 1, tzinfo=UTC)
WINDOW_START = datetime(2026, 12, 1, tzinfo=UTC)
WINDOW_END = datetime(2026, 12, 2, tzinfo=UTC)


def _bucket(
    workspace_id: uuid.UUID, project_id: uuid.UUID, *, dimension: str = "agent"
) -> CooMetricBucket:
    return CooMetricBucket(
        workspace_id=workspace_id,
        project_id=project_id,
        bucket_start=BUCKET_START,
        metric_key="cycle_time",
        dimension=dimension,
        count=3,
        sum_value=1200.0,
        histogram={"bounds": [100, 1000], "counts": [2, 1]},
    )


async def _analysis(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> CooAnalysis:
    analysis = CooAnalysis(
        workspace_id=workspace_id,
        project_id=project_id,
        window_start=WINDOW_START,
        window_end=WINDOW_END,
        status="succeeded",
        findings_count=1,
        consistency="current",
        base_seq=42,
        trigger="periodic",
    )
    db_session.add(analysis)
    await db_session.flush()
    return analysis


def _finding(
    analysis: CooAnalysis, *, subject_id: str, metric_key: str | None = None
) -> CooFinding:
    return CooFinding(
        workspace_id=analysis.workspace_id,
        project_id=analysis.project_id,
        analysis_id=analysis.id,
        kind="stuck",
        severity="warning",
        subject_type="task",
        subject_id=subject_id,
        metric_key=metric_key,
        observed_value=3600.0,
        threshold=86400.0,
        evidence={"window_start": WINDOW_START.isoformat()},
        tentative=False,
    )


def _improvement(
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    *,
    title: str = "Сократить ревью",
    status: str = "proposed",
) -> Improvement:
    return Improvement(
        workspace_id=workspace_id,
        project_id=project_id,
        title=title,
        summary="Сводка предложения",
        problem="Описание проблемы",
        status=status,
        severity="warning",
        finding_ids=[str(uuid.uuid4())],
        evidence={"base_seq": 42, "consistency": "current"},
    )


async def _count(db_session: AsyncSession, model: type[CooMetricBucket | CooFinding]) -> int:
    result = await db_session.execute(select(func.count()).select_from(model))
    return int(result.scalar_one())


async def test_metric_bucket_is_unique_by_key(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    db_session.add(_bucket(workspace_id, project_id))
    await db_session.flush()

    db_session.add(_bucket(workspace_id, project_id))
    with pytest.raises(IntegrityError):
        await db_session.flush()
    await db_session.rollback()


async def test_metric_bucket_allows_other_dimension(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    db_session.add(_bucket(workspace_id, project_id, dimension="agent"))
    db_session.add(_bucket(workspace_id, project_id, dimension="human_approval"))
    await db_session.flush()

    assert await _count(db_session, CooMetricBucket) == 2


async def test_analysis_is_unique_by_project_and_window(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    await _analysis(db_session, workspace_id, project_id)

    db_session.add(
        CooAnalysis(
            workspace_id=workspace_id,
            project_id=project_id,
            window_start=WINDOW_START,
            window_end=WINDOW_END,
            status="running",
            findings_count=0,
            trigger="manual",
        )
    )
    with pytest.raises(IntegrityError):
        await db_session.flush()
    await db_session.rollback()


async def test_finding_is_not_duplicated_by_rule_and_subject(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    analysis = await _analysis(db_session, workspace_id, project_id)
    subject_id = str(uuid.uuid4())
    db_session.add(_finding(analysis, subject_id=subject_id))
    await db_session.flush()

    # Находка без метрики тоже не дублируется: индекс сравнивает NULL как равные.
    db_session.add(_finding(analysis, subject_id=subject_id))
    with pytest.raises(IntegrityError):
        await db_session.flush()
    await db_session.rollback()


async def test_finding_with_other_metric_is_allowed(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    analysis = await _analysis(db_session, workspace_id, project_id)
    subject_id = str(uuid.uuid4())
    db_session.add(_finding(analysis, subject_id=subject_id, metric_key="cycle_time"))
    db_session.add(_finding(analysis, subject_id=subject_id, metric_key="human_wait"))
    await db_session.flush()

    assert await _count(db_session, CooFinding) == 2


async def test_improvement_open_topic_is_unique(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    db_session.add(_improvement(workspace_id, project_id))
    await db_session.flush()

    db_session.add(_improvement(workspace_id, project_id))
    with pytest.raises(IntegrityError):
        await db_session.flush()
    await db_session.rollback()


async def test_improvement_topic_is_free_after_rejection(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    first = _improvement(workspace_id, project_id)
    db_session.add(first)
    await db_session.flush()

    first.status = "rejected"
    await db_session.flush()
    db_session.add(_improvement(workspace_id, project_id))
    await db_session.flush()

    result = await db_session.execute(select(func.count()).select_from(Improvement))
    assert int(result.scalar_one()) == 2


async def test_task_keeps_soft_link_to_improvement(
    db_session: AsyncSession, workspace_id: uuid.UUID, project_id: uuid.UUID
) -> None:
    imp_id = uuid.uuid4()
    task = Task(
        workspace_id=workspace_id,
        project_id=project_id,
        title="Задача из предложения",
        imp_id=imp_id,
    )
    db_session.add(task)
    await db_session.flush()

    assert task.imp_id == imp_id


async def test_notification_accepts_imp_proposed_and_rejects_unknown_kind(
    db_session: AsyncSession, workspace_id: uuid.UUID
) -> None:
    user = User(username=f"member-{uuid.uuid4().hex[:8]}", password_hash="hash")
    db_session.add(user)
    await db_session.flush()

    db_session.add(Notification(workspace_id=workspace_id, user_id=user.id, kind="imp_proposed"))
    await db_session.flush()

    db_session.add(Notification(workspace_id=workspace_id, user_id=user.id, kind="unknown_kind"))
    with pytest.raises(IntegrityError):
        await db_session.flush()
    await db_session.rollback()
