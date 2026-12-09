"""Мульти-провайдеры git v2: GitHub (GHE), GitLab, Gitea с upsert PR и синком CI (D5)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable
from urllib.parse import quote, urlsplit

import httpx

from app.agent.urls import PinnedSSRFTransport, validate_provider_base_url
from app.core.config import get_settings
from app.core.logging import get_logger
from app.tools.contracts import (
    GIT_PROVIDER_GITEA,
    GIT_PROVIDER_GITHUB,
    GIT_PROVIDER_GITLAB,
    ToolsError,
)

log = get_logger(__name__)

GITHUB_API_VERSION = "2022-11-28"
PROVIDER_TIMEOUT_SECONDS = 30.0
GIT_SUFFIX = ".git"

DEFAULT_API_BASE_URLS: dict[str, str] = {
    GIT_PROVIDER_GITHUB: "https://api.github.com",
    GIT_PROVIDER_GITLAB: "https://gitlab.com/api/v4",
    GIT_PROVIDER_GITEA: "https://gitea.com/api/v1",
}

_SLUG_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


class ProviderError(ToolsError):
    """Провайдер git недоступен или отклонил запрос."""

    status_code = 502
    code = "provider_error"
    message = "Провайдер git вернул ошибку"


@dataclass(frozen=True, slots=True)
class PullRequestRef:
    """Открытый или обновлённый pull request в провайдере."""

    repository: str
    number: int | None
    url: str | None
    title: str
    head_branch: str
    base_branch: str
    created: bool = True
    status: str = "open"
    ci_status: str | None = None
    review_summary: dict[str, Any] | None = None
    draft: bool = False


@dataclass(frozen=True, slots=True)
class RepositoryCheckResult:
    """Итог проверки подключения репозитория (без раскрытия токена)."""

    ok: bool
    provider: str
    repository: str | None = None
    default_branch: str | None = None
    permissions: dict[str, bool] = field(default_factory=dict)
    error_code: str | None = None
    message: str | None = None


@dataclass(frozen=True, slots=True)
class PullRequestStatusSync:
    """Синхронизированный статус PR, проверок CI и сводки ревью."""

    status: str
    ci_status: str | None = None
    review_summary: dict[str, Any] | None = None


class GitProvider(Protocol):
    """Базовый контракт провайдера git: открытие pull request от имени агента."""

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


@runtime_checkable
class GitProviderV2(GitProvider, Protocol):
    """Расширенный провайдер git v2: upsert PR, проверка доступа и синхронизация CI/ревью."""

    async def upsert_pull_request(
        self,
        *,
        repository: str,
        head: str,
        base: str,
        title: str,
        body: str,
        token: str,
        draft: bool = False,
    ) -> PullRequestRef:
        """Идемпотентно создаёт PR или обновляет уже открытый для `head -> base`."""

    async def check_access(
        self,
        *,
        repository: str,
        token: str | None,
    ) -> RepositoryCheckResult:
        """Проверяет доступность репозитория и права токена."""

    async def fetch_pull_request_status(
        self,
        *,
        repository: str,
        number: int,
        token: str | None,
    ) -> PullRequestStatusSync:
        """Читает актуальный статус PR, проверок CI и ревью."""


def _is_scp_like(url: str) -> bool:
    """Адрес в scp-подобной форме: git@host:owner/repo.git."""

    tail = url.rpartition(":")[2]
    return "@" in url and ":" in url and "/" in tail


def _path_parts(url: str) -> list[str]:
    """Сегменты пути адреса репозитория."""

    parsed = urlsplit(url)
    if parsed.scheme in ("http", "https", "ssh", "git", "file"):
        return [part for part in parsed.path.split("/") if part]
    if _is_scp_like(url):
        _, _, tail = url.rpartition(":")
        return [part for part in tail.split("/") if part]
    return [part for part in url.split("/") if part]


def repository_slug(url: str) -> str:
    """Имя репозитория (`owner/repo` или `group/sub/repo`) со строгой защитой от path traversal."""

    if any(ch in url for ch in ("\x00", "\r", "\n", "?", "#")):
        raise ProviderError("Недопустимые символы в адресе репозитория")
    parts = _path_parts(url)
    if not parts:
        raise ProviderError("Не удалось определить репозиторий по адресу")
    cleaned: list[str] = []
    for idx, raw_part in enumerate(parts):
        part = raw_part
        if idx == len(parts) - 1 and part.endswith(GIT_SUFFIX):
            part = part[: -len(GIT_SUFFIX)]
        if not part or part in (".", "..") or not _SLUG_SEGMENT_RE.match(part):
            raise ProviderError("Недопустимый сегмент пути в имени репозитория")
        cleaned.append(part)
    if len(cleaned) >= 2:
        # Для GitLab допускаются вложенные группы; для локальных путей берём последние 2 сегмента.
        if urlsplit(url).scheme in ("http", "https", "ssh", "git") or _is_scp_like(url):
            return "/".join(cleaned)
        return f"{cleaned[-2]}/{cleaned[-1]}"
    return cleaned[0]


def validate_safe_https_url(url: str | None) -> str | None:
    """Проверяет URL PR от провайдера: допускает только `http:`/`https:` без XSS-схем."""

    if not url:
        return None
    parsed = urlsplit(url.strip())
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return None
    return url.strip()


async def _make_http_client(
    *,
    base_url: str,
    timeout_seconds: float,
    transport: httpx.AsyncBaseTransport | None,
) -> httpx.AsyncClient:
    """Создаёт `httpx.AsyncClient` с DNS-pinned SSRF-транспортом (если не задан тестовый)."""

    if transport is not None:
        return httpx.AsyncClient(
            timeout=timeout_seconds,
            transport=transport,
            follow_redirects=False,
            trust_env=False,
        )
    settings = get_settings()
    await validate_provider_base_url(
        base_url,
        allow_private=settings.agent_allow_private_provider_urls or settings.git_allow_local_repos,
    )
    ssrf_transport = PinnedSSRFTransport(
        allow_private=settings.agent_allow_private_provider_urls or settings.git_allow_local_repos,
    )
    return httpx.AsyncClient(
        timeout=timeout_seconds,
        transport=ssrf_transport,
        follow_redirects=False,
        trust_env=False,
    )


def _normalize_ci_state(raw: str | None) -> str | None:
    if not raw:
        return None
    low = raw.strip().lower()
    if low in ("success", "passed", "neutral", "skipped"):
        return "passed"
    if low in (
        "failure",
        "failed",
        "error",
        "timed_out",
        "action_required",
        "canceled",
        "cancelled",
    ):
        return "failed"
    if low in ("running", "in_progress", "queued"):
        return "running"
    if low in ("pending", "waiting", "created", "manual"):
        return "pending"
    return "unknown"


class GitHubProvider:
    """Провайдер GitHub REST (включая GitHub Enterprise с per-repo `api_base_url`)."""

    def __init__(
        self,
        *,
        base_url: str = DEFAULT_API_BASE_URLS[GIT_PROVIDER_GITHUB],
        timeout_seconds: float = PROVIDER_TIMEOUT_SECONDS,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout_seconds
        self._transport = transport

    def _headers(self, token: str | None) -> dict[str, str]:
        headers = {
            "X-GitHub-Api-Version": GITHUB_API_VERSION,
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    async def create_pull_request(
        self,
        *,
        repository: str,
        head: str,
        base: str,
        title: str,
        body: str,
        token: str,
        draft: bool = False,
    ) -> PullRequestRef:
        return await self.upsert_pull_request(
            repository=repository,
            head=head,
            base=base,
            title=title,
            body=body,
            token=token,
            draft=draft,
        )

    async def upsert_pull_request(
        self,
        *,
        repository: str,
        head: str,
        base: str,
        title: str,
        body: str,
        token: str,
        draft: bool = False,
    ) -> PullRequestRef:
        """Ищет открытый PR для `head -> base`; обновляет существующий или создаёт новый."""

        owner = repository.split("/", 1)[0]
        list_url = f"{self._base_url}/repos/{repository}/pulls"
        headers = self._headers(token)
        try:
            async with await _make_http_client(
                base_url=self._base_url, timeout_seconds=self._timeout, transport=self._transport
            ) as client:
                existing_resp = await client.get(
                    list_url,
                    headers=headers,
                    params={"state": "open", "head": f"{owner}:{head}", "base": base},
                )
                if existing_resp.status_code == 200:
                    existing_list = existing_resp.json()
                    if isinstance(existing_list, list) and existing_list:
                        existing = existing_list[0]
                        if isinstance(existing, dict) and isinstance(existing.get("number"), int):
                            pr_num = int(existing["number"])
                            patch_resp = await client.patch(
                                f"{list_url}/{pr_num}",
                                headers=headers,
                                json={"title": title, "body": body, "base": base},
                            )
                            if patch_resp.status_code < 400:
                                data = patch_resp.json()
                                return self._parse_pr(
                                    data,
                                    repository=repository,
                                    head=head,
                                    base=base,
                                    title=title,
                                    created=False,
                                    draft=draft,
                                )

                payload: dict[str, Any] = {
                    "title": title,
                    "head": head,
                    "base": base,
                    "body": body,
                }
                if draft:
                    payload["draft"] = True
                response = await client.post(list_url, headers=headers, json=payload)
        except httpx.HTTPError as exc:
            raise ProviderError("Провайдер git недоступен") from exc

        if response.status_code >= 400:
            log.warning(
                "git.provider_rejected",
                provider=GIT_PROVIDER_GITHUB,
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
        return self._parse_pr(
            data,
            repository=repository,
            head=head,
            base=base,
            title=title,
            created=True,
            draft=draft,
        )

    def _parse_pr(
        self,
        data: dict[str, Any],
        *,
        repository: str,
        head: str,
        base: str,
        title: str,
        created: bool,
        draft: bool,
    ) -> PullRequestRef:
        number = data.get("number")
        head_ref = data.get("head")
        base_ref = data.get("base")
        return PullRequestRef(
            repository=repository,
            number=int(number) if isinstance(number, int) else None,
            url=validate_safe_https_url(str(data["html_url"])) if data.get("html_url") else None,
            title=str(data.get("title") or title),
            head_branch=str(head_ref.get("ref")) if isinstance(head_ref, dict) else head,
            base_branch=str(base_ref.get("ref")) if isinstance(base_ref, dict) else base,
            created=created,
            status="merged" if data.get("merged") else str(data.get("state") or "open"),
            draft=bool(data.get("draft", draft)),
        )

    async def check_access(
        self,
        *,
        repository: str,
        token: str | None,
    ) -> RepositoryCheckResult:
        url = f"{self._base_url}/repos/{repository}"
        try:
            async with await _make_http_client(
                base_url=self._base_url, timeout_seconds=self._timeout, transport=self._transport
            ) as client:
                response = await client.get(url, headers=self._headers(token))
        except Exception as exc:
            return RepositoryCheckResult(
                ok=False,
                provider=GIT_PROVIDER_GITHUB,
                repository=repository,
                error_code="provider_unreachable",
                message=f"Не удалось подключиться к GitHub: {type(exc).__name__}",
            )
        if response.status_code in (401, 403):
            return RepositoryCheckResult(
                ok=False,
                provider=GIT_PROVIDER_GITHUB,
                repository=repository,
                error_code="auth_failed",
                message=f"Токен отклонён GitHub (HTTP {response.status_code})",
            )
        if response.status_code == 404:
            return RepositoryCheckResult(
                ok=False,
                provider=GIT_PROVIDER_GITHUB,
                repository=repository,
                error_code="repository_not_found",
                message="Репозиторий не найден или нет прав доступа",
            )
        if response.status_code >= 400:
            return RepositoryCheckResult(
                ok=False,
                provider=GIT_PROVIDER_GITHUB,
                repository=repository,
                error_code="provider_error",
                message=f"GitHub вернул ошибку HTTP {response.status_code}",
            )
        data = response.json()
        perms_raw = data.get("permissions") if isinstance(data, dict) else None
        perms = (
            {str(k): bool(v) for k, v in perms_raw.items()} if isinstance(perms_raw, dict) else {}
        )
        return RepositoryCheckResult(
            ok=True,
            provider=GIT_PROVIDER_GITHUB,
            repository=repository,
            default_branch=str(data.get("default_branch"))
            if isinstance(data, dict) and data.get("default_branch")
            else None,
            permissions=perms,
        )

    async def fetch_pull_request_status(
        self,
        *,
        repository: str,
        number: int,
        token: str | None,
    ) -> PullRequestStatusSync:
        headers = self._headers(token)
        pr_url = f"{self._base_url}/repos/{repository}/pulls/{number}"
        async with await _make_http_client(
            base_url=self._base_url, timeout_seconds=self._timeout, transport=self._transport
        ) as client:
            pr_resp = await client.get(pr_url, headers=headers)
            if pr_resp.status_code >= 400:
                raise ProviderError(
                    f"GitHub не вернул статус PR #{number}: HTTP {pr_resp.status_code}"
                )
            pr_data = pr_resp.json()
            state = "merged" if pr_data.get("merged") else str(pr_data.get("state") or "open")
            sha = (pr_data.get("head") or {}).get("sha") if isinstance(pr_data, dict) else None
            ci_status: str | None = None
            if isinstance(sha, str) and sha:
                st_resp = await client.get(
                    f"{self._base_url}/repos/{repository}/commits/{sha}/status",
                    headers=headers,
                )
                if st_resp.status_code == 200:
                    st_data = st_resp.json()
                    if isinstance(st_data, dict):
                        ci_status = _normalize_ci_state(str(st_data.get("state") or ""))
            reviews_resp = await client.get(f"{pr_url}/reviews", headers=headers)
            review_summary: dict[str, Any] | None = None
            if reviews_resp.status_code == 200:
                reviews = reviews_resp.json()
                if isinstance(reviews, list):
                    approved = sum(
                        1 for r in reviews if isinstance(r, dict) and r.get("state") == "APPROVED"
                    )
                    changes = sum(
                        1
                        for r in reviews
                        if isinstance(r, dict) and r.get("state") == "CHANGES_REQUESTED"
                    )
                    comments = [
                        {
                            "author": (r.get("user") or {}).get("login")
                            if isinstance(r.get("user"), dict)
                            else None,
                            "state": r.get("state"),
                            "body": str(r.get("body") or "")[:500],
                        }
                        for r in reviews[-5:]
                        if isinstance(r, dict) and r.get("body")
                    ]
                    review_summary = {
                        "approved": approved,
                        "changes_requested": changes,
                        "comments": comments,
                    }
            return PullRequestStatusSync(
                status=state, ci_status=ci_status, review_summary=review_summary
            )


class GitLabProvider:
    """Провайдер GitLab REST v4 (gitlab.com и self-hosted через `api_base_url`)."""

    def __init__(
        self,
        *,
        base_url: str = DEFAULT_API_BASE_URLS[GIT_PROVIDER_GITLAB],
        timeout_seconds: float = PROVIDER_TIMEOUT_SECONDS,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout_seconds
        self._transport = transport

    def _headers(self, token: str | None) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if token:
            headers["PRIVATE-TOKEN"] = token
        return headers

    async def create_pull_request(
        self,
        *,
        repository: str,
        head: str,
        base: str,
        title: str,
        body: str,
        token: str,
        draft: bool = False,
    ) -> PullRequestRef:
        return await self.upsert_pull_request(
            repository=repository,
            head=head,
            base=base,
            title=title,
            body=body,
            token=token,
            draft=draft,
        )

    async def upsert_pull_request(
        self,
        *,
        repository: str,
        head: str,
        base: str,
        title: str,
        body: str,
        token: str,
        draft: bool = False,
    ) -> PullRequestRef:
        encoded = quote(repository, safe="")
        mr_url = f"{self._base_url}/projects/{encoded}/merge_requests"
        headers = self._headers(token)
        mr_title = f"Draft: {title}" if draft and not title.lower().startswith("draft:") else title
        try:
            async with await _make_http_client(
                base_url=self._base_url, timeout_seconds=self._timeout, transport=self._transport
            ) as client:
                existing_resp = await client.get(
                    mr_url,
                    headers=headers,
                    params={"state": "opened", "source_branch": head, "target_branch": base},
                )
                if existing_resp.status_code == 200:
                    existing_list = existing_resp.json()
                    if isinstance(existing_list, list) and existing_list:
                        existing = existing_list[0]
                        if isinstance(existing, dict) and isinstance(existing.get("iid"), int):
                            iid = int(existing["iid"])
                            upd = await client.put(
                                f"{mr_url}/{iid}",
                                headers=headers,
                                json={
                                    "title": mr_title,
                                    "description": body,
                                    "target_branch": base,
                                },
                            )
                            if upd.status_code < 400:
                                return self._parse_mr(
                                    upd.json(),
                                    repository=repository,
                                    head=head,
                                    base=base,
                                    title=mr_title,
                                    created=False,
                                    draft=draft,
                                )
                resp = await client.post(
                    mr_url,
                    headers=headers,
                    json={
                        "source_branch": head,
                        "target_branch": base,
                        "title": mr_title,
                        "description": body,
                    },
                )
        except httpx.HTTPError as exc:
            raise ProviderError("Провайдер GitLab недоступен") from exc
        if resp.status_code >= 400:
            raise ProviderError(f"GitLab отклонил запрос: код {resp.status_code}")
        data = resp.json()
        if not isinstance(data, dict):
            raise ProviderError("GitLab вернул некорректный ответ")
        return self._parse_mr(
            data,
            repository=repository,
            head=head,
            base=base,
            title=mr_title,
            created=True,
            draft=draft,
        )

    def _parse_mr(
        self,
        data: dict[str, Any],
        *,
        repository: str,
        head: str,
        base: str,
        title: str,
        created: bool,
        draft: bool,
    ) -> PullRequestRef:
        iid = data.get("iid")
        state = str(data.get("state") or "opened")
        norm_state = "open" if state == "opened" else state
        pipeline = data.get("head_pipeline")
        ci_status = (
            _normalize_ci_state(str(pipeline.get("status")))
            if isinstance(pipeline, dict) and pipeline.get("status")
            else None
        )
        return PullRequestRef(
            repository=repository,
            number=int(iid) if isinstance(iid, int) else None,
            url=validate_safe_https_url(str(data["web_url"])) if data.get("web_url") else None,
            title=str(data.get("title") or title),
            head_branch=str(data.get("source_branch") or head),
            base_branch=str(data.get("target_branch") or base),
            created=created,
            status=norm_state,
            ci_status=ci_status,
            draft=bool(data.get("draft", draft)),
        )

    async def check_access(
        self,
        *,
        repository: str,
        token: str | None,
    ) -> RepositoryCheckResult:
        encoded = quote(repository, safe="")
        url = f"{self._base_url}/projects/{encoded}"
        try:
            async with await _make_http_client(
                base_url=self._base_url, timeout_seconds=self._timeout, transport=self._transport
            ) as client:
                resp = await client.get(url, headers=self._headers(token))
        except Exception as exc:
            return RepositoryCheckResult(
                ok=False,
                provider=GIT_PROVIDER_GITLAB,
                repository=repository,
                error_code="provider_unreachable",
                message=f"Не удалось подключиться к GitLab: {type(exc).__name__}",
            )
        if resp.status_code in (401, 403):
            return RepositoryCheckResult(
                ok=False,
                provider=GIT_PROVIDER_GITLAB,
                repository=repository,
                error_code="auth_failed",
                message=f"Токен отклонён GitLab (HTTP {resp.status_code})",
            )
        if resp.status_code >= 400:
            return RepositoryCheckResult(
                ok=False,
                provider=GIT_PROVIDER_GITLAB,
                repository=repository,
                error_code="provider_error",
                message=f"GitLab вернул ошибку HTTP {resp.status_code}",
            )
        data = resp.json()
        return RepositoryCheckResult(
            ok=True,
            provider=GIT_PROVIDER_GITLAB,
            repository=repository,
            default_branch=str(data.get("default_branch"))
            if isinstance(data, dict) and data.get("default_branch")
            else None,
            permissions={"pull": True, "push": True},
        )

    async def fetch_pull_request_status(
        self,
        *,
        repository: str,
        number: int,
        token: str | None,
    ) -> PullRequestStatusSync:
        encoded = quote(repository, safe="")
        url = f"{self._base_url}/projects/{encoded}/merge_requests/{number}"
        async with await _make_http_client(
            base_url=self._base_url, timeout_seconds=self._timeout, transport=self._transport
        ) as client:
            resp = await client.get(url, headers=self._headers(token))
            if resp.status_code >= 400:
                raise ProviderError(
                    f"GitLab не вернул статус MR !{number}: HTTP {resp.status_code}"
                )
            data = resp.json()
            state = str(data.get("state") or "opened")
            norm_state = "open" if state == "opened" else state
            pipeline = data.get("head_pipeline")
            ci_status = (
                _normalize_ci_state(str(pipeline.get("status")))
                if isinstance(pipeline, dict) and pipeline.get("status")
                else None
            )
            return PullRequestStatusSync(status=norm_state, ci_status=ci_status)


class GiteaProvider:
    """Провайдер Gitea / Forgejo REST v1 (с per-repo `api_base_url`)."""

    def __init__(
        self,
        *,
        base_url: str = DEFAULT_API_BASE_URLS[GIT_PROVIDER_GITEA],
        timeout_seconds: float = PROVIDER_TIMEOUT_SECONDS,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout_seconds
        self._transport = transport

    def _headers(self, token: str | None) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if token:
            headers["Authorization"] = f"token {token}"
        return headers

    async def create_pull_request(
        self,
        *,
        repository: str,
        head: str,
        base: str,
        title: str,
        body: str,
        token: str,
        draft: bool = False,
    ) -> PullRequestRef:
        return await self.upsert_pull_request(
            repository=repository,
            head=head,
            base=base,
            title=title,
            body=body,
            token=token,
            draft=draft,
        )

    async def upsert_pull_request(
        self,
        *,
        repository: str,
        head: str,
        base: str,
        title: str,
        body: str,
        token: str,
        draft: bool = False,
    ) -> PullRequestRef:
        pr_url = f"{self._base_url}/repos/{repository}/pulls"
        headers = self._headers(token)
        pr_title = f"WIP: {title}" if draft and not title.upper().startswith("WIP:") else title
        try:
            async with await _make_http_client(
                base_url=self._base_url, timeout_seconds=self._timeout, transport=self._transport
            ) as client:
                existing_resp = await client.get(pr_url, headers=headers, params={"state": "open"})
                if existing_resp.status_code == 200:
                    for item in (
                        existing_resp.json() if isinstance(existing_resp.json(), list) else []
                    ):
                        if not isinstance(item, dict):
                            continue
                        head_ref = (item.get("head") or {}).get("ref")
                        base_ref = (item.get("base") or {}).get("ref")
                        if (
                            head_ref == head
                            and base_ref == base
                            and isinstance(item.get("number"), int)
                        ):
                            pr_num = int(item["number"])
                            upd = await client.patch(
                                f"{pr_url}/{pr_num}",
                                headers=headers,
                                json={"title": pr_title, "body": body, "base": base},
                            )
                            if upd.status_code < 400:
                                return self._parse_pr(
                                    upd.json(),
                                    repository=repository,
                                    head=head,
                                    base=base,
                                    title=pr_title,
                                    created=False,
                                    draft=draft,
                                )
                resp = await client.post(
                    pr_url,
                    headers=headers,
                    json={"title": pr_title, "head": head, "base": base, "body": body},
                )
        except httpx.HTTPError as exc:
            raise ProviderError("Провайдер Gitea недоступен") from exc
        if resp.status_code >= 400:
            raise ProviderError(f"Gitea отклонил запрос: код {resp.status_code}")
        data = resp.json()
        if not isinstance(data, dict):
            raise ProviderError("Gitea вернул некорректный ответ")
        return self._parse_pr(
            data,
            repository=repository,
            head=head,
            base=base,
            title=pr_title,
            created=True,
            draft=draft,
        )

    def _parse_pr(
        self,
        data: dict[str, Any],
        *,
        repository: str,
        head: str,
        base: str,
        title: str,
        created: bool,
        draft: bool,
    ) -> PullRequestRef:
        number = data.get("number")
        head_ref = data.get("head")
        base_ref = data.get("base")
        return PullRequestRef(
            repository=repository,
            number=int(number) if isinstance(number, int) else None,
            url=validate_safe_https_url(str(data["html_url"])) if data.get("html_url") else None,
            title=str(data.get("title") or title),
            head_branch=str(head_ref.get("ref")) if isinstance(head_ref, dict) else head,
            base_branch=str(base_ref.get("ref")) if isinstance(base_ref, dict) else base,
            created=created,
            status="merged" if data.get("merged") else str(data.get("state") or "open"),
            draft=draft,
        )

    async def check_access(
        self,
        *,
        repository: str,
        token: str | None,
    ) -> RepositoryCheckResult:
        url = f"{self._base_url}/repos/{repository}"
        try:
            async with await _make_http_client(
                base_url=self._base_url, timeout_seconds=self._timeout, transport=self._transport
            ) as client:
                resp = await client.get(url, headers=self._headers(token))
        except Exception as exc:
            return RepositoryCheckResult(
                ok=False,
                provider=GIT_PROVIDER_GITEA,
                repository=repository,
                error_code="provider_unreachable",
                message=f"Не удалось подключиться к Gitea: {type(exc).__name__}",
            )
        if resp.status_code in (401, 403):
            return RepositoryCheckResult(
                ok=False,
                provider=GIT_PROVIDER_GITEA,
                repository=repository,
                error_code="auth_failed",
                message=f"Токен отклонён Gitea (HTTP {resp.status_code})",
            )
        if resp.status_code >= 400:
            return RepositoryCheckResult(
                ok=False,
                provider=GIT_PROVIDER_GITEA,
                repository=repository,
                error_code="provider_error",
                message=f"Gitea вернул ошибку HTTP {resp.status_code}",
            )
        data = resp.json()
        perms_raw = data.get("permissions") if isinstance(data, dict) else None
        perms = (
            {str(k): bool(v) for k, v in perms_raw.items()} if isinstance(perms_raw, dict) else {}
        )
        return RepositoryCheckResult(
            ok=True,
            provider=GIT_PROVIDER_GITEA,
            repository=repository,
            default_branch=str(data.get("default_branch"))
            if isinstance(data, dict) and data.get("default_branch")
            else None,
            permissions=perms,
        )

    async def fetch_pull_request_status(
        self,
        *,
        repository: str,
        number: int,
        token: str | None,
    ) -> PullRequestStatusSync:
        url = f"{self._base_url}/repos/{repository}/pulls/{number}"
        async with await _make_http_client(
            base_url=self._base_url, timeout_seconds=self._timeout, transport=self._transport
        ) as client:
            resp = await client.get(url, headers=self._headers(token))
            if resp.status_code >= 400:
                raise ProviderError(f"Gitea не вернул статус PR #{number}: HTTP {resp.status_code}")
            data = resp.json()
            state = "merged" if data.get("merged") else str(data.get("state") or "open")
            return PullRequestStatusSync(status=state)


def build_git_provider(
    provider: str,
    *,
    api_base_url: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> GitProviderV2:
    """Создаёт клиент провайдера git (`github`, `gitlab`, `gitea`) с per-repo `api_base_url`."""

    settings = get_settings()
    if provider == GIT_PROVIDER_GITLAB:
        base = api_base_url or DEFAULT_API_BASE_URLS[GIT_PROVIDER_GITLAB]
        return GitLabProvider(base_url=base, transport=transport)
    if provider == GIT_PROVIDER_GITEA:
        base = api_base_url or DEFAULT_API_BASE_URLS[GIT_PROVIDER_GITEA]
        return GiteaProvider(base_url=base, transport=transport)
    base = api_base_url or settings.git_api_base_url or DEFAULT_API_BASE_URLS[GIT_PROVIDER_GITHUB]
    return GitHubProvider(base_url=base, transport=transport)
