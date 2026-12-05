"""SSE-поток сессии агента: resume без потерь и дублей, истёкший курсор, keep-alive.

События потока пишутся прямо в БД: так тест управляет моментом обрыва соединения и не
зависит от скорости модели.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from typing import Any, cast

import httpx
import pytest
import pytest_asyncio
from app.agent.models import (
    STREAM_DELTA,
    STREAM_TURN_COMPLETED,
    STREAM_TURN_STARTED,
    TURN_RUNNING,
    TURN_SUCCEEDED,
    AgentTurn,
)
from app.agent.stream import append_event, purge_expired
from app.api.routes import agent_sessions as agent_sessions_routes
from app.core.db import get_engine, session_scope

from tests.helpers import DEFAULT_PASSWORD, ClientFactory, create_team, csrf_headers
from tests.integration.conftest import read_sse_frames

StreamItem = tuple[str, dict[str, object]]


@dataclass(slots=True)
class StreamContext:
    """Сессия агента и клиент, аутентифицированный на живом сервере."""

    session_id: uuid.UUID
    url: str
    client: httpx.AsyncClient


@pytest_asyncio.fixture
async def stream_context(
    client_factory: ClientFactory, live_server: str
) -> AsyncIterator[StreamContext]:
    """Проект, сессия агента и клиент с сессионной cookie на живом сервере."""

    team = await create_team(client_factory, roles=())
    project = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/projects",
        json={"name": "Проект"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert project.status_code == 201, project.text
    project_id = project.json()["id"]
    created = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/projects/{project_id}/agent-sessions",
        json={},
        headers=csrf_headers(team.owner.csrf),
    )
    assert created.status_code == 201, created.text
    session_id = uuid.UUID(created.json()["id"])

    client = httpx.AsyncClient(base_url=live_server)
    login = await client.post(
        "/api/auth/login",
        json={"username": team.owner.username, "password": DEFAULT_PASSWORD},
    )
    assert login.status_code == 200, login.text
    try:
        yield StreamContext(
            session_id=session_id,
            url=(
                f"/api/workspaces/{team.workspace_id}/projects/{project_id}"
                f"/agent-sessions/{session_id}/stream"
            ),
            client=client,
        )
    finally:
        await client.aclose()


def _seq(item: dict[str, object]) -> int:
    return int(str(item["seq"]))


def _type(item: dict[str, object]) -> str:
    return str(item["type"])


def _text(item: dict[str, object]) -> str:
    data = item["data"]
    assert isinstance(data, dict)
    return str(data.get("text") or "")


async def _create_turn(session_id: uuid.UUID) -> uuid.UUID:
    """Ход в состоянии running: события потока пишет тест, модель не вызывается."""

    async with session_scope() as session:
        turn = AgentTurn(session_id=session_id, status=TURN_RUNNING, attempts=[])
        session.add(turn)
        await session.flush()
        return turn.id


async def _write_events(
    session_id: uuid.UUID, turn_id: uuid.UUID, items: Sequence[StreamItem]
) -> list[int]:
    """Записывает события потока и возвращает их `seq`."""

    async with session_scope() as session:
        seqs: list[int] = []
        for event_type, data in items:
            event = await append_event(
                session,
                session_id=session_id,
                turn_id=turn_id,
                type=event_type,
                data=data,
            )
            seqs.append(event.seq)
    return seqs


async def _finish_turn(turn_id: uuid.UUID) -> None:
    async with session_scope() as session:
        turn = await session.get(AgentTurn, turn_id)
        assert turn is not None
        turn.status = TURN_SUCCEEDED


async def test_stream_resumes_during_turn_without_loss_or_duplicates(
    stream_context: StreamContext,
) -> None:
    """Обрыв во время хода: переподключение отдаёт только последующие события."""

    turn_id = await _create_turn(stream_context.session_id)
    first = await _write_events(
        stream_context.session_id,
        turn_id,
        [
            (STREAM_TURN_STARTED, {"turn_id": str(turn_id)}),
            (STREAM_DELTA, {"text": "раз"}),
            (STREAM_DELTA, {"text": "два"}),
        ],
    )

    received = await read_sse_frames(
        stream_context.client, url=stream_context.url, limit=3, wait_seconds=10
    )
    assert [_seq(item) for item in received] == first

    second = await _write_events(
        stream_context.session_id,
        turn_id,
        [
            (STREAM_DELTA, {"text": "три"}),
            (STREAM_DELTA, {"text": "четыре"}),
        ],
    )
    resumed = await read_sse_frames(
        stream_context.client,
        url=stream_context.url,
        headers={"Last-Event-ID": str(first[-1])},
        limit=2,
        wait_seconds=10,
    )

    assert [_seq(item) for item in resumed] == second
    assert [_type(item) for item in resumed] == [STREAM_DELTA, STREAM_DELTA]
    text = "".join(_text(item) for item in [*received, *resumed] if _type(item) == STREAM_DELTA)
    assert text == "раздватричетыре"


async def test_stream_resumes_after_turn_completion(
    stream_context: StreamContext,
) -> None:
    """Переподключение после завершения хода отдаёт оставшиеся события, включая итог."""

    turn_id = await _create_turn(stream_context.session_id)
    seqs = await _write_events(
        stream_context.session_id,
        turn_id,
        [
            (STREAM_TURN_STARTED, {"turn_id": str(turn_id)}),
            (STREAM_DELTA, {"text": "ответ"}),
            (STREAM_TURN_COMPLETED, {"turn_id": str(turn_id), "message_id": None}),
        ],
    )
    await _finish_turn(turn_id)

    first = await read_sse_frames(
        stream_context.client, url=stream_context.url, limit=2, wait_seconds=10
    )
    assert [_seq(item) for item in first] == seqs[:2]

    rest = await read_sse_frames(
        stream_context.client,
        url=stream_context.url,
        headers={"Last-Event-ID": str(seqs[1])},
        limit=1,
        wait_seconds=10,
    )
    assert [_seq(item) for item in rest] == [seqs[2]]
    assert [_type(item) for item in rest] == [STREAM_TURN_COMPLETED]


async def test_expired_cursor_returns_409(stream_context: StreamContext) -> None:
    """События до курсора удалены по сроку хранения: 409, клиент перечитывает историю."""

    turn_id = await _create_turn(stream_context.session_id)
    seqs = await _write_events(
        stream_context.session_id,
        turn_id,
        [
            (STREAM_DELTA, {"text": "раз"}),
            (STREAM_DELTA, {"text": "два"}),
            (STREAM_DELTA, {"text": "три"}),
        ],
    )
    async with session_scope() as session:
        await purge_expired(session, retention_hours=0)

    expired = await stream_context.client.get(stream_context.url, params={"after_seq": seqs[0]})
    assert expired.status_code == 409
    assert expired.json()["error"]["code"] == "stream_cursor_expired"

    # Курсор на последнем событии не устарел: после него событий нет.
    async with stream_context.client.stream(
        "GET", stream_context.url, params={"after_seq": seqs[-1]}
    ) as response:
        assert response.status_code == 200

    # Курсор 0 — чтение с начала: новый подписчик получает поток, а не 409.
    async with stream_context.client.stream("GET", stream_context.url) as response:
        assert response.status_code == 200


async def test_stream_does_not_hold_pooled_connection(stream_context: StreamContext) -> None:
    """Открытая подписка не удерживает соединение пула: чтение идёт короткими сессиями."""

    pool = cast(Any, get_engine().pool)
    async with stream_context.client.stream("GET", stream_context.url) as response:
        assert response.status_code == 200
        for _ in range(40):
            if pool.checkedout() == 0:
                break
            await asyncio.sleep(0.05)

        assert pool.checkedout() == 0


async def test_stream_sends_keep_alive_when_idle(
    stream_context: StreamContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Без событий поток не молчит: раз в интервал keep-alive уходит комментарий."""

    monkeypatch.setattr(agent_sessions_routes, "STREAM_KEEPALIVE_SECONDS", 0.1)
    monkeypatch.setattr(agent_sessions_routes, "STREAM_IDLE_POLL_SECONDS", 0.05)

    async def read() -> bool:
        async with stream_context.client.stream("GET", stream_context.url) as response:
            assert response.status_code == 200
            async for line in response.aiter_lines():
                if line.startswith(": keep-alive"):
                    return True
        return False

    assert await asyncio.wait_for(read(), timeout=10) is True
