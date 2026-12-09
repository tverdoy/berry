"""Integration-тесты политики тулзов: переопределение, событие аудита, повторные изменения.

Проверяется работа с базой: переопределение режима сохраняется и читается, изменение
публикует событие аудита `tool.policy_updated`, а две последовательные смены режима
одного тулза не теряются в журнале (D3, D10).
"""

from __future__ import annotations

import uuid

from app.events.models import Event
from app.tools.contracts import TOOL_MODE_DISABLED, ToolSpec
from app.tools.events import TOOL_POLICY_UPDATED
from app.tools.models import ProjectToolPolicy
from app.tools.policy import effective_mode, set_tool_mode
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession


def _spec(name: str = "fs_read") -> ToolSpec:
    """Спецификация тулза каталога: имя, режим по умолчанию."""

    from app.bootstrap import all_tool_specs

    for spec in all_tool_specs():
        if spec.name == name:
            return spec
    raise AssertionError(f"Тулз {name} отсутствует в каталоге")


async def _events(session: AsyncSession) -> list[Event]:
    """События изменения политики в порядке публикации."""

    result = await session.execute(
        select(Event).where(Event.type == TOOL_POLICY_UPDATED).order_by(Event.seq)
    )
    return list(result.scalars().all())


async def test_override_changes_effective_mode(
    db_session: AsyncSession,
    project_id: uuid.UUID,
    workspace_id: uuid.UUID,
    request_context: None,
) -> None:
    """Переопределение проектом меняет эффективный режим тулза (D3)."""

    spec = _spec("fs_read")
    await set_tool_mode(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        spec=spec,
        mode=TOOL_MODE_DISABLED,
    )
    await db_session.commit()

    mode = await effective_mode(db_session, project_id=project_id, spec=spec)

    assert mode == TOOL_MODE_DISABLED


async def test_policy_is_stored_for_project(
    db_session: AsyncSession,
    project_id: uuid.UUID,
    workspace_id: uuid.UUID,
    request_context: None,
) -> None:
    """Переопределение сохраняется в таблице политики проекта (D3)."""

    spec = _spec("git_log")
    await set_tool_mode(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        spec=spec,
        mode=TOOL_MODE_DISABLED,
    )
    await db_session.commit()

    stored = (
        await db_session.execute(
            select(ProjectToolPolicy).where(
                ProjectToolPolicy.project_id == project_id,
                ProjectToolPolicy.tool_name == "git_log",
            )
        )
    ).scalar_one()

    assert stored.mode == TOOL_MODE_DISABLED


async def test_policy_change_publishes_audit_event(
    db_session: AsyncSession,
    project_id: uuid.UUID,
    workspace_id: uuid.UUID,
    request_context: None,
) -> None:
    """Изменение политики публикует событие аудита с режимом и прежним режимом (D3)."""

    spec = _spec("fs_read")
    await set_tool_mode(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        spec=spec,
        mode=TOOL_MODE_DISABLED,
    )
    await db_session.commit()

    events = await _events(db_session)

    assert len(events) == 1
    event = events[0]
    assert event.retention_class == "audit"
    assert event.workspace_id == workspace_id
    assert event.payload["tool_name"] == "fs_read"
    assert event.payload["mode"] == TOOL_MODE_DISABLED
    assert event.payload["previous_mode"] == "allowed"
    assert event.payload["project_id"] == str(project_id)


async def test_two_consecutive_changes_keep_both_events(
    db_session: AsyncSession,
    project_id: uuid.UUID,
    workspace_id: uuid.UUID,
    request_context: None,
) -> None:
    """Две последовательные смены режима одного тулза не теряются в журнале (D10)."""

    spec = _spec("fs_read")
    await set_tool_mode(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        spec=spec,
        mode=TOOL_MODE_DISABLED,
    )
    await set_tool_mode(
        db_session,
        workspace_id=workspace_id,
        project_id=project_id,
        spec=spec,
        mode="approval_required",
    )
    await db_session.commit()

    events = await _events(db_session)

    assert len(events) == 2
    assert [event.payload["mode"] for event in events] == [
        TOOL_MODE_DISABLED,
        "approval_required",
    ]
    assert events[1].payload["previous_mode"] == TOOL_MODE_DISABLED
    assert events[0].idempotency_key != events[1].idempotency_key


async def test_allowed_is_rejected_for_mandatory_tool(
    db_session: AsyncSession,
    project_id: uuid.UUID,
    workspace_id: uuid.UUID,
    request_context: None,
) -> None:
    """Системно-защищённый тулз не переводится в allowed: 400 и без записи (D3, D7)."""

    from app.core.errors import ValidationError

    spec = ToolSpec(
        name="protected_branch_mutation",
        description="Системно защищённая операция",
        default_mode="approval_required",
        approval_mandatory=True,
    )
    try:
        await set_tool_mode(
            db_session,
            workspace_id=workspace_id,
            project_id=project_id,
            spec=spec,
            mode="allowed",
        )
    except ValidationError:
        pass
    else:
        raise AssertionError("Режим allowed для обязательного тулза должен быть отклонён")
    await db_session.commit()

    stored = (
        await db_session.execute(
            select(ProjectToolPolicy).where(
                ProjectToolPolicy.project_id == project_id,
                ProjectToolPolicy.tool_name == "protected_branch_mutation",
            )
        )
    ).scalar_one_or_none()

    assert stored is None
    assert await _events(db_session) == []
