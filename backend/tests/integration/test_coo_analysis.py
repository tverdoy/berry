"""Анализ COO: агрегаты, находки, сессия роли `coo` и ход (D11, D12).

Проверяется состав контекста хода (только агрегаты метрик и сводки находок), отсутствие
в нём текстов задач, вопросов, ответов и значений payload handoff, отсутствие хода без
находок и идемпотентность повторного запуска по паре «проект и окно» (D11, D12).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from app.agent.models import (
    SESSION_ACTIVE,
    SESSION_KIND_ROLE,
    TURN_RUNNING,
    AgentMessage,
    AgentSession,
    AgentTurn,
)
from app.agent.turns import RUN_TURN_JOB
from app.coo.analysis import run_analysis
from app.coo.contracts import (
    ANALYSIS_RUNNING,
    ANALYSIS_SUCCEEDED,
    OBS_KIND_NODE,
    TRIGGER_MANUAL,
    TRIGGER_PERIODIC,
)
from app.coo.models import CooAnalysis, CooFinding, CooObservation
from app.coo.projection import DURATION_BOUNDS, empty_histogram, observe
from app.office.context import turn_system_prompt
from app.office.contracts import QUESTION_PENDING, STEP_QUEUED, TASK_IN_PROGRESS, TASK_NEW
from app.office.models import Question, Task, TaskStep
from app.office.roles import ROLE_COO
from app.worker.models import Job
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.agent_helpers import ModelSpec, seed_model_chain
from tests.helpers import ClientFactory, Team, create_team, csrf_headers, read_events

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
# Последнее изменение состояния задачи десять суток назад: задача без прогресса.
IDLE_SINCE = NOW - timedelta(days=10)
# Корзина закрытых суток, которая попадает в окно анализа.
CLOSED_DAY = datetime(2026, 12, 6, tzinfo=UTC)

ANALYSIS_URL = "/api/projects/{project_id}/coo/analysis"

# Приватные тексты офиса: в контекст хода COO они попасть не должны (D12).
PRIVATE_TASK_TITLE = "Приватное название задачи"
PRIVATE_TASK_DESCRIPTION = "Приватное описание задачи"
PRIVATE_QUESTION = "Приватный текст вопроса"
PRIVATE_ANSWER = "Приватный ответ человека"
PRIVATE_HANDOFF = "Приватное значение payload handoff"

PRIVATE_VALUES = (
    PRIVATE_TASK_TITLE,
    PRIVATE_TASK_DESCRIPTION,
    PRIVATE_QUESTION,
    PRIVATE_ANSWER,
    PRIVATE_HANDOFF,
)


def _histogram(values: list[float]) -> dict[str, Any]:
    histogram = empty_histogram(DURATION_BOUNDS)
    for value in values:
        histogram = observe(histogram, value)
    return histogram


async def _stuck_task(
    db_session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> Task:
    """Задача без прогресса: правило `stuck` создаёт находку."""

    task = Task(
        workspace_id=workspace_id,
        project_id=project_id,
        title=PRIVATE_TASK_TITLE,
        description=PRIVATE_TASK_DESCRIPTION,
        status=TASK_IN_PROGRESS,
        created_at=IDLE_SINCE,
        updated_at=IDLE_SINCE,
    )
    db_session.add(task)
    await db_session.flush()
    return task


async def _private_context(
    db_session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    task_id: uuid.UUID,
) -> None:
    """Шаг с payload handoff и вопросы с приватными текстами."""

    step = TaskStep(
        task_id=task_id,
        seq=1,
        role_key="developer",
        status=STEP_QUEUED,
        input_payload={"goal": PRIVATE_HANDOFF},
    )
    db_session.add(step)
    await db_session.flush()
    agent_session = AgentSession(
        workspace_id=workspace_id,
        project_id=project_id,
        title="Сессия роли",
        status=SESSION_ACTIVE,
        kind=SESSION_KIND_ROLE,
        role_key="developer",
        task_id=task_id,
    )
    db_session.add(agent_session)
    await db_session.flush()
    turn = AgentTurn(session_id=agent_session.id, status=TURN_RUNNING)
    db_session.add(turn)
    await db_session.flush()
    db_session.add(
        Question(
            workspace_id=workspace_id,
            project_id=project_id,
            task_id=task_id,
            step_id=step.id,
            session_id=agent_session.id,
            turn_id=turn.id,
            question=PRIVATE_QUESTION,
            status=QUESTION_PENDING,
            expires_at=NOW - timedelta(hours=2),
        )
    )
    db_session.add(
        Question(
            workspace_id=workspace_id,
            project_id=project_id,
            task_id=task_id,
            step_id=step.id,
            session_id=agent_session.id,
            turn_id=turn.id,
            question=PRIVATE_QUESTION,
            status="answered",
            answer=PRIVATE_ANSWER,
            expires_at=NOW - timedelta(hours=3),
            answered_at=NOW - timedelta(hours=1),
        )
    )
    await db_session.flush()


async def _seed_bucket(
    db_session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
) -> None:
    """Наблюдения метрик закрытых суток: агрегат попадает в контекст хода."""

    for seq, duration_ms in enumerate((10_000, 20_000, 30_000), start=1):
        db_session.add(
            CooObservation(
                workspace_id=workspace_id,
                project_id=project_id,
                event_seq=10_000 + seq,
                occurred_at=CLOSED_DAY + timedelta(hours=12),
                kind=OBS_KIND_NODE,
                node_type="agent",
                outcome="success",
                active_duration_ms=duration_ms,
                wall_duration_ms=duration_ms,
            )
        )
    await db_session.flush()


async def _context_of(db_session: AsyncSession, *, session_id: uuid.UUID) -> str:
    """Текст сообщений сессии: в нём живёт контекст хода COO."""

    messages = (
        (
            await db_session.execute(
                select(AgentMessage)
                .where(AgentMessage.session_id == session_id)
                .order_by(AgentMessage.seq)
            )
        )
        .scalars()
        .all()
    )
    return "\n".join(message.content for message in messages)


async def test_analysis_starts_turn_with_aggregates(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Анализ собирает агрегаты и находки и запускает ход роли `coo` (D12)."""

    await seed_model_chain(
        db_session,
        workspace_id=workspace_id,
        models=[ModelSpec(base_url="https://api.example.com/v1")],
    )
    task = await _stuck_task(db_session, workspace_id=workspace_id, project_id=project_id)
    await _seed_bucket(db_session, workspace_id=workspace_id, project_id=project_id)
    await db_session.commit()

    outcome = await run_analysis(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        trigger=TRIGGER_MANUAL,
        now=NOW,
    )
    await db_session.commit()

    assert outcome.created is True
    # В v2 при запуске хода COO анализ остаётся `running` до `finalize_analysis_by_turn`.
    assert outcome.analysis.status == ANALYSIS_RUNNING
    assert outcome.analysis.findings_count == 1
    assert [finding.kind for finding in outcome.findings] == ["stuck"]
    assert outcome.analysis.trigger == TRIGGER_MANUAL

    # Сессия роли `coo` без задачи: ход запускается по находкам.
    agent_session = (
        (
            await db_session.execute(
                select(AgentSession).where(
                    AgentSession.project_id == project_id,
                    AgentSession.role_key == ROLE_COO,
                )
            )
        )
        .scalars()
        .one()
    )
    assert agent_session.kind == SESSION_KIND_ROLE
    assert agent_session.task_id is None
    assert outcome.session_id == agent_session.id

    turn = await db_session.get(AgentTurn, outcome.turn_id)
    assert turn is not None
    assert turn.job_id is not None

    # Контекст хода: агрегаты метрик и сводка находок.
    context = await _context_of(db_session, session_id=agent_session.id)
    assert "cycle_time" in context
    assert "agent" in context
    assert "count=3" in context
    assert "kind=stuck" in context
    assert str(task.id) in context
    assert "consistency=" in context
    assert "base_seq=" in context

    # Журнал: анализ и находка опубликованы; `analysis_finished` публикуется после завершения хода.
    assert len(await read_events(db_session, event_type="coo.analysis_started")) == 1
    assert len(await read_events(db_session, event_type="coo.finding_detected")) == 1


async def test_turn_context_has_no_private_texts(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """В контексте и промпте COO нет текстов задач, вопросов, ответов и payload handoff (D12)."""

    await seed_model_chain(
        db_session,
        workspace_id=workspace_id,
        models=[ModelSpec(base_url="https://api.example.com/v1")],
    )
    task = await _stuck_task(db_session, workspace_id=workspace_id, project_id=project_id)
    await _private_context(
        db_session, workspace_id=workspace_id, project_id=project_id, task_id=task.id
    )
    await _seed_bucket(db_session, workspace_id=workspace_id, project_id=project_id)
    await db_session.commit()

    outcome = await run_analysis(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        trigger=TRIGGER_MANUAL,
        now=NOW,
    )
    await db_session.commit()

    assert outcome.turn_id is not None
    agent_session = await db_session.get(AgentSession, outcome.session_id)
    assert agent_session is not None
    context = await _context_of(db_session, session_id=agent_session.id)
    prompt = await turn_system_prompt(db_session, agent_session=agent_session)
    prompt_text = prompt or ""

    for value in PRIVATE_VALUES:
        assert value not in context
        assert value not in prompt_text

    # В доказательствах находок приватных текстов тоже нет.
    for finding in outcome.findings:
        evidence = str(finding.evidence)
        for value in PRIVATE_VALUES:
            assert value not in evidence

    # И в журнале: payload событий состоит из идентификаторов и чисел.
    events = await read_events(
        db_session,
        types=("coo.analysis_started", "coo.analysis_finished", "coo.finding_detected"),
    )
    assert events
    for event in events:
        payload = str(event.payload)
        for value in PRIVATE_VALUES:
            assert value not in payload


async def test_analysis_without_findings_starts_no_turn(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Без находок ход не запускается: расхода не происходит (D12)."""

    await seed_model_chain(
        db_session,
        workspace_id=workspace_id,
        models=[ModelSpec(base_url="https://api.example.com/v1")],
    )
    db_session.add(
        Task(
            workspace_id=workspace_id,
            project_id=project_id,
            title=PRIVATE_TASK_TITLE,
            description=PRIVATE_TASK_DESCRIPTION,
            status=TASK_NEW,
            updated_at=NOW,
        )
    )
    await db_session.commit()

    outcome = await run_analysis(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        trigger=TRIGGER_MANUAL,
        now=NOW,
    )
    await db_session.commit()

    assert outcome.analysis.status == ANALYSIS_SUCCEEDED
    assert outcome.analysis.findings_count == 0
    assert outcome.findings == ()
    assert outcome.session_id is None
    assert outcome.turn_id is None

    sessions = (
        (await db_session.execute(select(AgentSession).where(AgentSession.role_key == ROLE_COO)))
        .scalars()
        .all()
    )
    assert sessions == []
    turns = (await db_session.execute(select(AgentTurn))).scalars().all()
    assert turns == []
    jobs = (await db_session.execute(select(Job).where(Job.type == RUN_TURN_JOB))).scalars().all()
    assert jobs == []


async def test_repeated_analysis_keeps_one_analysis_and_findings(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Повторный запуск того же окна не создаёт второй анализ и второй набор находок (D11)."""

    await seed_model_chain(
        db_session,
        workspace_id=workspace_id,
        models=[ModelSpec(base_url="https://api.example.com/v1")],
    )
    await _stuck_task(db_session, workspace_id=workspace_id, project_id=project_id)
    await db_session.commit()

    first = await run_analysis(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        trigger=TRIGGER_MANUAL,
        now=NOW,
    )
    await db_session.commit()
    second = await run_analysis(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        trigger=TRIGGER_MANUAL,
        now=NOW,
    )
    await db_session.commit()

    assert first.created is True
    assert second.created is False
    assert second.analysis.id == first.analysis.id
    assert len(second.findings) == 1
    # Второго хода нет: расхода не происходит.
    assert second.turn_id is None

    analyses = (
        (await db_session.execute(select(CooAnalysis).where(CooAnalysis.project_id == project_id)))
        .scalars()
        .all()
    )
    assert len(analyses) == 1
    findings = (
        (await db_session.execute(select(CooFinding).where(CooFinding.project_id == project_id)))
        .scalars()
        .all()
    )
    assert len(findings) == 1
    turns = (await db_session.execute(select(AgentTurn))).scalars().all()
    assert len(turns) == 1
    assert len(await read_events(db_session, event_type="coo.analysis_finished")) == 1


async def test_repeated_analysis_detects_findings_of_later_state(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """Повторный запуск подхватывает находку, появившуюся после первого запуска (D11).

    Периодическая задача закрывает пару «проект и окно» раньше человека: если в этот
    момент находки ещё нет, ручной запуск должен её увидеть. Второй анализ, второй
    набор находок и второй ход при этом не создаются.
    """

    await seed_model_chain(
        db_session,
        workspace_id=workspace_id,
        models=[ModelSpec(base_url="https://api.example.com/v1")],
    )
    db_session.add(
        Task(
            workspace_id=workspace_id,
            project_id=project_id,
            title=PRIVATE_TASK_TITLE,
            description=PRIVATE_TASK_DESCRIPTION,
            status=TASK_NEW,
            updated_at=NOW,
        )
    )
    await db_session.commit()

    first = await run_analysis(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        trigger=TRIGGER_PERIODIC,
        now=NOW,
    )
    await db_session.commit()
    assert first.created is True
    assert first.analysis.findings_count == 0
    assert first.turn_id is None

    # Задача застряла: повторный запуск того же окна должен её увидеть.
    await _stuck_task(db_session, workspace_id=workspace_id, project_id=project_id)
    await db_session.commit()

    second = await run_analysis(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        trigger=TRIGGER_MANUAL,
        now=NOW,
    )
    await db_session.commit()

    assert second.created is False
    assert second.analysis.id == first.analysis.id
    assert second.analysis.findings_count == 1
    assert [finding.kind for finding in second.findings] == ["stuck"]
    # Ход запускается: находка новая.
    assert second.turn_id is not None

    analyses = (
        (await db_session.execute(select(CooAnalysis).where(CooAnalysis.project_id == project_id)))
        .scalars()
        .all()
    )
    assert len(analyses) == 1
    findings = (
        (await db_session.execute(select(CooFinding).where(CooFinding.project_id == project_id)))
        .scalars()
        .all()
    )
    assert len(findings) == 1
    turns = (await db_session.execute(select(AgentTurn))).scalars().all()
    assert len(turns) == 1
    assert len(await read_events(db_session, event_type="coo.analysis_started")) == 1
    assert len(await read_events(db_session, event_type="coo.analysis_finished")) == 1
    assert len(await read_events(db_session, event_type="coo.finding_detected")) == 1


async def _create_project(team: Team, *, name: str = "Product") -> str:
    response = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/projects",
        json={"name": name},
        headers=csrf_headers(team.owner.csrf),
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


async def test_manual_run_returns_analysis_and_requires_coo_run(
    client_factory: ClientFactory,
    db_session: AsyncSession,
    request_context: None,
) -> None:
    """Ручной запуск: владелец запускает, участник без права `coo.run` получает 403 (D11)."""

    team = await create_team(client_factory, roles=("member",))
    project_id = await _create_project(team)

    allowed = await team.owner.client.post(
        ANALYSIS_URL.format(project_id=project_id),
        headers=csrf_headers(team.owner.csrf),
    )

    assert allowed.status_code == 200, allowed.text
    body = allowed.json()
    assert body["project_id"] == project_id
    assert body["status"] == ANALYSIS_SUCCEEDED
    assert body["created"] is True
    assert body["findings_count"] == 0
    assert body["turn_id"] is None

    refused = await team.by_role("member").client.post(
        ANALYSIS_URL.format(project_id=project_id),
        headers=csrf_headers(team.by_role("member").csrf),
    )

    assert refused.status_code == 403
    denied = await read_events(db_session, event_type="identity.access_denied")
    assert denied[-1].payload["action"] == "coo.run"
    assert denied[-1].payload["reason"] == "insufficient_role"


async def test_manual_run_without_csrf_is_refused(
    client_factory: ClientFactory,
    request_context: None,
) -> None:
    """Изменяющий запрос без CSRF-токена отклоняется (D15)."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)

    response = await team.owner.client.post(ANALYSIS_URL.format(project_id=project_id))

    assert response.status_code == 403
