//! Входящие подписанные git-вебхуки (`GitHub`, `GitLab`, `Gitea`) для синхронизации PR/CI/ревью.

use axum::body::Bytes;
use axum::extract::State;
use axum::routing::post;
use axum::{Json, Router};
use berry_core::{Actor, AppError};
use berry_tools::{
    GIT_PROVIDER_GITEA, GIT_PROVIDER_GITHUB, GIT_PROVIDER_GITLAB, GIT_PROVIDERS, ProjectRepository,
    PullRequest, decrypt_webhook_secret, normalize_ci_state, repository_slug,
    update_pull_request_sync, verify_webhook_signature,
};
use http::HeaderMap;
use serde::Serialize;
use serde_json::{Value, json};
use uuid::Uuid;

use crate::extractors::{ApiPath, ApiResult};
use crate::state::AppState;

/// Подроутер `/webhooks/git/{provider}`.
pub fn router() -> Router<AppState> {
    Router::new().route("/webhooks/git/{provider}", post(git_webhook_handler))
}

#[derive(Debug, Serialize)]
struct WebhookResponse {
    ok: bool,
    updated: usize,
}

/// Извлекает заголовок подписи/токена вебхука для указанного git-провайдера.
pub(crate) fn extract_webhook_signature_header<'a>(
    provider: &str,
    headers: &'a HeaderMap,
) -> &'a str {
    let header_name = match provider {
        GIT_PROVIDER_GITHUB => "x-hub-signature-256",
        GIT_PROVIDER_GITEA => "x-gitea-signature",
        GIT_PROVIDER_GITLAB => "x-gitlab-token",
        _ => return "",
    };
    headers
        .get(header_name)
        .and_then(|v| v.to_str().ok())
        .map(str::trim)
        .unwrap_or("")
}

fn extract_repo_full_name(provider: &str, payload: &Value) -> Option<String> {
    match provider {
        GIT_PROVIDER_GITHUB | GIT_PROVIDER_GITEA => payload
            .get("repository")
            .and_then(|r| r.get("full_name"))
            .and_then(Value::as_str)
            .map(str::to_string),
        GIT_PROVIDER_GITLAB => payload
            .get("project")
            .and_then(|p| p.get("path_with_namespace"))
            .and_then(Value::as_str)
            .map(str::to_string),
        _ => None,
    }
}

struct ParsedWebhookEvent {
    pr_number: Option<i32>,
    head_branch: Option<String>,
    pr_status: Option<String>,
    ci_status: Option<String>,
    review_summary: Option<Value>,
}

fn parse_webhook_event(provider: &str, payload: &Value) -> ParsedWebhookEvent {
    let mut pr_number: Option<i32> = None;
    let mut head_branch: Option<String> = None;
    let mut pr_status: Option<String> = None;
    let mut ci_status: Option<String> = None;
    let mut review_summary: Option<Value> = None;

    if provider == GIT_PROVIDER_GITHUB || provider == GIT_PROVIDER_GITEA {
        if let Some(pr) = payload.get("pull_request").and_then(Value::as_object) {
            if let Some(num) = pr.get("number").and_then(Value::as_i64) {
                pr_number = i32::try_from(num).ok();
            }
            if let Some(ref_name) = pr
                .get("head")
                .and_then(|h| h.get("ref"))
                .and_then(Value::as_str)
            {
                head_branch = Some(ref_name.to_string());
            }
            if pr.get("merged").and_then(Value::as_bool) == Some(true) {
                pr_status = Some("merged".to_string());
            } else if let Some(st) = pr.get("state").and_then(Value::as_str) {
                pr_status = Some(st.to_string());
            }
        }

        if let Some(check_run) = payload.get("check_run").and_then(Value::as_object) {
            let conclusion = check_run
                .get("conclusion")
                .and_then(Value::as_str)
                .or_else(|| check_run.get("status").and_then(Value::as_str));
            ci_status = normalize_ci_state(conclusion);
            if let Some(first_pr) = check_run
                .get("pull_requests")
                .and_then(Value::as_array)
                .and_then(|arr| arr.first())
                .and_then(Value::as_object)
            {
                if let Some(num) = first_pr.get("number").and_then(Value::as_i64) {
                    pr_number = i32::try_from(num).ok();
                }
                if let Some(ref_name) = first_pr
                    .get("head")
                    .and_then(|h| h.get("ref"))
                    .and_then(Value::as_str)
                {
                    head_branch = Some(ref_name.to_string());
                }
            }
            if head_branch.is_none()
                && let Some(hb) = check_run
                    .get("check_suite")
                    .and_then(|cs| cs.get("head_branch"))
                    .and_then(Value::as_str)
            {
                head_branch = Some(hb.to_string());
            }
        }

        if ci_status.is_none() && payload.get("state").is_some() && payload.get("sha").is_some() {
            ci_status = normalize_ci_state(payload.get("state").and_then(Value::as_str));
            if let Some(name) = payload
                .get("branches")
                .and_then(Value::as_array)
                .and_then(|arr| arr.first())
                .and_then(|b| b.get("name"))
                .and_then(Value::as_str)
            {
                head_branch = Some(name.to_string());
            }
        }

        if let Some(review) = payload.get("review").and_then(Value::as_object) {
            let state = review
                .get("state")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_ascii_uppercase();
            let author = review
                .get("user")
                .and_then(|u| u.get("login"))
                .and_then(Value::as_str);
            let body: String = review
                .get("body")
                .and_then(Value::as_str)
                .unwrap_or("")
                .chars()
                .take(500)
                .collect();
            review_summary = Some(json!({
                "approved": if state == "APPROVED" { 1 } else { 0 },
                "changes_requested": if state == "CHANGES_REQUESTED" { 1 } else { 0 },
                "comments": [{
                    "author": author,
                    "state": state,
                    "body": body,
                }],
            }));
        }
    } else if provider == GIT_PROVIDER_GITLAB {
        let kind = payload
            .get("object_kind")
            .and_then(Value::as_str)
            .unwrap_or("");
        if let Some(attrs) = payload.get("object_attributes").and_then(Value::as_object) {
            if kind == "merge_request" {
                if let Some(iid) = attrs.get("iid").and_then(Value::as_i64) {
                    pr_number = i32::try_from(iid).ok();
                }
                if let Some(branch) = attrs.get("source_branch").and_then(Value::as_str) {
                    head_branch = Some(branch.to_string());
                }
                if let Some(raw_state) = attrs.get("state").and_then(Value::as_str) {
                    if raw_state == "opened" {
                        pr_status = Some("open".to_string());
                    } else if !raw_state.is_empty() {
                        pr_status = Some(raw_state.to_string());
                    }
                }
            } else if kind == "pipeline" {
                if let Some(ref_name) = attrs.get("ref").and_then(Value::as_str) {
                    head_branch = Some(ref_name.to_string());
                }
                ci_status = normalize_ci_state(attrs.get("status").and_then(Value::as_str));
            }
        }
    }

    ParsedWebhookEvent {
        pr_number,
        head_branch,
        pr_status,
        ci_status,
        review_summary,
    }
}

fn merge_review_summary(existing: Option<&Value>, incoming: Option<&Value>) -> Option<Value> {
    let inc = incoming?;
    let Some(prev) = existing.and_then(Value::as_object) else {
        return Some(inc.clone());
    };
    let prev_approved = prev.get("approved").and_then(Value::as_i64).unwrap_or(0);
    let prev_changes = prev
        .get("changes_requested")
        .and_then(Value::as_i64)
        .unwrap_or(0);
    let inc_approved = inc.get("approved").and_then(Value::as_i64).unwrap_or(0);
    let inc_changes = inc
        .get("changes_requested")
        .and_then(Value::as_i64)
        .unwrap_or(0);

    let mut comments: Vec<Value> = prev
        .get("comments")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    if let Some(inc_comments) = inc.get("comments").and_then(Value::as_array) {
        comments.extend(inc_comments.iter().cloned());
    }
    if comments.len() > 10 {
        let start = comments.len() - 10;
        comments = comments.split_off(start);
    }

    Some(json!({
        "approved": prev_approved + inc_approved,
        "changes_requested": prev_changes + inc_changes,
        "comments": comments,
    }))
}

async fn git_webhook_handler(
    State(state): State<AppState>,
    ApiPath(provider): ApiPath<String>,
    headers: HeaderMap,
    raw_body: Bytes,
) -> ApiResult<Json<WebhookResponse>> {
    if !GIT_PROVIDERS.contains(&provider.as_str()) {
        return Err(AppError::validation(format!(
            "Неподдерживаемый провайдер вебхука: {provider}"
        ))
        .into());
    }

    let sig_header = extract_webhook_signature_header(&provider, &headers);
    if sig_header.is_empty() {
        return Err(AppError::unauthorized("Недействительная подпись вебхука").into());
    }

    let payload: Value = serde_json::from_slice(&raw_body)
        .map_err(|_| AppError::validation("Тело вебхука должно быть корректным JSON"))?;
    if !payload.is_object() {
        return Err(AppError::validation("Тело вебхука должно быть JSON-объектом").into());
    }

    let repo_name = extract_repo_full_name(&provider, &payload)
        .ok_or_else(|| AppError::validation("В теле вебхука отсутствует имя репозитория"))?;

    let keyring = state.settings.keyring()?;
    let mut tx = state.db.pool().begin().await?;

    let repo_rows: Vec<ProjectRepository> = sqlx::query_as(
        "SELECT id, project_id, provider, api_base_url, url, default_branch, \
                encrypted_token, token_mask, webhook_secret_encrypted, webhook_secret_mask, \
                created_at, updated_at \
         FROM project_repositories \
         WHERE provider = $1 AND webhook_secret_encrypted IS NOT NULL",
    )
    .bind(&provider)
    .fetch_all(&mut *tx)
    .await?;

    let matched_repos: Vec<ProjectRepository> = repo_rows
        .into_iter()
        .filter(|row| {
            repository_slug(&row.url)
                .map(|slug| slug.eq_ignore_ascii_case(&repo_name))
                .unwrap_or(false)
        })
        .collect();

    // Унифицируем отказ при неизвестном/ненастроенном репозитории и неверной подписи (401),
    // чтобы не раскрывать существование репозиториев неаутентифицированным клиентам.
    let mut verified_repos: Vec<ProjectRepository> = Vec::new();
    for row in matched_repos {
        if let Some(secret) = decrypt_webhook_secret(&row, &keyring)?
            && verify_webhook_signature(&provider, &secret, &raw_body, sig_header)
        {
            verified_repos.push(row);
        }
    }

    if verified_repos.is_empty() {
        return Err(AppError::unauthorized("Недействительная подпись вебхука").into());
    }

    let parsed = parse_webhook_event(&provider, &payload);
    let webhook_actor = Actor::system(format!("webhook:{provider}"));
    let mut updated_count: usize = 0;

    for repo in verified_repos {
        let workspace_id: Option<Uuid> =
            sqlx::query_scalar("SELECT workspace_id FROM projects WHERE id = $1")
                .bind(repo.project_id)
                .fetch_optional(&mut *tx)
                .await?;
        let Some(ws_id) = workspace_id else {
            continue;
        };

        let prs: Vec<PullRequest> = if let Some(number) = parsed.pr_number {
            sqlx::query_as(
                "SELECT id, project_id, session_id, turn_id, task_id, provider, repository, \
                        number, url, title, head_branch, base_branch, status, ci_status, \
                        review_summary, created_at, updated_at \
                 FROM pull_requests \
                 WHERE project_id = $1 AND number = $2",
            )
            .bind(repo.project_id)
            .bind(number)
            .fetch_all(&mut *tx)
            .await?
        } else if let Some(ref branch) = parsed.head_branch {
            sqlx::query_as(
                "SELECT id, project_id, session_id, turn_id, task_id, provider, repository, \
                        number, url, title, head_branch, base_branch, status, ci_status, \
                        review_summary, created_at, updated_at \
                 FROM pull_requests \
                 WHERE project_id = $1 AND head_branch = $2",
            )
            .bind(repo.project_id)
            .bind(branch)
            .fetch_all(&mut *tx)
            .await?
        } else {
            continue;
        };

        for pr_row in prs {
            let merged_reviews = merge_review_summary(
                pr_row.review_summary.as_ref(),
                parsed.review_summary.as_ref(),
            );
            if update_pull_request_sync(
                &mut tx,
                &pr_row,
                ws_id,
                parsed.pr_status.as_deref(),
                parsed.ci_status.as_deref(),
                merged_reviews,
                Some(webhook_actor.clone()),
            )
            .await?
            {
                updated_count += 1;
            }
        }
    }

    tx.commit().await?;

    tracing::info!(
        provider = %provider,
        repository = %repo_name,
        updated = updated_count,
        "git.webhook_processed"
    );

    Ok(Json(WebhookResponse {
        ok: true,
        updated: updated_count,
    }))
}
