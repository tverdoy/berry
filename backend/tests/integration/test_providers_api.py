"""Integration-тесты API провайдеров: права, изоляция, ключ только в маске."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from app.agent.connection import ConnectionCheck
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers import ClientFactory, Team, create_team, csrf_headers, read_events

API_KEY = "sk-live-0123456789abcdefghij"
BASE_URL = "https://api.example.com/v1"


async def _create_provider(
    team: Team, *, name: str = "OpenAI", workspace_id: uuid.UUID | None = None
) -> dict[str, Any]:
    response = await team.owner.client.post(
        f"/api/workspaces/{workspace_id or team.workspace_id}/providers",
        json={
            "name": name,
            "type": "openai_compatible",
            "base_url": BASE_URL,
            "api_key": API_KEY,
        },
        headers=csrf_headers(team.owner.csrf),
    )
    assert response.status_code == 201, response.text
    return dict(response.json())


async def _create_model(team: Team, provider_id: str, model_id: str = "gpt-4o") -> dict[str, Any]:
    response = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/providers/{provider_id}/models",
        json={
            "model_id": model_id,
            "display_name": model_id,
            "context_window": 128000,
            "max_output_tokens": 4096,
            "input_price_per_million": "2.50",
            "output_price_per_million": "10.00",
        },
        headers=csrf_headers(team.owner.csrf),
    )
    assert response.status_code == 201, response.text
    return dict(response.json())


async def test_owner_creates_provider_and_gets_only_the_mask(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=())

    provider = await _create_provider(team)

    assert provider["key_mask"].endswith(API_KEY[-4:])
    assert API_KEY not in str(provider)
    assert "encrypted_key" not in provider

    created = await read_events(db_session, event_type="provider.created")
    assert len(created) == 1
    assert API_KEY not in str(created[0].payload)
    assert created[0].payload["base_url"] == BASE_URL


async def test_update_publishes_changed_fields_without_the_key(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=())
    provider = await _create_provider(team)

    response = await team.owner.client.patch(
        f"/api/workspaces/{team.workspace_id}/providers/{provider['id']}",
        json={"api_key": "sk-live-rotated-9999"},
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 200
    assert response.json()["key_mask"].endswith("9999")
    assert "sk-live-rotated-9999" not in response.text

    updated = await read_events(db_session, event_type="provider.updated")
    assert len(updated) == 1
    assert updated[0].payload["changed_fields"] == ["api_key"]
    assert "sk-live-rotated-9999" not in str(updated[0].payload)


async def test_member_cannot_manage_providers_and_denial_is_audited(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=("member",))
    member = team.by_role("member")

    response = await member.client.post(
        f"/api/workspaces/{team.workspace_id}/providers",
        json={
            "name": "Forbidden",
            "type": "openai_compatible",
            "base_url": BASE_URL,
            "api_key": API_KEY,
        },
        headers=csrf_headers(member.csrf),
    )

    assert response.status_code == 403
    denied = await read_events(db_session, event_type="identity.access_denied")
    assert denied[-1].payload["action"] == "provider.manage"


async def test_viewer_reads_providers_without_keys(client_factory: ClientFactory) -> None:
    team = await create_team(client_factory, roles=("viewer",))
    await _create_provider(team)
    viewer = team.by_role("viewer")

    response = await viewer.client.get(f"/api/workspaces/{team.workspace_id}/providers")

    assert response.status_code == 200
    assert response.json()[0]["name"] == "OpenAI"
    assert API_KEY not in response.text
    assert "encrypted_key" not in response.text


async def test_provider_of_foreign_workspace_is_not_revealed(
    client_factory: ClientFactory,
) -> None:
    team = await create_team(client_factory, roles=("member",))
    member = team.by_role("member")

    other = await team.owner.client.post(
        "/api/workspaces",
        json={"name": "Other"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert other.status_code == 201
    foreign_workspace = uuid.UUID(other.json()["id"])
    provider = await _create_provider(team, name="Foreign", workspace_id=foreign_workspace)

    response = await member.client.get(
        f"/api/workspaces/{foreign_workspace}/providers/{provider['id']}"
    )

    assert response.status_code == 404


async def test_duplicate_provider_name_conflicts(client_factory: ClientFactory) -> None:
    team = await create_team(client_factory, roles=())
    await _create_provider(team)

    response = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/providers",
        json={
            "name": "OpenAI",
            "type": "openai_compatible",
            "base_url": BASE_URL,
            "api_key": API_KEY,
        },
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 409


async def test_unknown_provider_type_is_rejected(client_factory: ClientFactory) -> None:
    team = await create_team(client_factory, roles=())

    response = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/providers",
        json={
            "name": "Custom",
            "type": "custom_llm",
            "base_url": BASE_URL,
            "api_key": API_KEY,
        },
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 400


async def test_private_base_url_is_rejected(
    client_factory: ClientFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    team = await create_team(client_factory, roles=())

    async def private_resolve(host: str) -> list[str]:
        return ["10.0.0.5"]

    monkeypatch.setattr("app.agent.urls.resolve_host", private_resolve)

    response = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/providers",
        json={
            "name": "Internal",
            "type": "openai_compatible",
            "base_url": "https://provider.internal/v1",
            "api_key": API_KEY,
        },
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 400


async def test_delete_provider_in_use_conflicts(client_factory: ClientFactory) -> None:
    team = await create_team(client_factory, roles=())
    provider = await _create_provider(team)
    model = await _create_model(team, str(provider["id"]))

    assigned = await team.owner.client.put(
        f"/api/workspaces/{team.workspace_id}/model-assignments",
        json={"model_ids": [model["id"]]},
        headers=csrf_headers(team.owner.csrf),
    )
    assert assigned.status_code == 200

    response = await team.owner.client.delete(
        f"/api/workspaces/{team.workspace_id}/providers/{provider['id']}",
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 409
    remaining = await team.owner.client.get(
        f"/api/workspaces/{team.workspace_id}/providers/{provider['id']}"
    )
    assert remaining.status_code == 200


async def test_unused_provider_is_deleted_with_its_models(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=())
    provider = await _create_provider(team)
    await _create_model(team, str(provider["id"]))

    response = await team.owner.client.delete(
        f"/api/workspaces/{team.workspace_id}/providers/{provider['id']}",
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 204
    assert await read_events(db_session, event_type="provider.deleted")


async def test_model_update_and_delete(client_factory: ClientFactory) -> None:
    team = await create_team(client_factory, roles=())
    provider = await _create_provider(team)
    model = await _create_model(team, str(provider["id"]))

    updated = await team.owner.client.patch(
        f"/api/workspaces/{team.workspace_id}/providers/{provider['id']}/models/{model['id']}",
        json={"enabled": False, "display_name": "GPT-4o mini"},
        headers=csrf_headers(team.owner.csrf),
    )

    assert updated.status_code == 200
    assert updated.json()["enabled"] is False
    assert updated.json()["display_name"] == "GPT-4o mini"
    assert updated.json()["input_price_per_million"] == 2.5

    deleted = await team.owner.client.delete(
        f"/api/workspaces/{team.workspace_id}/providers/{provider['id']}/models/{model['id']}",
        headers=csrf_headers(team.owner.csrf),
    )
    assert deleted.status_code == 204


async def test_project_assignment_overrides_workspace_chain(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=())
    provider = await _create_provider(team)
    workspace_model = await _create_model(team, str(provider["id"]), "model-a")
    project_model = await _create_model(team, str(provider["id"]), "model-b")

    project = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/projects",
        json={"name": "Product"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert project.status_code == 201
    project_id = project.json()["id"]

    workspace_chain = await team.owner.client.put(
        f"/api/workspaces/{team.workspace_id}/model-assignments",
        json={"model_ids": [workspace_model["id"]]},
        headers=csrf_headers(team.owner.csrf),
    )
    project_chain = await team.owner.client.put(
        f"/api/workspaces/{team.workspace_id}/projects/{project_id}/model-assignments",
        json={"model_ids": [project_model["id"]]},
        headers=csrf_headers(team.owner.csrf),
    )

    assert workspace_chain.status_code == 200
    assert project_chain.status_code == 200
    assert project_chain.json()["model_ids"] == [project_model["id"]]
    assert project_chain.json()["effective_model_ids"] == [project_model["id"]]

    effective = await team.owner.client.get(
        f"/api/workspaces/{team.workspace_id}/projects/{project_id}/model-assignments"
    )
    assert effective.json()["effective_model_ids"] == [project_model["id"]]

    events = await read_events(db_session, event_type="model.assignment_updated")
    assert len(events) == 2
    assert events[0].payload["scope"] == "workspace"
    assert events[1].payload["scope"] == "project"
    assert events[1].payload["previous_model_ids"] == []


async def test_project_without_assignment_inherits_workspace_chain(
    client_factory: ClientFactory,
) -> None:
    team = await create_team(client_factory, roles=())
    provider = await _create_provider(team)
    model = await _create_model(team, str(provider["id"]))
    await team.owner.client.put(
        f"/api/workspaces/{team.workspace_id}/model-assignments",
        json={"model_ids": [model["id"]]},
        headers=csrf_headers(team.owner.csrf),
    )
    project = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/projects",
        json={"name": "Product"},
        headers=csrf_headers(team.owner.csrf),
    )

    response = await team.owner.client.get(
        f"/api/workspaces/{team.workspace_id}/projects/{project.json()['id']}/model-assignments"
    )

    assert response.status_code == 200
    assert response.json()["model_ids"] == []
    assert response.json()["effective_model_ids"] == [model["id"]]


async def test_chain_longer_than_five_is_rejected(client_factory: ClientFactory) -> None:
    team = await create_team(client_factory, roles=())

    response = await team.owner.client.put(
        f"/api/workspaces/{team.workspace_id}/model-assignments",
        json={"model_ids": [str(uuid.uuid4()) for _ in range(6)]},
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 400


async def test_connection_check_returns_error_type_without_the_key(
    client_factory: ClientFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    team = await create_team(client_factory, roles=("member",))
    provider = await _create_provider(team)
    member = team.by_role("member")

    async def fake_check(**kwargs: object) -> ConnectionCheck:
        return ConnectionCheck(ok=False, error="provider_auth")

    monkeypatch.setattr("app.api.routes.providers.check_connection", fake_check)

    denied = await member.client.post(
        f"/api/workspaces/{team.workspace_id}/providers/{provider['id']}/check",
        headers=csrf_headers(member.csrf),
    )
    response = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/providers/{provider['id']}/check",
        headers=csrf_headers(team.owner.csrf),
    )

    assert denied.status_code == 403
    assert response.status_code == 200
    assert response.json() == {"ok": False, "error": "provider_auth"}
    assert API_KEY not in response.text


async def test_provider_proxy_crud_masking_partial_patch_and_clear(
    client_factory: ClientFactory, db_session: AsyncSession
) -> None:
    team = await create_team(client_factory, roles=())
    proxy_secret = "proxy-api-secret-777"
    proxy_url = f"socks5://proxyuser:{proxy_secret}@127.0.0.1:1080"

    created_resp = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/providers",
        json={
            "name": "ProxiedOpenAI",
            "type": "openai_compatible",
            "base_url": BASE_URL,
            "api_key": API_KEY,
            "proxy_url": proxy_url,
        },
        headers=csrf_headers(team.owner.csrf),
    )
    assert created_resp.status_code == 201, created_resp.text
    created = created_resp.json()
    assert created["proxy_url_mask"] == "socks5://proxyuser:********@127.0.0.1:1080"
    assert proxy_secret not in created_resp.text
    assert "encrypted_proxy_url" not in created

    created_events = await read_events(db_session, event_type="provider.created")
    assert created_events[-1].payload["has_proxy"] is True
    assert proxy_secret not in str(created_events[-1].payload)

    # Частичный PATCH без поля proxy_url сохраняет текущую настройку прокси.
    rename_resp = await team.owner.client.patch(
        f"/api/workspaces/{team.workspace_id}/providers/{created['id']}",
        json={"name": "ProxiedOpenAI-v2"},
        headers=csrf_headers(team.owner.csrf),
    )
    assert rename_resp.status_code == 200, rename_resp.text
    assert rename_resp.json()["name"] == "ProxiedOpenAI-v2"
    assert rename_resp.json()["proxy_url_mask"] == "socks5://proxyuser:********@127.0.0.1:1080"
    assert proxy_secret not in rename_resp.text

    # Явная очистка через null удаляет прокси и фиксирует событие аудита.
    clear_resp = await team.owner.client.patch(
        f"/api/workspaces/{team.workspace_id}/providers/{created['id']}",
        json={"proxy_url": None},
        headers=csrf_headers(team.owner.csrf),
    )
    assert clear_resp.status_code == 200, clear_resp.text
    assert clear_resp.json()["proxy_url_mask"] is None

    updated_events = await read_events(db_session, event_type="provider.updated")
    assert updated_events[-1].payload["changed_fields"] == ["proxy_url"]
    assert updated_events[-1].payload["has_proxy"] is False
    assert proxy_secret not in str(updated_events[-1].payload)


@pytest.mark.parametrize(
    "bad_proxy_url",
    [
        "ftp://127.0.0.1:21",
        "socks4://127.0.0.1:1080",
        "http://169.254.169.254:80",
        "http://100.100.100.200:8080",
        "socks5://[fd00:ec2::254]:1080",
        "http://[fe80::1]:8080",
    ],
)
async def test_provider_proxy_rejects_bad_scheme_and_metadata_addresses(
    client_factory: ClientFactory,
    bad_proxy_url: str,
) -> None:
    team = await create_team(client_factory, roles=())

    response = await team.owner.client.post(
        f"/api/workspaces/{team.workspace_id}/providers",
        json={
            "name": "BadProxy",
            "type": "openai_compatible",
            "base_url": BASE_URL,
            "api_key": API_KEY,
            "proxy_url": bad_proxy_url,
        },
        headers=csrf_headers(team.owner.csrf),
    )

    assert response.status_code == 400


async def _pipe_tcp(reader: Any, writer: Any) -> None:
    import asyncio

    try:
        while True:
            chunk = await reader.read(65536)
            if not chunk:
                break
            writer.write(chunk)
            await writer.drain()
    except (ConnectionError, asyncio.CancelledError):
        pass
    finally:
        if not writer.is_closing():
            writer.close()


async def test_connection_check_routes_through_local_http_and_socks5_proxies(
    client_factory: ClientFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """POST /{provider_id}/check реально проходит через локальные HTTP и SOCKS5 прокси."""

    import asyncio
    import ipaddress

    from app.core.config import get_settings

    # Разрешаем локальный HTTP target в рамках теста, как в dev/e2e-профиле.
    settings = get_settings()
    monkeypatch.setattr(settings, "agent_allow_private_provider_urls", True)

    async def local_resolve(host: str) -> list[str]:
        return ["127.0.0.1"]

    monkeypatch.setattr("app.agent.urls.resolve_host", local_resolve)

    # 1. Локальный mock-провайдер на 127.0.0.1, отвечающий на GET /v1/models.
    upstream_hits = 0

    async def handle_upstream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal upstream_hits
        try:
            await reader.readuntil(b"\r\n\r\n")
            upstream_hits += 1
            body = b'{"data": [{"id": "gpt-4o"}]}'
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode("ascii")
                + body
            )
            await writer.drain()
        finally:
            writer.close()

    upstream_server = await asyncio.start_server(handle_upstream, "127.0.0.1", 0)
    upstream_port = int(upstream_server.sockets[0].getsockname()[1])

    # 2. Локальный HTTP forward-прокси (для http:// целевого провайдера).
    http_proxy_hits = 0

    async def handle_http_proxy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal http_proxy_hits
        up_writer: asyncio.StreamWriter | None = None
        try:
            req = await reader.readuntil(b"\r\n\r\n")
            http_proxy_hits += 1
            first_line, rest = req.split(b"\r\n", 1)
            method, full_url, proto = first_line.decode("ascii").split(" ", 2)
            # http://127.0.0.1:<port>/v1/models -> path /v1/models
            path = "/" + full_url.split("/", 3)[3]
            up_reader, up_writer = await asyncio.open_connection("127.0.0.1", upstream_port)
            up_writer.write(f"{method} {path} {proto}\r\n".encode("ascii") + rest)
            await up_writer.drain()
            await _pipe_tcp(up_reader, writer)
        finally:
            writer.close()
            if up_writer is not None and not up_writer.is_closing():
                up_writer.close()

    http_proxy = await asyncio.start_server(handle_http_proxy, "127.0.0.1", 0)
    http_proxy_port = int(http_proxy.sockets[0].getsockname()[1])

    # 3. Локальный SOCKS5-прокси (без авторизации) на 127.0.0.1.
    socks_proxy_hits = 0

    async def handle_socks5_proxy(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        nonlocal socks_proxy_hits
        up_writer: asyncio.StreamWriter | None = None
        try:
            ver, nmethods = await reader.readexactly(2)
            assert ver == 5
            await reader.readexactly(nmethods)
            writer.write(b"\x05\x00")
            await writer.drain()
            ver, cmd, _rsv, atyp = await reader.readexactly(4)
            assert ver == 5
            assert cmd == 1
            assert atyp == 1
            host = str(ipaddress.IPv4Address(await reader.readexactly(4)))
            port = int.from_bytes(await reader.readexactly(2), "big")
            socks_proxy_hits += 1
            up_reader, up_writer = await asyncio.open_connection(host, port)
            writer.write(b"\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x00")
            await writer.drain()
            await asyncio.gather(_pipe_tcp(reader, up_writer), _pipe_tcp(up_reader, writer))
        finally:
            writer.close()
            if up_writer is not None and not up_writer.is_closing():
                up_writer.close()

    socks_proxy = await asyncio.start_server(handle_socks5_proxy, "127.0.0.1", 0)
    socks_proxy_port = int(socks_proxy.sockets[0].getsockname()[1])

    try:
        team = await create_team(client_factory, roles=())
        target_base = f"http://local-llm.internal:{upstream_port}/v1"

        p_http = await team.owner.client.post(
            f"/api/workspaces/{team.workspace_id}/providers",
            json={
                "name": "ViaHttpProxy",
                "type": "openai_compatible",
                "base_url": target_base,
                "api_key": API_KEY,
                "proxy_url": f"http://127.0.0.1:{http_proxy_port}",
            },
            headers=csrf_headers(team.owner.csrf),
        )
        assert p_http.status_code == 201, p_http.text

        check_http = await team.owner.client.post(
            f"/api/workspaces/{team.workspace_id}/providers/{p_http.json()['id']}/check",
            headers=csrf_headers(team.owner.csrf),
        )
        assert check_http.status_code == 200
        assert check_http.json() == {"ok": True, "error": None}
        assert http_proxy_hits == 1

        p_socks = await team.owner.client.post(
            f"/api/workspaces/{team.workspace_id}/providers",
            json={
                "name": "ViaSocks5Proxy",
                "type": "openai_compatible",
                "base_url": target_base,
                "api_key": API_KEY,
                "proxy_url": f"socks5://127.0.0.1:{socks_proxy_port}",
            },
            headers=csrf_headers(team.owner.csrf),
        )
        assert p_socks.status_code == 201, p_socks.text

        check_socks = await team.owner.client.post(
            f"/api/workspaces/{team.workspace_id}/providers/{p_socks.json()['id']}/check",
            headers=csrf_headers(team.owner.csrf),
        )
        assert check_socks.status_code == 200
        assert check_socks.json() == {"ok": True, "error": None}
        assert socks_proxy_hits == 1
        assert upstream_hits == 2
    finally:
        http_proxy.close()
        socks_proxy.close()
        upstream_server.close()
        await http_proxy.wait_closed()
        await socks_proxy.wait_closed()
        await upstream_server.wait_closed()
