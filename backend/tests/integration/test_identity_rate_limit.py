"""Integration-тесты rate limit и временной блокировки попыток входа."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from app.core.config import get_settings
from app.identity import users
from app.identity.models import LoginAttempt
from app.identity.passwords import verify_password_async
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import DEFAULT_PASSWORD, ClientFactory, bootstrap_owner, login, read_events

WRONG_PASSWORD = "wrong-password-value"


async def _fail_login(client: httpx.AsyncClient, *, times: int) -> None:
    for _ in range(times):
        response = await client.post(
            "/api/auth/login", json={"username": "owner", "password": WRONG_PASSWORD}
        )
        assert response.status_code == 401


async def test_login_is_blocked_after_limit_and_publishes_event(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    settings = get_settings()
    client = await client_factory()
    await bootstrap_owner(client)
    fresh = await client_factory()

    await _fail_login(fresh, times=settings.login_rate_limit_attempts)

    blocked = await fresh.post(
        "/api/auth/login", json={"username": "owner", "password": DEFAULT_PASSWORD}
    )

    assert blocked.status_code == 429
    assert blocked.json()["error"]["code"] == "rate_limited"

    events = await read_events(db_session, event_type="identity.login_blocked")
    assert len(events) >= 1
    assert events[0].payload["username"] == "owner"
    assert events[0].payload["attempts"] >= settings.login_rate_limit_attempts
    assert events[0].retention_class == "audit"


async def test_failed_attempts_are_audited(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    client = await client_factory()
    await bootstrap_owner(client)
    fresh = await client_factory()

    await _fail_login(fresh, times=1)

    events = await read_events(db_session, event_type="identity.login_failed")
    assert len(events) == 1
    assert events[0].payload["reason"] == "invalid_credentials"
    assert events[0].payload["username"] == "owner"
    assert events[0].workspace_id is None


async def test_lockout_expires_after_window(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    settings = get_settings()
    client = await client_factory()
    await bootstrap_owner(client)
    fresh = await client_factory()

    await _fail_login(fresh, times=settings.login_rate_limit_attempts)

    shift = timedelta(
        seconds=settings.login_lockout_seconds + settings.login_rate_limit_window_seconds
    )
    attempts = (await db_session.execute(select(LoginAttempt))).scalars().all()
    for attempt in attempts:
        attempt.attempted_at = datetime.now(UTC) - shift
    await db_session.commit()

    csrf = await login(fresh, username="owner")
    assert csrf
    assert (await fresh.get("/api/auth/me")).status_code == 200


async def test_successful_login_resets_nothing_but_is_recorded(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    client = await client_factory()
    await bootstrap_owner(client)
    fresh = await client_factory()

    await _fail_login(fresh, times=1)
    await login(fresh, username="owner")

    attempts = (await db_session.execute(select(LoginAttempt))).scalars().all()
    assert [attempt.succeeded for attempt in attempts] == [False, True]

    events = await read_events(db_session, event_type="identity.login_succeeded")
    assert len(events) == 2  # bootstrap создал сессию, затем явный вход


async def test_login_verifies_password_for_unknown_username(
    client_factory: ClientFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Несуществующий пользователь тоже проходит проверку хеша: время ответа не выдаёт аккаунт."""

    calls: list[str] = []
    original = verify_password_async

    async def spy(password_hash: str, password: str) -> bool:
        calls.append(password_hash)
        return await original(password_hash, password)

    monkeypatch.setattr(users, "verify_password_async", spy)

    client = await client_factory()
    await bootstrap_owner(client)
    fresh = await client_factory()

    response = await fresh.post(
        "/api/auth/login", json={"username": "no-such-user", "password": WRONG_PASSWORD}
    )

    assert response.status_code == 401
    assert len(calls) == 1


async def test_spoofed_forwarded_header_does_not_bypass_lockout(
    client_factory: ClientFactory,
) -> None:
    """Без доверия прокси подмена X-Forwarded-For не сбрасывает счётчик попыток."""

    settings = get_settings()
    client = await client_factory()
    await bootstrap_owner(client)
    fresh = await client_factory()

    for attempt in range(settings.login_rate_limit_attempts):
        response = await fresh.post(
            "/api/auth/login",
            json={"username": "owner", "password": WRONG_PASSWORD},
            headers={"X-Forwarded-For": f"198.51.100.{attempt + 1}"},
        )
        assert response.status_code == 401

    blocked = await fresh.post(
        "/api/auth/login",
        json={"username": "owner", "password": DEFAULT_PASSWORD},
        headers={"X-Forwarded-For": "198.51.100.250"},
    )

    assert blocked.status_code == 429
    assert blocked.json()["error"]["code"] == "rate_limited"
