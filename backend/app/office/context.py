"""Сборка контекста хода роли/ассистента из БД, профилей, навыков и правил репо (v2, D1, D4).

Модуль заменяет `turn_system_prompt` и `assistant_system_prompt` из удалённого `office/runner.py`.
Он не импортирует `app.workflow` и `app.identity` напрямую: данные активного узла DAG и
секреты проекта приходят через параметры/SQL-запрос без нарушения границ слоёв.
"""

from __future__ import annotations

import asyncio
import shutil
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.models import ASSISTANT_MODE_PAIR, AgentSession
from app.core.config import get_settings
from app.office.artifacts import list_task_artifacts
from app.office.contracts import QUESTION_ANSWERED
from app.office.models import Question, Task, TaskStep
from app.office.profiles import load_skills_by_ids, resolve_profile
from app.office.prompts import (
    ArtifactContext,
    GraphNodeContext,
    HandoffInput,
    QuestionAnswer,
    SkillContext,
    build_role_system_prompt,
)
from app.office.roles import (
    ROLE_COORDINATOR,
    RoleDefinition,
    get_role,
    pair_mode_role_context,
)

DEFAULT_TASK_TITLE = "Задача офиса"
HANDOFF_SUMMARY_KEY = "_summary"

# Файлы правил репозитория, автоматически подгружаемые в контекст агентов (v2, D1).
REPO_RULE_FILES: tuple[str, ...] = ("AGENTS.md", "CLAUDE.md", ".berry/rules.md")
MAX_REPO_RULE_FILE_BYTES = 16_384


def split_handoff_input(raw: Mapping[str, Any] | None) -> tuple[str, dict[str, Any]]:
    """Разделяет входной payload на сводку (`summary`/`_summary`) и полезные данные."""

    if not raw:
        return "", {}
    data = dict(raw)
    summary = ""
    if isinstance(data.get(HANDOFF_SUMMARY_KEY), str):
        summary = str(data.pop(HANDOFF_SUMMARY_KEY))
    elif isinstance(data.get("summary"), str):
        summary = str(data.get("summary") or "")
    return summary, data


def load_repo_rules_from_dir(workspace_dir: Path | None) -> str:
    """Читает `AGENTS.md`, `CLAUDE.md` и `.berry/rules.md` из рабочей копии репозитория."""

    if workspace_dir is None or not workspace_dir.is_dir():
        return ""
    sections: list[str] = []
    root = workspace_dir.resolve()
    for rel_path in REPO_RULE_FILES:
        candidate = (root / rel_path).resolve()
        if not candidate.is_relative_to(root) or not candidate.is_file():
            continue
        try:
            raw = candidate.read_bytes()[:MAX_REPO_RULE_FILE_BYTES]
            content = raw.decode("utf-8", errors="replace").strip()
        except OSError:
            continue
        if content:
            sections.append(f"### {rel_path}\n{content}")
    return "\n\n".join(sections)


async def _read_git_blob(mirror_dir: Path, ref: str, rel_path: str) -> str:
    """Читает файл правил из bare-зеркала git через `git show <ref>:<path>` без хуков."""

    git_bin = shutil.which("git") or "/usr/bin/git"
    try:
        proc = await asyncio.create_subprocess_exec(
            git_bin,
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.fsmonitor=false",
            "--git-dir",
            str(mirror_dir),
            "show",
            f"{ref}:{rel_path}",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=5.0)
    except (OSError, TimeoutError):
        return ""
    if proc.returncode != 0 or not stdout:
        return ""
    return stdout[:MAX_REPO_RULE_FILE_BYTES].decode("utf-8", errors="replace").strip()


def _resolve_mirror_dir(sandbox_root: str, project_id: uuid.UUID) -> Path | None:
    mirror_dir = Path(sandbox_root).resolve() / "mirrors" / f"{project_id}.git"
    return mirror_dir if mirror_dir.is_dir() else None


async def load_repo_rules_for_project(
    *,
    project_id: uuid.UUID,
    git_branch: str | None = None,
    workspace_dir: Path | None = None,
) -> str:
    """Загружает правила репозитория из рабочей копии или bare-зеркала проекта."""

    if workspace_dir is not None:
        from_dir = await asyncio.to_thread(load_repo_rules_from_dir, workspace_dir)
        if from_dir:
            return from_dir

    settings = get_settings()
    mirror_dir = await asyncio.to_thread(_resolve_mirror_dir, settings.sandbox_root, project_id)
    if mirror_dir is None:
        return ""
    ref = git_branch or "HEAD"
    sections: list[str] = []
    for rel_path in REPO_RULE_FILES:
        content = await _read_git_blob(mirror_dir, ref, rel_path)
        if not content and ref != "HEAD":
            content = await _read_git_blob(mirror_dir, "HEAD", rel_path)
        if content:
            sections.append(f"### {rel_path}\n{content}")
    return "\n\n".join(sections)


def assistant_system_prompt(
    *,
    assistant_mode: str = "coordinator",
    repo_rules: str | None = None,
    available_tools: Sequence[str] = (),
    secrets: Sequence[str] = (),
) -> str:
    """Системный промпт основной сессии проекта: `Coordinator` или `Direct Pair Mode`."""

    if assistant_mode == ASSISTANT_MODE_PAIR:
        pair_ctx = pair_mode_role_context()
        role_def = RoleDefinition(
            role_key=pair_ctx.role_key,
            name=pair_ctx.name,
            purpose="Прямая парная разработка с кодом в ветке сессии.",
            instructions=pair_ctx.instructions,
            tool_names=pair_ctx.tool_names,
            allow_mcp=pair_ctx.allow_mcp,
            can_request_acceptance=False,
            handoff_contracts={},
        )
        return build_role_system_prompt(
            role=role_def,
            task_title=None,
            repo_rules=repo_rules,
            available_tools=available_tools or sorted(pair_ctx.tool_names),
            secrets=secrets,
        )
    role = get_role(ROLE_COORDINATOR)
    if role is None:  # pragma: no cover
        raise ValueError("Профиль coordinator отсутствует")
    return build_role_system_prompt(
        role=role,
        task_title=None,
        repo_rules=repo_rules,
        available_tools=available_tools or sorted(role.tool_names),
        secrets=secrets,
    )


async def turn_system_prompt(
    session: AsyncSession,
    *,
    agent_session: AgentSession,
    graph_context: GraphNodeContext | None = None,
    available_tools: Sequence[str] = (),
    secrets: Sequence[str] = (),
    workspace_dir: Path | None = None,
) -> str | None:
    """Собирает системный промпт хода по сессии: профиль, навыки, правила репо, задача и граф."""

    repo_rules = await load_repo_rules_for_project(
        project_id=agent_session.project_id,
        git_branch=graph_context.git_branch if graph_context is not None else None,
        workspace_dir=workspace_dir,
    )
    if agent_session.role_key is None:
        if agent_session.assistant_mode == ASSISTANT_MODE_PAIR:
            return assistant_system_prompt(
                assistant_mode=ASSISTANT_MODE_PAIR,
                repo_rules=repo_rules,
                available_tools=available_tools,
                secrets=secrets,
            )
        profile = await resolve_profile(
            session,
            workspace_id=agent_session.workspace_id,
            project_id=agent_session.project_id,
            role_key=ROLE_COORDINATOR,
        )
        if profile is None:
            return assistant_system_prompt(
                assistant_mode="coordinator",
                repo_rules=repo_rules,
                available_tools=available_tools,
                secrets=secrets,
            )
        skills = await _skill_contexts(
            session, workspace_id=agent_session.workspace_id, skill_ids=profile.skill_ids
        )
        return build_role_system_prompt(
            role=_as_role_definition(profile),
            task_title=None,
            skills=skills,
            repo_rules=repo_rules,
            available_tools=available_tools or sorted(profile.tool_names),
            secrets=secrets,
        )

    profile = await resolve_profile(
        session,
        workspace_id=agent_session.workspace_id,
        project_id=agent_session.project_id,
        role_key=agent_session.role_key,
    )
    if profile is None:
        return None
    skills = await _skill_contexts(
        session, workspace_id=agent_session.workspace_id, skill_ids=profile.skill_ids
    )
    task = await session.get(Task, agent_session.task_id) if agent_session.task_id else None
    handoff = await _resolve_handoff_input(session, agent_session=agent_session)
    return build_role_system_prompt(
        role=_as_role_definition(profile),
        task_title=task.title if task is not None else DEFAULT_TASK_TITLE,
        task_description=task.description if task is not None else "",
        handoff=handoff,
        artifacts=await _artifact_contexts(session, task=task),
        question_answers=await _question_answers(session, task=task),
        skills=skills,
        repo_rules=repo_rules,
        graph_context=graph_context,
        available_tools=available_tools or sorted(profile.tool_names),
        secrets=secrets,
    )


def _as_role_definition(profile: Any) -> RoleDefinition:
    return RoleDefinition(
        role_key=profile.role_key,
        name=profile.name,
        purpose=profile.purpose,
        instructions=profile.instructions,
        tool_names=profile.tool_names,
        allow_mcp=profile.allow_mcp,
        can_request_acceptance=profile.can_request_acceptance,
        handoff_contracts={},
    )


async def _skill_contexts(
    session: AsyncSession, *, workspace_id: uuid.UUID, skill_ids: Sequence[str]
) -> list[SkillContext]:
    rows = await load_skills_by_ids(session, workspace_id=workspace_id, skill_ids=skill_ids)
    return [SkillContext(name=row.name, content=row.content) for row in rows]


async def _resolve_handoff_input(
    session: AsyncSession, *, agent_session: AgentSession
) -> HandoffInput | None:
    """Читает входной payload узла `node_executions` (или legacy `task_steps`)."""

    if agent_session.node_execution_id is not None:
        row = (
            await session.execute(
                text(
                    "SELECT from_role, role_key, input_payload "
                    "FROM node_executions WHERE id = :exec_id"
                ),
                {"exec_id": agent_session.node_execution_id},
            )
        ).first()
        if row is not None:
            from_role, role_key, raw_payload = row[0], row[1], row[2]
            summary, payload = split_handoff_input(
                raw_payload if isinstance(raw_payload, Mapping) else None
            )
            if not from_role and not payload and not summary:
                return None
            return HandoffInput(
                from_role=str(from_role or ""),
                to_role=str(role_key or agent_session.role_key or ""),
                summary=summary,
                payload=payload,
            )

    if agent_session.step_id is not None:
        step = await session.get(TaskStep, agent_session.step_id)
        if step is not None:
            summary, payload = split_handoff_input(step.input_payload)
            if not step.from_role and not payload and not summary:
                return None
            return HandoffInput(
                from_role=step.from_role or "",
                to_role=step.role_key,
                summary=summary,
                payload=payload,
            )
    return None


async def _artifact_contexts(session: AsyncSession, *, task: Task | None) -> list[ArtifactContext]:
    if task is None:
        return []
    artifacts = await list_task_artifacts(session, workspace_id=task.workspace_id, task_id=task.id)
    return [
        ArtifactContext(kind=item.kind, title=item.title, content=item.content, url=item.url)
        for item in artifacts
    ]


async def _question_answers(session: AsyncSession, *, task: Task | None) -> list[QuestionAnswer]:
    if task is None:
        return []
    result = await session.execute(
        select(Question)
        .where(Question.task_id == task.id, Question.status == QUESTION_ANSWERED)
        .order_by(Question.asked_at)
    )
    return [
        QuestionAnswer(question=item.question, answer=item.answer or "")
        for item in result.scalars().all()
    ]
