"""Провайдеры git: GitHub REST с настраиваемым базовым адресом (D7).

Первая реализация — GitHub REST: POST {base}/repos/{owner}/{repo}/pulls. Токен
передаётся только заголовком Authorization: ни в аргументы запроса, ни в логи, ни
в текст ошибки он не попадает (D6, D8).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlsplit

import httpx

from app.core.logging import get_logger
from app.tools.contracts import ToolsError

log = get_logger(__name__)

# Версия API GitHub: фиксируется заголовком каждого запроса.
GITHUB_API_VERSION = "2022-11-28"
# Таймаут запроса к провайдеру.
PROVIDER_TIMEOUT_SECONDS = 30.0
# Суффикс имени репозитория в адресе git.
GIT_SUFFIX = ".git"


class ProviderError(ToolsError):
    """Провайдер git недоступен или отклонил запрос."""

    status_code = 502
    code = "provider_error"
    message = "Провайдер git вернул ошибку"


@dataclass(frozen=True, slots=True)
class PullRequestRef:
    """Открытый pull request в провайдере: номер, адрес и ветки."""

    repository: str
    number: int | None
    url: str | None
    title: str
    head_branch: str
    base_branch: str


class GitProvider(Protocol):
    """Провайдер git: открытие pull request от имени агента."""

    async def create_pull_request(
        self,
        *,
        repository: str,
        head: str,
        base: str,
        title: str,
        body: str,
        token: str,
    ) -> PullRequestRef:
        """Открывает pull request и возвращает ссылку на него."""


def _is_scp_like(url: str) -> bool:
    """Адрес в scp-подобной форме: git@host:owner/repo.git."""

    tail = url.rpartition(":")[2]
    return "@" in url and ":" in url and "/" in tail


def _path_parts(url: str) -> list[str]:
    """Сигменты пути адреса репозитория.

    Учитываются формы https://host/owner/repo.git, ssh://host/owner/repo.git,
    scp-подобная git@host:owner/repo.git и локальный путь.
    """

    parsed = urlsplit(url)
    if parsed.scheme in ("http", "https", "ssh", "git", "file"):
        return [part for part in parsed.path.split("/") if part]
    if _is_scp_like(url):
        _, _, tail = url.rpartition(":")
        return [part for part in tail.split("/") if part]
    return [part for part in url.split("/") if part]


def repository_slug(url: str) -> str:
    """Имя репозитория в форме owner/repo по адресу git.

    Используется в пути REST-запроса провайдера: repos/{owner}/{repo}/pulls.
    """

    parts = _path_parts(url)
    if not parts:
        raise ProviderError("Не удалось определить репозиторий по адресу")
    name = parts[-1]
    if name.endswith(GIT_SUFFIX):
        name = name[: -len(GIT_SUFFIX)]
    if len(parts) >= 2:
        return f"{parts[-2]}/{name}"
    return name


class GitHubProvider:
    """Провайдер GitHub REST: открытие pull request (D7).

    Базовый адрес настраивается (BERRY_GIT_API_BASE_URL): так подключается
    GitHub Enterprise. Токен уходит только заголовком Authorization.
    """

    def __init__(
        self,
        *,
        base_url: str,
        timeout_seconds: float = PROVIDER_TIMEOUT_SECONDS,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout_seconds
        self._transport = transport

    async def create_pull_request(
        self,
        *,
        repository: str,
        head: str,
        base: str,
        title: str,
        body: str,
        token: str,
    ) -> PullRequestRef:
        """Открывает pull request через REST GitHub."""

        url = f"{self._base_url}/repos/{repository}/pulls"
        headers = {
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": GITHUB_API_VERSION,
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
        }
        payload = {"title": title, "head": head, "base": base, "body": body}
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout, transport=self._transport
            ) as client:
                response = await client.post(url, headers=headers, json=payload)
        except httpx.HTTPError as exc:
            # Текст ошибки не содержит значения токена: в запросе его нет.
            raise ProviderError("Провайдер git недоступен") from exc
        if response.status_code >= 400:
            log.warning(
                "git.provider_rejected",
                status=response.status_code,
                repository=repository,
                head=head,
                base=base,
            )
            raise ProviderError(f"Провайдер git отклонил запрос: код {response.status_code}")
        try:
            data = response.json()
        except ValueError as exc:
            raise ProviderError("Провайдер git вернул некорректный ответ") from exc
        if not isinstance(data, dict):
            raise ProviderError("Провайдер git вернул некорректный ответ")
        number = data.get("number")
        head_ref = data.get("head")
        base_ref = data.get("base")
        return PullRequestRef(
            repository=repository,
            number=int(number) if isinstance(number, int) else None,
            url=str(data["html_url"]) if data.get("html_url") else None,
            title=str(data.get("title") or title),
            head_branch=str(head_ref.get("ref")) if isinstance(head_ref, dict) else head,
            base_branch=str(base_ref.get("ref")) if isinstance(base_ref, dict) else base,
        )
