"""Интеграционные тесты Group 7 (v2): профили, навыки, плейбуки, DAG-движок, `spec` и `steering`.

Проверяются ключевые контракты единого durable DAG-движка v2:
- CRUD `AgentProfile`, `ProjectSkill`, `PlaybookTemplate` и открытое чтение (`role.read`);
- переключение режимов `Coordinator` / `Direct Pair Mode` и `AGENTS.md` с редакцией секретов;
- редактирование `spec`-артефактов (`PATCH /artifacts/{id}` + ревизии + `artifact.updated`);
- терминальное завершение без `human_approval` (`code_review`);
- `parallel_fanout` + `join` (`fail_fast` с отменой соседей и изоляция `fanout_group_id`);
- `merge` через `git merge-tree --write-tree` (чистое слияние и исход `conflict`);
- `command_gate` (`shell_exec = disabled` → `command_gate_forbidden`, сбой → отчёт-артефакт);
- горячая замена `plan_change` (`409 plan_change_conflicts_with_active_nodes`, активация
  `ExecutionRun.version_id` и истечение срока → `expired`);
- атомарный учёт `AgentUsage` → `ExecutionRun.spent_cost_usd`/`spent_tokens`, `rework_limit`
  строго на rework, 403 на снятие потолков бюджета для `member`, запрет `restart` на финальных;
- безмодельные ожидания в `/queues`, проброс `approval.comment` в rework, live `steering`
  и `open_surface("settings", section="tools")`.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from app.agent.adapters import Usage
from app.agent.models import AgentSession, AgentTurn
from app.agent.usage import record_usage
from app.core.config import get_settings
from app.core.redaction import redact_text
from app.office.artifacts import create_artifact
from app.office.context import load_repo_rules_from_dir
from app.office.contracts import (
    ARTIFACT_REPORT,
    ARTIFACT_SPEC,
    TASK_CANCELLED,
    TASK_DONE,
)
from app.office.events import ARTIFACT_UPDATED
from app.office.models import Approval, Artifact, Question, Task
from app.office.tools.open_surface import OpenSurfaceTool
from app.tools.contracts import TOOL_MODE_DISABLED, ToolRunContext
from app.tools.models import ProjectRepository, ProjectToolPolicy
from app.workflow import attempts, engine, runs
from app.workflow.catalog import PlanDefinition
from app.workflow.contracts import (
    ATTEMPT_CANCELLED,
    ATTEMPT_FAILED,
    ATTEMPT_SUCCEEDED,
    ATTEMPT_WAITING_HUMAN,
    ERROR_COMMAND_GATE_FORBIDDEN,
    ERROR_REWORK_LIMIT_REACHED,
    OUTCOME_CONFLICT,
    OUTCOME_FAILURE,
    OUTCOME_REWORK,
    OUTCOME_SUCCESS,
    RUN_COMPLETED,
    RUN_FAILED,
    VERSION_ACTIVE,
    VERSION_EXPIRED,
)
from app.workflow.events import (
    PLAN_VERSION_ACTIVATED,
    STEERING_SENT,
)
from app.workflow.events import (
    VERSION_EXPIRED as EVENT_VERSION_EXPIRED,
)
from app.workflow.models import ExecutionRun, NodeExecution, WorkflowVersion
from app.workflow.recover import recover_runs
from app.workflow.steering import pop_pending_steering_notes_for_turn
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.agent_helpers import ModelSpec, seed_model_chain
from tests.helpers import ClientFactory, Team, create_team, csrf_headers, read_events
from tests.workflow_helpers import create_task, finish_attempt_with_turn, save_plan, start_run


async def _create_project(team: Team, *, name: str = "Mission") -> uuid.UUID:
    response = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/projects",
        json={"name": name, "visibility": "workspace"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert response.status_code == 201, response.text
    return uuid.UUID(str(response.json()["id"]))


async def _tick(db_session: AsyncSession, run: ExecutionRun) -> None:
    job = await engine.enqueue_tick(db_session, run=run, task_id=run.task_id)
    await engine.execution_tick_handler(db_session, job)
    await db_session.commit()


async def _git(cwd: Path, *args: str) -> str:
    git_bin = shutil.which("git") or "/usr/bin/git"
    proc = await asyncio.create_subprocess_exec(
        git_bin,
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "user.name=Berry",
        "-c",
        "user.email=berry@example.com",
        *args,
        cwd=str(cwd),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    assert proc.returncode == 0, f"git {args} failed: {stderr.decode()}"
    return stdout.decode().strip()


async def test_v2_profiles_skills_playbooks_crud_and_role_read_open(
    client_factory: ClientFactory,
) -> None:
    """CRUD профилей, навыков, плейбуков для `owner` (403 для `member`) и открытый `role.read`."""

    team = await create_team(client_factory, roles=("member",))
    member = team.by_role("member")
    project_id = await _create_project(team)

    # 1. Профиль агента: owner создаёт и обновляет, member получает 403 на запись, но 200 на чтение.
    profile_payload = {
        "role_key": "sec_auditor",
        "name": "Аудитор безопасности",
        "purpose": "Проверяет угрозы и права доступа",
        "instructions": "Ищи SSRF и утечки секретов.",
        "tool_groups": ["repo_read", "office_core"],
    }
    denied_profile = await member.client.post(
        f"/api/projects/{project_id}/roles",
        json=profile_payload,
        headers=csrf_headers(member.csrf),
    )
    assert denied_profile.status_code == 403

    created_profile = await team.owner.client.post(
        f"/api/projects/{project_id}/roles",
        json=profile_payload,
        headers=csrf_headers(team.owner.csrf),
    )
    assert created_profile.status_code == 201, created_profile.text
    assert created_profile.json()["role_key"] == "sec_auditor"

    # Открытое чтение эффективного назначения роли участником (`role.read`).
    assignment_read = await member.client.get(
        f"/api/projects/{project_id}/roles/sec_auditor/assignment"
    )
    assert assignment_read.status_code == 200, assignment_read.text
    assert assignment_read.json()["role_key"] == "sec_auditor"

    # 2. Навык проекта: owner создаёт/обновляет, member получает 403 на запись, 200 на чтение.
    denied_skill = await member.client.post(
        f"/api/projects/{project_id}/skills",
        json={
            "slug": "py-style",
            "name": "Python Style",
            "content": "Используй строгую типизацию.",
        },
        headers=csrf_headers(member.csrf),
    )
    assert denied_skill.status_code == 403

    created_skill = await team.owner.client.post(
        f"/api/projects/{project_id}/skills",
        json={
            "slug": "py-style",
            "name": "Python Style",
            "content": "Используй строгую типизацию.",
        },
        headers=csrf_headers(team.owner.csrf),
    )
    assert created_skill.status_code == 201, created_skill.text
    listed_skills = await member.client.get(f"/api/projects/{project_id}/skills")
    assert listed_skills.status_code == 200
    assert [s["slug"] for s in listed_skills.json()] == ["py-style"]

    # 3. Плейбук: встроенные отдаются по GET, пользовательский создаётся owner и удаляется.
    listed_pb = await member.client.get(f"/api/projects/{project_id}/playbooks")
    assert listed_pb.status_code == 200
    slugs = {pb["slug"] for pb in listed_pb.json()}
    assert {"quick_fix", "feature_delivery", "code_review", "parallel_fullstack"} <= slugs

    custom_pb = {
        "slug": "security_check",
        "name": "Проверка безопасности",
        "description": "Быстрый аудит ветки",
        "definition": {
            "start": "audit",
            "nodes": [
                {"key": "audit", "type": "agent", "title": "Аудит", "role": "sec_auditor"},
            ],
            "edges": [],
            "limits": {},
        },
    }
    assert (
        await member.client.post(
            f"/api/projects/{project_id}/playbooks",
            json=custom_pb,
            headers=csrf_headers(member.csrf),
        )
    ).status_code == 403

    created_pb = await team.owner.client.post(
        f"/api/projects/{project_id}/playbooks",
        json=custom_pb,
        headers=csrf_headers(team.owner.csrf),
    )
    assert created_pb.status_code == 201, created_pb.text
    deleted_pb = await team.owner.client.delete(
        f"/api/projects/{project_id}/playbooks/security_check",
        headers=csrf_headers(team.owner.csrf),
    )
    assert deleted_pb.status_code == 204


async def test_v2_session_modes_and_agents_md_redaction(
    client_factory: ClientFactory,
    tmp_path: Path,
) -> None:
    """Переключение `coordinator` ↔ `pair` и автоинъекция `AGENTS.md` с редакцией секретов."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)

    base_url = f"/api/workspaces/{team.workspace_id}/projects/{project_id}/agent-sessions"
    created = await team.owner.client.post(
        base_url,
        json={"title": "Парная работа", "assistant_mode": "coordinator"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]
    assert created.json()["assistant_mode"] == "coordinator"

    switched = await team.owner.client.patch(
        f"{base_url}/{session_id}",
        json={"assistant_mode": "pair"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert switched.status_code == 200, switched.text
    assert switched.json()["assistant_mode"] == "pair"

    # Чтение `AGENTS.md` и редакция секрета перед подмешиванием в промпт.
    secret = "ghp_1234567890abcdefghijklmnopqrstuvwxyz"
    (tmp_path / "AGENTS.md").write_text(
        f"Всегда запускай pytest.\nТокен: {secret}\n", encoding="utf-8"
    )
    raw_rules = load_repo_rules_from_dir(tmp_path)
    assert "Всегда запускай pytest." in raw_rules
    redacted = redact_text(raw_rules)
    assert secret not in redacted


async def test_v2_spec_artifact_patch_revisions_and_non_spec_reject(
    client_factory: ClientFactory,
    db_session: AsyncSession,
    request_context: None,
) -> None:
    """`PATCH /artifacts/{id}` обновляет `spec`, создаёт ревизию и событие; non-`spec` → 409."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    task = await create_task(db_session, workspace_id=team.workspace_id, project_id=project_id)
    spec = await create_artifact(
        db_session,
        workspace_id=team.workspace_id,
        task=task,
        kind=ARTIFACT_SPEC,
        title="Спецификация API",
        content="# v1\nПервая версия",
    )
    report = await create_artifact(
        db_session,
        workspace_id=team.workspace_id,
        task=task,
        kind=ARTIFACT_REPORT,
        title="Отчёт прогона",
        content="Все тесты зелёные",
    )
    await db_session.commit()

    patched = await team.owner.client.patch(
        f"/api/artifacts/{spec.id}",
        json={"content": "# v2\nОбновлённая спецификация", "title": "Спецификация API v2"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert patched.status_code == 200, patched.text
    body = patched.json()
    assert body["version"] == 2
    assert body["title"] == "Спецификация API v2"
    assert "Обновлённая спецификация" in body["content"]

    revisions = await team.owner.client.get(f"/api/artifacts/{spec.id}/revisions")
    assert revisions.status_code == 200, revisions.text
    rev_versions = [item["version"] for item in revisions.json()["revisions"]]
    assert rev_versions == [1, 2]

    updated_events = await read_events(db_session, event_type=ARTIFACT_UPDATED)
    assert len(updated_events) == 1
    assert updated_events[0].payload["version"] == 2
    assert "Обновлённая" not in str(updated_events[0].payload)

    non_spec = await team.owner.client.patch(
        f"/api/artifacts/{report.id}",
        json={"content": "Попытка правки отчёта"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert non_spec.status_code == 409


async def test_v2_code_review_completes_without_human_approval(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """План без `human_approval` (`code_review`) завершает прогон `completed` и задачу `done`."""

    definition: dict[str, Any] = {
        "start": "review",
        "nodes": [{"key": "review", "type": "agent", "title": "Ревьюер", "role": "reviewer"}],
        "edges": [],
        "limits": {},
    }
    task = await create_task(db_session, workspace_id=workspace_id, project_id=project_id)
    await save_plan(db_session, workspace_id=workspace_id, task_id=task.id, definition=definition)
    run = await start_run(db_session, workspace_id=workspace_id, task_id=task.id)
    await db_session.commit()

    await _tick(db_session, run)
    execs = await attempts.list_attempts(db_session, run=run)
    assert len(execs) == 1
    assert execs[0].node_key == "review"

    await finish_attempt_with_turn(db_session, run=run, attempt=execs[0], outcome=OUTCOME_SUCCESS)
    await _tick(db_session, run)

    stored_run = await db_session.get(ExecutionRun, run.id, populate_existing=True)
    stored_task = await db_session.get(Task, task.id, populate_existing=True)
    assert stored_run is not None
    assert stored_run.status == RUN_COMPLETED
    assert stored_task is not None
    assert stored_task.status == TASK_DONE


async def test_v2_parallel_fanout_join_fail_fast_and_rework_group_isolation(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """`parallel_fanout` + `join(fail_fast)` отменяет соседа; rework изолирует `fanout_group_id`."""

    definition: dict[str, Any] = {
        "start": "fanout",
        "nodes": [
            {
                "key": "fanout",
                "type": "parallel_fanout",
                "title": "Параллельная разработка",
                "branches": ["be", "fe"],
            },
            {"key": "be", "type": "agent", "title": "Backend", "role": "developer"},
            {"key": "fe", "type": "agent", "title": "Frontend", "role": "developer"},
            {
                "key": "sync",
                "type": "join",
                "title": "Сборка веток",
                "mode": "fail_fast",
                "fanout_key": "fanout",
            },
        ],
        "edges": [
            {"from_key": "be", "to_key": "sync", "condition": "success"},
            {"from_key": "fe", "to_key": "sync", "condition": "success"},
            {"from_key": "sync", "to_key": "fanout", "condition": "rework"},
        ],
        "limits": {"max_rework": 3, "max_iterations": 20},
    }
    # 1. Режим `fail_fast`: отказ ветки `be` немедленно отменяет активную ветку `fe` и её вопрос.
    task_ff = await create_task(db_session, workspace_id=workspace_id, project_id=project_id)
    await save_plan(
        db_session, workspace_id=workspace_id, task_id=task_ff.id, definition=definition
    )
    run_ff = await start_run(db_session, workspace_id=workspace_id, task_id=task_ff.id)
    await db_session.commit()

    await _tick(db_session, run_ff)
    ff_branches = [
        e
        for e in await attempts.list_attempts(db_session, run=run_ff)
        if e.node_key in ("be", "fe")
    ]
    assert len(ff_branches) == 2
    be_ff = next(e for e in ff_branches if e.node_key == "be")
    fe_ff = next(e for e in ff_branches if e.node_key == "fe")
    assert be_ff.fanout_group_id is not None
    assert be_ff.fanout_group_id == fe_ff.fanout_group_id
    assert be_ff.git_branch
    assert fe_ff.git_branch
    assert be_ff.git_branch != fe_ff.git_branch

    pending_q = Question(
        workspace_id=workspace_id,
        project_id=project_id,
        task_id=task_ff.id,
        node_execution_id=fe_ff.id,
        session_id=fe_ff.session_id,
        turn_id=fe_ff.turn_id,
        question="Какой цвет кнопки?",
        status="pending",
        expires_at=datetime.now(UTC) + timedelta(minutes=10),
    )
    db_session.add(pending_q)
    await attempts.finish_attempt(
        db_session,
        attempt=be_ff,
        status=ATTEMPT_FAILED,
        outcome=OUTCOME_FAILURE,
        error_code="no_handoff",
    )
    await db_session.commit()

    await _tick(db_session, run_ff)
    fe_ff_id, pending_q_id = fe_ff.id, pending_q.id
    db_session.expire_all()
    stored_fe = await db_session.get(NodeExecution, fe_ff_id, populate_existing=True)
    stored_q = await db_session.get(Question, pending_q_id, populate_existing=True)
    assert stored_fe is not None
    assert stored_fe.status == ATTEMPT_CANCELLED
    assert stored_q is not None
    assert stored_q.status == "cancelled"

    # 2. Цикл `rework` обратно на `fanout` порождает НОВУЮ `fanout_group_id` без смешивания волн.
    task = await create_task(db_session, workspace_id=workspace_id, project_id=project_id)
    await save_plan(db_session, workspace_id=workspace_id, task_id=task.id, definition=definition)
    run = await start_run(db_session, workspace_id=workspace_id, task_id=task.id)
    await db_session.commit()
    await _tick(db_session, run)
    first_wave = [
        e for e in await attempts.list_attempts(db_session, run=run) if e.node_key in ("be", "fe")
    ]
    first_group = first_wave[0].fanout_group_id
    assert first_group is not None
    await finish_attempt_with_turn(
        db_session, run=run, attempt=first_wave[0], outcome=OUTCOME_REWORK
    )
    await finish_attempt_with_turn(
        db_session, run=run, attempt=first_wave[1], outcome=OUTCOME_SUCCESS
    )
    await _tick(db_session, run)

    all_execs = await attempts.list_attempts(db_session, run=run)
    second_wave = [
        e for e in all_execs if e.node_key in ("be", "fe") and e.fanout_group_id != first_group
    ]
    assert len(second_wave) == 2
    assert second_wave[0].fanout_group_id is not None
    assert second_wave[0].fanout_group_id == second_wave[1].fanout_group_id

    for branch in second_wave:
        await finish_attempt_with_turn(db_session, run=run, attempt=branch, outcome=OUTCOME_SUCCESS)
    await _tick(db_session, run)

    stored_run = await db_session.get(ExecutionRun, run.id, populate_existing=True)
    assert stored_run is not None
    assert stored_run.status == RUN_COMPLETED


async def test_v2_merge_node_git_merge_tree_clean_and_conflict(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request_context: None,
) -> None:
    """Узел `merge` через `git merge-tree --write-tree`: чистое слияние и исход `conflict`."""

    sandbox_root = tmp_path / "sandbox"
    mirror_dir = sandbox_root / "mirrors" / f"{project_id}.git"
    work_dir = tmp_path / "work"
    work_dir.mkdir(parents=True)
    mirror_dir.parent.mkdir(parents=True, exist_ok=True)
    await _git(mirror_dir.parent, "init", "--bare", str(mirror_dir))
    await _git(work_dir, "init", "-b", "main")
    await _git(work_dir, "remote", "add", "origin", str(mirror_dir))
    (work_dir / "shared.txt").write_text("base\n", encoding="utf-8")
    await _git(work_dir, "add", "shared.txt")
    await _git(work_dir, "commit", "-m", "base")
    await _git(work_dir, "push", "origin", "main")

    # 1. Чистые непересекающиеся ветки `b1` и `b2`.
    await _git(work_dir, "checkout", "-b", "b1", "main")
    (work_dir / "a.txt").write_text("alpha\n", encoding="utf-8")
    await _git(work_dir, "add", "a.txt")
    await _git(work_dir, "commit", "-m", "add a")
    sha_b1 = await _git(work_dir, "rev-parse", "HEAD")
    await _git(work_dir, "push", "origin", "b1")

    await _git(work_dir, "checkout", "-b", "b2", "main")
    (work_dir / "b.txt").write_text("beta\n", encoding="utf-8")
    await _git(work_dir, "add", "b.txt")
    await _git(work_dir, "commit", "-m", "add b")
    sha_b2 = await _git(work_dir, "rev-parse", "HEAD")
    await _git(work_dir, "push", "origin", "b2")

    # 2. Конфликтующая ветка `c1` vs `c2` (обе правят `shared.txt`).
    await _git(work_dir, "checkout", "-b", "c1", "main")
    (work_dir / "shared.txt").write_text("from-c1\n", encoding="utf-8")
    await _git(work_dir, "add", "shared.txt")
    await _git(work_dir, "commit", "-m", "c1")
    sha_c1 = await _git(work_dir, "rev-parse", "HEAD")
    await _git(work_dir, "push", "origin", "c1")

    await _git(work_dir, "checkout", "-b", "c2", "main")
    (work_dir / "shared.txt").write_text("from-c2\n", encoding="utf-8")
    await _git(work_dir, "add", "shared.txt")
    await _git(work_dir, "commit", "-m", "c2")
    sha_c2 = await _git(work_dir, "rev-parse", "HEAD")
    await _git(work_dir, "push", "origin", "c2")

    monkeypatch.setattr(get_settings(), "sandbox_root", str(sandbox_root))
    db_session.add(
        ProjectRepository(
            project_id=project_id,
            provider="github",
            url="https://github.com/acme/demo.git",
            default_branch="main",
        )
    )
    await db_session.flush()

    merge_plan: dict[str, Any] = {
        "start": "merge",
        "nodes": [
            {"key": "merge", "type": "merge", "title": "Слияние веток"},
            {"key": "resolve", "type": "agent", "title": "Разбор конфликта", "role": "developer"},
        ],
        "edges": [{"from_key": "merge", "to_key": "resolve", "condition": "conflict"}],
        "limits": {},
    }

    # Случай A: чистое слияние -> `success` + новый commit SHA.
    task_clean = await create_task(db_session, workspace_id=workspace_id, project_id=project_id)
    v_clean = await save_plan(
        db_session, workspace_id=workspace_id, task_id=task_clean.id, definition=merge_plan
    )
    run_clean = await start_run(db_session, workspace_id=workspace_id, task_id=task_clean.id)
    merge_node = PlanDefinition.model_validate(v_clean.definition).node("merge")
    assert merge_node is not None
    exec_clean = await attempts.create_attempt(
        db_session,
        run=run_clean,
        node=merge_node,
        input_payload={
            "branch_refs": [{"node_key": "be", "ref": sha_b1}, {"node_key": "fe", "ref": sha_b2}]
        },
    )
    job_clean = await engine.enqueue_node(db_session, attempt=exec_clean)
    await db_session.commit()

    await engine.execution_run_node_handler(db_session, job_clean)
    await db_session.commit()
    stored_clean = await db_session.get(NodeExecution, exec_clean.id, populate_existing=True)
    assert stored_clean is not None
    assert stored_clean.status == ATTEMPT_SUCCEEDED
    assert stored_clean.outcome == OUTCOME_SUCCESS
    assert stored_clean.head_commit_sha is not None
    assert len(stored_clean.head_commit_sha) == 40

    # Случай B: конфликт -> `outcome == "conflict"`, список файлов, маршрутизация на `resolve`!
    task_conf = await create_task(db_session, workspace_id=workspace_id, project_id=project_id)
    v_conf = await save_plan(
        db_session, workspace_id=workspace_id, task_id=task_conf.id, definition=merge_plan
    )
    run_conf = await start_run(db_session, workspace_id=workspace_id, task_id=task_conf.id)
    exec_conf = await attempts.create_attempt(
        db_session,
        run=run_conf,
        node=PlanDefinition.model_validate(v_conf.definition).node("merge"),  # type: ignore[arg-type]
        input_payload={
            "branch_refs": [{"node_key": "be", "ref": sha_c1}, {"node_key": "fe", "ref": sha_c2}]
        },
    )
    job_conf = await engine.enqueue_node(db_session, attempt=exec_conf)
    await db_session.commit()

    await engine.execution_run_node_handler(db_session, job_conf)
    await db_session.commit()
    stored_conf = await db_session.get(NodeExecution, exec_conf.id, populate_existing=True)
    assert stored_conf is not None
    assert stored_conf.status == ATTEMPT_FAILED
    assert stored_conf.outcome == OUTCOME_CONFLICT
    assert "shared.txt" in (stored_conf.output_payload or {}).get("conflicting_files", [])

    await _tick(db_session, run_conf)
    conf_execs = await attempts.list_attempts(db_session, run=run_conf)
    assert [e.node_key for e in conf_execs] == ["merge", "resolve"]


async def test_v2_command_gate_forbidden_and_failure_artifact(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
    request_context: None,
) -> None:
    """`command_gate`: при `shell_exec=disabled` → `command_gate_forbidden`, при сбое → артефакт."""

    cg_plan: dict[str, Any] = {
        "start": "check",
        "nodes": [
            {
                "key": "check",
                "type": "command_gate",
                "title": "Прогон тестов",
                "commands": ["pytest -q"],
            }
        ],
        "edges": [],
        "limits": {},
    }

    # 1. `shell_exec = disabled` блокирует `command_gate` как при валидации, так и в рантайме.
    task1 = await create_task(db_session, workspace_id=workspace_id, project_id=project_id)
    v1 = await save_plan(
        db_session, workspace_id=workspace_id, task_id=task1.id, definition=cg_plan
    )
    run1 = await start_run(db_session, workspace_id=workspace_id, task_id=task1.id)
    policy = ProjectToolPolicy(
        project_id=project_id,
        tool_name="shell_exec",
        mode=TOOL_MODE_DISABLED,
    )
    db_session.add(policy)
    node1 = PlanDefinition.model_validate(v1.definition).node("check")
    assert node1 is not None
    exec1 = await attempts.create_attempt(db_session, run=run1, node=node1)
    job1 = await engine.enqueue_node(db_session, attempt=exec1)
    await db_session.commit()

    await engine.execution_run_node_handler(db_session, job1)
    await db_session.commit()
    stored1 = await db_session.get(NodeExecution, exec1.id, populate_existing=True)
    assert stored1 is not None
    assert stored1.status == ATTEMPT_FAILED
    assert stored1.error_code == ERROR_COMMAND_GATE_FORBIDDEN

    # 2. Разрешённый `shell_exec` + сбой команды → создаётся `report`-артефакт с редакцией секрета.
    policy.mode = "allowed"
    secret = "sk-proj-1234567890abcdef1234567890"

    async def _fake_run_commands(**kwargs: Any) -> tuple[int, str]:
        return 1, f"FAILED test_auth.py\nAuthorization: Bearer {secret}"

    monkeypatch.setattr("app.workflow.engine._run_commands_in_sandbox", _fake_run_commands)
    task2 = await create_task(db_session, workspace_id=workspace_id, project_id=project_id)
    v2 = await save_plan(
        db_session, workspace_id=workspace_id, task_id=task2.id, definition=cg_plan
    )
    run2 = await start_run(db_session, workspace_id=workspace_id, task_id=task2.id)
    node2 = PlanDefinition.model_validate(v2.definition).node("check")
    assert node2 is not None
    exec2 = await attempts.create_attempt(db_session, run=run2, node=node2)
    job2 = await engine.enqueue_node(db_session, attempt=exec2)
    await db_session.commit()

    await engine.execution_run_node_handler(db_session, job2)
    await db_session.commit()
    stored2 = await db_session.get(NodeExecution, exec2.id, populate_existing=True)
    assert stored2 is not None
    assert stored2.status == ATTEMPT_FAILED
    artifacts = list(
        (await db_session.execute(select(Artifact).where(Artifact.task_id == task2.id)))
        .scalars()
        .all()
    )
    assert len(artifacts) == 1
    assert artifacts[0].kind == ARTIFACT_REPORT
    assert "FAILED test_auth.py" in (artifacts[0].content or "")
    assert secret not in (artifacts[0].content or "")


async def test_v2_plan_change_hotswap_conflict_409_and_expiry(
    client_factory: ClientFactory,
    db_session: AsyncSession,
    request_context: None,
) -> None:
    """`plan_change`: несовместимый план → 409, одобрение меняет `version_id`, срок → `expired`."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    task = await create_task(db_session, workspace_id=team.workspace_id, project_id=project_id)
    v1_def: dict[str, Any] = {
        "start": "dev",
        "nodes": [
            {"key": "dev", "type": "agent", "title": "Разработчик", "role": "developer"},
            {"key": "approve", "type": "human_approval", "title": "Приёмка"},
        ],
        "edges": [{"from_key": "dev", "to_key": "approve", "condition": "success"}],
        "limits": {},
    }
    await save_plan(db_session, workspace_id=team.workspace_id, task_id=task.id, definition=v1_def)
    run = await start_run(db_session, workspace_id=team.workspace_id, task_id=task.id)
    await db_session.commit()
    await _tick(db_session, run)

    # 1. Удаление активного узла `dev` во время прогона → 409 conflict.
    incompatible: dict[str, Any] = {
        "start": "review",
        "nodes": [{"key": "review", "type": "agent", "title": "Ревью", "role": "reviewer"}],
        "edges": [],
        "limits": {},
    }
    conflict_resp = await team.owner.client.post(
        f"/api/tasks/{task.id}/workflow/versions",
        json={"definition": incompatible, "summary": "Удаление активного узла"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert conflict_resp.status_code == 409, conflict_resp.text
    assert conflict_resp.json()["error"]["code"] == "plan_change_conflicts_with_active_nodes"

    # 2. Совместимый план (`dev` сохранён) → одобрение атомарно меняет `run.version_id`.
    compatible: dict[str, Any] = {
        "start": "dev",
        "nodes": [
            {"key": "dev", "type": "agent", "title": "Разработчик", "role": "developer"},
            {"key": "review", "type": "agent", "title": "Ревьюер", "role": "reviewer"},
            {"key": "approve", "type": "human_approval", "title": "Приёмка"},
        ],
        "edges": [
            {"from_key": "dev", "to_key": "review", "condition": "success"},
            {"from_key": "review", "to_key": "approve", "condition": "success"},
        ],
        "limits": {},
    }
    v2_resp = await team.owner.client.post(
        f"/api/tasks/{task.id}/workflow/versions",
        json={"definition": compatible, "summary": "Добавить ревью"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert v2_resp.status_code == 201, v2_resp.text
    v2_id = uuid.UUID(v2_resp.json()["id"])
    v2_approval_id = uuid.UUID(v2_resp.json()["approval_id"])

    decided = await team.owner.client.post(
        f"/api/approvals/{v2_approval_id}/decide",
        json={"decision": "approve"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert decided.status_code == 200, decided.text

    run_id = run.id
    task_id = task.id
    db_session.expire_all()
    stored_run = await db_session.get(ExecutionRun, run_id, populate_existing=True)
    stored_v2 = await db_session.get(WorkflowVersion, v2_id, populate_existing=True)
    assert stored_run is not None
    assert stored_run.version_id == v2_id
    assert stored_v2 is not None
    assert stored_v2.status == VERSION_ACTIVE
    activated = await read_events(db_session, event_type=PLAN_VERSION_ACTIVATED)
    assert len(activated) == 1

    # 3. Истечение срока `plan_change` через `recover_runs` переводит v3 в `expired`.
    v3_resp = await team.owner.client.post(
        f"/api/tasks/{task_id}/workflow/versions",
        json={"definition": compatible, "summary": "Версия с истекшим сроком"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert v3_resp.status_code == 201, v3_resp.text
    v3_id = uuid.UUID(v3_resp.json()["id"])
    v3_approval_id = uuid.UUID(v3_resp.json()["approval_id"])
    v3_approval = await db_session.get(Approval, v3_approval_id, populate_existing=True)
    assert v3_approval is not None
    v3_approval.expires_at = datetime.now(UTC) - timedelta(seconds=5)
    await db_session.commit()

    report = await recover_runs(db_session, now=datetime.now(UTC))
    await db_session.commit()
    assert report.versions_expired == 1
    stored_v3 = await db_session.get(WorkflowVersion, v3_id, populate_existing=True)
    assert stored_v3 is not None
    assert stored_v3.status == VERSION_EXPIRED
    expired_ev = await read_events(db_session, event_type=EVENT_VERSION_EXPIRED)
    assert len(expired_ev) == 1


async def test_v2_usage_spend_rework_limit_budget_uncap_403_and_restart_guards(
    client_factory: ClientFactory,
    db_session: AsyncSession,
    request_context: None,
) -> None:
    """Атомарный расход `AgentUsage`, `rework_limit` только на rework, 403 `member` и `restart`."""

    team = await create_team(client_factory, roles=("member",))
    member = team.by_role("member")
    project_id = await _create_project(team)
    model_ids = await seed_model_chain(
        db_session,
        workspace_id=team.workspace_id,
        models=[
            ModelSpec(
                base_url="https://models.example.com/v1",
                input_price=Decimal("10.0"),
                output_price=Decimal("20.0"),
            )
        ],
    )
    from app.agent.models import ProviderModel

    model = await db_session.get(ProviderModel, model_ids[0])
    assert model is not None

    plan_def: dict[str, Any] = {
        "start": "dev",
        "nodes": [
            {"key": "dev", "type": "agent", "title": "Разработка", "role": "developer"},
            {"key": "qa", "type": "agent", "title": "Проверка", "role": "tester"},
        ],
        "edges": [
            {"from_key": "dev", "to_key": "qa", "condition": "success"},
            {"from_key": "qa", "to_key": "dev", "condition": "rework"},
        ],
        "limits": {"max_rework": 1, "max_iterations": 10},
    }
    task = await create_task(db_session, workspace_id=team.workspace_id, project_id=project_id)
    await save_plan(
        db_session, workspace_id=team.workspace_id, task_id=task.id, definition=plan_def
    )
    run = await start_run(db_session, workspace_id=team.workspace_id, task_id=task.id)
    await db_session.commit()
    await _tick(db_session, run)

    dev_exec = (await attempts.list_attempts(db_session, run=run))[0]
    assert dev_exec.session_id is not None
    assert dev_exec.turn_id is not None
    agent_session = await db_session.get(AgentSession, dev_exec.session_id)
    turn = await db_session.get(AgentTurn, dev_exec.turn_id)
    assert agent_session is not None
    assert turn is not None

    # 1. Атомарный инкремент `ExecutionRun.spent_cost_usd` и `spent_tokens` при записи `AgentUsage`.
    await record_usage(
        db_session,
        agent_session=agent_session,
        turn=turn,
        model=model,
        provider_type="openai_compatible",
        usage=Usage(input_tokens=1000, output_tokens=500, cached_tokens=0),
    )
    run_id, task_id, dev_exec_id = run.id, task.id, dev_exec.id
    await db_session.commit()
    db_session.expire_all()
    run_after_usage = await db_session.get(ExecutionRun, run_id, populate_existing=True)
    assert run_after_usage is not None
    assert run_after_usage.spent_tokens == 1500
    assert run_after_usage.spent_cost_usd > Decimal("0")

    # 2. `member` не может снять потолок бюджета (`null`), `owner` может.
    member_uncap = await member.client.put(
        f"/api/tasks/{task_id}/workflow/budget",
        json={"limits": {"cost_usd": None}},
        headers=csrf_headers(member.csrf),
    )
    assert member_uncap.status_code == 403, member_uncap.text

    owner_uncap = await team.owner.client.put(
        f"/api/tasks/{task_id}/workflow/budget",
        json={"limits": {"cost_usd": None}},
        headers=csrf_headers(team.owner.csrf),
    )
    assert owner_uncap.status_code == 200, owner_uncap.text
    assert owner_uncap.json()["run"]["limits"]["cost_usd"] is None

    # 3. `rework_count == max_rework` (1 == 1) НЕ блокирует `success`, но блокирует `rework`!
    run_after_usage = await db_session.get(ExecutionRun, run_id, populate_existing=True)
    dev_exec_fresh = await db_session.get(NodeExecution, dev_exec_id, populate_existing=True)
    assert run_after_usage is not None
    assert dev_exec_fresh is not None
    run_after_usage.rework_count = 1
    await db_session.flush()
    await finish_attempt_with_turn(
        db_session, run=run_after_usage, attempt=dev_exec_fresh, outcome=OUTCOME_SUCCESS
    )
    qa_exec = await runs.advance_run(
        db_session, run=run_after_usage, attempt=dev_exec_fresh, outcome=OUTCOME_SUCCESS
    )
    assert qa_exec is not None
    assert qa_exec.node_key == "qa"

    await attempts.finish_attempt(
        db_session, attempt=qa_exec, status=ATTEMPT_SUCCEEDED, outcome=OUTCOME_REWORK
    )
    blocked_next = await runs.advance_run(
        db_session, run=run_after_usage, attempt=qa_exec, outcome=OUTCOME_REWORK
    )
    assert blocked_next is None
    await db_session.commit()
    stored_failed = await db_session.get(ExecutionRun, run_id, populate_existing=True)
    assert stored_failed is not None
    assert stored_failed.status == RUN_FAILED
    assert stored_failed.error_code == ERROR_REWORK_LIMIT_REACHED

    # 4. Отмена `blocked` задачи разрешена, а `restart` на `cancelled` запрещён (409).
    cancel_resp = await team.owner.client.post(
        f"/api/tasks/{task_id}/cancel",
        headers=csrf_headers(team.owner.csrf),
    )
    assert cancel_resp.status_code == 200, cancel_resp.text
    assert cancel_resp.json()["status"] == TASK_CANCELLED

    restart_resp = await team.owner.client.post(
        f"/api/tasks/{task_id}/workflow/restart",
        headers=csrf_headers(team.owner.csrf),
    )
    assert restart_resp.status_code == 409, restart_resp.text


async def test_v2_modelless_queues_comment_to_rework_steering_and_settings_section(
    client_factory: ClientFactory,
    db_session: AsyncSession,
    request_context: None,
) -> None:
    """Безмодельные ожидания в `/queues`, `approval.comment` в rework, `steering` и `section`."""

    team = await create_team(client_factory, roles=())
    project_id = await _create_project(team)
    plan_def: dict[str, Any] = {
        "start": "approve",
        "nodes": [
            {"key": "approve", "type": "human_approval", "title": "Приёмка"},
            {"key": "fix", "type": "agent", "title": "Исправление", "role": "developer"},
        ],
        "edges": [
            {"from_key": "approve", "to_key": "fix", "condition": "human_reject"},
            {"from_key": "fix", "to_key": "approve", "condition": "success"},
        ],
        "limits": {},
    }
    task = await create_task(db_session, workspace_id=team.workspace_id, project_id=project_id)
    await save_plan(
        db_session, workspace_id=team.workspace_id, task_id=task.id, definition=plan_def
    )
    run = await start_run(db_session, workspace_id=team.workspace_id, task_id=task.id)
    await db_session.commit()
    await _tick(db_session, run)

    # 1. Безмодельный `human_approval`: `session_id=None`, `turn_id=None`, виден в `/queues`.
    approve_exec = (await attempts.list_attempts(db_session, run=run))[0]
    assert approve_exec.status == ATTEMPT_WAITING_HUMAN
    assert approve_exec.session_id is None
    assert approve_exec.turn_id is None

    queues_resp = await team.owner.client.get(
        f"/api/workspaces/{team.workspace_id}/queues", params={"project_id": str(project_id)}
    )
    assert queues_resp.status_code == 200, queues_resp.text
    approvals_q = queues_resp.json()["approvals"]
    assert len(approvals_q) == 1
    approval_id = approvals_q[0]["id"]
    assert approvals_q[0]["session_id"] is None

    # 2. Отклонение с комментарием пробрасывает `approval.comment` в rework-узел `fix`!
    reject_comment = "Нужно добавить проверку пустого входа"
    decide_resp = await team.owner.client.post(
        f"/api/approvals/{approval_id}/decide",
        json={"decision": "deny", "comment": reject_comment},
        headers=csrf_headers(team.owner.csrf),
    )
    assert decide_resp.status_code == 200, decide_resp.text

    await _tick(db_session, run)
    execs = await attempts.list_attempts(db_session, run=run)
    fix_exec = next(e for e in execs if e.node_key == "fix")
    assert fix_exec.input_payload is not None
    assert reject_comment in json.dumps(fix_exec.input_payload, ensure_ascii=False)

    # 3. Live `steering`: отправка в активный узел `fix` и однократная доставка перед итерацией LLM!
    steer_resp = await team.owner.client.post(
        f"/api/tasks/{task.id}/workflow/steering",
        json={"content": "Используй строгий Pydantic-валидатор"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert steer_resp.status_code == 201, steer_resp.text
    steer_events = await read_events(db_session, event_type=STEERING_SENT)
    assert len(steer_events) == 1
    assert "Pydantic" not in str(steer_events[0].payload)

    assert fix_exec.turn_id is not None
    delivered = await pop_pending_steering_notes_for_turn(db_session, turn_id=fix_exec.turn_id)
    assert delivered == ["Используй строгий Pydantic-валидатор"]
    assert await pop_pending_steering_notes_for_turn(db_session, turn_id=fix_exec.turn_id) == []

    # 4. `open_surface("settings", section="tools")` формирует URL без импорта `app.coo`.
    ctx = ToolRunContext(
        workspace_id=team.workspace_id,
        project_id=project_id,
        session_id=fix_exec.session_id or uuid.uuid4(),
        turn_id=fix_exec.turn_id,
        tool_call_id=uuid.uuid4(),
    )
    surf = await OpenSurfaceTool().execute(
        {"surface": "settings", "params": {"section": "tools"}}, ctx
    )
    assert surf.is_error is False, surf.content
    surf_body = json.loads(surf.content)
    assert surf_body["path"].endswith(f"/projects/{project_id}/settings?section=tools")
