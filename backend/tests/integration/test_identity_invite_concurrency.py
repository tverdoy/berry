"""Приглашение используется ровно один раз даже при параллельной регистрации."""

from __future__ import annotations

import asyncio

from app.identity.models import Membership, User
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import (
    DEFAULT_PASSWORD,
    ClientFactory,
    bootstrap_owner,
    first_workspace_id,
    issue_invite,
)


async def test_parallel_registration_with_one_invite_creates_single_member(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    owner = await client_factory()
    csrf = await bootstrap_owner(owner)
    workspace_id = await first_workspace_id(owner)
    invite = await issue_invite(owner, workspace_id=workspace_id, csrf=csrf)
    token = str(invite["token"])

    clients = [await client_factory() for _ in range(2)]
    responses = await asyncio.gather(
        *[
            client.post(
                "/api/auth/register",
                json={
                    "invite_token": token,
                    "username": f"racer{index}",
                    "password": DEFAULT_PASSWORD,
                },
            )
            for index, client in enumerate(clients)
        ]
    )

    assert sorted(response.status_code for response in responses) == [201, 409]

    users = int((await db_session.execute(select(func.count()).select_from(User))).scalar_one())
    members = int(
        (await db_session.execute(select(func.count()).select_from(Membership))).scalar_one()
    )
    assert users == 2
    assert members == 2
