"""Поток поверхностей: доставка, сужение, курсор, права и безопасность payload (D2, D3, D4).

Поток поверхностей — существующий маршрут `GET /api/events/stream`: он отдаёт доменные
события журнала в порядке возрастания `seq`, сужается до проекта параметром
`project_id`, доставляет уведомления только получателю и возобновляется с курсора
`after_seq` или заголовка `Last-Event-ID`.
"""

from __future__ import annotations

import asyncio
import json
import socket
import uuid
from collections.abc import AsyncIterator
from typing import cast

import httpx
import pytest
import pytest_asyncio
import uvicorn
from app.core.config import Settings
from app.core.logging import log_records
from app.events.models import Event
from app.events.publisher import publish
from app.main import create_app
from app.observability.diagnostics import span_records, trace_ids_for
from app.office.artifacts import create_artifact
from app.office.events import NOTIFICATION_CREATED
from app.office.tasks import add_comment, create_task
from sqlalchemy.ext.asyncio import AsyncSession

from tests.conftest import TEST_DATABASE_URL
from tests.helpers import DEFAULT_PASSWORD, ClientFactory, Member, create_team, csrf_headers
from tests.integration.conftest import read_sse_frames

TRACED_SETTINGS = Settings(
    environment="test",
    otel_enabled=True,
    log_level="WARNING",
    database_url=TEST_DATABASE_URL,
    otel_service_name="berry-test",
)

# Тексты, которых не должно быть в потоке, логах и спанах доставки (D3).
TASK_TITLE = "Секретное название задачи 4711"
COMMENT_TEXT = "Секретный комментарий задачи 8152"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest_asyncio.fixture
async def traced_live_server() -> AsyncIterator[str]:
    """API на свободном порту с трассировкой: спаны доставки видны в буфере диагностики."""

    port = _free_port()
    config = uvicorn.Config(
        create_app(TRACED_SETTINGS),
        host="127.0.0.1",
        port=port,
        log_level="warning",
        lifespan="off",
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    while not server.started:  # noqa: ASYNC110 - короткое ожидание старта сервера
        await asyncio.sleep(0.05)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await task


async def _login(client: httpx.AsyncClient, member: Member) -> None:
    response = await client.post(
        "/api/auth/login",
        json={"username": member.username, "password": DEFAULT_PASSWORD},
    )
    assert response.status_code == 200, response.text


async def _create_project(owner: Member, *, workspace_id: uuid.UUID, name: str) -> uuid.UUID:
    response = await owner.client.post(
        f"/api/workspaces/{workspace_id}/projects",
        json={"name": name},
        headers=csrf_headers(owner.csrf),
    )
    assert response.status_code == 201, response.text
    return uuid.UUID(str(response.json()["id"]))


async def _create_task(
    db_session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    title: str,
) -> uuid.UUID:
    task = await create_task(
        db_session, workspace_id=workspace_id, project_id=project_id, title=title
    )
    await db_session.commit()
    return task.id


async def _publish_notification(
    db_session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    recipient_id: uuid.UUID,
    task_id: uuid.UUID | None = None,
) -> None:
    """Публикует уведомление участнику: в журнале видно, кому оно адресовано."""

    entity_id = str(uuid.uuid4())
    await publish(
        db_session,
        event_type=NOTIFICATION_CREATED,
        payload={
            "entity_type": "notification",
            "entity_id": entity_id,
            "workspace_id": str(workspace_id),
            "user_id": str(recipient_id),
            "kind": "question_asked",
            "task_id": str(task_id) if task_id is not None else None,
            "question_id": None,
            "approval_id": None,
        },
        idempotency_key=f"notification:{entity_id}:created",
        workspace_id=workspace_id,
    )
    await db_session.commit()


def _seqs(frames: list[dict[str, object]], *, event_type: str | None = None) -> list[int]:
    return [
        int(str(frame["seq"]))
        for frame in frames
        if event_type is None or frame["type"] == event_type
    ]


async def _wait_for_logs(correlation_id: str, *, attempts: int = 50) -> list[dict[str, object]]:
    """Ждёт запись лога запроса: поток закрывается вместе с ответом клиенту."""

    for _ in range(attempts):
        records = log_records(correlation_id)
        if records:
            return records
        await asyncio.sleep(0.1)
    return log_records(correlation_id)


async def test_stream_delivers_workspace_events_in_order(
    client_factory: ClientFactory,
    db_session: AsyncSession,
    traced_live_server: str,
    request_context: None,
) -> None:
    """События workspace приходят в порядке возрастания seq, без пропусков и дублей."""

    team = await create_team(client_factory, roles=("member",))
    project_id = await _create_project(
        team.owner, workspace_id=team.workspace_id, name="Проект потока"
    )
    await _create_task(
        db_session,
        workspace_id=team.workspace_id,
        project_id=project_id,
        title="Первая задача",
    )
    await _create_task(
        db_session,
        workspace_id=team.workspace_id,
        project_id=project_id,
        title="Вторая задача",
    )

    url = f"/api/events/stream?workspace_id={team.workspace_id}"
    async with httpx.AsyncClient(base_url=traced_live_server) as client:
        await _login(client, team.owner)
        frames = await read_sse_frames(client, url=url, limit=10, wait_seconds=5)

    created = _seqs(frames, event_type="task.created")
    assert len(created) == 2
    assert created == sorted(created)
    assert len(set(created)) == len(created)


async def test_stream_narrows_to_project(
    client_factory: ClientFactory,
    db_session: AsyncSession,
    traced_live_server: str,
    request_context: None,
) -> None:
    """Сужение по project_id отдаёт события только своего проекта."""

    team = await create_team(client_factory, roles=("member",))
    first = await _create_project(team.owner, workspace_id=team.workspace_id, name="Первый проект")
    second = await _create_project(team.owner, workspace_id=team.workspace_id, name="Второй проект")
    first_task = await create_task(
        db_session, workspace_id=team.workspace_id, project_id=first, title="Задача первого"
    )
    second_task = await create_task(
        db_session, workspace_id=team.workspace_id, project_id=second, title="Задача второго"
    )
    # Артефакт в payload не несёт project_id: принадлежность проекту определяется задачей.
    await create_artifact(
        db_session,
        workspace_id=team.workspace_id,
        task=first_task,
        kind="report",
        title="Отчёт первого",
        content="Содержимое",
    )
    await create_artifact(
        db_session,
        workspace_id=team.workspace_id,
        task=second_task,
        kind="report",
        title="Отчёт второго",
        content="Содержимое",
    )
    await db_session.commit()
    first_task_id = str(first_task.id)

    url = f"/api/events/stream?workspace_id={team.workspace_id}&project_id={first}"
    async with httpx.AsyncClient(base_url=traced_live_server) as client:
        await _login(client, team.owner)
        frames = await read_sse_frames(client, url=url, limit=20, wait_seconds=5)

    payloads = [cast(dict[str, object], frame["payload"]) for frame in frames]
    task_events = [payload for payload in payloads if payload.get("entity_type") == "task"]
    assert task_events
    assert all(payload.get("project_id") == str(first) for payload in task_events)
    assert all(payload.get("project_id") != str(second) for payload in task_events)

    artifact_events = [payload for payload in payloads if payload.get("entity_type") == "artifact"]
    assert artifact_events
    assert all(payload.get("task_id") == first_task_id for payload in artifact_events)

    # Событие самого проекта принадлежит проекту, а чужое — нет.
    project_events = [payload for payload in payloads if payload.get("entity_type") == "project"]
    assert project_events
    assert all(payload.get("entity_id") == str(first) for payload in project_events)


async def test_notification_is_delivered_only_to_recipient(
    client_factory: ClientFactory,
    db_session: AsyncSession,
    traced_live_server: str,
    request_context: None,
) -> None:
    """Уведомление другого участника в поток не попадает."""

    team = await create_team(client_factory, roles=("member",))
    member = team.by_role("member")
    await _publish_notification(
        db_session,
        workspace_id=team.workspace_id,
        recipient_id=member.user_id,
    )

    url = f"/api/events/stream?workspace_id={team.workspace_id}"
    async with httpx.AsyncClient(base_url=traced_live_server) as client:
        await _login(client, team.owner)
        owner_frames = await read_sse_frames(client, url=url, limit=20, wait_seconds=5)

    assert not _seqs(owner_frames, event_type=NOTIFICATION_CREATED)

    async with httpx.AsyncClient(base_url=traced_live_server) as client:
        await _login(client, member)
        member_frames = await read_sse_frames(client, url=url, limit=20, wait_seconds=5)

    assert _seqs(member_frames, event_type=NOTIFICATION_CREATED)


async def test_stream_resumes_from_cursor(
    client_factory: ClientFactory,
    db_session: AsyncSession,
    traced_live_server: str,
    request_context: None,
) -> None:
    """Возобновление по after_seq и заголовку Last-Event-ID отдаёт только новые события."""

    team = await create_team(client_factory, roles=("member",))
    project_id = await _create_project(
        team.owner, workspace_id=team.workspace_id, name="Проект resume"
    )
    await _create_task(
        db_session, workspace_id=team.workspace_id, project_id=project_id, title="До resume"
    )

    url = f"/api/events/stream?workspace_id={team.workspace_id}"
    async with httpx.AsyncClient(base_url=traced_live_server) as client:
        await _login(client, team.owner)
        first = await read_sse_frames(client, url=url, limit=5, wait_seconds=5)
        last_seq = max(int(str(frame["seq"])) for frame in first)

        await _create_task(
            db_session, workspace_id=team.workspace_id, project_id=project_id, title="После resume"
        )

        resumed = await read_sse_frames(
            client,
            url=url,
            headers={"Last-Event-ID": str(last_seq)},
            limit=5,
            wait_seconds=5,
        )
        by_param = await read_sse_frames(
            client,
            url=f"{url}&after_seq={last_seq}",
            limit=5,
            wait_seconds=5,
        )

    assert _seqs(resumed, event_type="task.created")
    assert all(seq > last_seq for seq in _seqs(resumed))
    assert all(seq > last_seq for seq in _seqs(by_param))


async def test_cursor_beyond_journal_reads_from_beginning(
    client_factory: ClientFactory,
    db_session: AsyncSession,
    traced_live_server: str,
    request_context: None,
) -> None:
    """Курсор за пределами журнала начинает чтение с начала, без ошибки."""

    team = await create_team(client_factory, roles=("member",))
    project_id = await _create_project(
        team.owner, workspace_id=team.workspace_id, name="Проект курсора"
    )
    await _create_task(
        db_session, workspace_id=team.workspace_id, project_id=project_id, title="Задача курсора"
    )

    async with httpx.AsyncClient(base_url=traced_live_server) as client:
        await _login(client, team.owner)
        frames = await read_sse_frames(
            client,
            url=f"/api/events/stream?workspace_id={team.workspace_id}&after_seq=999999",
            limit=20,
            wait_seconds=5,
        )

    assert frames
    assert _seqs(frames, event_type="task.created")
    assert min(_seqs(frames)) == min(await _journal_seqs(db_session))


async def test_stream_sends_keepalive_when_idle(
    client_factory: ClientFactory,
    traced_live_server: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Без новых событий поток отдаёт heartbeat и остаётся открытым."""

    monkeypatch.setattr("app.api.routes.events.SSE_POLL_INTERVAL", 0.05)
    monkeypatch.setattr("app.api.routes.events.SSE_KEEPALIVE_SECONDS", 0.25)

    team = await create_team(client_factory, roles=("member",))

    async def read() -> bool:
        async with httpx.AsyncClient(base_url=traced_live_server) as client:
            await _login(client, team.owner)
            async with client.stream(
                "GET", f"/api/events/stream?workspace_id={team.workspace_id}"
            ) as response:
                assert response.status_code == 200
                async for line in response.aiter_lines():
                    if line.startswith(":"):
                        return True
        return False

    assert await asyncio.wait_for(read(), timeout=10)


async def test_stream_without_events_read_scope_is_denied(
    client_factory: ClientFactory,
    db_session: AsyncSession,
    traced_live_server: str,
    request_context: None,
) -> None:
    """Токен без области events:read не открывает поток: 403 и событие отказа."""

    team = await create_team(client_factory, roles=("member",))
    issued = await team.owner.client.post(
        "/api/tokens",
        json={"name": "cli", "scopes": ["surfaces:read"]},
        headers=csrf_headers(team.owner.csrf),
    )
    assert issued.status_code == 201, issued.text
    raw_token = str(issued.json()["token"])

    async with httpx.AsyncClient(base_url=traced_live_server) as client:
        response = await client.get(
            f"/api/events/stream?workspace_id={team.workspace_id}",
            headers={"Authorization": f"Bearer {raw_token}"},
        )

    assert response.status_code == 403
    denied = [
        event for event in await _read_events(db_session) if event.type == "identity.access_denied"
    ]
    assert denied
    assert denied[-1].payload["action"] == "events.read"
    assert denied[-1].payload["reason"] == "missing_token_scope"


async def test_stream_of_foreign_workspace_is_not_found(
    client_factory: ClientFactory,
    traced_live_server: str,
) -> None:
    """Чужой workspace недоступен и не раскрывается: 404."""

    team = await create_team(client_factory, roles=("member",))
    member = team.by_role("member")
    other = await team.owner.client.post(
        "/api/workspaces",
        json={"name": "Чужой workspace"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert other.status_code == 201, other.text
    other_workspace_id = uuid.UUID(str(other.json()["id"]))

    async with httpx.AsyncClient(base_url=traced_live_server) as client:
        await _login(client, member)
        response = await client.get(f"/api/events/stream?workspace_id={other_workspace_id}")

    assert response.status_code == 404


async def test_stream_payload_has_no_texts_and_observability_has_no_payload(
    client_factory: ClientFactory,
    db_session: AsyncSession,
    traced_live_server: str,
    request_context: None,
) -> None:
    """В потоке, логах и спанах доставки нет текстов задачи и комментария (D3)."""

    team = await create_team(client_factory, roles=("member",))
    project_id = await _create_project(
        team.owner, workspace_id=team.workspace_id, name="Проект payload"
    )
    task = await create_task(
        db_session,
        workspace_id=team.workspace_id,
        project_id=project_id,
        title=TASK_TITLE,
        description="Секретное описание задачи 1357",
    )
    await add_comment(
        db_session,
        workspace_id=team.workspace_id,
        task=task,
        content=COMMENT_TEXT,
    )
    await db_session.commit()

    correlation_id = "surface-payload-check"
    url = f"/api/events/stream?workspace_id={team.workspace_id}"
    async with httpx.AsyncClient(base_url=traced_live_server) as client:
        await _login(client, team.owner)
        frames = await read_sse_frames(
            client,
            url=url,
            headers={"x-correlation-id": correlation_id},
            limit=20,
            wait_seconds=5,
        )

    assert frames
    delivered = json.dumps(frames, ensure_ascii=False)
    assert TASK_TITLE not in delivered
    assert COMMENT_TEXT not in delivered
    assert "Секретное описание задачи 1357" not in delivered

    records = await _wait_for_logs(correlation_id)
    logged = json.dumps(records, ensure_ascii=False, default=str)
    assert TASK_TITLE not in logged
    assert COMMENT_TEXT not in logged

    spans = span_records(trace_ids_for(correlation_id))
    assert spans
    traced = json.dumps(spans, ensure_ascii=False, default=str)
    assert TASK_TITLE not in traced
    assert COMMENT_TEXT not in traced
    delivered_spans = [span for span in spans if span["name"] == "surface.stream"]
    assert delivered_spans
    for span in delivered_spans:
        assert set(span["attributes"]) == {"surface.event_type"}


async def _journal_seqs(db_session: AsyncSession) -> list[int]:
    """Номера событий журнала в порядке публикации."""

    from app.events.models import Event
    from sqlalchemy import select

    db_session.expire_all()
    result = await db_session.execute(select(Event.seq).order_by(Event.seq))
    return [int(seq) for seq in result.scalars().all()]


async def _read_events(db_session: AsyncSession) -> list[Event]:
    """События журнала в порядке публикации."""

    from app.events.models import Event
    from sqlalchemy import select

    db_session.expire_all()
    result = await db_session.execute(select(Event).order_by(Event.seq))
    return list(result.scalars().all())
