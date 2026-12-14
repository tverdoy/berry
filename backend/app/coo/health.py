"""Детерминированный монитор здоровья доски без LLM и без одноразовых находок (v2, D12).

Вычисляет операционные застревания на лету по текущему состоянию БД и журналу:
- задачи без прогресса (комментарии `task.comment_added` и события COO НЕ сбрасывают таймер!);
- активные прогоны `ExecutionRun` в статусе `running` (нормальное ожидание `waiting_human`
  исключено: ночное ожидание ответа человека не является застреванием!);
- предложения улучшения `proposed` с просроченным триажем (`imp_triage_stalled`, без
  автоматического отклонения!);
- истёкшие ожидания человека (вопросы/подтверждения) и просроченные lease узлов.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.models import AgentSession
from app.coo.contracts import (
    FINDING_KIND_IMP_TRIAGE_STALLED,
    FINDING_KIND_STUCK,
    IMP_PROPOSED,
    SEVERITY_CRITICAL,
    SEVERITY_WARNING,
    SUBJECT_APPROVAL,
    SUBJECT_ATTEMPT,
    SUBJECT_IMP,
    SUBJECT_QUESTION,
    SUBJECT_RUN,
    SUBJECT_TASK,
)
from app.coo.events import (
    COO_ANALYSIS_FINISHED,
    COO_ANALYSIS_STARTED,
    COO_FINDING_DETECTED,
    IMP_CONVERTED,
    IMP_CREATED,
    IMP_DECIDED,
)
from app.coo.models import Improvement
from app.core.config import Settings, get_settings
from app.events.models import Event
from app.office.contracts import (
    APPROVAL_PENDING,
    QUESTION_PENDING,
    TASK_AWAITING_ACCEPTANCE,
    TASK_BLOCKED_ON_HUMAN,
    TASK_IN_PROGRESS,
)
from app.office.events import TASK_COMMENT_ADDED
from app.office.models import Approval, Question, Task
from app.workflow.contracts import ATTEMPT_RUNNING, RUN_RUNNING
from app.workflow.models import ExecutionRun, NodeExecution

# Задачи в активной работе (комментарии и события COO не сбрасывают застревание).
HEALTH_TASK_STATUSES = (TASK_IN_PROGRESS, TASK_BLOCKED_ON_HUMAN, TASK_AWAITING_ACCEPTANCE)
# Прогоны, которые обязаны двигаться сами: `waiting_human` сознательно ИСКЛЮЧЁН (D12).
HEALTH_ACTIVE_RUN_STATUSES = (RUN_RUNNING,)

# События, не являющиеся реальным прогрессом задачи/прогона.
NON_PROGRESS_EVENT_TYPES = (
    TASK_COMMENT_ADDED,
    COO_ANALYSIS_STARTED,
    COO_ANALYSIS_FINISHED,
    COO_FINDING_DETECTED,
    IMP_CREATED,
    IMP_DECIDED,
    IMP_CONVERTED,
)


@dataclass(frozen=True, slots=True)
class HealthAlert:
    """Живой операционный сигнал монитора здоровья доски (не пишется в `coo_findings`)."""

    kind: str
    severity: str
    subject_type: str
    subject_id: str
    task_id: uuid.UUID | None
    run_id: uuid.UUID | None
    idle_seconds: float
    threshold_seconds: float
    status: str
    last_event_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class BoardHealthReport:
    """Снимок здоровья доски проекта на текущий момент без запуска LLM."""

    project_id: uuid.UUID
    checked_at: datetime
    stalled_tasks: tuple[HealthAlert, ...]
    stalled_runs: tuple[HealthAlert, ...]
    stalled_imp_triage: tuple[HealthAlert, ...]
    expired_human_waits: tuple[HealthAlert, ...]
    expired_leases: tuple[HealthAlert, ...]

    @property
    def total_alerts(self) -> int:
        return (
            len(self.stalled_tasks)
            + len(self.stalled_runs)
            + len(self.stalled_imp_triage)
            + len(self.expired_human_waits)
            + len(self.expired_leases)
        )


def is_task_stalled(
    *,
    status: str,
    last_progress_at: datetime,
    now: datetime,
    threshold_seconds: int,
) -> bool:
    """Чистое правило: задача застряла, если активна и без прогресса дольше порога."""

    if status not in HEALTH_TASK_STATUSES:
        return False
    return (now - last_progress_at).total_seconds() > threshold_seconds


def is_run_stalled(
    *,
    status: str,
    last_progress_at: datetime,
    now: datetime,
    threshold_seconds: int,
) -> bool:
    """Чистое правило: `waiting_human` НИКОГДА не считается застреванием прогона."""

    if status not in HEALTH_ACTIVE_RUN_STATUSES:
        return False
    return (now - last_progress_at).total_seconds() > threshold_seconds


def is_imp_triage_stalled(
    *,
    status: str,
    created_at: datetime,
    now: datetime,
    triage_timeout_seconds: int,
) -> bool:
    """Чистое правило: предложение `proposed` ждёт триажа дольше `imp_triage_timeout`."""

    if status != IMP_PROPOSED:
        return False
    return (now - created_at).total_seconds() > triage_timeout_seconds


async def _last_task_real_progress(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    task_ids: Sequence[uuid.UUID],
    since: datetime | None = None,
) -> dict[uuid.UUID, datetime]:
    """Последнее реальное событие прогресса по задачам (с partition pruning по `occurred_at`)."""

    if not task_ids:
        return {}
    identifiers = [str(task_id) for task_id in task_ids]
    key = func.coalesce(Event.payload["task_id"].astext, Event.payload["entity_id"].astext)
    filters: list[Any] = [
        Event.workspace_id == workspace_id,
        Event.type.notin_(NON_PROGRESS_EVENT_TYPES),
        or_(Event.project_id == project_id, Event.project_id.is_(None)),
        key.in_(identifiers),
    ]
    if since is not None:
        filters.append(Event.occurred_at >= since)
    stmt = select(key, func.max(Event.occurred_at)).where(*filters).group_by(key)
    result: dict[uuid.UUID, datetime] = {}
    for identifier, moment in (await session.execute(stmt)).all():
        if identifier is None or moment is None:
            continue
        try:
            parsed = uuid.UUID(str(identifier))
        except ValueError:
            continue
        result[parsed] = moment
    return result


async def _last_run_real_progress(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    run_ids: Sequence[uuid.UUID],
    since: datetime | None = None,
) -> dict[uuid.UUID, datetime]:
    """Последнее реальное событие прогресса по прогонам (с partition pruning по `occurred_at`)."""

    if not run_ids:
        return {}
    identifiers = [str(run_id) for run_id in run_ids]
    key = Event.payload["run_id"].astext
    filters: list[Any] = [
        Event.workspace_id == workspace_id,
        Event.type.notin_(NON_PROGRESS_EVENT_TYPES),
        or_(Event.project_id == project_id, Event.project_id.is_(None)),
        key.in_(identifiers),
    ]
    if since is not None:
        filters.append(Event.occurred_at >= since)
    stmt = select(key, func.max(Event.occurred_at)).where(*filters).group_by(key)
    result: dict[uuid.UUID, datetime] = {}
    for identifier, moment in (await session.execute(stmt)).all():
        if identifier is None or moment is None:
            continue
        try:
            parsed = uuid.UUID(str(identifier))
        except ValueError:
            continue
        result[parsed] = moment
    return result


async def check_board_health(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    now: datetime | None = None,
    settings: Settings | None = None,
) -> BoardHealthReport:
    """Вычисляет текущее здоровье доски проекта без LLM и без мутации БД (D12)."""

    moment = now or datetime.now(UTC)
    cfg = settings or get_settings()

    # 1. Задачи без прогресса (комментарии не сбрасывают таймер).
    tasks = list(
        (
            await session.execute(
                select(Task).where(
                    Task.workspace_id == workspace_id,
                    Task.project_id == project_id,
                    Task.status.in_(HEALTH_TASK_STATUSES),
                )
            )
        )
        .scalars()
        .all()
    )
    task_cutoff = moment - timedelta(seconds=max(cfg.coo_stuck_task_seconds * 2, 86400))
    task_progress = await _last_task_real_progress(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        task_ids=[t.id for t in tasks],
        since=task_cutoff,
    )
    stalled_tasks: list[HealthAlert] = []
    for task in tasks:
        last_event = task_progress.get(task.id)
        reference = last_event or task.created_at
        if is_task_stalled(
            status=task.status,
            last_progress_at=reference,
            now=moment,
            threshold_seconds=cfg.coo_stuck_task_seconds,
        ):
            stalled_tasks.append(
                HealthAlert(
                    kind=FINDING_KIND_STUCK,
                    severity=SEVERITY_WARNING,
                    subject_type=SUBJECT_TASK,
                    subject_id=str(task.id),
                    task_id=task.id,
                    run_id=None,
                    idle_seconds=(moment - reference).total_seconds(),
                    threshold_seconds=float(cfg.coo_stuck_task_seconds),
                    status=task.status,
                    last_event_at=last_event,
                )
            )

    # 2. Активные прогоны `running` без прогресса (`waiting_human` сознательно исключён!).
    runs = list(
        (
            await session.execute(
                select(ExecutionRun).where(
                    ExecutionRun.workspace_id == workspace_id,
                    ExecutionRun.project_id == project_id,
                    ExecutionRun.status.in_(HEALTH_ACTIVE_RUN_STATUSES),
                )
            )
        )
        .scalars()
        .all()
    )
    run_cutoff = moment - timedelta(seconds=max(cfg.coo_stuck_run_seconds * 2, 86400))
    run_progress = await _last_run_real_progress(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        run_ids=[r.id for r in runs],
        since=run_cutoff,
    )
    stalled_runs: list[HealthAlert] = []
    for run in runs:
        last_event = run_progress.get(run.id)
        reference = last_event or run.started_at
        if is_run_stalled(
            status=run.status,
            last_progress_at=reference,
            now=moment,
            threshold_seconds=cfg.coo_stuck_run_seconds,
        ):
            stalled_runs.append(
                HealthAlert(
                    kind=FINDING_KIND_STUCK,
                    severity=SEVERITY_WARNING,
                    subject_type=SUBJECT_RUN,
                    subject_id=str(run.id),
                    task_id=run.task_id,
                    run_id=run.id,
                    idle_seconds=(moment - reference).total_seconds(),
                    threshold_seconds=float(cfg.coo_stuck_run_seconds),
                    status=run.status,
                    last_event_at=last_event,
                )
            )

    # 3. Предложения улучшения с просроченным триажем (никогда не отклоняются автоматически).
    proposed_imps = list(
        (
            await session.execute(
                select(Improvement).where(
                    Improvement.workspace_id == workspace_id,
                    Improvement.project_id == project_id,
                    Improvement.status == IMP_PROPOSED,
                )
            )
        )
        .scalars()
        .all()
    )
    stalled_imp_triage: list[HealthAlert] = []
    for imp in proposed_imps:
        if is_imp_triage_stalled(
            status=imp.status,
            created_at=imp.created_at,
            now=moment,
            triage_timeout_seconds=cfg.coo_imp_triage_timeout_seconds,
        ):
            stalled_imp_triage.append(
                HealthAlert(
                    kind=FINDING_KIND_IMP_TRIAGE_STALLED,
                    severity=SEVERITY_WARNING,
                    subject_type=SUBJECT_IMP,
                    subject_id=str(imp.id),
                    task_id=imp.task_id,
                    run_id=None,
                    idle_seconds=(moment - imp.created_at).total_seconds(),
                    threshold_seconds=float(cfg.coo_imp_triage_timeout_seconds),
                    status=imp.status,
                )
            )

    # 4. Просроченные вопросы и подтверждения человека.
    expired_waits: list[HealthAlert] = []
    questions = list(
        (
            await session.execute(
                select(Question).where(
                    Question.workspace_id == workspace_id,
                    Question.project_id == project_id,
                    Question.status == QUESTION_PENDING,
                    Question.expires_at <= moment,
                )
            )
        )
        .scalars()
        .all()
    )
    for q in questions:
        expired_waits.append(
            HealthAlert(
                kind=FINDING_KIND_STUCK,
                severity=SEVERITY_CRITICAL,
                subject_type=SUBJECT_QUESTION,
                subject_id=str(q.id),
                task_id=q.task_id,
                run_id=None,
                idle_seconds=(moment - q.expires_at).total_seconds(),
                threshold_seconds=0.0,
                status=q.status,
            )
        )

    project_tasks_subq = select(Task.id).where(
        Task.workspace_id == workspace_id, Task.project_id == project_id
    )
    project_sessions_subq = select(AgentSession.id).where(
        AgentSession.workspace_id == workspace_id,
        AgentSession.project_id == project_id,
    )
    approvals = list(
        (
            await session.execute(
                select(Approval)
                .where(
                    Approval.status == APPROVAL_PENDING,
                    Approval.expires_at <= moment,
                    or_(
                        Approval.task_id.in_(project_tasks_subq),
                        Approval.session_id.in_(project_sessions_subq),
                    ),
                )
                .limit(200)
            )
        )
        .scalars()
        .all()
    )
    for appr in approvals:
        expired_waits.append(
            HealthAlert(
                kind=FINDING_KIND_STUCK,
                severity=SEVERITY_CRITICAL,
                subject_type=SUBJECT_APPROVAL,
                subject_id=str(appr.id),
                task_id=appr.task_id,
                run_id=appr.run_id,
                idle_seconds=(moment - appr.expires_at).total_seconds(),
                threshold_seconds=0.0,
                status=appr.status,
            )
        )

    # 5. Истёкшие lease узлов исполнения.
    expired_leases: list[HealthAlert] = []
    executions = list(
        (
            await session.execute(
                select(NodeExecution)
                .join(ExecutionRun, ExecutionRun.id == NodeExecution.run_id)
                .where(
                    ExecutionRun.workspace_id == workspace_id,
                    ExecutionRun.project_id == project_id,
                    NodeExecution.status == ATTEMPT_RUNNING,
                    NodeExecution.lease_expires_at.is_not(None),
                    NodeExecution.lease_expires_at <= moment,
                )
            )
        )
        .scalars()
        .all()
    )
    for exc in executions:
        if exc.lease_expires_at is None:
            continue
        expired_leases.append(
            HealthAlert(
                kind=FINDING_KIND_STUCK,
                severity=SEVERITY_CRITICAL,
                subject_type=SUBJECT_ATTEMPT,
                subject_id=str(exc.id),
                task_id=exc.task_id,
                run_id=exc.run_id,
                idle_seconds=(moment - exc.lease_expires_at).total_seconds(),
                threshold_seconds=0.0,
                status=exc.status,
            )
        )

    return BoardHealthReport(
        project_id=project_id,
        checked_at=moment,
        stalled_tasks=tuple(stalled_tasks),
        stalled_runs=tuple(stalled_runs),
        stalled_imp_triage=tuple(stalled_imp_triage),
        expired_human_waits=tuple(expired_waits),
        expired_leases=tuple(expired_leases),
    )
