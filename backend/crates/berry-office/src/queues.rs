//! Очереди человека (`HumanQueues`): ожидающие вопросы и подтверждения workspace
//! со счётчиками и `head_cursor` журнала событий, ограниченные `BERRY_SURFACE_QUEUE_LIMIT`.

use std::collections::BTreeMap;

use berry_core::{Result, Settings};
use berry_events::global_head_cursor_conn;
use berry_observability::metrics;
use sqlx::{PgConnection, Postgres, QueryBuilder};
use uuid::Uuid;

use crate::approvals::{ApprovalListFilter, list_approvals};
use crate::contracts::{APPROVAL_PENDING, ApprovalKind, QUESTION_PENDING};
use crate::models::{ActionStatuses, ApprovalQueueEntry, HumanQueues, Question, QueueCounts};
use crate::questions::QUESTION_COLUMNS;
use crate::workflow_signals::latest_run_status;

/// Вычисляет эффективный лимит очереди с ограничением `BERRY_SURFACE_QUEUE_LIMIT`.
pub fn effective_queue_limit(settings: &Settings, requested: Option<i64>) -> i64 {
    let max_limit = settings.surface_queue_limit.max(1);
    match requested {
        Some(limit) => limit.clamp(1, max_limit),
        None => max_limit,
    }
}

/// Возвращает ожидающие вопросы workspace (от ранних к поздним), учитывая видимые проекты.
pub async fn pending_questions(
    conn: &mut PgConnection,
    settings: &Settings,
    workspace_id: Uuid,
    project_id: Option<Uuid>,
    visible_project_ids: Option<&[Uuid]>,
    limit: Option<i64>,
) -> Result<Vec<Question>> {
    if let Some([]) = visible_project_ids {
        return Ok(Vec::new());
    }

    let eff_limit = effective_queue_limit(settings, limit);
    let mut qb = QueryBuilder::<Postgres>::new("SELECT ");
    qb.push(QUESTION_COLUMNS);
    qb.push(" FROM questions WHERE workspace_id = ");
    qb.push_bind(workspace_id);
    qb.push(" AND status = ");
    qb.push_bind(QUESTION_PENDING);

    if let Some(pid) = project_id {
        qb.push(" AND project_id = ");
        qb.push_bind(pid);
    }
    if let Some(visible) = visible_project_ids {
        qb.push(" AND project_id = ANY(");
        qb.push_bind(visible.to_vec());
        qb.push(")");
    }

    qb.push(" ORDER BY asked_at ASC, id ASC LIMIT ");
    qb.push_bind(eff_limit);

    let rows: Vec<Question> = qb.build_query_as().fetch_all(&mut *conn).await?;
    Ok(rows)
}

/// Возвращает ожидающие подтверждения workspace (от ранних к поздним), учитывая видимые проекты.
pub async fn pending_approvals(
    conn: &mut PgConnection,
    settings: &Settings,
    workspace_id: Uuid,
    project_id: Option<Uuid>,
    visible_project_ids: Option<&[Uuid]>,
    kind: Option<ApprovalKind>,
    limit: Option<i64>,
) -> Result<Vec<ApprovalQueueEntry>> {
    let eff_limit = effective_queue_limit(settings, limit);
    list_approvals(
        conn,
        &ApprovalListFilter {
            workspace_ids: vec![workspace_id],
            visible_project_ids: visible_project_ids.map(|s| s.to_vec()),
            project_id,
            status: Some(APPROVAL_PENDING.to_string()),
            kind,
            limit: eff_limit,
        },
    )
    .await
}

/// Строит объединённые очереди человека workspace: ожидающие вопросы, подтверждения,
/// точные счётчики (`counts`, `approvals_by_kind`) и `head_cursor` журнала событий.
pub async fn get_workspace_queues(
    conn: &mut PgConnection,
    settings: &Settings,
    workspace_id: Uuid,
    project_id: Option<Uuid>,
    visible_project_ids: Option<&[Uuid]>,
    kind: Option<ApprovalKind>,
    limit: Option<i64>,
) -> Result<HumanQueues> {
    let questions = pending_questions(
        conn,
        settings,
        workspace_id,
        project_id,
        visible_project_ids,
        limit,
    )
    .await?;
    let approvals = pending_approvals(
        conn,
        settings,
        workspace_id,
        project_id,
        visible_project_ids,
        kind,
        limit,
    )
    .await?;

    let mut approvals_by_kind: BTreeMap<String, usize> = BTreeMap::new();
    for entry in &approvals {
        *approvals_by_kind
            .entry(entry.approval.kind.as_str().to_string())
            .or_insert(0) += 1;
    }

    if !questions.is_empty() {
        metrics().add_counter(
            "surface_queue_items_total",
            &[("kind", "question"), ("result", "shown")],
            questions.len() as f64,
        );
    }
    if !approvals.is_empty() {
        metrics().add_counter(
            "surface_queue_items_total",
            &[("kind", "approval"), ("result", "shown")],
            approvals.len() as f64,
        );
    }

    let head = global_head_cursor_conn(conn).await?;

    Ok(HumanQueues {
        counts: QueueCounts {
            questions: questions.len(),
            approvals: approvals.len(),
            approvals_by_kind,
        },
        questions,
        approvals,
        head_cursor: head.format(),
    })
}

/// Читает обновлённые статусы шага, задачи и последнего прогона `execution_runs`
/// после действия человека (ответ на вопрос или решение по подтверждению).
pub async fn get_action_statuses(
    conn: &mut PgConnection,
    task_id: Option<Uuid>,
    step_id: Option<Uuid>,
) -> Result<ActionStatuses> {
    let (resolved_step_id, step_status) = if let Some(sid) = step_id {
        let st: Option<String> = sqlx::query_scalar("SELECT status FROM task_steps WHERE id = $1")
            .bind(sid)
            .fetch_optional(&mut *conn)
            .await?;
        match st {
            Some(status) => (Some(sid), Some(status)),
            None => (None, None),
        }
    } else {
        (None, None)
    };

    let (resolved_task_id, task_status) = if let Some(tid) = task_id {
        let st: Option<String> = sqlx::query_scalar("SELECT status FROM tasks WHERE id = $1")
            .bind(tid)
            .fetch_optional(&mut *conn)
            .await?;
        match st {
            Some(status) => (Some(tid), Some(status)),
            None => (None, None),
        }
    } else {
        (None, None)
    };

    let (run_id, run_status) = if let Some(tid) = task_id {
        match latest_run_status(conn, tid).await? {
            Some((rid, st)) => (Some(rid), Some(st)),
            None => (None, None),
        }
    } else {
        (None, None)
    };

    Ok(ActionStatuses {
        step_id: resolved_step_id,
        step_status,
        task_id: resolved_task_id,
        task_status,
        run_id,
        run_status,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn queue_limit_clamps_to_settings_ceiling() {
        let settings = Settings {
            surface_queue_limit: 50,
            ..Settings::default()
        };
        assert_eq!(effective_queue_limit(&settings, None), 50);
        assert_eq!(effective_queue_limit(&settings, Some(10)), 10);
        assert_eq!(effective_queue_limit(&settings, Some(500)), 50);
        assert_eq!(effective_queue_limit(&settings, Some(0)), 1);
        assert_eq!(effective_queue_limit(&settings, Some(-5)), 1);
    }
}
