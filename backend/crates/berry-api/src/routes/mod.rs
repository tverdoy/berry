//! Все 28 модулей HTTP/SSE-маршрутов `/api/*`.

pub mod activity;
pub mod admin;
pub mod agent_sessions;
pub mod approvals;
pub mod artifacts;
pub mod auth;
pub mod coo;
pub mod diagnostics;
pub mod environments;
pub mod events;
pub mod improvements;
pub mod mcp_servers;
pub mod members;
pub mod notifications;
pub mod playbooks;
pub mod projects;
pub mod providers;
pub mod questions;
pub mod queues;
pub mod repositories;
pub mod roles;
pub mod surfaces;
pub mod tasks;
pub mod tokens;
pub mod tools;
pub mod webhooks;
pub mod workflow;
pub mod workspaces;

use axum::Router;

use crate::state::AppState;

/// Объединяет все 28 модулей маршрутов API (монтируются под префиксом `/api`).
pub fn api_router() -> Router<AppState> {
    Router::new()
        .merge(auth::router())
        .merge(workspaces::router())
        .merge(activity::router())
        .merge(members::router())
        .merge(projects::router())
        .merge(coo::router())
        .merge(improvements::router())
        .merge(providers::router())
        .merge(agent_sessions::router())
        .merge(tools::router())
        .merge(approvals::router())
        .merge(tasks::router())
        .merge(questions::router())
        .merge(workflow::router())
        .merge(artifacts::router())
        .merge(roles::router())
        .merge(playbooks::router())
        .merge(notifications::router())
        .merge(surfaces::router())
        .merge(queues::router())
        .merge(repositories::router())
        .merge(environments::router())
        .merge(webhooks::router())
        .merge(mcp_servers::router())
        .merge(tokens::router())
        .merge(events::router())
        .merge(diagnostics::router())
        .merge(admin::router())
}
