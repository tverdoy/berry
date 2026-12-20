//! Композиционный слой `berry-bin`: связывание всех межкрейтовых трейтов (`TurnRuntimeHooks`,
//! `SubagentSpawner`, `ApprovalBackend`, `TaskGitHook`, `ToolProvider`, `RecipientResolver`,
//! `SurfaceAuthorizer`) и регистрация полного реестра фоновых обработчиков `WorkerRegistry`.

use std::sync::Arc;

use async_trait::async_trait;
use berry_agent::{
    AgentSession, AgentTurn, AgentUsage, CLEANUP_STREAM_JOB, FINAL_TURN_STATUSES, RESUME_TURN_JOB,
    RUN_TURN_JOB, RoleContext, RunTurnJobHandler, StreamCleanupHandler, SubagentRequest,
    SuspendTrigger, TOOL_CALL_PENDING_APPROVAL, TOOL_CALL_RUNNING, TURN_RUNNING, TURN_SUCCEEDED,
    TURN_WAITING_HUMAN, TurnDeadLetterHook, TurnExecutionConfig, TurnExecutorBuildRequest,
    TurnRuntimeHooks, TurnToolExecutor, WaitingHumanRecord, default_cancel_turn_artifacts,
    get_session_by_id, get_turn_opt, recover_expired_turns, run_subagent,
};
use berry_api::{IdentityRecipientResolver, IdentitySurfaceAuthorizer};
use berry_coo::{
    CooMetricsProjection, CooToolProvider, finalize_analysis_by_turn, register_coo_handlers,
};
use berry_core::{CryptoKeyring, Database, Result, Settings, redact_str};
use berry_events::{
    ENSURE_PARTITIONS_JOB, Projection, ProjectionEngine, WorkspaceActivityProjection,
    apply_retention, ensure_event_partitions,
};
use berry_identity::cleanup_old_login_attempts;
use berry_office::{
    APPROVAL_PENDING, OfficeApprovalBackend, OfficeTaskGitHook, OfficeToolProvider,
    RecipientResolver, RoleContextBuildOptions, SurfaceAuthorizer, TaskExecutionStarter,
    TurnWaitingHumanHooks, build_role_context, cancel_pending_turn_approvals,
    cancel_pending_turn_questions, ensure_profile_events_registered, role_aliases_for_chain,
};
use berry_tools::{
    ApprovalBackend, CoreToolProvider, DockerCli, GitToolService, HostGitService, McpToolService,
    REASON_ORPHANED, SandboxManagerImpl, SubagentSpawner, TaskGitHook, ToolApprovalRequest,
    ToolExecContext, ToolExecResult, ToolExecutorBuildInput, ToolExecutorImpl, ToolProvider,
    ToolServices, WIP_REF_PREFIX, WIP_TARBALL_PREFIX, cancel_open_tool_calls, check_daemon,
    cleanup_orphan_sandboxes, collect_project_secrets, sync_open_pull_requests,
};
use berry_worker::{
    CLEANUP_ATTEMPTS_JOB, DeadLetterHook, GIT_SYNC_PR_JOB, JobContext, JobHandler, JobRecord,
    WorkerRegistry, default_periodic_schedules,
};
use berry_workflow::{
    NODE_EXEC_ACTIVE_STATUSES, WorkflowNodeRunnerConfig, WorkflowTaskExecutionStarter,
    WorkflowToolProvider, WorkflowTurnHooks, enqueue_tick, ensure_playbook_events_registered,
    finish_execution_by_turn, get_execution_opt, get_run_opt, increment_run_spend_for_turn,
    pop_pending_steering_notes_for_turn, recompute_run_and_task_status, register_workflow_handlers,
    resolve_active_node_context,
};
use chrono::{DateTime, Utc};
use serde_json::Value;
use sqlx::PgConnection;
use uuid::Uuid;

/// Тип задачи периодического догона проекций (`workspace_activity` и `coo_metrics`).
pub const PROJECTION_CATCH_UP_JOB: &str = "projection.catch_up";
/// Тип задачи пересборки проекций (всех или указанной в `payload.projection`).
pub const PROJECTION_REBUILD_JOB: &str = "projection.rebuild";
/// Тип задачи применения политики удержания журнала событий.
pub const EVENT_LOG_RETENTION_JOB: &str = "event_log.apply_retention";
/// Тип задачи 3-фазной уборки осиротевших песочниц и зависших ходов.
pub const SANDBOX_CLEANUP_JOB: &str = "sandbox.cleanup";
/// Тип задачи периодической проверки доступности Docker-демона песочницы.
pub const SANDBOX_DAEMON_CHECK_JOB: &str = "sandbox.daemon_check";

/// Срок хранения записей `login_attempts` (сутки).
const LOGIN_ATTEMPTS_RETENTION_DAYS: i64 = 30;
/// Максимальное число открытых PR, синхронизируемых за один проход `git.sync_pr_status`.
const GIT_SYNC_PR_BATCH_LIMIT: i64 = 50;

/// Возвращает полный список активных проекций журнала событий (`workspace_activity`, `coo_metrics`).
pub fn registered_projections() -> Vec<Arc<dyn Projection>> {
    vec![
        Arc::new(WorkspaceActivityProjection),
        Arc::new(CooMetricsProjection),
    ]
}

/// Строит кольцо мастер-ключей для рантайма воркера/хуков.
///
/// Если ключи заданы в окружении, строго валидирует их (ошибка при неверном формате).
/// В production отсутствие ключей завершается ошибкой; в `development`/`test` без
/// настроенных ключей создаётся эфемерное кольцо в памяти с предупреждением в лог.
pub fn resolve_keyring_for_runtime(settings: &Settings) -> Result<Arc<CryptoKeyring>> {
    if settings.master_key.is_some() || settings.master_keys.is_some() || settings.is_production() {
        return Ok(Arc::new(settings.keyring()?));
    }
    tracing::warn!(
        "BERRY_MASTER_KEY / BERRY_MASTER_KEYS не заданы в не-production режиме; \
         используется эфемерный ключ (расшифровка ранее сохранённых секретов будет недоступна)"
    );
    let ephemeral = CryptoKeyring::generate_key_b64();
    Ok(Arc::new(CryptoKeyring::from_raw(None, Some(&ephemeral))?))
}

/// Реализация `berry_tools::SubagentSpawner`, запускающая изолированного саб-агента через `berry_agent::run_subagent`.
#[derive(Clone)]
pub struct BerrySubagentSpawner {
    config: TurnExecutionConfig,
}

impl BerrySubagentSpawner {
    /// Создаёт спавнер саб-агентов поверх конфигурации исполнения хода.
    pub fn new(config: TurnExecutionConfig) -> Self {
        Self { config }
    }
}

#[async_trait]
impl SubagentSpawner for BerrySubagentSpawner {
    async fn spawn(
        &self,
        ctx: &ToolExecContext,
        task: String,
        allowed_tools: Option<Vec<String>>,
    ) -> Result<ToolExecResult> {
        let outcome = run_subagent(
            &self.config,
            SubagentRequest {
                workspace_id: ctx.workspace_id,
                project_id: ctx.project_id,
                parent_session_id: ctx.session_id,
                parent_turn_id: ctx.turn_id,
                parent_tool_call_id: ctx.tool_call_id,
                task,
                allowed_tools,
                deadline: ctx.deadline,
                parent_cancel: ctx.cancel.clone(),
            },
        )
        .await?;

        let mut res = if outcome.is_error {
            ToolExecResult::error(
                outcome
                    .error_code
                    .unwrap_or_else(|| "subagent_failed".to_string()),
                outcome.content,
            )
        } else {
            ToolExecResult::ok(outcome.content)
        };
        if let Some(subagent_session_id) = outcome.subagent_session_id {
            res = res.with_subagent_session_id(subagent_session_id);
        }
        Ok(res)
    }
}

/// Полная композиционная реализация `berry_agent::TurnRuntimeHooks`, объединяющая
/// `berry-identity`, `berry-tools`, `berry-office`, `berry-workflow` и `berry-coo`.
#[derive(Clone)]
pub struct BerryRuntimeHooks {
    db: Database,
    settings: Arc<Settings>,
    keyring: Arc<CryptoKeyring>,
    recipients: Arc<dyn RecipientResolver>,
    workflow_turn_hooks: Arc<WorkflowTurnHooks>,
    approval_backend: Arc<OfficeApprovalBackend>,
    task_git_hook: Arc<dyn TaskGitHook>,
    host_git: Arc<HostGitService>,
    docker: Arc<DockerCli>,
    tool_providers: Vec<Arc<dyn ToolProvider>>,
}

impl BerryRuntimeHooks {
    /// Собирает и связывает все доменные зависимости для исполнения ходов и узлов DAG.
    pub fn new(db: Database, settings: Arc<Settings>, keyring: Arc<CryptoKeyring>) -> Result<Self> {
        ensure_profile_events_registered();
        ensure_playbook_events_registered();

        let recipients: Arc<dyn RecipientResolver> = Arc::new(IdentityRecipientResolver);
        let surface_authorizer: Arc<dyn SurfaceAuthorizer> =
            Arc::new(IdentitySurfaceAuthorizer::new(db.pool().clone()));
        let task_starter: Arc<dyn TaskExecutionStarter> = Arc::new(
            WorkflowTaskExecutionStarter::new(Arc::clone(&settings), Some(Arc::clone(&recipients))),
        );
        let workflow_turn_hooks = Arc::new(WorkflowTurnHooks::new(Some(Arc::clone(&recipients))));
        let approval_backend = Arc::new(OfficeApprovalBackend::new(
            Arc::clone(&settings),
            Some(Arc::clone(&recipients)),
            Some(Arc::clone(&workflow_turn_hooks) as Arc<dyn TurnWaitingHumanHooks>),
        ));
        let task_git_hook: Arc<dyn TaskGitHook> = Arc::new(OfficeTaskGitHook);
        let host_git = Arc::new(HostGitService::from_settings(
            &settings,
            Some(db.pool().clone()),
        ));
        let docker = Arc::new(DockerCli::from_settings(&settings)?);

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

        Ok(Self {
            db,
            settings,
            keyring,
            recipients,
            workflow_turn_hooks,
            approval_backend,
            task_git_hook,
            host_git,
            docker,
            tool_providers,
        })
    }

    /// Возвращает общий резолвер получателей уведомлений на базе `berry-identity`.
    pub fn recipients(&self) -> Arc<dyn RecipientResolver> {
        Arc::clone(&self.recipients)
    }

    /// Возвращает хостовый git-сервис bare-зеркал.
    pub fn host_git(&self) -> Arc<HostGitService> {
        Arc::clone(&self.host_git)
    }

    /// Возвращает обёртку Docker CLI песочницы.
    pub fn docker(&self) -> Arc<DockerCli> {
        Arc::clone(&self.docker)
    }
}

#[async_trait]
impl TurnRuntimeHooks for BerryRuntimeHooks {
    async fn resolve_role_context(
        &self,
        conn: &mut PgConnection,
        agent_session: &AgentSession,
    ) -> Result<RoleContext> {
        let active_node = resolve_active_node_context(conn, agent_session).await?;
        let secrets = collect_project_secrets(conn, agent_session.project_id, &self.keyring)
            .await
            .unwrap_or_default();

        let options = RoleContextBuildOptions {
            in_workflow_run: active_node.in_workflow_run,
            node_execution_id: active_node
                .node_execution_id
                .or(agent_session.node_execution_id),
            graph_context: active_node.graph_context,
            allowed_outcomes: active_node.allowed_outcomes,
            output_schema: active_node.output_schema,
            secrets,
            workspace_dir: None,
        };

        build_role_context(conn, agent_session, &self.settings, options).await
    }

    fn role_aliases(&self, role_key: Option<&str>) -> (Option<String>, Vec<String>) {
        role_aliases_for_chain(role_key)
    }

    async fn pop_steering_notes(
        &self,
        conn: &mut PgConnection,
        turn_id: Uuid,
    ) -> Result<Vec<String>> {
        pop_pending_steering_notes_for_turn(conn, turn_id).await
    }

    async fn on_usage_recorded(
        &self,
        conn: &mut PgConnection,
        _agent_session: &AgentSession,
        turn: Option<&AgentTurn>,
        usage: &AgentUsage,
    ) -> Result<()> {
        let Some(turn_row) = turn else {
            return Ok(());
        };
        let tokens = i64::from(usage.input_tokens.max(0)) + i64::from(usage.output_tokens.max(0));
        let cost_usd = if usage.currency.as_deref().is_none_or(|c| c == "USD") {
            usage.cost
        } else {
            None
        };
        increment_run_spend_for_turn(conn, turn_row.id, cost_usd, tokens).await
    }

    async fn on_turn_waiting_human(
        &self,
        conn: &mut PgConnection,
        agent_session: &AgentSession,
        turn: &AgentTurn,
        trigger: &SuspendTrigger,
    ) -> Result<WaitingHumanRecord> {
        match trigger.kind.as_str() {
            "tool_call" => {
                let approval_id = self
                    .approval_backend
                    .request_tool_approval(
                        conn,
                        ToolApprovalRequest {
                            workspace_id: agent_session.workspace_id,
                            session_id: agent_session.id,
                            turn_id: turn.id,
                            tool_call_id: trigger.tool_call_id,
                            tool_name: trigger.tool_name.clone(),
                            arguments: trigger.payload.clone(),
                            deadline: None,
                        },
                    )
                    .await?;
                Ok(WaitingHumanRecord {
                    approval_id: Some(approval_id),
                    question_id: None,
                })
            }
            "question" => {
                let question = trigger
                    .payload
                    .get("question")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_string();
                let context = trigger
                    .payload
                    .get("context")
                    .and_then(Value::as_str)
                    .map(str::to_string);
                let question_id = self
                    .approval_backend
                    .create_question_for_turn(
                        conn,
                        agent_session.workspace_id,
                        agent_session.id,
                        turn.id,
                        &question,
                        context,
                        None,
                    )
                    .await?;
                Ok(WaitingHumanRecord {
                    approval_id: None,
                    question_id: Some(question_id),
                })
            }
            "task_acceptance" => {
                let summary = trigger
                    .payload
                    .get("summary")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_string();
                let approval_id = self
                    .approval_backend
                    .create_acceptance_approval(
                        conn,
                        agent_session.workspace_id,
                        agent_session.id,
                        turn.id,
                        &summary,
                        None,
                    )
                    .await?;
                Ok(WaitingHumanRecord {
                    approval_id: Some(approval_id),
                    question_id: None,
                })
            }
            _ => {
                self.workflow_turn_hooks
                    .mark_waiting_human(conn, turn.id)
                    .await?;
                Ok(WaitingHumanRecord::default())
            }
        }
    }

    async fn on_turn_resumed(&self, conn: &mut PgConnection, turn_id: Uuid) -> Result<()> {
        self.workflow_turn_hooks.mark_resumed(conn, turn_id).await
    }

    async fn on_turn_finished(
        &self,
        conn: &mut PgConnection,
        agent_session: &AgentSession,
        turn: &AgentTurn,
        final_status: &str,
    ) -> Result<()> {
        // 1. Завершаем асинхронный `CooAnalysis`, если этот ход относился к ретроспективе COO.
        let _ = finalize_analysis_by_turn(
            conn,
            turn.id,
            final_status == TURN_SUCCEEDED,
            turn.error_code.as_deref(),
            None,
        )
        .await?;

        // 2. Если ролевая сессия принадлежит `NodeExecution` DAG (в том числе после `agent.resume_turn`),
        // закрываем исполнение узла и ставим `execution.tick` для продвижения графа.
        let exec_id_opt = match agent_session.node_execution_id {
            Some(id) => Some(id),
            None => {
                sqlx::query_scalar::<_, Uuid>(
                    "SELECT id FROM node_executions \
                 WHERE turn_id = $1 AND status = ANY($2) \
                 LIMIT 1",
                )
                .bind(turn.id)
                .bind(NODE_EXEC_ACTIVE_STATUSES)
                .fetch_optional(&mut *conn)
                .await?
            }
        };

        if let Some(exec_id) = exec_id_opt
            && let Some(exec) = get_execution_opt(conn, exec_id).await?
            && exec.status.is_active()
            && let Some(run) = get_run_opt(conn, exec.run_id).await?
        {
            let finished = finish_execution_by_turn(conn, &run, exec.id).await?;
            if finished.status.is_final() {
                let updated_run =
                    recompute_run_and_task_status(conn, Some(self.recipients.as_ref()), run.id)
                        .await?;
                if updated_run.status.is_active() {
                    let _ = enqueue_tick(
                        conn,
                        updated_run.workspace_id,
                        updated_run.id,
                        updated_run.task_id,
                    )
                    .await?;
                }
            }
        }

        Ok(())
    }

    async fn on_turn_cancelled_cleanup(
        &self,
        conn: &mut PgConnection,
        workspace_id: Uuid,
        session_id: Uuid,
        turn_id: Uuid,
        now: DateTime<Utc>,
    ) -> Result<()> {
        if let Some(session) = get_session_by_id(conn, session_id).await? {
            let _ =
                cancel_open_tool_calls(conn, workspace_id, session.project_id, session_id, turn_id)
                    .await?;
            let _ = cancel_pending_turn_approvals(conn, workspace_id, turn_id, Some(now)).await?;
            let _ = cancel_pending_turn_questions(conn, turn_id).await?;
            return Ok(());
        }
        default_cancel_turn_artifacts(conn, turn_id, now).await
    }

    async fn cleanup_wip_snapshot(&self, project_id: Uuid, wip_ref: &str) -> Result<()> {
        if wip_ref.starts_with(WIP_TARBALL_PREFIX) {
            berry_tools::sandbox::git_mirror::delete_wip_tarball(
                self.host_git.sandbox_root(),
                wip_ref,
            );
            return Ok(());
        }
        if wip_ref.starts_with(WIP_REF_PREFIX) {
            let mirror = self.host_git.mirror_path(project_id);
            self.host_git
                .delete_wip_ref(&mirror, wip_ref, Some(project_id))
                .await?;
        }
        Ok(())
    }

    async fn build_tool_executor(
        &self,
        req: TurnExecutorBuildRequest,
    ) -> Result<Option<Arc<dyn TurnToolExecutor>>> {
        let (task_id, step_id) = {
            let mut conn = self.db.pool().acquire().await?;
            get_session_by_id(&mut conn, req.session_id)
                .await?
                .map(|s| (s.task_id, s.step_id))
                .unwrap_or((None, None))
        };

        let sandbox = Arc::new(SandboxManagerImpl::new(
            self.db.pool().clone(),
            Arc::clone(&self.settings),
            Arc::clone(&self.keyring),
            Arc::clone(&self.docker),
            Arc::clone(&self.host_git),
        ));
        let git = Arc::new(GitToolService::new(
            self.db.pool().clone(),
            Arc::clone(&self.settings),
            Arc::clone(&self.keyring),
            Arc::clone(&self.host_git),
        ));
        let mcp = Arc::new(McpToolService::new(
            self.db.pool().clone(),
            Arc::clone(&self.settings),
            Arc::clone(&self.keyring),
            Arc::clone(&self.docker),
        ));
        let subagent: Option<Arc<dyn SubagentSpawner>> = if req.is_subagent {
            None
        } else {
            let child_cfg = TurnExecutionConfig::new(
                self.db.clone(),
                Arc::clone(&self.settings),
                Arc::clone(&self.keyring),
                Arc::new(self.clone()),
            );
            Some(Arc::new(BerrySubagentSpawner::new(child_cfg)))
        };

        let services = Arc::new(ToolServices {
            sandbox: Some(sandbox),
            git: Some(git),
            mcp: Some(mcp),
            subagent,
            task_git_hook: Some(Arc::clone(&self.task_git_hook)),
        });

        let executor = ToolExecutorImpl::build(ToolExecutorBuildInput {
            pool: self.db.pool().clone(),
            settings: Arc::clone(&self.settings),
            keyring: Arc::clone(&self.keyring),
            docker: Arc::clone(&self.docker),
            workspace_id: req.workspace_id,
            project_id: req.project_id,
            session_id: req.session_id,
            turn_id: req.turn_id,
            role_context: req.role_context,
            task_id,
            step_id,
            deadline: req.deadline,
            is_subagent: req.is_subagent,
            allowed_tools: req.allowed_tools,
            providers: self.tool_providers.clone(),
            services,
            approval_backend: Some(Arc::clone(&self.approval_backend) as Arc<dyn ApprovalBackend>),
        })
        .await?;

        Ok(Some(Arc::new(executor)))
    }
}

// --- Обработчики фоновых задач и dead-letter хуки композиционного корня ---

/// Полный dead-letter хук ходов (`agent.run_turn` / `agent.resume_turn`):
/// вызывает `TurnDeadLetterHook`, отменяет открытые вызовы/подтверждения/вопросы
/// и закрывает связанный `CooAnalysis` с кодом `dead_letter`.
#[derive(Debug, Default, Clone, Copy)]
pub struct BerryTurnDeadLetterHook;

#[async_trait]
impl DeadLetterHook for BerryTurnDeadLetterHook {
    async fn on_dead_letter(&self, conn: &mut PgConnection, job: &JobRecord) -> Result<()> {
        let Some(turn_id) = job.payload_turn_id() else {
            return Ok(());
        };
        let Some(turn) = get_turn_opt(conn, turn_id).await? else {
            return Ok(());
        };
        if FINAL_TURN_STATUSES.contains(&turn.status.as_str()) {
            return Ok(());
        }

        TurnDeadLetterHook.on_dead_letter(conn, job).await?;

        let now = Utc::now();
        if let Some(session) = get_session_by_id(conn, turn.session_id).await? {
            let _ = cancel_open_tool_calls(
                conn,
                session.workspace_id,
                session.project_id,
                session.id,
                turn.id,
            )
            .await?;
            let _ = cancel_pending_turn_approvals(conn, session.workspace_id, turn.id, Some(now))
                .await?;
            let _ = cancel_pending_turn_questions(conn, turn.id).await?;
        }
        let _ =
            finalize_analysis_by_turn(conn, turn.id, false, Some("dead_letter"), Some(now)).await?;
        Ok(())
    }
}

/// Обработчик `projection.catch_up`: догоняет журнал всеми проекциями (`workspace_activity`, `coo_metrics`).
#[derive(Debug, Default, Clone, Copy)]
pub struct ProjectionCatchUpHandler;

#[async_trait]
impl JobHandler for ProjectionCatchUpHandler {
    async fn handle(&self, ctx: JobContext) -> Result<()> {
        let engine = ProjectionEngine::new(ctx.db);
        for projection in registered_projections() {
            let applied = engine.catch_up(projection.as_ref(), None).await?;
            tracing::info!(
                projection = projection.name(),
                applied,
                "projection.caught_up"
            );
        }
        Ok(())
    }
}

/// Обработчик `projection.rebuild`: пересобирает все проекции либо одну по `payload.projection`.
#[derive(Debug, Default, Clone, Copy)]
pub struct ProjectionRebuildHandler;

#[async_trait]
impl JobHandler for ProjectionRebuildHandler {
    async fn handle(&self, ctx: JobContext) -> Result<()> {
        let target_name = ctx
            .job
            .payload
            .get("projection")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty());
        let use_snapshot = ctx
            .job
            .payload
            .get("use_snapshot")
            .and_then(Value::as_bool)
            .unwrap_or(true);

        let engine = ProjectionEngine::new(ctx.db);
        for projection in registered_projections() {
            if let Some(expected) = target_name
                && projection.name() != expected
            {
                continue;
            }
            let applied = engine
                .rebuild(projection.as_ref(), use_snapshot, None)
                .await?;
            tracing::info!(
                projection = projection.name(),
                use_snapshot,
                applied,
                "projection.rebuilt_by_job"
            );
        }
        Ok(())
    }
}

/// Обработчик `events.ensure_partitions`: заранее создаёт месячные партиции `events` на 3 месяца вперёд.
#[derive(Debug, Default, Clone, Copy)]
pub struct EnsurePartitionsHandler;

#[async_trait]
impl JobHandler for EnsurePartitionsHandler {
    async fn handle(&self, ctx: JobContext) -> Result<()> {
        let mut tx = ctx.db.pool().begin().await?;
        let created = ensure_event_partitions(&mut tx, None, 0, 3).await?;
        tx.commit().await?;
        tracing::info!(
            created_count = created.len(),
            "event_log.ensure_partitions_job"
        );
        Ok(())
    }
}

/// Обработчик `event_log.apply_retention`: снимает снапшоты обеих проекций и отсоединяет истёкшие партиции.
#[derive(Debug, Default, Clone, Copy)]
pub struct ApplyRetentionHandler;

#[async_trait]
impl JobHandler for ApplyRetentionHandler {
    async fn handle(&self, ctx: JobContext) -> Result<()> {
        let projections = registered_projections();
        let result = apply_retention(&ctx.db, &ctx.settings, &projections).await?;
        tracing::info!(
            deleted = result.deleted,
            detached_partitions = result.detached_partitions.len(),
            protected_by_projections = result.protected_by_projections,
            idempotency_deleted = result.idempotency_deleted,
            "event_log.retention_job"
        );
        Ok(())
    }
}

/// Обработчик `identity.cleanup_attempts`: очищает устаревшие записи попыток входа.
#[derive(Debug, Default, Clone, Copy)]
pub struct CleanupAttemptsHandler;

#[async_trait]
impl JobHandler for CleanupAttemptsHandler {
    async fn handle(&self, ctx: JobContext) -> Result<()> {
        let deleted =
            cleanup_old_login_attempts(ctx.db.pool(), LOGIN_ATTEMPTS_RETENTION_DAYS).await?;
        tracing::info!(deleted, "identity.cleanup_attempts_job");
        Ok(())
    }
}

/// Обработчик `git.sync_pr_status`: синхронизирует статусы открытых pull request'ов и CI вне БД tx.
#[derive(Clone)]
pub struct GitSyncPrStatusHandler {
    keyring: Arc<CryptoKeyring>,
}

impl GitSyncPrStatusHandler {
    /// Создаёт обработчик синхронизации PR с кольцом ключей расшифровки токенов.
    pub fn new(keyring: Arc<CryptoKeyring>) -> Self {
        Self { keyring }
    }
}

#[async_trait]
impl JobHandler for GitSyncPrStatusHandler {
    async fn handle(&self, ctx: JobContext) -> Result<()> {
        let summary = sync_open_pull_requests(
            ctx.db.pool(),
            &ctx.settings,
            &self.keyring,
            GIT_SYNC_PR_BATCH_LIMIT,
        )
        .await?;
        tracing::info!(
            checked = summary.checked,
            updated = summary.updated,
            failed = summary.failed,
            "git.sync_pr_status_finished"
        );
        Ok(())
    }
}

/// Обработчик `sandbox.cleanup`: убирает осиротевшие песочницы/контейнеры, восстанавливает
/// зависшие ходы с истёкшим lease и отменяет открытые вызовы/подтверждения завершённых ходов.
#[derive(Clone)]
pub struct SandboxCleanupHandler {
    docker: Arc<DockerCli>,
    hooks: Arc<dyn TurnRuntimeHooks>,
}

impl SandboxCleanupHandler {
    /// Создаёт обработчик очистки песочниц.
    pub fn new(docker: Arc<DockerCli>, hooks: Arc<dyn TurnRuntimeHooks>) -> Self {
        Self { docker, hooks }
    }
}

#[async_trait]
impl JobHandler for SandboxCleanupHandler {
    async fn handle(&self, ctx: JobContext) -> Result<()> {
        let moment = Utc::now();
        let cleanup = cleanup_orphan_sandboxes(
            ctx.db.pool(),
            Some(self.docker.as_ref()),
            &ctx.settings,
            Some(moment),
        )
        .await?;

        let (recovered_turns, wip_cleanups, cancelled) = {
            let mut tx = ctx.db.pool().begin().await?;
            let (recovered, wips) =
                recover_expired_turns(&mut tx, self.hooks.as_ref(), Some(moment)).await?;
            let cancelled = cancel_lost_turn_calls(&mut tx, moment).await?;
            tx.commit().await?;
            (recovered, wips, cancelled)
        };

        for (project_id, wip_ref) in wip_cleanups {
            if let Err(err) = self.hooks.cleanup_wip_snapshot(project_id, &wip_ref).await {
                tracing::warn!(
                    project_id = %project_id,
                    error = %redact_str(&err.to_string()),
                    "sandbox.cleanup_wip_failed"
                );
            }
        }

        tracing::info!(
            runs_stopped = cleanup.runs_stopped,
            containers_removed = cleanup.containers_removed,
            networks_removed = cleanup.networks_removed,
            volumes_removed = cleanup.volumes_removed,
            workspaces_removed = cleanup.workspaces_removed,
            recovered_turns,
            cancelled,
            "sandbox.cleanup_job"
        );
        Ok(())
    }
}

async fn cancel_lost_turn_calls(conn: &mut PgConnection, now: DateTime<Utc>) -> Result<u64> {
    let lost_turns: Vec<(Uuid, Uuid, Uuid, Uuid)> = sqlx::query_as(
        "SELECT DISTINCT t.id, t.session_id, s.workspace_id, s.project_id \
         FROM agent_turns t \
         JOIN agent_sessions s ON s.id = t.session_id \
         WHERE t.id IN ( \
             SELECT tc.turn_id \
             FROM agent_tool_calls tc \
             JOIN agent_turns tt ON tt.id = tc.turn_id \
             WHERE tc.status IN ($1, $2) \
               AND tt.status NOT IN ($3, $4) \
             UNION \
             SELECT a.turn_id \
             FROM approvals a \
             JOIN agent_turns tt ON tt.id = a.turn_id \
             WHERE a.status = $5 \
               AND tt.status NOT IN ($3, $4) \
             UNION \
             SELECT sr.turn_id \
             FROM sandbox_runs sr \
             WHERE sr.reason = $6 \
               AND sr.finished_at >= $7 \
         )",
    )
    .bind(TOOL_CALL_PENDING_APPROVAL)
    .bind(TOOL_CALL_RUNNING)
    .bind(TURN_RUNNING)
    .bind(TURN_WAITING_HUMAN)
    .bind(APPROVAL_PENDING)
    .bind(REASON_ORPHANED)
    .bind(now)
    .fetch_all(&mut *conn)
    .await?;

    let mut cancelled = 0u64;
    for (turn_id, session_id, workspace_id, project_id) in lost_turns {
        let tc =
            cancel_open_tool_calls(conn, workspace_id, project_id, session_id, turn_id).await?;
        let ap = cancel_pending_turn_approvals(conn, workspace_id, turn_id, Some(now)).await?;
        let qs = cancel_pending_turn_questions(conn, turn_id).await?;
        cancelled = cancelled
            .saturating_add(tc as u64)
            .saturating_add(ap)
            .saturating_add(qs);
    }
    Ok(cancelled)
}

/// Обработчик `sandbox.daemon_check`: периодически проверяет Docker-демон и обновляет метрики Prometheus.
#[derive(Debug, Default, Clone, Copy)]
pub struct SandboxDaemonCheckHandler;

#[async_trait]
impl JobHandler for SandboxDaemonCheckHandler {
    async fn handle(&self, ctx: JobContext) -> Result<()> {
        let _ = check_daemon(&ctx.settings).await;
        Ok(())
    }
}

/// Собирает полный `WorkerRegistry` со всеми 24 обработчиками фоновых задач,
/// dead-letter хуками и 12 периодическими расписаниями `berry`.
pub fn build_worker_registry(db: Database, settings: Arc<Settings>) -> Result<WorkerRegistry> {
    let keyring = resolve_keyring_for_runtime(&settings)?;
    let hooks = Arc::new(BerryRuntimeHooks::new(
        db.clone(),
        Arc::clone(&settings),
        Arc::clone(&keyring),
    )?);
    let hooks_dyn: Arc<dyn TurnRuntimeHooks> = Arc::clone(&hooks) as Arc<dyn TurnRuntimeHooks>;

    let mut registry = WorkerRegistry::new();

    // 1. Встроенные системные задачи (`noop`, `jobs.cleanup`, `worker.migration_check`).
    registry.register_builtin_handlers();

    // 2. Агентный рантайм (`agent.run_turn`, `agent.resume_turn`, `agent.cleanup_stream` + DLQ).
    let run_turn_handler = Arc::new(RunTurnJobHandler::new(
        Arc::clone(&keyring),
        Arc::clone(&hooks_dyn),
    ));
    let turn_dlq = Arc::new(BerryTurnDeadLetterHook);
    registry
        .register_handler(
            RUN_TURN_JOB,
            Arc::clone(&run_turn_handler) as Arc<dyn JobHandler>,
        )
        .register_handler(RESUME_TURN_JOB, run_turn_handler)
        .register_handler_typed(CLEANUP_STREAM_JOB, StreamCleanupHandler)
        .register_dead_letter_hook(
            RUN_TURN_JOB,
            Arc::clone(&turn_dlq) as Arc<dyn DeadLetterHook>,
        )
        .register_dead_letter_hook(RESUME_TURN_JOB, turn_dlq);

    // 3. Проекции и жизненный цикл журнала событий.
    registry
        .register_handler_typed(PROJECTION_CATCH_UP_JOB, ProjectionCatchUpHandler)
        .register_handler_typed(PROJECTION_REBUILD_JOB, ProjectionRebuildHandler)
        .register_handler_typed(ENSURE_PARTITIONS_JOB, EnsurePartitionsHandler)
        .register_handler_typed(EVENT_LOG_RETENTION_JOB, ApplyRetentionHandler);

    // 4. Identity, Git PR sync и песочница.
    registry
        .register_handler_typed(CLEANUP_ATTEMPTS_JOB, CleanupAttemptsHandler)
        .register_handler_typed(
            GIT_SYNC_PR_JOB,
            GitSyncPrStatusHandler::new(Arc::clone(&keyring)),
        )
        .register_handler_typed(
            SANDBOX_CLEANUP_JOB,
            SandboxCleanupHandler::new(hooks.docker(), Arc::clone(&hooks_dyn)),
        )
        .register_handler_typed(SANDBOX_DAEMON_CHECK_JOB, SandboxDaemonCheckHandler);

    // 5. Единый DAG-движок Workflow (`execution.*` + legacy `workflow.*` + `WorkflowNodeDeadLetterHook`).
    let workflow_cfg = WorkflowNodeRunnerConfig::new(
        db,
        Arc::clone(&settings),
        Arc::clone(&keyring),
        Arc::clone(&hooks_dyn),
        Some(hooks.recipients()),
    )
    .with_git_service(hooks.host_git());
    register_workflow_handlers(&mut registry, workflow_cfg);

    // 6. Engineering Ops / COO (`coo.analyze`, `coo.analyze_project`).
    register_coo_handlers(&mut registry, Some(hooks_dyn));

    // 7. Все 12 периодических расписаний (`periodic_schedules`).
    registry.register_periodic_many(default_periodic_schedules(&settings));

    Ok(registry)
}

#[cfg(test)]
mod tests {
    use berry_coo::{COO_ANALYZE_JOB, COO_ANALYZE_PROJECT_JOB};
    use berry_worker::{JOBS_CLEANUP_JOB, MIGRATION_CHECK_JOB, NOOP_JOB};
    use berry_workflow::{
        EXECUTION_CANCEL_JOB, EXECUTION_RECOVER_JOB, EXECUTION_RUN_NODE_JOB, EXECUTION_TICK_JOB,
        LEGACY_WORKFLOW_ADVANCE_JOB, LEGACY_WORKFLOW_CANCEL_JOB, LEGACY_WORKFLOW_NODE_JOB,
        LEGACY_WORKFLOW_RECOVER_JOB,
    };
    use sqlx::postgres::PgPoolOptions;

    use super::*;

    fn lazy_db() -> Database {
        let pool = PgPoolOptions::new()
            .connect_lazy("postgres://berry:berry@127.0.0.1:5433/berry")
            .expect("lazy pool creation must not perform I/O");
        Database::from_pool(pool, "postgres://berry:berry@127.0.0.1:5433/berry")
    }

    #[tokio::test]
    async fn build_worker_registry_registers_all_job_types_dlq_hooks_and_periodic_schedules() {
        let key = CryptoKeyring::generate_key_b64();
        let settings = Arc::new(Settings {
            master_key: Some(key),
            ..Settings::default()
        });
        let registry = build_worker_registry(lazy_db(), Arc::clone(&settings))
            .expect("build_worker_registry must succeed");

        let expected_handlers = [
            NOOP_JOB,
            JOBS_CLEANUP_JOB,
            MIGRATION_CHECK_JOB,
            RUN_TURN_JOB,
            RESUME_TURN_JOB,
            CLEANUP_STREAM_JOB,
            PROJECTION_CATCH_UP_JOB,
            PROJECTION_REBUILD_JOB,
            ENSURE_PARTITIONS_JOB,
            EVENT_LOG_RETENTION_JOB,
            CLEANUP_ATTEMPTS_JOB,
            GIT_SYNC_PR_JOB,
            SANDBOX_CLEANUP_JOB,
            SANDBOX_DAEMON_CHECK_JOB,
            EXECUTION_TICK_JOB,
            LEGACY_WORKFLOW_ADVANCE_JOB,
            EXECUTION_RUN_NODE_JOB,
            LEGACY_WORKFLOW_NODE_JOB,
            EXECUTION_CANCEL_JOB,
            LEGACY_WORKFLOW_CANCEL_JOB,
            EXECUTION_RECOVER_JOB,
            LEGACY_WORKFLOW_RECOVER_JOB,
            COO_ANALYZE_JOB,
            COO_ANALYZE_PROJECT_JOB,
        ];

        assert_eq!(expected_handlers.len(), 24);
        assert_eq!(registry.handler_types().len(), expected_handlers.len());
        for job_type in expected_handlers {
            assert!(
                registry.has_handler(job_type),
                "Обработчик фоновой задачи не зарегистрирован: {job_type}"
            );
        }

        // Проверяем dead-letter хуки на всех критичных очередях ходов и узлов workflow.
        for dlq_type in [
            RUN_TURN_JOB,
            RESUME_TURN_JOB,
            EXECUTION_RUN_NODE_JOB,
            LEGACY_WORKFLOW_NODE_JOB,
        ] {
            assert!(
                registry.get_dead_letter_hook(dlq_type).is_some(),
                "Dead-letter хук не зарегистрирован для {dlq_type}"
            );
        }

        // Все 12 периодических расписаний обязаны иметь зарегистрированный обработчик.
        let schedules = registry.periodic_schedules();
        assert_eq!(schedules.len(), 12);
        for spec in schedules {
            assert!(
                registry.has_handler(&spec.job_type),
                "Периодическая задача {} не имеет обработчика",
                spec.job_type
            );
        }
    }

    #[test]
    fn registered_projections_include_workspace_activity_and_coo_metrics() {
        let names: Vec<String> = registered_projections()
            .into_iter()
            .map(|p| p.name().to_string())
            .collect();
        assert_eq!(names, vec!["workspace_activity", "coo_metrics"]);
    }
}
