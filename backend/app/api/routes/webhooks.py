"""Входящие HMAC-вебхуки git (`GitHub`, `GitLab`, `Gitea`) для синхронизации CI/ревью (D5)."""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.transactions import TransactionalRoute
from app.core.context import Actor
from app.core.crypto import decrypt_secret
from app.core.db import get_db_session
from app.core.errors import AuthenticationError, NotFoundError, ValidationError
from app.core.logging import get_logger
from app.identity.models import Project
from app.tools.contracts import (
    GIT_PROVIDER_GITEA,
    GIT_PROVIDER_GITHUB,
    GIT_PROVIDER_GITLAB,
    GIT_PROVIDERS,
)
from app.tools.git.providers import _normalize_ci_state, repository_slug
from app.tools.git.pull_requests import update_pull_request_sync
from app.tools.models import ProjectRepository, PullRequest
from app.tools.sandbox.git import webhook_secret_aad

log = get_logger(__name__)

router = APIRouter(route_class=TransactionalRoute, prefix="/webhooks/git", tags=["webhooks"])


class WebhookResponse(BaseModel):
    ok: bool
    updated: int = 0


def _verify_signature(provider: str, *, secret: str, raw_body: bytes, headers: Any) -> bool:
    """Проверяет подпись входящего вебхука в постоянном времени (`hmac.compare_digest`)."""

    if provider == GIT_PROVIDER_GITHUB:
        sig = str(headers.get("x-hub-signature-256") or "").strip()
        if not sig.startswith("sha256="):
            return False
        expected = (
            "sha256=" + hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
        )
        return hmac.compare_digest(sig, expected)
    if provider == GIT_PROVIDER_GITEA:
        sig = str(headers.get("x-gitea-signature") or "").strip()
        if not sig:
            return False
        expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, expected)
    if provider == GIT_PROVIDER_GITLAB:
        token = str(headers.get("x-gitlab-token") or "").strip()
        if not token:
            return False
        return hmac.compare_digest(token, secret)
    return False


def _extract_repo_full_name(provider: str, payload: dict[str, Any]) -> str | None:
    if provider in (GIT_PROVIDER_GITHUB, GIT_PROVIDER_GITEA):
        repo = payload.get("repository")
        if isinstance(repo, dict):
            full_name = repo.get("full_name")
            if isinstance(full_name, str):
                return full_name
    if provider == GIT_PROVIDER_GITLAB:
        project = payload.get("project")
        if isinstance(project, dict):
            path_ns = project.get("path_with_namespace")
            if isinstance(path_ns, str):
                return path_ns
    return None


def _parse_event(
    provider: str, payload: dict[str, Any]
) -> tuple[int | None, str | None, str | None, str | None, dict[str, Any] | None]:
    """Извлекает `(pr_number, head_branch, pr_status, ci_status, review_summary)` из вебхука."""

    pr_number: int | None = None
    head_branch: str | None = None
    pr_status: str | None = None
    ci_status: str | None = None
    review_summary: dict[str, Any] | None = None

    if provider in (GIT_PROVIDER_GITHUB, GIT_PROVIDER_GITEA):
        pr = payload.get("pull_request")
        if isinstance(pr, dict):
            if isinstance(pr.get("number"), int):
                pr_number = int(pr["number"])
            head = pr.get("head")
            if isinstance(head, dict) and isinstance(head.get("ref"), str):
                head_branch = head["ref"]
            if pr.get("merged"):
                pr_status = "merged"
            elif isinstance(pr.get("state"), str):
                pr_status = str(pr["state"])

        # check_run / check_suite / commit status
        check_run = payload.get("check_run")
        if isinstance(check_run, dict):
            conclusion = check_run.get("conclusion") or check_run.get("status")
            ci_status = _normalize_ci_state(str(conclusion) if conclusion else None)
            prs = check_run.get("pull_requests")
            if isinstance(prs, list) and prs and isinstance(prs[0], dict):
                if isinstance(prs[0].get("number"), int):
                    pr_number = int(prs[0]["number"])
                head = prs[0].get("head")
                if isinstance(head, dict) and isinstance(head.get("ref"), str):
                    head_branch = head["ref"]
            check_suite = check_run.get("check_suite")
            if head_branch is None and isinstance(check_suite, dict):
                if isinstance(check_suite.get("head_branch"), str):
                    head_branch = check_suite["head_branch"]

        if "state" in payload and "sha" in payload and ci_status is None:
            ci_status = _normalize_ci_state(str(payload.get("state")))
            branches = payload.get("branches")
            if isinstance(branches, list) and branches and isinstance(branches[0], dict):
                if isinstance(branches[0].get("name"), str):
                    head_branch = branches[0]["name"]

        review = payload.get("review")
        if isinstance(review, dict):
            state = str(review.get("state") or "").upper()
            author = (
                (review.get("user") or {}).get("login")
                if isinstance(review.get("user"), dict)
                else None
            )
            review_summary = {
                "approved": 1 if state == "APPROVED" else 0,
                "changes_requested": 1 if state == "CHANGES_REQUESTED" else 0,
                "comments": [
                    {
                        "author": author,
                        "state": state,
                        "body": str(review.get("body") or "")[:500],
                    }
                ],
            }

    elif provider == GIT_PROVIDER_GITLAB:
        attrs = payload.get("object_attributes")
        kind = str(payload.get("object_kind") or "")
        if kind == "merge_request" and isinstance(attrs, dict):
            if isinstance(attrs.get("iid"), int):
                pr_number = int(attrs["iid"])
            if isinstance(attrs.get("source_branch"), str):
                head_branch = attrs["source_branch"]
            raw_state = str(attrs.get("state") or "")
            pr_status = "open" if raw_state == "opened" else (raw_state or None)
        elif kind == "pipeline" and isinstance(attrs, dict):
            if isinstance(attrs.get("ref"), str):
                head_branch = attrs["ref"]
            ci_status = _normalize_ci_state(str(attrs.get("status") or ""))

    return pr_number, head_branch, pr_status, ci_status, review_summary


@router.post("/{provider}", response_model=WebhookResponse)
async def git_webhook_endpoint(
    provider: str,
    request: Request,
    session: AsyncSession = Depends(get_db_session),
) -> WebhookResponse:
    """Принимает подписанные вебхуки GitHub/GitLab/Gitea и синхронизирует PR/CI/ревью (D5)."""

    if provider not in GIT_PROVIDERS:
        raise ValidationError(f"Неподдерживаемый провайдер вебхука: {provider}")
    raw_body = await request.body()
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValidationError("Тело вебхука должно быть корректным JSON") from exc
    if not isinstance(payload, dict):
        raise ValidationError("Тело вебхука должно быть JSON-объектом")

    repo_name = _extract_repo_full_name(provider, payload)
    if not repo_name:
        raise ValidationError("В теле вебхука отсутствует имя репозитория")

    # Находим репозитории данного провайдера с настроенным секретом вебхука.
    repo_rows = list(
        (
            await session.execute(
                select(ProjectRepository).where(
                    ProjectRepository.provider == provider,
                    ProjectRepository.webhook_secret_encrypted.is_not(None),
                )
            )
        )
        .scalars()
        .all()
    )
    matched_repos: list[ProjectRepository] = []
    for row in repo_rows:
        try:
            slug = repository_slug(row.url)
        except Exception as exc:
            log.debug("git.webhook_slug_skip", repo_id=str(row.id), error=type(exc).__name__)
            continue
        if slug.lower() == repo_name.lower():
            matched_repos.append(row)

    if not matched_repos:
        raise NotFoundError("Репозиторий с настроенным вебхуком не найден")

    verified_repos: list[ProjectRepository] = []
    for row in matched_repos:
        if not row.webhook_secret_encrypted:
            continue
        secret = decrypt_secret(row.webhook_secret_encrypted, aad=webhook_secret_aad(row.id))
        if _verify_signature(provider, secret=secret, raw_body=raw_body, headers=request.headers):
            verified_repos.append(row)

    if not verified_repos:
        raise AuthenticationError("Недействительная подпись вебхука")

    pr_number, head_branch, pr_status, ci_status, review_summary = _parse_event(provider, payload)
    updated_count = 0
    for repo in verified_repos:
        project = await session.get(Project, repo.project_id)
        workspace_id = project.workspace_id if project is not None else None
        stmt = select(PullRequest).where(PullRequest.project_id == repo.project_id)
        if pr_number is not None:
            stmt = stmt.where(PullRequest.number == pr_number)
        elif head_branch is not None:
            stmt = stmt.where(PullRequest.head_branch == head_branch)
        else:
            continue
        prs = list((await session.execute(stmt)).scalars().all())
        for pr_row in prs:
            merged_reviews = review_summary
            if review_summary is not None and isinstance(pr_row.review_summary, dict):
                prev_comments = list(pr_row.review_summary.get("comments") or [])
                merged_reviews = {
                    "approved": int(pr_row.review_summary.get("approved") or 0)
                    + int(review_summary.get("approved") or 0),
                    "changes_requested": int(pr_row.review_summary.get("changes_requested") or 0)
                    + int(review_summary.get("changes_requested") or 0),
                    "comments": (prev_comments + list(review_summary.get("comments") or []))[-10:],
                }
            if await update_pull_request_sync(
                session,
                row=pr_row,
                workspace_id=workspace_id,
                status=pr_status,
                ci_status=ci_status,
                review_summary=merged_reviews,
                actor=Actor(type="system", id=f"webhook:{provider}"),
            ):
                updated_count += 1

    log.info(
        "git.webhook_processed",
        provider=provider,
        repository=repo_name,
        updated=updated_count,
    )
    return WebhookResponse(ok=True, updated=updated_count)
