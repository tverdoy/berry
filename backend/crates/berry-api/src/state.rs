//! Состояние HTTP-сервера `berry-api` и композиция доменных зависимостей (DI).

use std::sync::Arc;

use async_trait::async_trait;
use berry_agent::ToolSpec;
use berry_coo::CooToolProvider;
use berry_core::{Database, Result, Settings};
use berry_events::EventFanout;
use berry_identity::{Action, AuthActor, policy::authorize, project_recipients};
use berry_office::{
    OfficeToolProvider, PlanChangeHandler, RecipientResolver, SurfaceAuthorizer,
    TaskExecutionStarter, ensure_profile_events_registered,
};
use berry_tools::{CoreToolProvider, ToolProvider};
use berry_workflow::{
    WorkflowPlanChangeHandler, WorkflowTaskExecutionStarter, WorkflowToolProvider,
    ensure_playbook_events_registered,
};
use http::StatusCode;
use sqlx::{PgConnection, PgPool};
use uuid::Uuid;

/// Резолвер получателей уведомлений, делегирующий расчёт прав в `berry-identity`.
#[derive(Debug, Default, Clone, Copy)]
pub struct IdentityRecipientResolver;

#[async_trait]
impl RecipientResolver for IdentityRecipientResolver {
    async fn resolve_recipients(
        &self,
        conn: &mut PgConnection,
        workspace_id: Uuid,
        project_id: Option<Uuid>,
        policy_action: &str,
    ) -> Result<Vec<Uuid>> {
        let action: Action = policy_action.parse()?;
        project_recipients(conn, workspace_id, project_id, action).await
    }
}

/// Авторизатор поверхностей (`open_surface`), проверяющий права через `berry_identity::policy::authorize`.
#[derive(Debug, Clone)]
pub struct IdentitySurfaceAuthorizer {
    pool: PgPool,
}

impl IdentitySurfaceAuthorizer {
    /// Создаёт авторизатор поверхностей поверх пула подключений PostgreSQL.
    pub fn new(pool: PgPool) -> Self {
        Self { pool }
    }
}

#[async_trait]
impl SurfaceAuthorizer for IdentitySurfaceAuthorizer {
    async fn can_open_surface(
        &self,
        conn: &mut PgConnection,
        workspace_id: Uuid,
        project_id: Uuid,
        user_id: Uuid,
        required_action: &str,
    ) -> Result<bool> {
        let user_row: Option<(String, bool, bool)> =
            sqlx::query_as("SELECT username, is_active, is_superadmin FROM users WHERE id = $1")
                .bind(user_id)
                .fetch_optional(&mut *conn)
                .await?;

        let Some((username, is_active, is_superadmin)) = user_row else {
            return Ok(false);
        };
        if !is_active {
            return Ok(false);
        }

        let actor = AuthActor {
            user_id,
            username,
            is_superadmin,
            session_id: None,
            csrf_token: None,
            token_id: None,
            token_scopes: None,
        };
        let action = required_action
            .parse::<Action>()
            .unwrap_or(Action::SurfaceRead);

        match authorize(
            &self.pool,
            conn,
            &actor,
            workspace_id,
            action,
            Some(project_id),
        )
        .await
        {
            Ok(_) => Ok(true),
            Err(err)
                if err.status == StatusCode::FORBIDDEN || err.status == StatusCode::NOT_FOUND =>
            {
                Ok(false)
            }
            Err(err) => Err(err),
        }
    }
}

/// Общее разделяемое состояние HTTP/SSE-сервера `berry-api`.
#[derive(Clone)]
pub struct AppState {
    /// Подключение к PostgreSQL 16 (пул и URL для `PgListener`).
    pub db: Database,
    /// Конфигурация приложения `BERRY_*`.
    pub settings: Arc<Settings>,
    /// Единый per-process push-fanout журнала событий поверх `LISTEN/NOTIFY`.
    pub fanout: Arc<EventFanout>,
    /// Резолвер получателей уведомлений на базе `berry-identity`.
    pub recipients: Arc<dyn RecipientResolver>,
    /// Авторизатор доступа к поверхностям на базе `berry-identity`.
    pub surface_authorizer: Arc<dyn SurfaceAuthorizer>,
    /// Обработчик решений и истечения срока по подтверждениям вида `plan_change`.
    pub plan_change_handler: Arc<dyn PlanChangeHandler>,
    /// Стартер DAG-прогонов задач для офисных маршрутов и тулзов.
    pub task_starter: Arc<dyn TaskExecutionStarter>,
    /// Зарегистрированные провайдеры встроенных тулзов (`core`, `office`, `workflow`, `coo`).
    pub tool_providers: Vec<Arc<dyn ToolProvider>>,
}

impl AppState {
    /// Создаёт и связывает все доменные реализации `AppState`.
    pub fn new(db: Database, settings: Arc<Settings>) -> Self {
        ensure_profile_events_registered();
        ensure_playbook_events_registered();

        let fanout = Arc::new(EventFanout::new(db.clone()));
        let recipients: Arc<dyn RecipientResolver> = Arc::new(IdentityRecipientResolver);
        let surface_authorizer: Arc<dyn SurfaceAuthorizer> =
            Arc::new(IdentitySurfaceAuthorizer::new(db.pool().clone()));
        let plan_change_handler: Arc<dyn PlanChangeHandler> = Arc::new(WorkflowPlanChangeHandler);
        let task_starter: Arc<dyn TaskExecutionStarter> = Arc::new(
            WorkflowTaskExecutionStarter::new(Arc::clone(&settings), Some(Arc::clone(&recipients))),
        );

        let tool_providers: Vec<Arc<dyn ToolProvider>> = vec![
            Arc::new(CoreToolProvider),
            Arc::new(OfficeToolProvider::new(
                db.pool().clone(),
                Some(Arc::clone(&task_starter)),
                Some(Arc::clone(&surface_authorizer)),
            )),
            Arc::new(WorkflowToolProvider::new(
                db.pool().clone(),
                Arc::clone(&settings),
                Some(Arc::clone(&recipients)),
            )),
            Arc::new(CooToolProvider::new(
                db.pool().clone(),
                Arc::clone(&settings),
                Some(Arc::clone(&recipients)),
            )),
        ];

        Self {
            db,
            settings,
            fanout,
            recipients,
            surface_authorizer,
            plan_change_handler,
            task_starter,
            tool_providers,
        }
    }

    /// Возвращает спецификации дополнительных (не-`core`) провайдеров тулзов для каталога проекта.
    pub fn extra_tool_specs(&self) -> Vec<ToolSpec> {
        let mut specs = Vec::new();
        for provider in &self.tool_providers {
            if provider.name() == "core" {
                continue;
            }
            specs.extend(provider.specs());
        }
        specs
    }
}
