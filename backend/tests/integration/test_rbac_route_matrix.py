"""Интеграционная матрица RBAC по всем HTTP-маршрутам (10.4).

Проверяет по интроспекции `create_app()`:
- 401 на каждом защищённом маршруте без аутентификации;
- 403 при отсутствии X-CSRF-Token на мутирующих cookie-запросах;
- изоляцию чужого workspace (404) и `restricted`-проекта (404);
- матрицу прав 4 ролей (`owner`, `admin`, `member`, `viewer`) и ограничение PAT scopes.
"""

from __future__ import annotations

import re
import uuid

import pytest
from app.identity.models import Project
from app.identity.policy import ACTION_SCOPES, Action
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import ClientFactory, create_team, csrf_headers
from tests.unit.test_rbac_route_coverage import (
    MUTATING_METHODS,
    PUBLIC_ROUTES,
    iter_all_routes,
)

pytestmark = pytest.mark.asyncio


def _materialize_path(path: str, *, workspace_id: uuid.UUID, project_id: uuid.UUID) -> str:
    """Подставляет валидные UUID во все path-параметры маршрута."""

    dummy = str(uuid.uuid4())
    result = path.replace("{workspace_id}", str(workspace_id)).replace(
        "{project_id}", str(project_id)
    )
    return re.sub(r"\{[^}]+\}", dummy, result)


async def test_all_protected_routes_reject_unauthenticated_with_401(
    client_factory: ClientFactory,
) -> None:
    """Каждый защищённый маршрут возвращает 401 без cookie и без Bearer PAT."""

    anon = await client_factory()
    ws_id = uuid.uuid4()
    proj_id = uuid.uuid4()
    failures: list[str] = []

    for info in iter_all_routes():
        if (info.method, info.path) in PUBLIC_ROUTES:
            continue
        url = _materialize_path(info.path, workspace_id=ws_id, project_id=proj_id)
        response = await anon.request(info.method, url)
        if response.status_code != 401:
            failures.append(f"{info.method} {info.path} -> {response.status_code}")

    assert not failures, "Защищённые маршруты не вернули 401 без входа:\n" + "\n".join(failures)


async def test_mutating_routes_reject_missing_csrf_for_cookie_session(
    client_factory: ClientFactory,
) -> None:
    """Cookie-сессия без X-CSRF-Token получает 403 на каждом мутирующем защищённом маршруте."""

    team = await create_team(client_factory, roles=())
    proj_resp = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/projects",
        json={"name": "Primary", "visibility": "workspace"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert proj_resp.status_code == 201, proj_resp.text
    proj_id = uuid.UUID(proj_resp.json()["id"])

    failures: list[str] = []
    for info in iter_all_routes():
        if (info.method, info.path) in PUBLIC_ROUTES:
            continue
        if info.method not in MUTATING_METHODS:
            continue
        url = _materialize_path(info.path, workspace_id=team.workspace_id, project_id=proj_id)
        response = await team.owner.client.request(info.method, url)
        if response.status_code != 403:
            failures.append(f"{info.method} {info.path} -> {response.status_code}")

    assert not failures, "Мутирующие маршруты без CSRF не вернули 403:\n" + "\n".join(failures)


async def test_rbac_four_roles_restricted_project_and_pat_scope(
    client_factory: ClientFactory,
    db_session: AsyncSession,
) -> None:
    """Матрица 4 ролей, чужой workspace (404), restricted-проект (404) и узкий PAT scope (403)."""

    team = await create_team(client_factory, roles=("admin", "member", "viewer"))
    ws_id = team.workspace_id
    admin = team.by_role("admin")
    member = team.by_role("member")
    viewer = team.by_role("viewer")

    # Создаём открытый для workspace проект.
    proj_resp = await team.owner.client.post(
        f"/api/workspaces/{ws_id}/projects",
        json={"name": "Workspace Project", "visibility": "workspace"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert proj_resp.status_code == 201, proj_resp.text
    proj_id = uuid.UUID(proj_resp.json()["id"])

    # 1. Чужой workspace не раскрывается (404).
    foreign_ws_resp = await team.owner.client.post(
        "/api/workspaces",
        json={"name": "Foreign Co"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert foreign_ws_resp.status_code == 201, foreign_ws_resp.text
    foreign_ws_id = uuid.UUID(foreign_ws_resp.json()["id"])
    res_foreign = await member.client.get(f"/api/workspaces/{foreign_ws_id}/projects")
    assert res_foreign.status_code == 404

    # 2. Restricted-проект скрыт (404) от участника workspace, не добавленного в ProjectMember.
    restricted = Project(
        workspace_id=ws_id,
        name="Secret Project",
        visibility="restricted",
    )
    db_session.add(restricted)
    await db_session.commit()

    res_restricted = await member.client.get(f"/api/projects/{restricted.id}/tasks")
    assert res_restricted.status_code == 404

    res_restricted_health = await member.client.get(f"/api/projects/{restricted.id}/coo/health")
    assert res_restricted_health.status_code == 404

    # 3. viewer может читать coo/health, но не может создавать задачи или править артефакты;
    #    member может создавать задачи, но не запускать COO; admin имеет доступ к ролям.
    res_viewer_health = await viewer.client.get(f"/api/projects/{proj_id}/coo/health")
    assert res_viewer_health.status_code == 200

    res_viewer_write = await viewer.client.post(
        f"/api/projects/{proj_id}/tasks",
        json={"title": "viewer attempt"},
        headers=csrf_headers(viewer.csrf),
    )
    assert res_viewer_write.status_code == 403

    res_viewer_patch_artifact = await viewer.client.patch(
        f"/api/artifacts/{uuid.uuid4()}",
        json={"content": "nope"},
        headers=csrf_headers(viewer.csrf),
    )
    assert res_viewer_patch_artifact.status_code in (403, 404)

    res_member_write = await member.client.post(
        f"/api/projects/{proj_id}/tasks",
        json={"title": "member allowed"},
        headers=csrf_headers(member.csrf),
    )
    assert res_member_write.status_code == 201

    res_member_coo = await member.client.post(
        f"/api/projects/{proj_id}/coo/analysis",
        headers=csrf_headers(member.csrf),
    )
    assert res_member_coo.status_code == 403

    res_admin_roles = await admin.client.get(f"/api/projects/{proj_id}/roles")
    assert res_admin_roles.status_code == 200

    # 4. Узкий PAT (`tasks:read`) может читать задачи, но получает 403 на запись.
    pat_resp = await team.owner.client.post(
        "/api/tokens",
        json={"name": "readonly-pat", "scopes": [ACTION_SCOPES[Action.TASK_READ]]},
        headers=csrf_headers(team.owner.csrf),
    )
    assert pat_resp.status_code == 201, pat_resp.text
    pat_token = pat_resp.json()["token"]
    pat_client = await client_factory()
    pat_headers = {"Authorization": f"Bearer {pat_token}"}

    res_pat_read = await pat_client.get(f"/api/projects/{proj_id}/tasks", headers=pat_headers)
    assert res_pat_read.status_code == 200

    res_pat_write = await pat_client.post(
        f"/api/projects/{proj_id}/tasks",
        json={"title": "pat write denied"},
        headers=pat_headers,
    )
    assert res_pat_write.status_code == 403
