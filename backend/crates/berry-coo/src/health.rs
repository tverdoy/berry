//! Детерминированный read-only монитор здоровья доски без LLM (`get_project_board_health`).
//!
//! Вычисляет операционные застревания по живому состоянию БД и журналу событий:
//! - `stalled_tasks` (без прогресса дольше `coo_stuck_task_seconds`, игнорируя `task.comment_added`
//!   и события `coo.*`/`imp.*`);
//! - `stalled_runs` (строго `status = 'running'` без прогресса дольше `coo_stuck_run_seconds`;
//!   `waiting_human` сознательно исключён);
//! - `stalled_imp_triage` (`proposed` старше `coo_imp_triage_timeout_seconds`, никогда не отклоняются
//!   автоматически);
//! - `expired_human_waits` (просроченные pending вопросы и подтверждения — `critical`);
//! - `expired_leases` (узлы `running` с истёкшим `lease_expires_at` — `critical`).

use std::collections::HashMap;

use berry_core::{Result, Settings};
use berry_office::{
    APPROVAL_PENDING, EVENT_TASK_COMMENT_ADDED, QUESTION_PENDING, TASK_AWAITING_ACCEPTANCE,
    TASK_BLOCKED_ON_HUMAN, TASK_IN_PROGRESS,
};
use berry_workflow::{NODE_EXEC_RUNNING, RUN_RUNNING};
use chrono::{DateTime, Duration, Utc};
use sqlx::PgConnection;
use uuid::Uuid;

use crate::contracts::{
    EVENT_COO_ANALYSIS_FINISHED, EVENT_COO_ANALYSIS_STARTED, EVENT_COO_FINDING_DETECTED,
    EVENT_IMP_CONVERTED, EVENT_IMP_CREATED, EVENT_IMP_DECIDED, FindingKind, FindingSeverity,
    IMP_PROPOSED, SubjectType,
};
use crate::models::{BoardHealthReport, HealthAlert};

/// Активные статусы задачи на доске, отслеживаемые монитором здоровья.
pub const HEALTH_TASK_STATUSES: &[&str] = &[
    TASK_IN_PROGRESS,
    TASK_BLOCKED_ON_HUMAN,
    TASK_AWAITING_ACCEPTANCE,
];

/// Активные статусы прогона, которые обязаны двигаться сами (`waiting_human` исключён!).
pub const HEALTH_ACTIVE_RUN_STATUSES: &[&str] = &[RUN_RUNNING];

/// События, не являющиеся реальным прогрессом задачи/прогона (не сбрасывают таймер застревания).
pub const NON_PROGRESS_EVENT_TYPES: &[&str] = &[
    EVENT_TASK_COMMENT_ADDED,
    EVENT_COO_ANALYSIS_STARTED,
    EVENT_COO_ANALYSIS_FINISHED,
    EVENT_COO_FINDING_DETECTED,
    EVENT_IMP_CREATED,
    EVENT_IMP_DECIDED,
    EVENT_IMP_CONVERTED,
];

/// Чистое правило: задача застряла, если активна и без реального прогресса дольше порога.
pub fn is_task_stalled(
    status: &str,
    last_progress_at: DateTime<Utc>,
    now: DateTime<Utc>,
    threshold_seconds: i64,
) -> bool {
    if !HEALTH_TASK_STATUSES.contains(&status) {
        return false;
    }
    elapsed_seconds(now, last_progress_at) > (threshold_seconds as f64)
}

/// Чистое правило: прогон застрял, если строго `running` и без прогресса дольше порога.
/// Статус `waiting_human` НИКОГДА не считается застреванием прогона.
pub fn is_run_stalled(
    status: &str,
    last_progress_at: DateTime<Utc>,
    now: DateTime<Utc>,
    threshold_seconds: i64,
) -> bool {
    if !HEALTH_ACTIVE_RUN_STATUSES.contains(&status) {
        return false;
    }
    elapsed_seconds(now, last_progress_at) > (threshold_seconds as f64)
}

/// Чистое правило: предложение `proposed` ждёт триажа дольше `triage_timeout_seconds`.
pub fn is_imp_triage_stalled(
    status: &str,
    created_at: DateTime<Utc>,
    now: DateTime<Utc>,
    triage_timeout_seconds: i64,
) -> bool {
    if status != IMP_PROPOSED {
        return false;
    }
    elapsed_seconds(now, created_at) > (triage_timeout_seconds as f64)
}

fn elapsed_seconds(now: DateTime<Utc>, since: DateTime<Utc>) -> f64 {
    (now - since).num_microseconds().unwrap_or(0) as f64 / 1_000_000.0
}

async fn last_task_real_progress(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Uuid,
    task_ids: &[Uuid],
    since: DateTime<Utc>,
) -> Result<HashMap<Uuid, DateTime<Utc>>> {
    if task_ids.is_empty() {
        return Ok(HashMap::new());
    }
    let identifiers: Vec<String> = task_ids.iter().map(Uuid::to_string).collect();
    let non_progress: Vec<String> = NON_PROGRESS_EVENT_TYPES
        .iter()
        .map(|s| (*s).to_string())
        .collect();

    let rows: Vec<(Option<String>, Option<DateTime<Utc>>)> = sqlx::query_as(
        "SELECT COALESCE(payload->>'task_id', payload->>'entity_id') AS k, \
                MAX(occurred_at) AS last_at \
         FROM events \
         WHERE workspace_id = $1 \
           AND NOT (type = ANY($2)) \
           AND (project_id = $3 OR project_id IS NULL) \
           AND COALESCE(payload->>'task_id', payload->>'entity_id') = ANY($4) \
           AND occurred_at >= $5 \
         GROUP BY COALESCE(payload->>'task_id', payload->>'entity_id')",
    )
    .bind(workspace_id)
    .bind(non_progress)
    .bind(project_id)
    .bind(identifiers)
    .bind(since)
    .fetch_all(&mut *conn)
    .await?;

    let mut result = HashMap::with_capacity(rows.len());
    for (key_opt, ts_opt) in rows {
        if let (Some(key), Some(ts)) = (key_opt, ts_opt)
            && let Ok(parsed) = Uuid::parse_str(&key)
        {
            result.insert(parsed, ts);
        }
    }
    Ok(result)
}

async fn last_run_real_progress(
    conn: &mut PgConnection,
    workspace_id: Uuid,
    project_id: Uuid,
    run_ids: &[Uuid],
    since: DateTime<Utc>,
) -> Result<HashMap<Uuid, DateTime<Utc>>> {
    if run_ids.is_empty() {
        return Ok(HashMap::new());
    }
    let identifiers: Vec<String> = run_ids.iter().map(Uuid::to_string).collect();
    let non_progress: Vec<String> = NON_PROGRESS_EVENT_TYPES
        .iter()
        .map(|s| (*s).to_string())
        .collect();

    let rows: Vec<(Option<String>, Option<DateTime<Utc>>)> = sqlx::query_as(
        "SELECT payload->>'run_id' AS k, MAX(occurred_at) AS last_at \
         FROM events \
         WHERE workspace_id = $1 \
           AND NOT (type = ANY($2)) \
           AND (project_id = $3 OR project_id IS NULL) \
           AND payload->>'run_id' = ANY($4) \
           AND occurred_at >= $5 \
         GROUP BY payload->>'run_id'",
    )
    .bind(workspace_id)
    .bind(non_progress)
    .bind(project_id)
    .bind(identifiers)
    .bind(since)
    .fetch_all(&mut *conn)
    .await?;

    let mut result = HashMap::with_capacity(rows.len());
    for (key_opt, ts_opt) in rows {
        if let (Some(key), Some(ts)) = (key_opt, ts_opt)
            && let Ok(parsed) = Uuid::parse_str(&key)
        {
            result.insert(parsed, ts);
        }
    }
    Ok(result)
}

/// Внутренняя строка выборки просроченных подтверждений.
type ExpiredApprovalRow = (Uuid, Option<Uuid>, Option<Uuid>, String, DateTime<Utc>);

/// Вычисляет живое здоровье доски проекта без запуска LLM и без мутации БД.
pub async fn get_project_board_health(
    conn: &mut PgConnection,
    settings: &Settings,
    workspace_id: Uuid,
    project_id: Uuid,
    now: Option<DateTime<Utc>>,
) -> Result<BoardHealthReport> {
    let moment = now.unwrap_or_else(Utc::now);

    // 1. Задачи без реального прогресса (комментарии и события COO/IMP игнорируются).
    let active_task_statuses: Vec<String> = HEALTH_TASK_STATUSES
        .iter()
        .map(|s| (*s).to_string())
        .collect();
    let tasks: Vec<(Uuid, String, DateTime<Utc>)> = sqlx::query_as(
        "SELECT id, status, created_at \
         FROM tasks \
         WHERE workspace_id = $1 AND project_id = $2 AND status = ANY($3)",
    )
    .bind(workspace_id)
    .bind(project_id)
    .bind(active_task_statuses)
    .fetch_all(&mut *conn)
    .await?;

    let task_ids: Vec<Uuid> = tasks.iter().map(|(id, _, _)| *id).collect();
    let task_cutoff =
        moment - Duration::seconds((settings.coo_stuck_task_seconds.saturating_mul(2)).max(86_400));
    let task_progress =
        last_task_real_progress(conn, workspace_id, project_id, &task_ids, task_cutoff).await?;

    let mut stalled_tasks = Vec::new();
    for (task_id, status, created_at) in tasks {
        let last_event = task_progress.get(&task_id).copied();
        let reference = last_event.unwrap_or(created_at);
        if is_task_stalled(&status, reference, moment, settings.coo_stuck_task_seconds) {
            stalled_tasks.push(HealthAlert {
                kind: FindingKind::Stuck,
                severity: FindingSeverity::Warning,
                subject_type: SubjectType::Task,
                subject_id: task_id.to_string(),
                task_id: Some(task_id),
                run_id: None,
                idle_seconds: elapsed_seconds(moment, reference),
                threshold_seconds: settings.coo_stuck_task_seconds as f64,
                status,
                last_event_at: last_event,
            });
        }
    }

    // 2. Активные прогоны `running` без прогресса (`waiting_human` сознательно исключён).
    let active_run_statuses: Vec<String> = HEALTH_ACTIVE_RUN_STATUSES
        .iter()
        .map(|s| (*s).to_string())
        .collect();
    let runs: Vec<(Uuid, Uuid, String, DateTime<Utc>)> = sqlx::query_as(
        "SELECT id, task_id, status, started_at \
         FROM execution_runs \
         WHERE workspace_id = $1 AND project_id = $2 AND status = ANY($3)",
    )
    .bind(workspace_id)
    .bind(project_id)
    .bind(active_run_statuses)
    .fetch_all(&mut *conn)
    .await?;

    let run_ids: Vec<Uuid> = runs.iter().map(|(id, _, _, _)| *id).collect();
    let run_cutoff =
        moment - Duration::seconds((settings.coo_stuck_run_seconds.saturating_mul(2)).max(86_400));
    let run_progress =
        last_run_real_progress(conn, workspace_id, project_id, &run_ids, run_cutoff).await?;

    let mut stalled_runs = Vec::new();
    for (run_id, task_id, status, started_at) in runs {
        let last_event = run_progress.get(&run_id).copied();
        let reference = last_event.unwrap_or(started_at);
        if is_run_stalled(&status, reference, moment, settings.coo_stuck_run_seconds) {
            stalled_runs.push(HealthAlert {
                kind: FindingKind::Stuck,
                severity: FindingSeverity::Warning,
                subject_type: SubjectType::Run,
                subject_id: run_id.to_string(),
                task_id: Some(task_id),
                run_id: Some(run_id),
                idle_seconds: elapsed_seconds(moment, reference),
                threshold_seconds: settings.coo_stuck_run_seconds as f64,
                status,
                last_event_at: last_event,
            });
        }
    }

    // 3. Предложения улучшения `proposed` с просроченным триажем (никогда не отклоняются сами).
    let proposed_imps: Vec<(Uuid, Option<Uuid>, String, DateTime<Utc>)> = sqlx::query_as(
        "SELECT id, task_id, status, created_at \
         FROM improvements \
         WHERE workspace_id = $1 AND project_id = $2 AND status = $3",
    )
    .bind(workspace_id)
    .bind(project_id)
    .bind(IMP_PROPOSED)
    .fetch_all(&mut *conn)
    .await?;

    let mut stalled_imp_triage = Vec::new();
    for (imp_id, task_id, status, created_at) in proposed_imps {
        if is_imp_triage_stalled(
            &status,
            created_at,
            moment,
            settings.coo_imp_triage_timeout_seconds,
        ) {
            stalled_imp_triage.push(HealthAlert {
                kind: FindingKind::ImpTriageStalled,
                severity: FindingSeverity::Warning,
                subject_type: SubjectType::Imp,
                subject_id: imp_id.to_string(),
                task_id,
                run_id: None,
                idle_seconds: elapsed_seconds(moment, created_at),
                threshold_seconds: settings.coo_imp_triage_timeout_seconds as f64,
                status,
                last_event_at: None,
            });
        }
    }

    // 4. Просроченные вопросы и подтверждения человека (`critical`).
    let mut expired_human_waits = Vec::new();
    let questions: Vec<(Uuid, Uuid, String, DateTime<Utc>)> = sqlx::query_as(
        "SELECT id, task_id, status, expires_at \
         FROM questions \
         WHERE workspace_id = $1 \
           AND project_id = $2 \
           AND status = $3 \
           AND expires_at <= $4",
    )
    .bind(workspace_id)
    .bind(project_id)
    .bind(QUESTION_PENDING)
    .bind(moment)
    .fetch_all(&mut *conn)
    .await?;

    for (q_id, task_id, status, expires_at) in questions {
        expired_human_waits.push(HealthAlert {
            kind: FindingKind::Stuck,
            severity: FindingSeverity::Critical,
            subject_type: SubjectType::Question,
            subject_id: q_id.to_string(),
            task_id: Some(task_id),
            run_id: None,
            idle_seconds: elapsed_seconds(moment, expires_at),
            threshold_seconds: 0.0,
            status,
            last_event_at: None,
        });
    }

    let approvals: Vec<ExpiredApprovalRow> = sqlx::query_as(
        "SELECT id, task_id, COALESCE(execution_run_id, run_id) AS eff_run_id, status, expires_at \
         FROM approvals \
         WHERE status = $1 \
           AND expires_at <= $2 \
           AND ( \
               task_id IN (SELECT id FROM tasks WHERE workspace_id = $3 AND project_id = $4) \
               OR session_id IN (SELECT id FROM agent_sessions WHERE workspace_id = $3 AND project_id = $4) \
           ) \
         LIMIT 200",
    )
    .bind(APPROVAL_PENDING)
    .bind(moment)
    .bind(workspace_id)
    .bind(project_id)
    .fetch_all(&mut *conn)
    .await?;

    for (appr_id, task_id, run_id, status, expires_at) in approvals {
        expired_human_waits.push(HealthAlert {
            kind: FindingKind::Stuck,
            severity: FindingSeverity::Critical,
            subject_type: SubjectType::Approval,
            subject_id: appr_id.to_string(),
            task_id,
            run_id,
            idle_seconds: elapsed_seconds(moment, expires_at),
            threshold_seconds: 0.0,
            status,
            last_event_at: None,
        });
    }

    // 5. Истёкшие lease активных узлов исполнения (`critical`).
    let executions: Vec<(Uuid, Uuid, Uuid, String, DateTime<Utc>)> = sqlx::query_as(
        "SELECT ne.id, ne.task_id, ne.run_id, ne.status, ne.lease_expires_at \
         FROM node_executions ne \
         JOIN execution_runs er ON er.id = ne.run_id \
         WHERE er.workspace_id = $1 \
           AND er.project_id = $2 \
           AND ne.status = $3 \
           AND ne.lease_expires_at IS NOT NULL \
           AND ne.lease_expires_at <= $4",
    )
    .bind(workspace_id)
    .bind(project_id)
    .bind(NODE_EXEC_RUNNING)
    .bind(moment)
    .fetch_all(&mut *conn)
    .await?;

    let mut expired_leases = Vec::new();
    for (exec_id, task_id, run_id, status, lease_expires_at) in executions {
        expired_leases.push(HealthAlert {
            kind: FindingKind::Stuck,
            severity: FindingSeverity::Critical,
            subject_type: SubjectType::Attempt,
            subject_id: exec_id.to_string(),
            task_id: Some(task_id),
            run_id: Some(run_id),
            idle_seconds: elapsed_seconds(moment, lease_expires_at),
            threshold_seconds: 0.0,
            status,
            last_event_at: None,
        });
    }

    Ok(BoardHealthReport::new(
        project_id,
        moment,
        stalled_tasks,
        stalled_runs,
        stalled_imp_triage,
        expired_human_waits,
        expired_leases,
    ))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn health_rules_exclude_waiting_human_and_ignore_non_progress_events() {
        let now = DateTime::parse_from_rfc3339("2026-12-10T12:00:00Z")
            .unwrap()
            .with_timezone(&Utc);

        assert!(NON_PROGRESS_EVENT_TYPES.contains(&EVENT_TASK_COMMENT_ADDED));
        assert!(NON_PROGRESS_EVENT_TYPES.contains(&EVENT_COO_FINDING_DETECTED));
        assert!(NON_PROGRESS_EVENT_TYPES.contains(&EVENT_IMP_CREATED));

        // Ночное ожидание `waiting_human` (8 часов) НИКОГДА не считается застреванием прогона.
        assert!(!is_run_stalled(
            "waiting_human",
            now - Duration::hours(8),
            now,
            7_200,
        ));
        assert!(is_run_stalled(
            RUN_RUNNING,
            now - Duration::hours(3),
            now,
            7_200,
        ));
        assert!(!is_run_stalled(
            RUN_RUNNING,
            now - Duration::hours(1),
            now,
            7_200,
        ));

        assert!(is_task_stalled(
            TASK_IN_PROGRESS,
            now - Duration::hours(25),
            now,
            86_400,
        ));
        assert!(!is_task_stalled(
            "done",
            now - Duration::days(30),
            now,
            86_400,
        ));

        assert!(is_imp_triage_stalled(
            IMP_PROPOSED,
            now - Duration::days(4),
            now,
            259_200,
        ));
        assert!(!is_imp_triage_stalled(
            "accepted",
            now - Duration::days(10),
            now,
            259_200,
        ));
    }
}
