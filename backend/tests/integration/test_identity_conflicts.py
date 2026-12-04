"""Конфликты уникальности не откатывают транзакцию запроса целиком."""

from __future__ import annotations

import pytest
from app.core.errors import ConflictError
from app.identity.roles import Role
from app.identity.users import count_users, create_user
from app.identity.workspaces import (
    create_project,
    create_workspace,
    list_projects,
)
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import DEFAULT_PASSWORD


async def test_duplicate_username_keeps_outer_transaction(db_session: AsyncSession) -> None:
    await create_user(db_session, username="first", password=DEFAULT_PASSWORD)
    await db_session.flush()

    with pytest.raises(ConflictError):
        await create_user(db_session, username="first", password=DEFAULT_PASSWORD)

    # Внешняя транзакция жива: ранее созданный пользователь не потерян.
    await create_user(db_session, username="second", password=DEFAULT_PASSWORD)
    await db_session.commit()

    assert await count_users(db_session) == 2


async def test_duplicate_project_name_keeps_outer_transaction(db_session: AsyncSession) -> None:
    user = await create_user(db_session, username="owner", password=DEFAULT_PASSWORD)
    workspace = await create_workspace(db_session, name="Acme", created_by=user.id)
    await db_session.flush()
    await create_project(db_session, workspace_id=workspace.id, name="Первый", created_by=user.id)

    with pytest.raises(ConflictError):
        await create_project(
            db_session, workspace_id=workspace.id, name="Первый", created_by=user.id
        )

    await create_project(db_session, workspace_id=workspace.id, name="Второй", created_by=user.id)
    await db_session.commit()

    projects = await list_projects(
        db_session, workspace_id=workspace.id, user_id=user.id, role=Role.OWNER
    )
    assert {project.name for project in projects} == {"Первый", "Второй"}
