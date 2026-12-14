"""Ретроспективный цикл Engineering Ops: per-project задачи, статус и блок при лаге (v2, D12).

- Периодическая задача `coo.analyze` лишь ставит отдельные задачи `coo.analyze_project`
  по каждому активному проекту (без единой долгой транзакции по всем проектам).
- Если `lag_events > coo_max_lag_events`, генерация IMP (запуск LLM-хода) блокируется.
- Если запущен диагностический ход агента, `CooAnalysis` остаётся в `running` до фактического
  завершения хода (`finalize_analysis_by_turn` переводит в `succeeded`/`failed`).
- Контекст хода содержит `analysis_id`, метрики, находки и историю открытых/отклонённых IMP
  (с редакцией секретов), чтобы агент не дублировал отклонённые идеи в период cooldown.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.errors import ModelNotConfiguredError
from app.agent.events import AGENT_SESSION_CREATED
from app.agent.models import SESSION_ACTIVE, SESSION_KIND_ROLE, AgentSession
from app.agent.turns import send_message
from app.coo.contracts import (
    ANALYSIS_FAILED,
    ANALYSIS_RUNNING,
    ANALYSIS_SUCCEEDED,
    CONSISTENCY_CURRENT,
    CONSISTENCY_EVENTUAL,
    IMP_OPEN_STATUSES,
    IMP_REJECTED,
    TRIGGER_PERIODIC,
)
from app.coo.detection import (
    DetectedFinding,
    DetectionThresholds,
    detect_anomalies,
    detect_stuck,
)
from app.coo.events import COO_ANALYSIS_FINISHED, COO_ANALYSIS_STARTED
from app.coo.findings import record_finding
from app.coo.metrics import (
    MetricSeries,
    metrics_freshness,
    read_series,
    rolling_window,
)
from app.coo.models import CooAnalysis, CooFinding, Improvement
from app.coo.triage import check_pending_impacts
from app.core.config import Settings, get_settings
from app.core.context import Actor, get_actor
from app.core.logging import get_logger
from app.core.redaction import redact_text
from app.events.publisher import publish
from app.observability.metrics import record_coo_analysis, record_coo_finding
from app.observability.tracing import start_coo_analysis_span
from app.office.models import Task
from app.office.roles import ROLE_COO
from app.worker.queue import enqueue
from app.workflow.models import ExecutionRun

log = get_logger(__name__)

ANALYSIS_JOB = "coo.analyze"
ANALYSIS_PROJECT_JOB = "coo.analyze_project"
COO_SESSION_TITLE = "Анализ Engineering Ops"

RESULT_SUCCEEDED = "succeeded"
RESULT_REUSED = "reused"


@dataclass(frozen=True, slots=True)
class AnalysisOutcome:
    """Итог запуска анализа проекта."""

    analysis: CooAnalysis
    findings: tuple[CooFinding, ...]
    created: bool
    session_id: uuid.UUID | None = None
    turn_id: uuid.UUID | None = None
    blocked_by_lag: bool = False


async def run_analysis(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    trigger: str,
    window_start: datetime | None = None,
    window_end: datetime | None = None,
    now: datetime | None = None,
    actor: Actor | None = None,
) -> AnalysisOutcome:
    """Анализ одного проекта: детекция, проверка лага, асинхронный диагностический ход (D12)."""

    settings = get_settings()
    moment = now or datetime.now(UTC)
    default_start, default_end = rolling_window(days=settings.coo_window_days, now=moment)
    start = window_start or default_start
    end = window_end or default_end
    subject = actor if actor is not None else get_actor()

    with start_coo_analysis_span(project_id=str(project_id), trigger=trigger):
        started = time.monotonic()
        # Попутно проверяем замкнутый эффект уже внедрённых улучшений этого проекта.
        await check_pending_impacts(session, project_id=project_id, now=moment)

        analysis, created, restarted = await _open_analysis(
            session,
            workspace_id=workspace_id,
            project_id=project_id,
            window_start=start,
            window_end=end,
            trigger=trigger,
            moment=moment,
            actor=subject,
        )
        detections = await _detect(
            session,
            workspace_id=workspace_id,
            project_id=project_id,
            window_start=start,
            window_end=end,
            moment=moment,
            settings=settings,
        )
        freshness = await metrics_freshness(
            session, project_id=project_id, workspace_id=workspace_id
        )
        consistency = CONSISTENCY_EVENTUAL if freshness.eventual else CONSISTENCY_CURRENT
        lag_blocked = freshness.lag_events > settings.coo_max_lag_events

        fresh: list[CooFinding] = []
        for detection in detections:
            recorded = await record_finding(
                session,
                workspace_id=workspace_id,
                project_id=project_id,
                analysis_id=analysis.id,
                detection=detection,
                consistency=consistency,
                base_seq=freshness.last_seq,
                lag_events=freshness.lag_events,
                actor=subject,
            )
            if recorded.created:
                fresh.append(recorded.finding)
                record_coo_finding(kind=detection.kind, severity=detection.severity)

        own = await _analysis_findings(session, analysis_id=analysis.id)
        aggregates = await read_series(
            session,
            workspace_id=workspace_id,
            project_id=project_id,
            window_start=start,
            window_end=end,
            now=moment,
        )

        session_id: uuid.UUID | None = None
        turn_id: uuid.UUID | None = None
        findings_for_turn = fresh or (own if restarted else [])
        if not lag_blocked and findings_for_turn:
            recent_imps = await _recent_improvements_for_context(
                session, project_id=project_id, now=moment
            )
            session_id, turn_id = await _start_coo_turn(
                session,
                workspace_id=workspace_id,
                project_id=project_id,
                analysis_id=analysis.id,
                window_start=start,
                window_end=end,
                consistency=consistency,
                base_seq=freshness.last_seq,
                lag_events=freshness.lag_events,
                aggregates=aggregates,
                findings=own,
                recent_improvements=recent_imps,
                actor=subject,
            )
        elif lag_blocked and fresh:
            log.warning(
                "coo.analysis.imp_blocked_by_lag",
                project_id=str(project_id),
                lag_events=freshness.lag_events,
                max_lag=settings.coo_max_lag_events,
            )

        analysis.findings_count = len(own)
        analysis.consistency = consistency
        analysis.base_seq = freshness.last_seq
        analysis.session_id = session_id or analysis.session_id
        analysis.turn_id = turn_id or analysis.turn_id

        if turn_id is not None:
            # Асинхронный статус: `CooAnalysis` остаётся `running` до завершения хода LLM.
            analysis.status = ANALYSIS_RUNNING
            analysis.finished_at = None
            analysis.error_code = None
            await session.flush()
        else:
            analysis.status = ANALYSIS_SUCCEEDED
            analysis.finished_at = moment
            analysis.error_code = None
            await session.flush()
            await _publish_analysis_finished(
                session,
                analysis=analysis,
                consistency=consistency,
                base_seq=freshness.last_seq,
                actor=subject,
            )

        result = RESULT_SUCCEEDED if created else RESULT_REUSED
        record_coo_analysis(result=result, duration=time.monotonic() - started)
        return AnalysisOutcome(
            analysis=analysis,
            findings=tuple(own),
            created=created,
            session_id=session_id,
            turn_id=turn_id,
            blocked_by_lag=lag_blocked,
        )


async def finalize_analysis_by_turn(
    session: AsyncSession,
    *,
    turn_id: uuid.UUID,
    succeeded: bool,
    error_code: str | None = None,
    now: datetime | None = None,
) -> CooAnalysis | None:
    """Обновляет статус `CooAnalysis` по фактическому завершению хода агента (D12)."""

    analysis = (
        await session.execute(
            select(CooAnalysis)
            .where(CooAnalysis.turn_id == turn_id, CooAnalysis.status == ANALYSIS_RUNNING)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if analysis is None:
        return None
    moment = now or datetime.now(UTC)
    analysis.status = ANALYSIS_SUCCEEDED if succeeded else ANALYSIS_FAILED
    analysis.error_code = None if succeeded else (error_code or "turn_failed")
    analysis.finished_at = moment
    await session.flush()
    await _publish_analysis_finished(
        session,
        analysis=analysis,
        consistency=analysis.consistency or CONSISTENCY_CURRENT,
        base_seq=analysis.base_seq,
        actor=None,
    )
    return analysis


async def enqueue_project_analyses(
    session: AsyncSession,
    *,
    now: datetime | None = None,
) -> int:
    """Ставит отдельные задачи `coo.analyze_project` по каждому активному проекту (D12)."""

    settings = get_settings()
    moment = now or datetime.now(UTC)
    window_start, _ = rolling_window(days=settings.coo_window_days, now=moment)
    candidates = await _candidate_projects(session, window_start=window_start)
    for workspace_id, project_id in candidates:
        await enqueue(
            session,
            type=ANALYSIS_PROJECT_JOB,
            payload={
                "workspace_id": str(workspace_id),
                "project_id": str(project_id),
                "trigger": TRIGGER_PERIODIC,
            },
            queue="default",
        )
    return len(candidates)


async def analyze_projects(
    session: AsyncSession,
    *,
    now: datetime | None = None,
    actor: Actor | None = None,
) -> list[AnalysisOutcome]:
    """Синхронный обход проектов (для прямых тестов и обратной совместимости)."""

    settings = get_settings()
    moment = now or datetime.now(UTC)
    window_start, window_end = rolling_window(days=settings.coo_window_days, now=moment)
    outcomes: list[AnalysisOutcome] = []
    for workspace_id, project_id in await _candidate_projects(session, window_start=window_start):
        try:
            async with session.begin_nested():
                outcome = await run_analysis(
                    session,
                    workspace_id=workspace_id,
                    project_id=project_id,
                    trigger=TRIGGER_PERIODIC,
                    window_start=window_start,
                    window_end=window_end,
                    now=moment,
                    actor=actor,
                )
        except Exception:
            log.exception("coo.analysis.project_failed", project_id=str(project_id))
            continue
        outcomes.append(outcome)
    return outcomes


async def _publish_analysis_finished(
    session: AsyncSession,
    *,
    analysis: CooAnalysis,
    consistency: str,
    base_seq: int | None,
    actor: Actor | None,
) -> None:
    await publish(
        session,
        event_type=COO_ANALYSIS_FINISHED,
        payload={
            "entity_id": str(analysis.id),
            "workspace_id": str(analysis.workspace_id),
            "project_id": str(analysis.project_id),
            "window_start": analysis.window_start,
            "window_end": analysis.window_end,
            "status": analysis.status,
            "trigger": analysis.trigger,
            "findings_count": analysis.findings_count,
            "consistency": consistency,
            "base_seq": base_seq,
        },
        idempotency_key=f"coo_analysis:{analysis.id}:finished:{analysis.status}",
        workspace_id=analysis.workspace_id,
        actor=actor,
    )


async def _candidate_projects(
    session: AsyncSession, *, window_start: datetime
) -> list[tuple[uuid.UUID, uuid.UUID]]:
    task_rows = (
        await session.execute(
            select(Task.workspace_id, Task.project_id)
            .where(Task.updated_at >= window_start)
            .distinct()
        )
    ).all()
    run_rows = (
        await session.execute(
            select(ExecutionRun.workspace_id, ExecutionRun.project_id)
            .where(ExecutionRun.started_at >= window_start)
            .distinct()
        )
    ).all()
    projects: dict[uuid.UUID, uuid.UUID] = {}
    for workspace_id, project_id in (*task_rows, *run_rows):
        projects.setdefault(project_id, workspace_id)
    return [(workspace_id, project_id) for project_id, workspace_id in projects.items()]


async def _open_analysis(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    window_start: datetime,
    window_end: datetime,
    trigger: str,
    moment: datetime,
    actor: Actor | None,
) -> tuple[CooAnalysis, bool, bool]:
    stmt = select(CooAnalysis).where(
        CooAnalysis.project_id == project_id,
        CooAnalysis.window_start == window_start,
        CooAnalysis.window_end == window_end,
    )
    existing = (await session.execute(stmt)).scalars().first()
    if existing is not None:
        restarted = False
        if existing.status == ANALYSIS_FAILED:
            existing.status = ANALYSIS_RUNNING
            existing.error_code = None
            existing.finished_at = None
            await session.flush()
            restarted = True
        return existing, False, restarted
    analysis = CooAnalysis(
        workspace_id=workspace_id,
        project_id=project_id,
        window_start=window_start,
        window_end=window_end,
        status=ANALYSIS_RUNNING,
        findings_count=0,
        trigger=trigger,
        started_at=moment,
    )
    try:
        async with session.begin_nested():
            session.add(analysis)
            await session.flush()
    except IntegrityError:
        current = (await session.execute(stmt)).scalars().first()
        if current is None:
            raise
        return current, False, False
    await publish(
        session,
        event_type=COO_ANALYSIS_STARTED,
        payload={
            "entity_id": str(analysis.id),
            "workspace_id": str(workspace_id),
            "project_id": str(project_id),
            "window_start": window_start,
            "window_end": window_end,
            "trigger": trigger,
        },
        idempotency_key=f"coo_analysis:{analysis.id}:started",
        workspace_id=workspace_id,
        actor=actor,
    )
    return analysis, True, False


async def _detect(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    window_start: datetime,
    window_end: datetime,
    moment: datetime,
    settings: Settings,
) -> list[DetectedFinding]:
    thresholds = DetectionThresholds.from_settings(settings)
    stuck = await detect_stuck(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        now=moment,
        thresholds=thresholds,
    )
    anomalies = await detect_anomalies(
        session,
        workspace_id=workspace_id,
        project_id=project_id,
        window_start=window_start,
        window_end=window_end,
        now=moment,
        thresholds=thresholds,
    )
    return [*stuck, *anomalies]


async def _recent_improvements_for_context(
    session: AsyncSession, *, project_id: uuid.UUID, now: datetime
) -> list[Improvement]:
    """Открытые и недавно отклонённые (в cooldown) предложения для защиты от дублей."""

    stmt = (
        select(Improvement)
        .where(
            Improvement.project_id == project_id,
            Improvement.status.in_((*IMP_OPEN_STATUSES, IMP_REJECTED)),
        )
        .order_by(Improvement.created_at.desc())
        .limit(20)
    )
    rows = list((await session.execute(stmt)).scalars().all())
    return [
        row
        for row in rows
        if row.status in IMP_OPEN_STATUSES
        or (row.cooldown_until is not None and row.cooldown_until > now)
    ]


async def _start_coo_turn(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    analysis_id: uuid.UUID,
    window_start: datetime,
    window_end: datetime,
    consistency: str,
    base_seq: int,
    lag_events: int,
    aggregates: Sequence[MetricSeries],
    findings: Sequence[CooFinding],
    recent_improvements: Sequence[Improvement],
    actor: Actor | None,
) -> tuple[uuid.UUID | None, uuid.UUID | None]:
    if not findings:
        return None, None
    agent_session = await _create_coo_session(
        session, workspace_id=workspace_id, project_id=project_id, actor=actor
    )
    content = build_context(
        project_id=project_id,
        analysis_id=analysis_id,
        window_start=window_start,
        window_end=window_end,
        consistency=consistency,
        base_seq=base_seq,
        lag_events=lag_events,
        aggregates=aggregates,
        findings=findings,
        recent_improvements=recent_improvements,
    )
    try:
        sent = await send_message(session, agent_session=agent_session, content=content)
    except ModelNotConfiguredError:
        log.warning("coo.analysis.model_not_configured", project_id=str(project_id))
        return agent_session.id, None
    return agent_session.id, sent.turn.id


async def _create_coo_session(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    actor: Actor | None,
) -> AgentSession:
    agent_session = AgentSession(
        workspace_id=workspace_id,
        project_id=project_id,
        title=COO_SESSION_TITLE,
        status=SESSION_ACTIVE,
        kind=SESSION_KIND_ROLE,
        role_key=ROLE_COO,
        task_id=None,
        step_id=None,
    )
    session.add(agent_session)
    await session.flush()
    await publish(
        session,
        event_type=AGENT_SESSION_CREATED,
        payload={
            "entity_id": str(agent_session.id),
            "project_id": str(project_id),
            "title_length": len(COO_SESSION_TITLE),
        },
        idempotency_key=f"agent_session:{agent_session.id}:created",
        workspace_id=workspace_id,
        actor=actor,
    )
    return agent_session


def build_context(
    *,
    project_id: uuid.UUID,
    window_start: datetime,
    window_end: datetime,
    consistency: str,
    base_seq: int,
    lag_events: int,
    aggregates: Sequence[MetricSeries],
    findings: Sequence[CooFinding],
    analysis_id: uuid.UUID | None = None,
    recent_improvements: Sequence[Improvement] = (),
) -> str:
    """Контекст диагностического хода Engineering Ops с анти-повтором отклонённых IMP."""

    lines = [
        f"Анализ Engineering Ops (COO) по проекту {project_id}.",
        f"analysis_id={analysis_id}" if analysis_id is not None else "",
        f"Окно: {_stamp(window_start)} — {_stamp(window_end)}.",
        f"Проекция метрик: consistency={consistency}, base_seq={base_seq}, "
        f"lag_events={lag_events}.",
        "",
        "Агрегаты метрик окна (metric_key, dimension, count, sum, mean, p50, p90):",
    ]
    lines = [line for line in lines if line != "" or line == ""]
    if aggregates:
        lines.extend(
            f"- {item.metric_key} | {item.dimension or '-'} | count={item.count} | "
            f"sum={_number(item.sum_value)} | mean={_number(item.mean)} | "
            f"p50={_number(item.p50)} | p90={_number(item.p90)}"
            for item in aggregates
        )
    else:
        lines.append("- нет данных")
    lines.append("")
    lines.append(f"Находки ({len(findings)}):")
    if findings:
        lines.extend(
            f"- finding_id={finding.id} | kind={finding.kind} | severity={finding.severity} | "
            f"subject_type={finding.subject_type} | subject_id={finding.subject_id} | "
            f"dimension={finding.dimension or '-'} | metric_key={finding.metric_key or '-'} | "
            f"observed={_number(finding.observed_value)} | "
            f"baseline={_number(finding.baseline_value)} | "
            f"threshold={_number(finding.threshold)} | tentative={finding.tentative}"
            for finding in findings
        )
    else:
        lines.append("- нет")

    if recent_improvements:
        lines.append("")
        lines.append("Открытые и недавно отклонённые предложения (НЕ дублируй в период cooldown):")
        for imp in recent_improvements:
            comment = redact_text(imp.decision_comment or "")[:200] if imp.decision_comment else "-"
            lines.append(
                f"- imp_id={imp.id} | status={imp.status} | dedup_key={imp.dedup_key or '-'} | "
                f"title={redact_text(imp.title)[:120]} | comment={comment}"
            )

    lines.append("")
    lines.append(
        "Используй диагностические тулзы (coo_query_metrics, coo_list_incident_samples, "
        "coo_list_improvements, coo_read_profile_config, coo_read_workflow_plan), "
        "затем оформи доказательное предложение через imp_create с analysis_id, category, "
        "proposed_change и finding_ids этого анализа."
    )
    return "\n".join(lines)


async def _analysis_findings(session: AsyncSession, *, analysis_id: uuid.UUID) -> list[CooFinding]:
    stmt = (
        select(CooFinding)
        .where(CooFinding.analysis_id == analysis_id)
        .order_by(CooFinding.detected_at, CooFinding.id)
    )
    return list((await session.execute(stmt)).scalars().all())


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat()


def _number(value: float | None) -> str:
    if value is None:
        return "-"
    return f"{value:.6g}"
