"""Фиктивный GitHub-совместимый git-хост: e2e и ручная проверка PR без внешнего GitHub.

Запуск (из backend/):

    uv run python scripts/fake_git_host.py --port 8002

Сервис отвечает на подмножество GitHub REST, которое использует провайдер git (D7):

| Маршрут | Назначение |
|---|---|
| `GET /repos/{owner}/{repo}` | карточка репозитория |
| `POST /repos/{owner}/{repo}/pulls` | открытие PR |
| `GET /repos/{owner}/{repo}/pulls` | список открытых PR (проверка e2e) |
| `GET /repos/{owner}/{repo}/pulls/{number}` | карточка PR |
| `GET /_fake/requests` | журнал принятых запросов (диагностика e2e) |

Заголовок `Authorization: Bearer <токен>` обязателен: без него сервис отвечает 401.
Токен по умолчанию любой непустой; `--api-token` задаёт ожидаемое значение.
Заголовок `X-GitHub-Api-Version` принимается и попадает в журнал запросов.

Состояние (репозитории и PR) живёт в памяти процесса: после перезапуска пусто.
"""

from __future__ import annotations

import argparse
import hashlib
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import uvicorn
from fastapi import FastAPI, Header, Request, Response
from fastapi.responses import JSONResponse

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8002
DEFAULT_BRANCH = "main"
API_VERSION_HEADER = "x-github-api-version"
EXPECTED_API_VERSION = "2022-11-28"


@dataclass(slots=True)
class PullRequest:
    """Открытый PR: поля в форме GitHub REST."""

    number: int
    title: str
    body: str
    head: str
    base: str
    draft: bool
    owner: str
    repo: str
    created_at: str

    def payload(self) -> dict[str, Any]:
        """Тело ответа GitHub REST для PR."""

        full_name = f"{self.owner}/{self.repo}"
        return {
            "id": self.number,
            "number": self.number,
            "state": "open",
            "title": self.title,
            "body": self.body,
            "draft": self.draft,
            "head": {"ref": self.head, "label": f"{self.owner}:{self.head}"},
            "base": {"ref": self.base, "label": f"{self.owner}:{self.base}"},
            "html_url": f"https://github.com/{full_name}/pull/{self.number}",
            "url": f"https://api.github.com/repos/{full_name}/pulls/{self.number}",
            "user": {"login": "berry-agent"},
            "created_at": self.created_at,
            "merged": False,
            "mergeable_state": "unknown",
        }


@dataclass(slots=True)
class Repository:
    """Репозиторий фиктивного хоста: карточка и открытые PR."""

    owner: str
    name: str
    default_branch: str = DEFAULT_BRANCH
    pulls: dict[int, PullRequest] = field(default_factory=dict)
    next_number: int = 1

    def payload(self) -> dict[str, Any]:
        """Тело ответа GitHub REST для репозитория."""

        full_name = f"{self.owner}/{self.name}"
        return {
            "id": _stable_id(full_name),
            "name": self.name,
            "full_name": full_name,
            "private": False,
            "owner": {"login": self.owner},
            "html_url": f"https://github.com/{full_name}",
            "clone_url": f"https://github.com/{full_name}.git",
            "default_branch": self.default_branch,
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
        }


@dataclass(slots=True)
class RequestLog:
    """Журнал принятых запросов: метод, путь, наличие токена и версия API."""

    entries: list[dict[str, Any]] = field(default_factory=list)

    def add(self, method: str, path: str, *, authorized: bool, api_version: str | None) -> None:
        """Записывает запрос. Значение токена не сохраняется."""

        self.entries.append(
            {
                "method": method,
                "path": path,
                "authorized": authorized,
                "api_version": api_version,
            }
        )


def _stable_id(value: str) -> int:
    """Идентификатор репозитория: одинаков для одного и того же имени в любом запуске."""

    digest = hashlib.sha256(value.encode("utf-8")).digest()
    return int.from_bytes(digest[:4], "big") % 100000


def _error(
    status: int, message: str, *, errors: list[dict[str, Any]] | None = None
) -> JSONResponse:
    """Ошибка в форме GitHub REST."""

    body: dict[str, Any] = {
        "message": message,
        "documentation_url": "https://docs.github.com/rest",
    }
    if errors is not None:
        body["errors"] = errors
    return JSONResponse(status_code=status, content=body)


def _unauthorized() -> JSONResponse:
    """Отказ без заголовка `Authorization`."""

    return _error(401, "Bad credentials")


def create_app(*, api_token: str | None = None) -> FastAPI:
    """Приложение фиктивного git-хоста.

    `api_token` — ожидаемое значение токена; `None` принимает любой непустой.
    """

    app = FastAPI(
        title="berry fake git host",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        # Встроенная телеметрия FastAPI несовместима с opentelemetry-api 1.46
        # (вызов _logs.get_logger с позиционными аргументами).
        telemetry={"tracing": False, "metrics": False, "logs": False},
    )
    repositories: dict[tuple[str, str], Repository] = {}
    log = RequestLog()

    def authorized(authorization: str | None) -> bool:
        """Проверка заголовка `Authorization`: токен обязателен."""

        if not authorization:
            return False
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            return False
        return api_token is None or token.strip() == api_token

    def repository(owner: str, repo: str) -> Repository:
        """Репозиторий фиктивного хоста: создаётся при первом обращении."""

        key = (owner, repo)
        if key not in repositories:
            repositories[key] = Repository(owner=owner, name=repo)
        return repositories[key]

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/_fake/requests")
    async def requests_log() -> dict[str, Any]:
        """Журнал принятых запросов: без значений заголовков авторизации."""

        return {"requests": log.entries}

    @app.get("/repos/{owner}/{repo}")
    async def get_repository(
        owner: str,
        repo: str,
        authorization: str | None = Header(default=None),
        x_github_api_version: str | None = Header(default=None),
    ) -> Response:
        log.add(
            "GET",
            f"/repos/{owner}/{repo}",
            authorized=authorization is not None,
            api_version=x_github_api_version,
        )
        if not authorized(authorization):
            return _unauthorized()
        return JSONResponse(repository(owner, repo).payload())

    @app.get("/repos/{owner}/{repo}/pulls")
    async def list_pulls(
        owner: str,
        repo: str,
        authorization: str | None = Header(default=None),
        x_github_api_version: str | None = Header(default=None),
    ) -> Response:
        log.add(
            "GET",
            f"/repos/{owner}/{repo}/pulls",
            authorized=authorization is not None,
            api_version=x_github_api_version,
        )
        if not authorized(authorization):
            return _unauthorized()
        stored = repository(owner, repo)
        pulls = [item.payload() for item in stored.pulls.values()]
        return JSONResponse(pulls)

    @app.get("/repos/{owner}/{repo}/pulls/{number}")
    async def get_pull(
        owner: str,
        repo: str,
        number: int,
        authorization: str | None = Header(default=None),
        x_github_api_version: str | None = Header(default=None),
    ) -> Response:
        log.add(
            "GET",
            f"/repos/{owner}/{repo}/pulls/{number}",
            authorized=authorization is not None,
            api_version=x_github_api_version,
        )
        if not authorized(authorization):
            return _unauthorized()
        stored = repository(owner, repo)
        pull = stored.pulls.get(number)
        if pull is None:
            return _error(404, "Not Found")
        return JSONResponse(pull.payload())

    @app.post("/repos/{owner}/{repo}/pulls")
    async def create_pull(
        owner: str,
        repo: str,
        request: Request,
        authorization: str | None = Header(default=None),
        x_github_api_version: str | None = Header(default=None),
    ) -> Response:
        log.add(
            "POST",
            f"/repos/{owner}/{repo}/pulls",
            authorized=authorization is not None,
            api_version=x_github_api_version,
        )
        if not authorized(authorization):
            return _unauthorized()
        try:
            body = await request.json()
        except ValueError:
            return _error(400, "Problems parsing JSON")
        if not isinstance(body, dict):
            return _error(400, "Problems parsing JSON")

        title = str(body.get("title") or "").strip()
        head = str(body.get("head") or "").strip()
        base = str(body.get("base") or "").strip()
        problems: list[dict[str, Any]] = []
        if not title:
            problems.append({"resource": "PullRequest", "field": "title", "code": "missing_field"})
        if not head:
            problems.append({"resource": "PullRequest", "field": "head", "code": "missing_field"})
        if not base:
            problems.append({"resource": "PullRequest", "field": "base", "code": "missing_field"})
        if problems:
            return _error(422, "Validation Failed", errors=problems)

        stored = repository(owner, repo)
        pull = PullRequest(
            number=stored.next_number,
            title=title,
            body=str(body.get("body") or ""),
            head=head,
            base=base,
            draft=bool(body.get("draft")),
            owner=owner,
            repo=repo,
            created_at=datetime.now(UTC).isoformat(),
        )
        stored.next_number += 1
        stored.pulls[pull.number] = pull
        return JSONResponse(status_code=201, content=pull.payload())

    return app


def main() -> None:
    """Запуск сервера из командной строки."""

    parser = argparse.ArgumentParser(description="Фиктивный GitHub-совместимый git-хост")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument(
        "--api-token",
        default=None,
        help="Ожидаемый токен; без него принимается любой непустой Bearer-токен",
    )
    args = parser.parse_args()
    uvicorn.run(
        create_app(api_token=args.api_token),
        host=args.host,
        port=args.port,
        log_level="warning",
    )


if __name__ == "__main__":
    main()
