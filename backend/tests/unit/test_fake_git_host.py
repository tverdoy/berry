"""Фиктивный git-хост: успешные ответы GitHub REST и отказ без токена."""

from __future__ import annotations

import httpx
import pytest
from scripts.fake_git_host import create_app

TOKEN = "fake-git-token"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}


def _client(api_token: str | None = None) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(api_token=api_token)),
        base_url="http://fake-git",
        headers=HEADERS,
    )


async def test_repository_is_returned_with_token() -> None:
    async with _client() as client:
        response = await client.get("/repos/berry/tools")

    assert response.status_code == 200
    body = response.json()
    assert body["full_name"] == "berry/tools"
    assert body["default_branch"] == "main"
    assert body["owner"]["login"] == "berry"


async def test_repository_without_token_is_rejected() -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app()),
        base_url="http://fake-git",
    ) as client:
        response = await client.get("/repos/berry/tools")

    assert response.status_code == 401
    assert response.json()["message"] == "Bad credentials"


async def test_repository_without_token_logs_authorized_false() -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app()),
        base_url="http://fake-git",
    ) as client:
        response = await client.get("/repos/berry/tools")
        log = await client.get("/_fake/requests")

    assert response.status_code == 401
    entries = log.json()["requests"]
    assert entries[-1]["path"] == "/repos/berry/tools"
    assert entries[-1]["authorized"] is False


async def test_wrong_token_is_rejected() -> None:
    async with _client(api_token="expected-token") as client:
        response = await client.get("/repos/berry/tools")

    assert response.status_code == 401


async def test_pull_request_is_created_and_listed() -> None:
    async with _client() as client:
        created = await client.post(
            "/repos/berry/tools/pulls",
            json={"title": "Правки", "head": "feature", "base": "main", "body": "Описание"},
        )
        listed = await client.get("/repos/berry/tools/pulls")

    assert created.status_code == 201
    body = created.json()
    assert body["number"] == 1
    assert body["state"] == "open"
    assert body["title"] == "Правки"
    assert body["head"]["ref"] == "feature"
    assert body["base"]["ref"] == "main"
    assert body["html_url"].endswith("/pull/1")

    assert listed.status_code == 200
    pulls = listed.json()
    assert len(pulls) == 1
    assert pulls[0]["number"] == body["number"]


async def test_pull_request_without_token_is_rejected() -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app()),
        base_url="http://fake-git",
    ) as client:
        response = await client.post(
            "/repos/berry/tools/pulls",
            json={"title": "Правки", "head": "feature", "base": "main"},
        )

    assert response.status_code == 401


async def test_pull_request_without_title_is_rejected() -> None:
    async with _client() as client:
        response = await client.post(
            "/repos/berry/tools/pulls",
            json={"head": "feature", "base": "main"},
        )

    assert response.status_code == 422
    assert response.json()["message"] == "Validation Failed"


async def test_api_version_header_is_accepted_and_logged() -> None:
    async with _client() as client:
        response = await client.get(
            "/repos/berry/tools",
            headers={**HEADERS, "X-GitHub-Api-Version": "2022-11-28"},
        )
        log = await client.get("/_fake/requests")

    assert response.status_code == 200
    entries = log.json()["requests"]
    assert entries[-1]["api_version"] == "2022-11-28"
    # Значение токена в журнале не сохраняется.
    assert "fake-git-token" not in log.text


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/repos/berry/tools", 200),
        ("/repos/berry/tools/pulls", 200),
    ],
)
async def test_read_endpoints_require_token(path: str, expected: int) -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app()),
        base_url="http://fake-git",
    ) as client:
        response = await client.get(path)

    assert response.status_code == 401
