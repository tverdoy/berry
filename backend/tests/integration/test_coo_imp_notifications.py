"""Уведомление о предложении улучшения: получатели, ссылка на IMP и состав события (D17)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from dataclasses import dataclass

import pytest
from app.coo.contracts import IMP_PROPOSED
from app.coo.models import Improvement
from app.core.context import Actor, context_scope
from app.core.errors import ValidationError
from app.identity.models import Membership, Project, User, Workspace
from app.identity.recipients import ProjectRecipientResolver
from app.office.contracts import NOTIFICATION_IMP_PROPOSED
from app.office.events import NOTIFICATION_CREATED
from app.office.notifications import (
    create_notifications,
    get_recipient_resolver,
    set_recipient_resolver,
)
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import read_events

IMP_TITLE = "Сократить ожидание ответа человека"
IMP_SUMMARY = "Медианное ожидание ответа вдвое выше базы"
IMP_PROBLEM = "Ожидание ответа человека превысило базовую медиану"

EVENT_FIELDS = {
    "entity_type",
    "entity_id",
    "workspace_id",
    "user_id",
    "kind",
    "task_id",
    "question_id",
    "approval_id",
    "imp_id",
}


@dataclass(slots=True)
class ImpTeam:
    """Workspace с участниками всех ролей и проектом."""

    workspace_id: uuid.UUID
    project_id: uuid.UUID
    users: dict[str, uuid.UUID]


@pytest.fixture(autouse=True)
def coo_context() -> Iterator[None]:
    """Контекст выполнения: события публикуются с субъектом и correlation_id."""

    with context_scope(
        correlation_id="coo-imp-notification", actor=Actor(type="user", id="tester")
    ):
        yield


@pytest.fixture(autouse=True)
def recipient_resolver() -> Iterator[None]:
    """Резолвер получателей: слой идентичности, как в точках композиции."""

    previous = get_recipient_resolver()
    set_recipient_resolver(ProjectRecipientResolver())
    try:
        yield
    finally:
        set_recipient_resolver(previous)


@pytest.fixture
async def team(db_session: AsyncSession) -> ImpTeam:
    """Workspace с участниками ролей owner, admin, member и viewer."""

    users: dict[str, uuid.UUID] = {}
    for role in ("owner", "admin", "member", "viewer"):
        user = User(username=f"{role}-{uuid.uuid4().hex[:8]}", password_hash="hash")
        db_session.add(user)
        await db_session.flush()
        users[role] = user.id

    workspace = Workspace(
        name="Acme",
        slug=f"acme-{uuid.uuid4().hex[:8]}",
        created_by=users["owner"],
    )
    db_session.add(workspace)
    await db_session.flush()

    for role, user_id in users.items():
        db_session.add(Membership(workspace_id=workspace.id, user_id=user_id, role=role))
    await db_session.flush()

    project = Project(workspace_id=workspace.id, name="Product", visibility="workspace")
    db_session.add(project)
    await db_session.flush()

    return ImpTeam(workspace_id=workspace.id, project_id=project.id, users=users)


async def _improvement(db_session: AsyncSession, team: ImpTeam) -> Improvement:
    imp = Improvement(
        workspace_id=team.workspace_id,
        project_id=team.project_id,
        title=IMP_TITLE,
        summary=IMP_SUMMARY,
        problem=IMP_PROBLEM,
        status=IMP_PROPOSED,
        severity="warning",
        finding_ids=[],
        evidence={},
    )
    db_session.add(imp)
    await db_session.flush()
    return imp


async def test_imp_notification_reaches_participants_with_triage_right(
    db_session: AsyncSession, team: ImpTeam
) -> None:
    """Уведомление получают участники с правом imp.triage, участник без права — нет."""

    imp = await _improvement(db_session, team)

    created = await create_notifications(
        db_session,
        workspace_id=team.workspace_id,
        project_id=team.project_id,
        kind=NOTIFICATION_IMP_PROPOSED,
        imp_id=imp.id,
    )

    recipients = {notification.user_id for notification in created}
    assert recipients == {team.users["owner"], team.users["admin"], team.users["member"]}
    assert team.users["viewer"] not in recipients
    for notification in created:
        assert notification.kind == NOTIFICATION_IMP_PROPOSED
        assert notification.imp_id == imp.id
        assert notification.task_id is None
        assert notification.question_id is None
        assert notification.approval_id is None


async def test_imp_notification_event_contains_identifiers_only(
    db_session: AsyncSession, team: ImpTeam
) -> None:
    """Событие уведомления ссылается на предложение и не содержит его текстов."""

    imp = await _improvement(db_session, team)

    created = await create_notifications(
        db_session,
        workspace_id=team.workspace_id,
        project_id=team.project_id,
        kind=NOTIFICATION_IMP_PROPOSED,
        imp_id=imp.id,
    )

    events = await read_events(db_session, event_type=NOTIFICATION_CREATED)
    assert len(events) == len(created)
    for event in events:
        payload = event.payload
        assert set(payload) <= EVENT_FIELDS
        assert payload["kind"] == NOTIFICATION_IMP_PROPOSED
        assert payload["imp_id"] == str(imp.id)
        assert payload["task_id"] is None
        assert IMP_TITLE not in str(payload)
        assert IMP_SUMMARY not in str(payload)
        assert IMP_PROBLEM not in str(payload)


async def test_imp_notification_requires_proposal(db_session: AsyncSession, team: ImpTeam) -> None:
    """Уведомление о предложении без ссылки на предложение не создаётся."""

    with pytest.raises(ValidationError):
        await create_notifications(
            db_session,
            workspace_id=team.workspace_id,
            project_id=team.project_id,
            kind=NOTIFICATION_IMP_PROPOSED,
        )
