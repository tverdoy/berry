"""Сбор агрегатов и находок COO: анализ проекта, сессия роли `coo` и ход (D11, D12).

Анализ отвечает на пару «проект и окно»: повторный запуск возвращает существующий
анализ и не создаёт второй анализ, второй набор находок и второй ход (D11). Правила
детекции при повторном запуске проверяются заново: изменившееся состояние проекта не
должно ждать следующих суток, а ход запускается только по новым находкам.

Контекст хода COO собирается из агрегатов метрик и сводок находок: числа, коды,
идентификаторы, окно, базовое значение, порог, `consistency` и `base_seq`. Тексты задач,
вопросов, ответов, значения payload handoff и содержимое планов в контекст не попадают:
в слое COO они не читаются (D12, D16).

События `coo.analysis_started`, `coo.analysis_finished` и `coo.finding_detected`
публикуются в той же транзакции, что и запись анализа и находки (D16).

Слой COO не смотрит в `app.identity`: права проверяет только policy-слой (D1).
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
    ANALYSIS_RUNNING,
    ANALYSIS_SUCCEEDED,
    CONSISTENCY_CURRENT,
    CONSISTENCY_EVENTUAL,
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
from app.coo.metrics import MetricSeries, closed_window, metrics_freshness, read_series
from app.coo.models import CooAnalysis, CooFinding
from app.core.config import Settings, get_settings
from app.core.context import Actor, get_actor
from app.core.logging import get_logger
from app.events.publisher import publish
from app.observability.metrics import record_coo_analysis, record_coo_finding
from app.observability.tracing import start_coo_analysis_span
from app.office.models import Task
from app.office.roles import ROLE_COO
from app.workflow.models import WorkflowRun

log = get_logger(__name__)

# Тип периодической задачи анализа: регистрация в `PERIODIC_JOBS` — в
# `app.worker.queue`, обработчик — в `app.worker.handlers` (D11).
ANALYSIS_JOB = "coo.analyze"

# Название сессии роли COO: у сессии нет задачи, она живёт ради хода анализа (D12).
COO_SESSION_TITLE = "Анализ COO"

# Результаты анализа в метрике `coo_analyses_total` (D16).
RESULT_SUCCEEDED = "succeeded"
RESULT_REUSED = "reused"


@dataclass(frozen=True, slots=True)
class AnalysisOutcome:
    """Итог анализа COO: запись анализа, находки, ход и признак нового анализа."""

    analysis: CooAnalysis
    findings: tuple[CooFinding, ...]
    created: bool
    session_id: uuid.UUID | None = None
    turn_id: uuid.UUID | None = None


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
    """Анализ проекта за окно: агрегаты, находки, сессия роли `coo` и ход (D11, D12).

    Повторный запуск для той же пары «проект и окно» не создаёт второй анализ, второй
    набор находок и второй ход: возвращается уже завершённый анализ (D11).

    Без находок ход не запускается и расхода не происходит (D12).
    """

    settings = get_settings()
    moment = now or datetime.now(UTC)
    default_start, default_end = closed_window(days=settings.coo_baseline_days, now=moment)
    start = window_start or default_start
    end = window_end or default_end
    subject = actor if actor is not None else get_actor()

    with start_coo_analysis_span(project_id=str(project_id), trigger=trigger):
        started = time.monotonic()
        analysis, created = await _open_analysis(
            session,
            workspace_id=workspace_id,
            project_id=project_id,
            window_start=start,
            window_end=end,
            trigger=trigger,
            moment=moment,
            actor=subject,
        )
        # Повторный запуск для той же пары «проект и окно» не создаёт второй анализ,
        # второй набор находок и второй ход (D11). Правила детекции при этом проверяются
        # заново: изменившееся состояние проекта не должно ждать следующих суток.
        detections = await _detect(
            session,
            workspace_id=workspace_id,
            project_id=project_id,
            window_start=start,
            window_end=end,
            moment=moment,
            settings=settings,
        )
        freshness = await metrics_freshness(session)
        consistency = CONSISTENCY_EVENTUAL if freshness.eventual else CONSISTENCY_CURRENT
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
        # Находки этого анализа: сохранённые ранее и созданные сейчас. Находка, созданная
        # прошлым анализом, этому анализу не принадлежит (D11).
        own = await _analysis_findings(session, analysis_id=analysis.id)
        aggregates = await read_series(
            session,
            workspace_id=workspace_id,
            project_id=project_id,
            window_start=start,
            window_end=end,
            now=moment,
        )
        session_id, turn_id = await _start_coo_turn(
            session,
            workspace_id=workspace_id,
            project_id=project_id,
            window_start=start,
            window_end=end,
            consistency=consistency,
            base_seq=freshness.last_seq,
            lag_events=freshness.lag_events,
            aggregates=aggregates,
            # Ход запускается только по новым находкам: повторный запуск не плодит ходы (D11).
            findings=own if fresh else [],
            actor=subject,
        )
        analysis.status = ANALYSIS_SUCCEEDED
        analysis.findings_count = len(own)
        analysis.consistency = consistency
        analysis.base_seq = freshness.last_seq
        analysis.finished_at = moment
        await session.flush()
        await publish(
            session,
            event_type=COO_ANALYSIS_FINISHED,
            payload={
                "entity_id": str(analysis.id),
                "workspace_id": str(workspace_id),
                "project_id": str(project_id),
                "window_start": start,
                "window_end": end,
                "status": analysis.status,
                "trigger": analysis.trigger,
                "findings_count": analysis.findings_count,
                "consistency": consistency,
                "base_seq": freshness.last_seq,
            },
            idempotency_key=f"coo_analysis:{analysis.id}:finished",
            workspace_id=workspace_id,
            actor=subject,
        )
        # Переиспользованный анализ — повторный запуск, а не новый анализ (D11).
        result = RESULT_SUCCEEDED if created else RESULT_REUSED
        record_coo_analysis(result=result, duration=time.monotonic() - started)
        return AnalysisOutcome(
            analysis=analysis,
            findings=tuple(own),
            created=created,
            session_id=session_id,
            turn_id=turn_id,
        )


async def analyze_projects(
    session: AsyncSession,
    *,
    now: datetime | None = None,
    actor: Actor | None = None,
) -> list[AnalysisOutcome]:
    """Периодический обход проектов: анализ там, где в окне была работа (D11).

    Обход идёт по проектам с задачами, обновлёнными в окне, и с прогонами, начатыми в
    окне: анализ проекта без работы не несёт смысла.
    """

    settings = get_settings()
    moment = now or datetime.now(UTC)
    window_start, window_end = closed_window(days=settings.coo_baseline_days, now=moment)
    outcomes: list[AnalysisOutcome] = []
    for workspace_id, project_id in await _candidate_projects(session, window_start=window_start):
        try:
            # Savepoint: сбой анализа одного проекта не отменяет остальные.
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


async def _candidate_projects(
    session: AsyncSession, *, window_start: datetime
) -> list[tuple[uuid.UUID, uuid.UUID]]:
    """Проекты с работой в окне: пары «workspace, проект»."""

    task_rows = (
        await session.execute(
            select(Task.workspace_id, Task.project_id)
            .where(Task.updated_at >= window_start)
            .distinct()
        )
    ).all()
    run_rows = (
        await session.execute(
            select(WorkflowRun.workspace_id, WorkflowRun.project_id)
            .where(WorkflowRun.started_at >= window_start)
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
) -> tuple[CooAnalysis, bool]:
    """Находит или создаёт запись анализа для пары «проект и окно» (D11)."""

    stmt = select(CooAnalysis).where(
        CooAnalysis.project_id == project_id,
        CooAnalysis.window_start == window_start,
        CooAnalysis.window_end == window_end,
    )
    existing = (await session.execute(stmt)).scalars().first()
    if existing is not None:
        return existing, False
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
        # Savepoint: гонка двух запусков не отменяет транзакцию вызывающего.
        async with session.begin_nested():
            session.add(analysis)
            await session.flush()
    except IntegrityError:
        current = (await session.execute(stmt)).scalars().first()
        if current is None:
            raise
        return current, False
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
    return analysis, True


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
    """Правила детекции проекта: застревания и аномалии базового окна (D5, D6)."""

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


async def _start_coo_turn(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    window_start: datetime,
    window_end: datetime,
    consistency: str,
    base_seq: int,
    lag_events: int,
    aggregates: Sequence[MetricSeries],
    findings: Sequence[CooFinding],
    actor: Actor | None,
) -> tuple[uuid.UUID | None, uuid.UUID | None]:
    """Сессия роли `coo` и ход с контекстом из агрегатов (D12).

    Без находок ход не запускается: расхода не происходит (D12).
    """

    if not findings:
        return None, None
    agent_session = await _create_coo_session(
        session, workspace_id=workspace_id, project_id=project_id, actor=actor
    )
    content = build_context(
        project_id=project_id,
        window_start=window_start,
        window_end=window_end,
        consistency=consistency,
        base_seq=base_seq,
        lag_events=lag_events,
        aggregates=aggregates,
        findings=findings,
    )
    try:
        sent = await send_message(session, agent_session=agent_session, content=content)
    except ModelNotConfiguredError:
        # Для роли не назначена модель: анализ и находки сохранены, ход не запущен.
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
    """Сессия роли `coo`: без задачи и шага, только ради хода анализа (D12)."""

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
) -> str:
    """Контекст хода COO: агрегаты метрик и сводки находок (D12).

    В контекст попадают только числа, коды, идентификаторы, окно и положение проекции:
    тексты задач, вопросов, ответов и значения payload handoff не читаются и не
    передаются (D12, D16).
    """

    lines = [
        f"Анализ COO по проекту {project_id}.",
        f"Окно: {_stamp(window_start)} — {_stamp(window_end)}.",
        f"Проекция метрик: consistency={consistency}, base_seq={base_seq}, "
        f"lag_events={lag_events}.",
        "",
        "Агрегаты метрик окна (metric_key, dimension, count, sum, mean, p50, p90):",
    ]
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
            f"metric_key={finding.metric_key or '-'} | "
            f"observed={_number(finding.observed_value)} | "
            f"baseline={_number(finding.baseline_value)} | "
            f"threshold={_number(finding.threshold)} | tentative={finding.tentative}"
            for finding in findings
        )
    else:
        lines.append("- нет")
    lines.append("")
    lines.append(
        "Оформи предложение улучшения через тулз imp_create: перечисли в finding_ids "
        "идентификаторы finding_id находок этого анализа."
    )
    return "\n".join(lines)


async def _analysis_findings(session: AsyncSession, *, analysis_id: uuid.UUID) -> list[CooFinding]:
    """Находки анализа: они уже сохранены, повторный запуск их не дублирует."""

    stmt = (
        select(CooFinding)
        .where(CooFinding.analysis_id == analysis_id)
        .order_by(CooFinding.detected_at, CooFinding.id)
    )
    return list((await session.execute(stmt)).scalars().all())


def _stamp(moment: datetime) -> str:
    """Момент времени в ISO-формате UTC: у всех чисел контекста одинаковый вид."""

    return moment.astimezone(UTC).isoformat()


def _number(value: float | None) -> str:
    """Число агрегата короткой строкой; отсутствующее значение помечено прочерком."""

    if value is None:
        return "-"
    return f"{value:.6g}"
