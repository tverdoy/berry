"""Интеграционные тесты Engineering Ops & Closed-Loop Learning v2 (Группа 8, D12)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from app.coo.analysis import enqueue_project_analyses, finalize_analysis_by_turn, run_analysis
from app.coo.contracts import (
    ANALYSIS_FAILED,
    ANALYSIS_RUNNING,
    ANALYSIS_SUCCEEDED,
    ERROR_IMP_ALREADY_CONVERTED,
    ERROR_IMP_ALREADY_DECIDED,
    ERROR_IMP_COOLDOWN_ACTIVE,
    FINDING_CONVERTED,
    FINDING_DISMISSED,
    FINDING_KIND_FAILURE_CLUSTER,
    FINDING_OPEN,
    IMPACT_IMPROVED,
    IMPACT_PENDING,
    METRIC_FAILURE_REASON,
    OBS_KIND_NODE,
    SEVERITY_CRITICAL,
    SUBJECT_PROJECT,
    TRIGGER_MANUAL,
)
from app.coo.detection import DetectedFinding
from app.coo.findings import record_finding
from app.coo.health import check_board_health
from app.coo.improvements import CooConflictError, create_improvement
from app.coo.metrics import metrics_freshness, read_series
from app.coo.models import CooAnalysis, CooObservation
from app.coo.projection import coo_metrics_projection
from app.coo.triage import (
    convert_improvement,
    decide_improvement,
    evaluate_improvement_impact,
)
from app.events.projections import catch_up
from app.events.publisher import publish
from app.identity.models import Project, Workspace
from app.office.contracts import TASK_DONE, TASK_IN_PROGRESS
from app.office.events import TASK_COMMENT_ADDED
from app.office.models import Task
from app.worker.models import Job
from app.workflow.contracts import RUN_RUNNING, RUN_WAITING_HUMAN
from app.workflow.events import NODE_FINISHED, RUN_CANCELLED, RUN_FINISHED
from app.workflow.models import ExecutionRun, WorkflowPlan, WorkflowVersion
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


async def _seed_project(session: AsyncSession) -> tuple[Workspace, Project]:
    ws = Workspace(name="Ops WS", slug=f"ops-{uuid.uuid4().hex[:8]}")
    session.add(ws)
    await session.flush()
    proj = Project(workspace_id=ws.id, name="Ops Project", visibility="workspace")
    session.add(proj)
    await session.flush()
    return ws, proj


async def test_coo_observations_projection_percentiles_and_project_lag(
    session_factory: async_sessionmaker[AsyncSession],
    request_context: None,
) -> None:
    """8.1: Идемпотентная проекция, точные p50/p90 с 1-го дня, watermark-only и project lag."""

    async with session_factory() as db_session:
        ws, proj = await _seed_project(db_session)
        _, other_proj = await _seed_project(db_session)
        task = Task(
            workspace_id=ws.id,
            project_id=proj.id,
            title="Задача телеметрии",
            description="",
            status=TASK_IN_PROGRESS,
        )
        db_session.add(task)
        await db_session.flush()
        run_id = uuid.uuid4()

        for idx, dur_ms in enumerate((1000, 2000, 3000, 4000, 5000), start=1):
            await publish(
                db_session,
                event_type=NODE_FINISHED,
                payload={
                    "entity_id": str(uuid.uuid4()),
                    "workspace_id": str(ws.id),
                    "project_id": str(proj.id),
                    "task_id": str(task.id),
                    "run_id": str(run_id),
                    "node_key": "dev",
                    "node_type": "agent",
                    "profile_key": "developer",
                    "status": "succeeded",
                    "outcome": "success",
                    "duration_ms": dur_ms,
                },
                idempotency_key=f"obs-node-{idx}-{uuid.uuid4()}",
                workspace_id=ws.id,
                project_id=proj.id,
                task_id=task.id,
            )
        # Отмена прогона не должна учитываться как ошибка.
        await publish(
            db_session,
            event_type=RUN_CANCELLED,
            payload={
                "entity_id": str(run_id),
                "workspace_id": str(ws.id),
                "project_id": str(proj.id),
                "task_id": str(task.id),
                "run_id": str(run_id),
                "plan_id": str(uuid.uuid4()),
                "version_id": str(uuid.uuid4()),
                "status": "cancelled",
            },
            idempotency_key=f"obs-cancel-{uuid.uuid4()}",
            workspace_id=ws.id,
            project_id=proj.id,
            task_id=task.id,
        )
        # Коммит обязателен, чтобы `only_below_xmin=True` в `catch_up()` увидел события.
        await db_session.commit()
        ws_id = ws.id
        proj_id = proj.id
        other_proj_id = other_proj.id

    async with session_factory() as db_session:
        # Событие чужого проекта не увеличивает lag нашего проекта.
        fresh_before = await metrics_freshness(db_session, project_id=proj_id, workspace_id=ws_id)
        fresh_other = await metrics_freshness(
            db_session, project_id=other_proj_id, workspace_id=ws_id
        )
        assert fresh_before.lag_events == 6
        assert fresh_other.lag_events == 0

        await catch_up(db_session, coo_metrics_projection)
        await db_session.commit()
        snap = await coo_metrics_projection.snapshot(db_session)
        assert snap["watermark_only"] is True
        assert "rows" not in snap

        now = datetime.now(UTC) + timedelta(minutes=1)
        series = await read_series(
            db_session,
            workspace_id=ws_id,
            project_id=proj_id,
            window_start=now - timedelta(days=1),
            window_end=now,
            metric_key="cycle_time",
        )
        assert len(series) == 1
        assert series[0].count == 5
        assert series[0].p50 == pytest.approx(3.0)
        assert series[0].p90 == pytest.approx(4.6)

        failures = await read_series(
            db_session,
            workspace_id=ws_id,
            project_id=proj_id,
            window_start=now - timedelta(days=1),
            window_end=now,
            metric_key=METRIC_FAILURE_REASON,
        )
        assert failures == []


async def test_board_health_monitor_excludes_waiting_human_and_comments(
    db_session: AsyncSession,
    request_context: None,
) -> None:
    """8.2: Монитор здоровья исключает `waiting_human` и комментарии, не создавая LLM-вызовов."""

    ws, proj = await _seed_project(db_session)
    old = datetime.now(UTC) - timedelta(days=2)
    task = Task(
        workspace_id=ws.id,
        project_id=proj.id,
        title="Зависшая задача",
        description="",
        status=TASK_IN_PROGRESS,
        created_at=old,
        updated_at=old,
    )
    db_session.add(task)
    await db_session.flush()

    # Свежий комментарий не должен сбрасывать таймер застревания задачи.
    await publish(
        db_session,
        event_type=TASK_COMMENT_ADDED,
        payload={
            "entity_id": str(uuid.uuid4()),
            "workspace_id": str(ws.id),
            "project_id": str(proj.id),
            "task_id": str(task.id),
            "content_length": 12,
        },
        idempotency_key=f"comment-{uuid.uuid4()}",
        workspace_id=ws.id,
        project_id=proj.id,
        task_id=task.id,
    )

    plan = WorkflowPlan(workspace_id=ws.id, project_id=proj.id, task_id=task.id)
    db_session.add(plan)
    await db_session.flush()
    ver = WorkflowVersion(plan_id=plan.id, version=1, status="active", definition={})
    db_session.add(ver)
    await db_session.flush()

    task2 = Task(
        workspace_id=ws.id,
        project_id=proj.id,
        title="Вторая задача с активным прогоном",
        description="",
        status=TASK_DONE,
        created_at=old,
        updated_at=old,
    )
    db_session.add(task2)
    await db_session.flush()
    plan2 = WorkflowPlan(workspace_id=ws.id, project_id=proj.id, task_id=task2.id)
    db_session.add(plan2)
    await db_session.flush()
    ver2 = WorkflowVersion(plan_id=plan2.id, version=1, status="active", definition={})
    db_session.add(ver2)
    await db_session.flush()

    waiting_run = ExecutionRun(
        workspace_id=ws.id,
        project_id=proj.id,
        task_id=task.id,
        plan_id=plan.id,
        version_id=ver.id,
        status=RUN_WAITING_HUMAN,
        started_at=old,
        updated_at=old,
    )
    running_run = ExecutionRun(
        workspace_id=ws.id,
        project_id=proj.id,
        task_id=task2.id,
        plan_id=plan2.id,
        version_id=ver2.id,
        status=RUN_RUNNING,
        started_at=old,
        updated_at=old,
    )
    db_session.add_all([waiting_run, running_run])
    await db_session.flush()

    report = await check_board_health(db_session, workspace_id=ws.id, project_id=proj.id)
    assert len(report.stalled_tasks) == 1
    assert report.stalled_tasks[0].task_id == task.id
    # `waiting_human` НЕ в списке застрявших, а `running` — в списке.
    assert [item.run_id for item in report.stalled_runs] == [running_run.id]


async def test_partial_unique_findings_cooldown_triage_and_closed_loop_impact(
    db_session: AsyncSession,
    request_context: None,
) -> None:
    """8.2–8.4: Частичный индекс находок, cooldown, FOR UPDATE триаж и проверка эффекта."""

    ws, proj = await _seed_project(db_session)
    now = datetime.now(UTC)
    analysis = CooAnalysis(
        workspace_id=ws.id,
        project_id=proj.id,
        window_start=now - timedelta(days=7),
        window_end=now,
        status=ANALYSIS_SUCCEEDED,
        trigger=TRIGGER_MANUAL,
        consistency="current",
        base_seq=1,
    )
    db_session.add(analysis)
    await db_session.flush()

    # Два разных `error_code` сосуществуют одновременно как открытые находки.
    det_timeout = DetectedFinding(
        kind=FINDING_KIND_FAILURE_CLUSTER,
        severity=SEVERITY_CRITICAL,
        subject_type=SUBJECT_PROJECT,
        subject_id=str(proj.id),
        metric_key=METRIC_FAILURE_REASON,
        dimension="provider_timeout",
        observed_value=0.6,
        threshold=0.4,
        evidence={"error_code": "provider_timeout", "dimension": "provider_timeout"},
    )
    det_sandbox = DetectedFinding(
        kind=FINDING_KIND_FAILURE_CLUSTER,
        severity=SEVERITY_CRITICAL,
        subject_type=SUBJECT_PROJECT,
        subject_id=str(proj.id),
        metric_key=METRIC_FAILURE_REASON,
        dimension="sandbox_unavailable",
        observed_value=0.5,
        threshold=0.4,
        evidence={"error_code": "sandbox_unavailable", "dimension": "sandbox_unavailable"},
    )
    rec1 = await record_finding(
        db_session,
        workspace_id=ws.id,
        project_id=proj.id,
        analysis_id=analysis.id,
        detection=det_timeout,
    )
    rec2 = await record_finding(
        db_session,
        workspace_id=ws.id,
        project_id=proj.id,
        analysis_id=analysis.id,
        detection=det_sandbox,
    )
    assert rec1.created is True
    assert rec2.created is True

    # Создаём IMP и отклоняем -> cooldown + находка переходит в `dismissed`.
    imp_rej = await create_improvement(
        db_session,
        workspace_id=ws.id,
        project_id=proj.id,
        title="Повторяемый провал timeout",
        summary="Добавить retry",
        problem="Слишком много provider_timeout",
        category="model",
        proposed_change="Увеличить таймаут и добавить fallback",
        dedup_key="model:failure_cluster:provider_timeout",
        finding_ids=[rec1.finding.id],
        analysis_id=analysis.id,
        now=now,
    )
    await decide_improvement(
        db_session, improvement=imp_rej, decision="rejected", comment="Неактуально", actor_id=None
    )
    await db_session.refresh(rec1.finding)
    assert rec1.finding.status == FINDING_DISMISSED

    # Повторное решение отдаёт точный 409 код `imp_already_decided`.
    with pytest.raises(CooConflictError) as exc_decided:
        await decide_improvement(
            db_session, improvement=imp_rej, decision="accepted", comment=None, actor_id=None
        )
    assert exc_decided.value.code == ERROR_IMP_ALREADY_DECIDED

    # После `dismissed` та же аномалия снова создаёт открытую находку (partial unique index).
    rec1_again = await record_finding(
        db_session,
        workspace_id=ws.id,
        project_id=proj.id,
        analysis_id=analysis.id,
        detection=det_timeout,
    )
    assert rec1_again.created is True
    assert rec1_again.finding.id != rec1.finding.id
    assert rec1_again.finding.status == FINDING_OPEN

    # Повторный IMP с тем же `dedup_key` в период cooldown отклоняется.
    with pytest.raises(CooConflictError) as exc_cd:
        await create_improvement(
            db_session,
            workspace_id=ws.id,
            project_id=proj.id,
            title="Новая попытка retry",
            summary="Повтор",
            problem="Всё ещё timeout",
            dedup_key="model:failure_cluster:provider_timeout",
            finding_ids=[rec1_again.finding.id],
            analysis_id=analysis.id,
            now=now + timedelta(days=1),
        )
    assert exc_cd.value.code == ERROR_IMP_COOLDOWN_ACTIVE

    # Конвертация принятого IMP сохраняет `problem` + `proposed_change` и проверяет эффект.
    imp_ok = await create_improvement(
        db_session,
        workspace_id=ws.id,
        project_id=proj.id,
        title="Стабилизировать песочницу",
        summary="Прогрев образов",
        problem="Частые сбои sandbox_unavailable",
        category="environment",
        proposed_change="Настроить pre-warm среды",
        finding_ids=[rec2.finding.id],
        analysis_id=analysis.id,
        now=now,
    )
    imp_ok.metric_snapshot_before = {
        "captured_at": now.isoformat(),
        "metric_key": "cycle_time",
        "dimension": "agent",
        "observed_value": 100.0,
        "samples": 5,
    }
    await decide_improvement(
        db_session, improvement=imp_ok, decision="accepted", comment="Берём", actor_id=None
    )
    task = await convert_improvement(db_session, improvement=imp_ok, actor_id=None, now=now)
    assert "Частые сбои sandbox_unavailable" in task.description
    assert "Настроить pre-warm среды" in task.description
    assert imp_ok.impact_status == IMPACT_PENDING
    await db_session.refresh(rec2.finding)
    assert rec2.finding.status == FINDING_CONVERTED

    with pytest.raises(CooConflictError) as exc_conv:
        await convert_improvement(db_session, improvement=imp_ok, actor_id=None, now=now)
    assert exc_conv.value.code == ERROR_IMP_ALREADY_CONVERTED

    # Закрываем задачу и добавляем улучшенные наблюдения -> `impact_status == 'improved'`.
    done_at = now + timedelta(days=1)
    task.status = TASK_DONE
    task.updated_at = done_at
    for i in range(4):
        db_session.add(
            CooObservation(
                workspace_id=ws.id,
                project_id=proj.id,
                event_seq=900000 + i,
                event_txid=10,
                occurred_at=done_at + timedelta(hours=i + 1),
                kind=OBS_KIND_NODE,
                node_type="agent",
                active_duration_ms=40000,
                wall_duration_ms=40000,
            )
        )
    await db_session.flush()
    await evaluate_improvement_impact(
        db_session, improvement=imp_ok, now=done_at + timedelta(days=8)
    )
    assert imp_ok.impact_status == IMPACT_IMPROVED


async def test_per_project_enqueue_and_async_analysis_finalize(
    db_session: AsyncSession,
    request_context: None,
) -> None:
    """8.3: `enqueue_project_analyses` ставит per-project задачи, статус обновляется по ходу."""

    ws, proj = await _seed_project(db_session)
    db_session.add(
        Task(
            workspace_id=ws.id,
            project_id=proj.id,
            title="Активная задача",
            description="",
            status=TASK_IN_PROGRESS,
        )
    )
    await db_session.flush()

    queued = await enqueue_project_analyses(db_session)
    assert queued >= 1
    jobs = list(
        (await db_session.execute(select(Job).where(Job.type == "coo.analyze_project")))
        .scalars()
        .all()
    )
    assert any(j.payload.get("project_id") == str(proj.id) for j in jobs)

    # Проверяем асинхронную финализацию `CooAnalysis` по завершению хода.
    turn_id = uuid.uuid4()
    now = datetime.now(UTC)
    analysis = CooAnalysis(
        workspace_id=ws.id,
        project_id=proj.id,
        window_start=now - timedelta(days=7),
        window_end=now,
        status=ANALYSIS_RUNNING,
        trigger=TRIGGER_MANUAL,
        turn_id=turn_id,
    )
    db_session.add(analysis)
    await db_session.flush()

    finalized = await finalize_analysis_by_turn(
        db_session, turn_id=turn_id, succeeded=False, error_code="provider_timeout"
    )
    assert finalized is not None
    assert finalized.status == ANALYSIS_FAILED
    assert finalized.error_code == "provider_timeout"
    # Повторный запуск на том же окне разрешён после `failed`.
    outcome = await run_analysis(
        db_session,
        workspace_id=ws.id,
        project_id=proj.id,
        trigger=TRIGGER_MANUAL,
        window_start=analysis.window_start,
        window_end=analysis.window_end,
    )
    assert outcome.analysis.id == analysis.id
    assert outcome.analysis.status in (ANALYSIS_RUNNING, ANALYSIS_SUCCEEDED)
    _ = RUN_FINISHED
