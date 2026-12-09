"""Интеграционные тесты IAM v2, безопасности, криптографии rewrap и защиты от инъекций (Group 1)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from app.agent.models import ModelProvider
from app.agent.providers import provider_aad, provider_api_key, provider_v2_aad
from app.cli.crypto import rewrap_all_secrets
from app.core.crypto import (
    _encrypt_v1_for_tests,
    decrypt_secret,
    envelope_kid,
    parse_master_keys,
)
from app.core.errors import ValidationError
from app.identity.models import LoginAttempt, PersonalAccessToken, User
from app.identity.rate_limit import lockout_state, record_attempt
from app.identity.tokens import issue_token, resolve_token
from app.office.artifacts import create_artifact
from app.office.models import Task
from app.office.tasks import OfficeValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import ClientFactory, bootstrap_owner, create_team, csrf_headers


async def test_viewer_creating_workspace_does_not_become_superadmin(
    client_factory: ClientFactory,
) -> None:
    """Viewer, создавший свой workspace, НЕ получает is_superadmin и доступ к /diagnostics."""

    team = await create_team(client_factory, roles=("viewer",), owner_username="superowner")
    viewer = team.by_role("viewer")

    ws_resp = await viewer.client.post(
        "/api/workspaces",
        json={"name": "Viewer Owned WS"},
        headers=csrf_headers(viewer.csrf),
    )
    assert ws_resp.status_code == 201
    assert ws_resp.json()["role"] == "owner"

    diag = await viewer.client.get("/api/diagnostics/any-corr-id")
    assert diag.status_code == 403

    deact = await viewer.client.post(
        f"/api/admin/users/{team.owner.user_id}/deactivate",
        headers=csrf_headers(viewer.csrf),
    )
    assert deact.status_code == 403

    owner_diag = await team.owner.client.get("/api/diagnostics/any-corr-id")
    assert owner_diag.status_code == 200


async def test_superadmin_deactivate_user_and_last_superadmin_guard(
    client_factory: ClientFactory,
) -> None:
    """Суперадмин деактивирует пользователя и отзывает токены; последнего суперадмина нельзя."""

    team = await create_team(client_factory, roles=("member",), owner_username="rootadmin")
    member = team.by_role("member")

    self_deact = await team.owner.client.post(
        f"/api/admin/users/{team.owner.user_id}/deactivate",
        headers=csrf_headers(team.owner.csrf),
    )
    assert self_deact.status_code == 409

    tok_resp = await member.client.post(
        "/api/tokens",
        json={"name": "cli", "scopes": ["workspaces:read"]},
        headers=csrf_headers(member.csrf),
    )
    assert tok_resp.status_code == 201
    raw_pat = tok_resp.json()["token"]

    deact = await team.owner.client.post(
        f"/api/admin/users/{member.user_id}/deactivate",
        headers=csrf_headers(team.owner.csrf),
    )
    assert deact.status_code == 200
    body = deact.json()
    assert body["is_active"] is False
    assert body["sessions_revoked"] >= 1
    assert body["tokens_revoked"] >= 1

    assert (await member.client.get("/api/auth/me")).status_code == 401
    pat_client = await client_factory()
    assert (
        await pat_client.get("/api/workspaces", headers={"Authorization": f"Bearer {raw_pat}"})
    ).status_code == 401


async def test_pat_scopes_enforced_on_global_routes_and_session_delete(
    client_factory: ClientFactory,
) -> None:
    """PAT проверяет scopes на /workspaces, /events и запрещён на /auth/sessions."""

    owner_client = await client_factory()
    owner_csrf = await bootstrap_owner(owner_client, username="patowner")

    tok_resp = await owner_client.post(
        "/api/tokens",
        json={"name": "narrow", "scopes": ["tasks:read"]},
        headers=csrf_headers(owner_csrf),
    )
    assert tok_resp.status_code == 201
    raw_pat = tok_resp.json()["token"]

    pat_client = await client_factory()
    auth_header = {"Authorization": f"Bearer {raw_pat}"}

    assert (await pat_client.get("/api/workspaces", headers=auth_header)).status_code == 403
    assert (
        await pat_client.post("/api/workspaces", json={"name": "No"}, headers=auth_header)
    ).status_code == 403
    assert (await pat_client.get("/api/events", headers=auth_header)).status_code == 403
    assert (
        await pat_client.delete(f"/api/auth/sessions/{uuid.uuid4()}", headers=auth_header)
    ).status_code == 403


async def test_admin_cannot_revoke_owner_session(client_factory: ClientFactory) -> None:
    """Администратор не может отозвать сессию владельца workspace (403)."""

    team = await create_team(client_factory, roles=("admin",), owner_username="wsowner")
    admin = team.by_role("admin")

    sessions_resp = await admin.client.get(f"/api/workspaces/{team.workspace_id}/sessions")
    assert sessions_resp.status_code == 200
    owner_sessions = [s for s in sessions_resp.json() if s["user_id"] == str(team.owner.user_id)]
    assert owner_sessions

    revoke_resp = await admin.client.delete(
        f"/api/workspaces/{team.workspace_id}/sessions/{owner_sessions[0]['id']}",
        headers=csrf_headers(admin.csrf),
    )
    assert revoke_resp.status_code == 403
    assert (await team.owner.client.get("/api/auth/me")).status_code == 200


async def test_project_member_api_and_workspace_removal_cleanup(
    client_factory: ClientFactory,
) -> None:
    """Управление ProjectMember в restricted-проекте и очистка при удалении из workspace."""

    team = await create_team(client_factory, roles=("member",), owner_username="pmowner")
    member = team.by_role("member")

    proj_resp = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/projects",
        json={"name": "Secret Project", "visibility": "restricted"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert proj_resp.status_code == 201
    project_id = proj_resp.json()["id"]

    assert (
        await member.client.get(f"/api/workspaces/{team.workspace_id}/projects/{project_id}")
    ).status_code == 404

    add_resp = await team.owner.client.post(
        f"/api/projects/{project_id}/members",
        json={"user_id": str(member.user_id)},
        headers=csrf_headers(team.owner.csrf),
    )
    assert add_resp.status_code == 201
    assert (
        await member.client.get(f"/api/workspaces/{team.workspace_id}/projects/{project_id}")
    ).status_code == 200

    list_resp = await team.owner.client.get(f"/api/projects/{project_id}/members")
    assert list_resp.status_code == 200
    assert [m["user_id"] for m in list_resp.json()] == [str(member.user_id)]

    rm_ws = await team.owner.client.delete(
        f"/api/workspaces/{team.workspace_id}/members/{member.user_id}",
        headers=csrf_headers(team.owner.csrf),
    )
    assert rm_ws.status_code == 204
    list_after = await team.owner.client.get(f"/api/projects/{project_id}/members")
    assert list_after.status_code == 200
    assert list_after.json() == []


async def test_change_password_revokes_other_sessions_and_all_pats(
    client_factory: ClientFactory,
) -> None:
    """POST /api/auth/password отзывает остальные сессии и все PAT пользователя."""

    c1 = await client_factory()
    csrf1 = await bootstrap_owner(c1, username="pwowner", password="initial-password-123")

    c2 = await client_factory()
    login2 = await c2.post(
        "/api/auth/login",
        json={"username": "pwowner", "password": "initial-password-123"},
    )
    assert login2.status_code == 200

    tok_resp = await c1.post(
        "/api/tokens",
        json={"name": "pat1", "scopes": ["workspaces:read"]},
        headers=csrf_headers(csrf1),
    )
    raw_pat = tok_resp.json()["token"]

    chg = await c1.post(
        "/api/auth/password",
        json={
            "current_password": "initial-password-123",
            "new_password": "new-strong-password-456",
        },
        headers=csrf_headers(csrf1),
    )
    assert chg.status_code == 200
    assert chg.json()["sessions_revoked"] == 1
    assert chg.json()["tokens_revoked"] == 1

    assert (await c1.get("/api/auth/me")).status_code == 200
    assert (await c2.get("/api/auth/me")).status_code == 401
    pat_client = await client_factory()
    assert (
        await pat_client.get("/api/workspaces", headers={"Authorization": f"Bearer {raw_pat}"})
    ).status_code == 401


async def test_rate_limit_full_lockout_and_three_buckets(db_session: AsyncSession) -> None:
    """Блокировка держится весь срок lockout (15m > 5m window) и работает по 3 корзинам."""

    base = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
    for i in range(5):
        attempt = LoginAttempt(
            username="alice",
            source="198.51.100.1",
            succeeded=False,
            attempted_at=base + timedelta(seconds=i * 10),
        )
        db_session.add(attempt)
    await db_session.flush()

    state_10m = await lockout_state(
        db_session,
        username="alice",
        source="198.51.100.1",
        now=base + timedelta(minutes=10),
        limit=5,
        window_seconds=300,
        lockout_seconds=900,
    )
    assert state_10m.is_blocked
    assert state_10m.bucket == "pair"

    state_16m = await lockout_state(
        db_session,
        username="alice",
        source="198.51.100.1",
        now=base + timedelta(minutes=16),
        limit=5,
        window_seconds=300,
        lockout_seconds=900,
    )
    assert not state_16m.is_blocked

    for i in range(6):
        await record_attempt(db_session, username="bob", source=f"203.0.113.{i}", succeeded=False)
    user_state = await lockout_state(
        db_session,
        username="bob",
        source="203.0.113.99",
        limit=5,
        user_limit=6,
        ip_limit=20,
        window_seconds=300,
        lockout_seconds=900,
    )
    assert user_state.is_blocked
    assert user_state.bucket == "user"


async def test_pat_max_ttl_and_last_used_throttle(db_session: AsyncSession) -> None:
    """PAT проверяет верхний предел TTL и не перезаписывает last_used_at чаще раза в 60с."""

    user = User(username=f"pat-{uuid.uuid4().hex[:8]}", password_hash="hash")
    db_session.add(user)
    await db_session.flush()

    with pytest.raises(ValidationError, match="Срок действия"):
        await issue_token(
            db_session,
            user_id=user.id,
            name="too-long",
            scopes=["workspaces:read"],
            expires_in_seconds=60 * 60 * 24 * 999,
        )

    _token, raw = await issue_token(
        db_session,
        user_id=user.id,
        name="ok",
        scopes=["workspaces:read"],
        expires_in_seconds=3600,
    )
    first = await resolve_token(db_session, raw)
    assert first is not None
    assert first.last_used_at is not None
    first_ts = first.last_used_at

    second = await resolve_token(db_session, raw)
    assert second is not None
    assert second.last_used_at == first_ts


async def test_crypto_rewrap_upgrades_v1_provider_secret_to_v2_active_kid(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
) -> None:
    """CLI rewrap перешифровывает legacy v1 + v1 AAD секреты в v2.<active_kid> + v2 AAD."""

    key_old = bytes(range(32))
    key_new = bytes(range(32, 64))
    provider_id = uuid.uuid4()
    plaintext = "sk-legacy-secret-1234567890"
    legacy_env = _encrypt_v1_for_tests(plaintext, aad=provider_aad(provider_id), master_key=key_old)
    provider = ModelProvider(
        id=provider_id,
        workspace_id=workspace_id,
        name="Legacy",
        type="openai_compatible",
        base_url="https://api.example.com/v1",
        encrypted_key=legacy_env,
        key_mask="********7890",
        enabled=True,
    )
    db_session.add(provider)
    await db_session.flush()

    ring = parse_master_keys(f"k2:{key_new.hex()},k1:{key_old.hex()}")
    summary = await rewrap_all_secrets(db_session, keyring=ring)
    assert summary.rewrapped == 1

    refreshed = (
        await db_session.execute(select(ModelProvider).where(ModelProvider.id == provider_id))
    ).scalar_one()
    assert envelope_kid(refreshed.encrypted_key) == "k2"
    summary2 = await rewrap_all_secrets(db_session, keyring=ring)
    assert summary2.rewrapped == 0
    assert summary2.skipped >= 1

    assert (
        decrypt_secret(
            refreshed.encrypted_key,
            aad=provider_v2_aad(workspace_id=workspace_id, provider_id=provider_id),
            keyring=ring,
        )
        == plaintext
    )


async def test_artifact_url_rejects_dangerous_schemes(
    db_session: AsyncSession,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request_context: None,
) -> None:
    """URL артефакта принимает только http/https с хостом и отклоняет javascript:/data:/file:."""

    task = Task(workspace_id=workspace_id, project_id=project_id, title="Artifact URL test")
    db_session.add(task)
    await db_session.flush()

    for bad_url in (
        "javascript:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "file:///etc/passwd",
        "https://example.com/\nEvil",
    ):
        with pytest.raises(OfficeValidationError):
            await create_artifact(
                db_session,
                workspace_id=workspace_id,
                task=task,
                kind="link",
                title="Bad link",
                url=bad_url,
            )

    ok_artifact = await create_artifact(
        db_session,
        workspace_id=workspace_id,
        task=task,
        kind="link",
        title="Good link",
        url="https://example.com/report",
    )
    assert ok_artifact.url == "https://example.com/report"


def test_provider_api_key_placeholder() -> None:
    """Санити-проверка импорта provider_api_key и PersonalAccessToken."""

    assert callable(provider_api_key)
    assert PersonalAccessToken.__tablename__ == "personal_access_tokens"
