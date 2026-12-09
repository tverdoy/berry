"""Integration-тесты Group 2 (v2 D10): MVCC `(txid, seq)`, 2-уровневое партиционирование,
роли `berry_app`/`berry_retention`, `DETACH PARTITION CONCURRENTLY`, `restricted`-изоляция
и push-fanout SSE `EventFanout` на 50+ вкладках с длинной транзакцией и мгновенным отзывом.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from app.agent.models import SESSION_ACTIVE, STREAM_DELTA, TURN_RUNNING, AgentSession, AgentTurn
from app.agent.stream import append_event, cursor_expired, purge_expired
from app.coo.events import register_coo_events
from app.events.cursor import EventCursor
from app.events.models import Event
from app.events.partitions import ensure_event_partitions, list_monthly_partitions
from app.events.projections import (
    catch_up,
    get_checkpoint_cursor,
    rebuild,
    workspace_activity_projection,
)
from app.events.publisher import publish
from app.events.retention import apply_retention
from app.identity.recipients import ProjectRecipientResolver
from app.office.contracts import NOTIFICATION_IMP_PROPOSED
from app.office.events import NOTIFICATION_CREATED
from app.office.notifications import create_notifications, set_recipient_resolver
from app.office.tasks import create_task
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.helpers import DEFAULT_PASSWORD, ClientFactory, create_team, csrf_headers


async def test_berry_app_role_cannot_update_or_delete_events(
    session_factory: async_sessionmaker[AsyncSession],
    event_types: None,
    request_context: None,
) -> None:
    """Роль БД `berry_app` может читать и вставлять в `events`, но UPDATE/DELETE отклоняются."""

    workspace_id = uuid.uuid4()
    async with session_factory() as session:
        result = await publish(
            session,
            event_type="board.task_created",
            payload={"entity_id": "t-role-1", "title": "Задача"},
            idempotency_key="role-check-1",
            workspace_id=workspace_id,
        )
        event_id = result.event.id
        await session.commit()

    async with session_factory() as session:
        await session.execute(text("SET LOCAL ROLE berry_app"))
        # Чтение и публикация нового события под berry_app работают.
        count = int((await session.execute(select(func.count()).select_from(Event))).scalar_one())
        assert count == 1
        published = await publish(
            session,
            event_type="board.task_created",
            payload={"entity_id": "t-role-2", "title": "Вторая"},
            idempotency_key="role-check-2",
            workspace_id=workspace_id,
        )
        assert published.event.seq > 0
        await session.commit()

    # UPDATE под berry_app отклоняется на уровне прав роли БД (до триггера).
    async with session_factory() as session:
        await session.execute(text("SET LOCAL ROLE berry_app"))
        with pytest.raises(DBAPIError) as update_err:
            await session.execute(update(Event).where(Event.id == event_id).values(type="tampered"))
        assert "permission denied" in str(update_err.value).lower()
        await session.rollback()

    # DELETE под berry_app отклоняется даже при попытке включить berry.retention = 'on'.
    async with session_factory() as session:
        await session.execute(text("SET LOCAL ROLE berry_app"))
        await session.execute(text("SET LOCAL berry.retention = 'on'"))
        with pytest.raises(DBAPIError) as delete_err:
            await session.execute(delete(Event).where(Event.id == event_id))
        assert "permission denied" in str(delete_err.value).lower()
        await session.rollback()


async def test_out_of_order_txid_vs_seq_zero_drops_no_deadlock_and_no_double_count(
    session_factory: async_sessionmaker[AsyncSession],
    event_types: None,
    request_context: None,
) -> None:
    """Обратный порядок `seq` vs `txid` не теряет события, не даёт deadlock и двойного счёта."""

    ws1 = uuid.uuid4()
    ws2 = uuid.uuid4()

    async with session_factory() as tx1, session_factory() as tx2:
        # tx1 получает меньший txid первым (присвоением xid), но НЕ берёт seq.
        tx1_id = int((await tx1.execute(text("SELECT pg_current_xact_id()::text"))).scalar_one())
        # tx2 получает больший txid, но ПЕРВЫМ берёт меньший seq и коммитится!
        res2 = await publish(
            tx2,
            event_type="board.task_created",
            payload={"entity_id": "tx2-first-seq", "title": "Из tx2"},
            idempotency_key="out-of-order-tx2",
            workspace_id=ws2,
        )
        tx2_id = int(res2.event.txid)
        seq2 = int(res2.event.seq)
        await tx2.commit()

        # tx1 теперь берёт БОЛЬШИЙ seq при МЕНЬШЕМ txid (обратный порядок!).
        res1 = await publish(
            tx1,
            event_type="board.task_created",
            payload={"entity_id": "tx1-second-seq", "title": "Из tx1"},
            idempotency_key="out-of-order-tx1",
            workspace_id=ws1,
        )
        assert int(res1.event.txid) == tx1_id
        assert tx1_id < tx2_id
        assert int(res1.event.seq) > seq2

        # Пока tx1 открыта (xmin == tx1_id), проекция не перепрыгивает через tx2!
        async with session_factory() as reader:
            applied_while_open = await catch_up(reader, workspace_activity_projection)
            await reader.commit()
        assert applied_while_open == 0

        # Теперь tx1 коммитится.
        await tx1.commit()

    # Два параллельных воркера догоняют одну проекцию — FOR UPDATE SKIP LOCKED исключает дубли.
    async def run_worker_catchup() -> int:
        async with session_factory() as worker_session:
            applied = await catch_up(worker_session, workspace_activity_projection)
            await worker_session.commit()
            return applied

    counts = await asyncio.gather(run_worker_catchup(), run_worker_catchup())
    assert sum(counts) == 2

    async with session_factory() as verify_session:
        state = await workspace_activity_projection.read_state(verify_session)
        ws1_rows = await workspace_activity_projection.read_state(
            verify_session, workspace_key=str(ws1)
        )
        ws2_rows = await workspace_activity_projection.read_state(
            verify_session, workspace_key=str(ws2)
        )
        cursor = await get_checkpoint_cursor(verify_session, workspace_activity_projection.name)

    assert len(state) == 2
    assert len(ws1_rows) == 1
    assert ws1_rows[0]["event_count"] == 1
    assert len(ws2_rows) == 1
    assert ws2_rows[0]["event_count"] == 1
    assert cursor == EventCursor(txid=tx2_id, seq=seq2)

    # Пересборка с начала даёт идентичное состояние.
    async with session_factory() as rebuild_session:
        rebuilt = await rebuild(rebuild_session, workspace_activity_projection, use_snapshot=False)
        await rebuild_session.commit()
        rebuilt_state = await workspace_activity_projection.read_state(rebuild_session)
    assert rebuilt == 2
    assert rebuilt_state == state


async def test_month_rollover_partitions_detach_concurrently_and_notification_project_id(
    session_factory: async_sessionmaker[AsyncSession],
    client_factory: ClientFactory,
    request_context: None,
) -> None:
    """Автосоздание партиций на смену месяца, DETACH CONCURRENTLY и project_id в notification."""

    register_coo_events()
    set_recipient_resolver(ProjectRecipientResolver())

    now = datetime.now(UTC)
    future_month = now + timedelta(days=120)

    # 1. Предсоздание будущих партиций для всех 3 классов удержания.
    async with session_factory() as session:
        await ensure_event_partitions(session, now=future_month, months_back=0, months_ahead=2)
        await session.commit()
        parts = await list_monthly_partitions(session)
        part_names = {p.name for p in parts}
        expected_suffix = f"{future_month.year:04d}_{future_month.month:02d}"
        assert f"events_default_{expected_suffix}" in part_names
        assert f"events_audit_{expected_suffix}" in part_names
        assert f"events_metrics_{expected_suffix}" in part_names

    # 2. Просроченная партиция default отсоединяется через DETACH PARTITION CONCURRENTLY,
    #    а 365-дневные audit и metrics того же месяца остаются нетронутыми.
    old_moment = now - timedelta(days=150)
    old_suffix = f"{old_moment.year:04d}_{old_moment.month:02d}"
    ws = uuid.uuid4()
    async with session_factory() as session:
        await publish(
            session,
            event_type="task.created",
            payload={
                "entity_id": str(uuid.uuid4()),
                "workspace_id": str(ws),
                "project_id": str(uuid.uuid4()),
                "status": "new",
                "title_length": 5,
            },
            idempotency_key="ret-def-old",
            workspace_id=ws,
            occurred_at=old_moment,
        )
        await publish(
            session,
            event_type="approval.requested",
            payload={
                "entity_id": str(uuid.uuid4()),
                "kind": "plan_change",
                "workspace_id": str(ws),
                "project_id": str(uuid.uuid4()),
                "status": "pending",
                "expires_at": now.isoformat(),
            },
            idempotency_key="ret-audit-old",
            workspace_id=ws,
            occurred_at=old_moment,
        )
        await publish(
            session,
            event_type="question.asked",
            payload={
                "entity_id": str(uuid.uuid4()),
                "workspace_id": str(ws),
                "project_id": str(uuid.uuid4()),
                "task_id": str(uuid.uuid4()),
                "step_id": str(uuid.uuid4()),
                "session_id": str(uuid.uuid4()),
                "turn_id": str(uuid.uuid4()),
                "status": "pending",
                "expires_at": now.isoformat(),
            },
            idempotency_key="ret-metrics-old",
            workspace_id=ws,
            occurred_at=old_moment,
        )
        await session.commit()

    async with session_factory() as session:
        res = await apply_retention(session, now=now, projections=[])
        await session.commit()
        remaining_parts = {p.name for p in await list_monthly_partitions(session)}

    assert f"events_default_{old_suffix}" in res.detached_partitions
    assert f"events_default_{old_suffix}" not in remaining_parts
    assert f"events_audit_{old_suffix}" in remaining_parts
    assert f"events_metrics_{old_suffix}" in remaining_parts
    assert res.deleted == 1

    # 3. notification.created (включая imp_proposed) несёт project_id в payload и колонке events.
    team = await create_team(client_factory, roles=("member",))
    proj_resp = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/projects",
        json={"name": "NotifProject"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert proj_resp.status_code == 201
    proj_id = uuid.UUID(proj_resp.json()["id"])

    async with session_factory() as session:
        await create_notifications(
            session,
            workspace_id=team.workspace_id,
            project_id=proj_id,
            kind=NOTIFICATION_IMP_PROPOSED,
            imp_id=uuid.uuid4(),
        )
        await session.commit()
        notif_event = (
            await session.execute(
                select(Event)
                .where(Event.type == NOTIFICATION_CREATED)
                .order_by(Event.seq.desc())
                .limit(1)
            )
        ).scalar_one()
    assert notif_event.project_id == proj_id
    assert notif_event.payload["project_id"] == str(proj_id)


async def test_events_and_stream_hide_restricted_project_events(
    client_factory: ClientFactory,
    session_factory: async_sessionmaker[AsyncSession],
    live_server: str,
    request_context: None,
) -> None:
    """`GET /api/events*` и `GET /api/events/stream` скрывают события `restricted`-проекта."""

    team = await create_team(client_factory, roles=("member",))
    member = team.by_role("member")

    open_resp = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/projects",
        json={"name": "OpenProj", "visibility": "workspace"},
        headers=csrf_headers(team.owner.csrf),
    )
    restricted_resp = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/projects",
        json={"name": "SecretProj", "visibility": "restricted"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert open_resp.status_code == 201
    assert restricted_resp.status_code == 201
    open_id = uuid.UUID(open_resp.json()["id"])
    restricted_id = uuid.UUID(restricted_resp.json()["id"])

    async with session_factory() as session:
        open_task = await create_task(
            session, workspace_id=team.workspace_id, project_id=open_id, title="Открытая"
        )
        secret_task = await create_task(
            session, workspace_id=team.workspace_id, project_id=restricted_id, title="Закрытая"
        )
        await session.commit()

    # REST GET /api/events с workspace_id и без workspace_id не раскрывает restricted-проект.
    for url in (f"/api/events?workspace_id={team.workspace_id}", "/api/events"):
        resp = await member.client.get(url)
        assert resp.status_code == 200
        assert "X-Berry-Head-Cursor" in resp.headers
        items = resp.json()
        assert str(restricted_id) not in json.dumps(items)
        assert str(secret_task.id) not in json.dumps(items)
        assert any(item.get("task_id") == str(open_task.id) for item in items)

    # REST entity history закрытой задачи пуст для member, но виден owner.
    member_hist = await member.client.get(f"/api/events/entities/task/{secret_task.id}")
    assert member_hist.status_code == 200
    assert member_hist.json() == []

    owner_hist = await team.owner.client.get(f"/api/events/entities/task/{secret_task.id}")
    assert owner_hist.status_code == 200
    assert len(owner_hist.json()) == 1

    # Живой SSE-поток workspace для member получает события открытого проекта, но НЕ закрытого.
    async with httpx.AsyncClient(base_url=live_server, trust_env=False) as sse_client:
        login = await sse_client.post(
            "/api/auth/login",
            json={"username": member.username, "password": DEFAULT_PASSWORD},
        )
        assert login.status_code == 200
        received: list[dict[str, object]] = []

        async def consume() -> None:
            async with sse_client.stream(
                "GET",
                f"/api/events/stream?workspace_id={team.workspace_id}&after_cursor=latest",
            ) as response:
                assert response.status_code == 200
                async for line in response.aiter_lines():
                    if line.startswith("data: "):
                        received.append(json.loads(line[6:]))
                        if len(received) >= 1:
                            return

        task_consume = asyncio.create_task(consume())
        await asyncio.sleep(0.25)

        async with session_factory() as session:
            # Сначала публикуем событие в restricted-проект, затем в открытый.
            await create_task(
                session,
                workspace_id=team.workspace_id,
                project_id=restricted_id,
                title="Секрет live",
            )
            visible_live = await create_task(
                session,
                workspace_id=team.workspace_id,
                project_id=open_id,
                title="Видимая live",
            )
            await session.commit()

        await asyncio.wait_for(task_consume, timeout=5.0)
        assert len(received) == 1
        assert received[0]["task_id"] == str(visible_live.id)
        assert str(restricted_id) not in json.dumps(received)


async def test_sse_fanout_50_tabs_long_tx_zero_stall_and_instant_revocation(
    client_factory: ClientFactory,
    session_factory: async_sessionmaker[AsyncSession],
    live_server: str,
    request_context: None,
) -> None:
    """50+ SSE-вкладок поверх EventFanout: 0 stall при длинной транзакции и мгновенный отзыв."""

    team = await create_team(client_factory, roles=("member",))
    member = team.by_role("member")
    proj_resp = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/projects",
        json={"name": "FanoutProj"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert proj_resp.status_code == 201
    proj_id = uuid.UUID(proj_resp.json()["id"])

    # Не-ASCII Last-Event-ID не вызывает 500 на /api/events/stream.
    head_resp = await team.owner.client.get(f"/api/events/head?workspace_id={team.workspace_id}")
    assert head_resp.status_code == 200
    head_cursor = head_resp.json()["head_cursor"]
    assert EventCursor.parse(head_cursor) is not None

    # Выпускаем PAT владельца для 50 вкладок (чтобы не логиниться 50 раз) и cookie для member.
    pat_resp = await team.owner.client.post(
        "/api/tokens",
        json={"name": "fanout-tabs", "scopes": ["events:read"]},
        headers=csrf_headers(team.owner.csrf),
    )
    assert pat_resp.status_code == 201
    pat_token = str(pat_resp.json()["token"])

    num_tabs = 50
    ready_count = 0
    all_ready = asyncio.Event()
    got_fast_count = 0
    all_got_fast = asyncio.Event()
    tab_events: list[list[str]] = [[] for _ in range(num_tabs)]

    async with httpx.AsyncClient(
        base_url=live_server,
        trust_env=False,
        limits=httpx.Limits(max_connections=120, max_keepalive_connections=120),
        timeout=httpx.Timeout(20.0, read=20.0),
    ) as shared_client:

        async def run_tab(idx: int) -> None:
            nonlocal ready_count, got_fast_count
            async with shared_client.stream(
                "GET",
                f"/api/events/stream?workspace_id={team.workspace_id}&after_cursor=latest",
                headers=[
                    (b"authorization", f"Bearer {pat_token}".encode("ascii")),
                    # Сырой Latin-1 байт `²` (0xb2): сервер не падает с 500 и игнорирует.
                    (b"last-event-id", b"\xb2"),
                ],
            ) as response:
                assert response.status_code == 200
                ready_count += 1
                if ready_count == num_tabs:
                    all_ready.set()
                async for line in response.aiter_lines():
                    if line.startswith("data: "):
                        payload = json.loads(line[6:])
                        if payload.get("type") == "task.created":
                            tab_events[idx].append(str(payload["task_id"]))
                            if len(tab_events[idx]) == 1:
                                got_fast_count += 1
                                if got_fast_count == num_tabs:
                                    all_got_fast.set()
                            if len(tab_events[idx]) >= 2:
                                return

        tab_tasks = [asyncio.create_task(run_tab(i)) for i in range(num_tabs)]
        await asyncio.wait_for(all_ready.wait(), timeout=10.0)
        # Небольшая пауза, чтобы все подписчики дошли до queue.get().
        await asyncio.sleep(0.25)

        # Открываем длинную пишущую транзакцию tx_long (держит xmin), НЕ коммитим!
        async with session_factory() as long_tx:
            long_task = await create_task(
                long_tx,
                workspace_id=team.workspace_id,
                project_id=proj_id,
                title="Долгая транзакция",
            )
            # Параллельно быстро публикуем и коммитим tx_fast (txid > xmin)!
            async with session_factory() as fast_tx:
                fast_task = await create_task(
                    fast_tx,
                    workspace_id=team.workspace_id,
                    project_id=proj_id,
                    title="Быстрая транзакция",
                )
                await fast_tx.commit()

            # Все 50 вкладок ОБЯЗАНЫ получить fast_task МГНОВЕННО, пока long_tx всё ещё открыта!
            await asyncio.wait_for(all_got_fast.wait(), timeout=5.0)
            for idx in range(num_tabs):
                assert tab_events[idx] == [str(fast_task.id)]

            # Теперь коммитим long_tx — все 50 вкладок получают и long_task (0 потерянных!).
            await long_tx.commit()

        await asyncio.wait_for(asyncio.gather(*tab_tasks), timeout=5.0)
        for idx in range(num_tabs):
            assert set(tab_events[idx]) == {str(fast_task.id), str(long_task.id)}

    # Мгновенный обрыв SSE-потока при отзыве сессии участника.
    async with httpx.AsyncClient(
        base_url=live_server, trust_env=False, timeout=15.0
    ) as member_client:
        login = await member_client.post(
            "/api/auth/login",
            json={"username": member.username, "password": DEFAULT_PASSWORD},
        )
        assert login.status_code == 200
        stream_started = asyncio.Event()

        async def watch_until_closed() -> None:
            async with member_client.stream(
                "GET",
                f"/api/events/stream?workspace_id={team.workspace_id}&after_cursor=latest",
            ) as response:
                assert response.status_code == 200
                stream_started.set()
                async for _ in response.aiter_lines():
                    pass

        watcher = asyncio.create_task(watch_until_closed())
        await asyncio.wait_for(stream_started.wait(), timeout=5.0)
        await asyncio.sleep(0.2)

        # Отзываем сессию участника через API владельца.
        sessions_resp = await team.owner.client.get(f"/api/workspaces/{team.workspace_id}/sessions")
        assert sessions_resp.status_code == 200
        member_sessions = [s for s in sessions_resp.json() if s["username"] == member.username]
        assert member_sessions
        for sess in member_sessions:
            rev = await team.owner.client.delete(
                f"/api/workspaces/{team.workspace_id}/sessions/{sess['id']}",
                headers=csrf_headers(team.owner.csrf),
            )
            assert rev.status_code == 204

        # Поток обязан завершиться мгновенно (< 3с, не дожидаясь 30с страховочной проверки!).
        await asyncio.wait_for(watcher, timeout=3.0)


async def test_agent_stream_cursor_expired_off_by_one_and_gap_event(
    client_factory: ClientFactory,
    session_factory: async_sessionmaker[AsyncSession],
    live_server: str,
    request_context: None,
) -> None:
    """Проверяет фикс `cursor < oldest - 1` и явное событие `event: gap` на `/events/stream`."""

    team = await create_team(client_factory, roles=("member",))
    proj_resp = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/projects",
        json={"name": "StreamCheck"},
        headers=csrf_headers(team.owner.csrf),
    )
    proj_id = uuid.UUID(proj_resp.json()["id"])

    # 1. Проверяем off-by-one в app/agent/stream.py:502: cursor == oldest - 1 НЕ устарел!
    async with session_factory() as session:
        agent_session = AgentSession(
            workspace_id=team.workspace_id,
            project_id=proj_id,
            title="Поток",
            status=SESSION_ACTIVE,
        )
        session.add(agent_session)
        await session.flush()
        turn = AgentTurn(session_id=agent_session.id, status=TURN_RUNNING)
        session.add(turn)
        await session.flush()
        old_time = datetime.now(UTC) - timedelta(hours=100)
        ev1 = await append_event(
            session,
            session_id=agent_session.id,
            turn_id=turn.id,
            type=STREAM_DELTA,
            data={"text": "a"},
        )
        ev2 = await append_event(
            session,
            session_id=agent_session.id,
            turn_id=turn.id,
            type=STREAM_DELTA,
            data={"text": "b"},
        )
        ev1.created_at = old_time
        await session.flush()
        await session.refresh(agent_session)
        purged = await purge_expired(session, retention_hours=24)
        assert purged == 1
        assert ev2.seq == 2
        # oldest == 2: cursor=1 (нужно следующее = 2) -> НЕ устарел!
        assert await cursor_expired(session, agent_session=agent_session, cursor=1) is False
        # Если удалить ещё и ev2 и добавить ev3 (oldest=3), то cursor=1 (< 3 - 1) УСТАРЕЛ!
        ev2.created_at = old_time
        ev3 = await append_event(
            session,
            session_id=agent_session.id,
            turn_id=turn.id,
            type=STREAM_DELTA,
            data={"text": "c"},
        )
        await session.flush()
        await session.refresh(agent_session)
        assert ev3.seq == 3
        assert await purge_expired(session, retention_hours=24) == 1
        assert await cursor_expired(session, agent_session=agent_session, cursor=1) is True
        assert await cursor_expired(session, agent_session=agent_session, cursor=2) is False
        await session.commit()

    # 2. Не-ASCII Last-Event-ID на /agent-sessions/{id}/stream не даёт 500.
    async with httpx.AsyncClient(base_url=live_server, trust_env=False, timeout=5.0) as client:
        login = await client.post(
            "/api/auth/login",
            json={"username": team.owner.username, "password": DEFAULT_PASSWORD},
        )
        assert login.status_code == 200
        # Проверяем явное событие `event: gap` при курсоре впереди головы журнала.
        gap_events: list[tuple[str, dict[str, object]]] = []
        async with client.stream(
            "GET",
            f"/api/events/stream?workspace_id={team.workspace_id}&after_cursor=999999999:999999999",
        ) as response:
            assert response.status_code == 200
            current_event = ""
            async for line in response.aiter_lines():
                if line.startswith("event: "):
                    current_event = line[7:].strip()
                elif line.startswith("data: "):
                    gap_events.append((current_event, json.loads(line[6:])))
                    if current_event == "gap":
                        break
        assert gap_events
        assert gap_events[0][0] == "gap"
        assert gap_events[0][1]["reason"] == "cursor_ahead_of_head"
