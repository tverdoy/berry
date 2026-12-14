//! Маршруты вопросов офиса: список вопросов проекта и ответ человека.

use axum::extract::State;
use axum::routing::{get, post};
use axum::{Json, Router};
use berry_core::AppError;
use berry_identity::{Action, policy::authorize, resolve_project_workspace_id};
use berry_office::{
    DEFAULT_QUESTIONS_LIMIT, MAX_QUESTIONS_LIMIT, Question, QuestionStatus, answer_question,
    get_action_statuses, get_question, list_project_questions,
};
use chrono::{DateTime, Utc};
use http::HeaderMap;
use serde::{Deserialize, Serialize};
use uuid::Uuid;

use crate::extractors::{
    ApiJson, ApiPath, ApiQuery, ApiResult, Authenticated, require_csrf, with_actor_context,
};
use crate::state::AppState;

/// Подроутер `/projects/{project_id}/questions` и `/questions/{question_id}/answer`.
pub fn router() -> Router<AppState> {
    Router::new()
        .route(
            "/projects/{project_id}/questions",
            get(list_project_questions_handler),
        )
        .route(
            "/questions/{question_id}/answer",
            post(answer_question_handler),
        )
}

#[derive(Debug, Deserialize)]
struct QuestionsQuery {
    #[serde(default)]
    status: Option<String>,
    #[serde(default)]
    limit: Option<i64>,
}

#[derive(Debug, Deserialize)]
struct AnswerRequest {
    answer: String,
}

#[derive(Debug, Serialize)]
struct ProjectQuestionItem {
    id: Uuid,
    task_id: Uuid,
    step_id: Option<Uuid>,
    node_execution_id: Option<Uuid>,
    status: String,
    question: String,
    context: Option<String>,
    answer: Option<String>,
    answered_by: Option<Uuid>,
    asked_at: DateTime<Utc>,
    expires_at: DateTime<Utc>,
    answered_at: Option<DateTime<Utc>>,
}

impl From<Question> for ProjectQuestionItem {
    fn from(q: Question) -> Self {
        Self {
            id: q.id,
            task_id: q.task_id,
            step_id: q.step_id,
            node_execution_id: q.node_execution_id,
            status: q.status.as_str().to_string(),
            question: q.question,
            context: q.context,
            answer: q.answer,
            answered_by: q.answered_by,
            asked_at: q.asked_at,
            expires_at: q.expires_at,
            answered_at: q.answered_at,
        }
    }
}

#[derive(Debug, Serialize)]
struct QuestionListResponse {
    questions: Vec<ProjectQuestionItem>,
}

#[derive(Debug, Serialize)]
struct EntityStatus {
    id: Option<Uuid>,
    status: Option<String>,
}

#[derive(Debug, Serialize)]
struct QuestionAnswerResponse {
    #[serde(flatten)]
    question: ProjectQuestionItem,
    step: EntityStatus,
    task: EntityStatus,
    run: EntityStatus,
}

async fn list_project_questions_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    ApiPath(project_id): ApiPath<Uuid>,
    ApiQuery(query): ApiQuery<QuestionsQuery>,
) -> ApiResult<Json<QuestionListResponse>> {
    let limit = query.limit.unwrap_or(DEFAULT_QUESTIONS_LIMIT);
    if !(1..=MAX_QUESTIONS_LIMIT).contains(&limit) {
        return Err(AppError::validation(format!(
            "limit должен быть в диапазоне 1..={MAX_QUESTIONS_LIMIT}"
        ))
        .into());
    }
    let status: Option<QuestionStatus> = match query.status.as_deref() {
        Some(raw) => Some(raw.parse()?),
        None => None,
    };

    let questions = with_actor_context(&actor, None, async {
        let mut conn = state.db.pool().acquire().await?;
        let workspace_id = resolve_project_workspace_id(&mut conn, project_id).await?;
        let _ = authorize(
            state.db.pool(),
            &mut conn,
            &actor,
            workspace_id,
            Action::QuestionRead,
            Some(project_id),
        )
        .await?;
        list_project_questions(&mut conn, workspace_id, project_id, status, limit).await
    })
    .await?;

    Ok(Json(QuestionListResponse {
        questions: questions
            .into_iter()
            .map(ProjectQuestionItem::from)
            .collect(),
    }))
}

async fn answer_question_handler(
    State(state): State<AppState>,
    Authenticated(actor): Authenticated,
    headers: HeaderMap,
    ApiPath(question_id): ApiPath<Uuid>,
    ApiJson(payload): ApiJson<AnswerRequest>,
) -> ApiResult<Json<QuestionAnswerResponse>> {
    require_csrf(&actor, &headers)?;
    let (answered, statuses) = with_actor_context(&actor, None, async {
        let mut tx = state.db.pool().begin().await?;
        let question = get_question(&mut tx, question_id).await?;
        let _ = authorize(
            state.db.pool(),
            &mut tx,
            &actor,
            question.workspace_id,
            Action::QuestionAnswer,
            Some(question.project_id),
        )
        .await?;
        let answered = answer_question(
            &mut tx,
            Some(state.db.pool()),
            &question,
            &payload.answer,
            Some(actor.user_id),
            None,
        )
        .await?;
        let statuses =
            get_action_statuses(&mut tx, Some(answered.task_id), answered.step_id).await?;
        tx.commit().await?;
        Ok::<_, AppError>((answered, statuses))
    })
    .await?;

    Ok(Json(QuestionAnswerResponse {
        question: ProjectQuestionItem::from(answered),
        step: EntityStatus {
            id: statuses.step_id,
            status: statuses.step_status,
        },
        task: EntityStatus {
            id: statuses.task_id,
            status: statuses.task_status,
        },
        run: EntityStatus {
            id: statuses.run_id,
            status: statuses.run_status,
        },
    }))
}
