//! Исполнение хода агента: атомарный захват, `LISTEN turn_cancel`, mid-turn compaction,
//! цикл тулзов, 2-фазный durable suspend/resume, восстановление lease и обработчик очереди.

use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};

use async_trait::async_trait;
use berry_core::{CryptoKeyring, Database, Result, Settings};
use berry_events::{PublishInput, publish_event};
use berry_observability::metrics;
use berry_worker::{DeadLetterHook, JobContext, JobHandler, JobRecord};
use chrono::{DateTime, Utc};
use serde_json::{Map, Value, json};
use sqlx::{PgConnection, PgPool, postgres::PgListener};
use tokio_util::sync::CancellationToken;
use uuid::Uuid;

use crate::adapters::{
    AdapterFactory, DefaultAdapterFactory, ModelStreamEvent, StreamControl, TokenUsage,
    call_model_with_fallback,
};
use crate::assignments::resolve_chain;
use crate::context::{
    COLLAPSE_KEEP_RECENT_GROUPS, COLLAPSE_TOOL_RESULT_MIN_CHARS,
    COLLAPSE_TOOL_RESULT_PREVIEW_CHARS, CompactionPlan, Conversation, build_summary_input,
    build_system_prompt, collapse_old_tool_results, compaction_plan, load_conversation,
    needs_compaction, rebuild_conversation, store_summary, summarize_with_fallback,
};
use crate::errors::{
    APPROVAL_TIMEOUT_CODE, COMPACTION_FAILED_CODE, CompactionError, MODEL_NOT_CONFIGURED_CODE,
    ProviderError, TOOL_ITERATION_LIMIT_CODE, TURN_TIMEOUT_CODE, UNEXPECTED_TOOL_CALL_CODE,
    WORKER_INTERRUPTED_CODE,
};
use crate::models::{
    AgentToolCall, AgentTurn, EVENT_TOOL_CALL_STARTED, FINAL_TURN_STATUSES, MESSAGE_ROLE_ASSISTANT,
    MESSAGE_ROLE_USER, ResolvedModel, STREAM_DELTA, STREAM_THINKING_DELTA,
    STREAM_TOOL_CALL_STARTED, STREAM_TURN_CANCELLED, STREAM_TURN_COMPLETED, STREAM_TURN_FAILED,
    STREAM_TURN_STARTED, STREAM_TURN_WAITING_HUMAN, TOOL_CALL_PENDING_APPROVAL, TURN_CANCELLED,
    TURN_FAILED, TURN_QUEUED, TURN_RUNNING, TURN_SUCCEEDED, TURN_WAITING_HUMAN, TurnAttemptRecord,
    USAGE_PURPOSE_TURN,
};
use crate::sessions::{ToolResultRecord, add_message, add_tool_result_message, get_session_by_id};
use crate::stream::{
    DeltaBatcher, append_stream_event, collect_turn_text, tool_call_started_data,
    turn_completed_data,
};
use crate::tool_contract::{
    RoleContext, SuspendTrigger, ToolCallInput, ToolCallOutput, ToolDefinition,
    TurnExecutorBuildRequest, TurnRuntimeHooks, TurnToolExecutor,
};
use crate::transcript::{ContentBlock, serialize_blocks};
use crate::turns::{
    TURN_CANCEL_CHANNEL, TURN_COLUMNS, build_turn_started_event, cancel_turn, complete_turn,
    fail_turn, get_turn_opt, suspend_turn,
};
use crate::usage::{RecordUsageInput, get_turn_usage_totals, record_usage};

/// Порог детектора зацикливания на идентичном падающем вызове тулза подряд.
pub const MAX_IDENTICAL_FAILING_CALLS: usize = 3;
/// Интервал страховочного опроса отмены хода при потере `LISTEN`-соединения.
const CANCEL_FALLBACK_POLL_INTERVAL: Duration = Duration::from_millis(500);
/// Коды ошибок тулза, означающие истечение срока ожидания подтверждения человека.
const APPROVAL_EXPIRED_CODES: &[&str] = &["approval_expired", APPROVAL_TIMEOUT_CODE];

/// Конфигурация зависимостей рантайма ходов агента.
#[derive(Clone)]
pub struct TurnExecutionConfig {
    pub db: Database,
    pub settings: Arc<Settings>,
    pub keyring: Arc<CryptoKeyring>,
    pub hooks: Arc<dyn TurnRuntimeHooks>,
    pub adapter_factory: Arc<dyn AdapterFactory>,
}

impl TurnExecutionConfig {
    /// Создаёт конфигурацию рантайма со стандартной фабрикой адаптеров (`OpenAI` + `Anthropic`).
    pub fn new(
        db: Database,
        settings: Arc<Settings>,
        keyring: Arc<CryptoKeyring>,
        hooks: Arc<dyn TurnRuntimeHooks>,
    ) -> Self {
        Self {
            db,
            settings,
            keyring,
            hooks,
            adapter_factory: Arc::new(DefaultAdapterFactory),
        }
    }
}

/// Запрос исполнения или возобновления одного хода агента.
#[derive(Debug, Clone)]
pub struct ExecuteTurnRequest {
    pub turn_id: Uuid,
    pub job_id: Option<Uuid>,
    pub attempt: i32,
    pub worker_id: Option<String>,
    pub system_prompt_override: Option<String>,
    pub external_cancel: CancellationToken,
}

impl ExecuteTurnRequest {
    /// Создаёт минимальный запрос запуска хода.
    pub fn new(turn_id: Uuid) -> Self {
        Self {
            turn_id,
            job_id: None,
            attempt: 1,
            worker_id: None,
            system_prompt_override: None,
            external_cancel: CancellationToken::new(),
        }
    }
}

/// Куда относится расход вызовов модели (родительский ход или саб-агент).
#[derive(Debug, Clone)]
pub struct UsageTarget {
    pub session_id: Uuid,
    pub turn_id: Option<Uuid>,
    pub purpose: String,
    pub subagent_session_id: Option<Uuid>,
}

/// Внутреннее состояние исполняемого хода.
#[derive(Debug)]
pub struct TurnState {
    pub turn_id: Uuid,
    pub session_id: Option<Uuid>,
    pub workspace_id: Option<Uuid>,
    pub project_id: Option<Uuid>,
    pub text: String,
    pub unsaved_text: String,
    pub unsaved_thinking: String,
    pub unsaved_thinking_signature: Option<String>,
    pub attempts: Vec<TurnAttemptRecord>,
    pub usage: Option<TokenUsage>,
    pub last_input_tokens: Option<i32>,
    pub model: Option<ResolvedModel>,
    pub served_model: Option<String>,
    pub deadline: Option<DateTime<Utc>>,
    pub tool_calls: usize,
    pub iterations: usize,
    pub current_iteration: i32,
    pub prior_active_elapsed_ms: i32,
    pub run_started: Instant,
    pub resumed_from_waiting: bool,
    pub lease_owner: Option<String>,
    pub result: String,
    pub last_failure_sig: Option<(String, String, String)>,
    pub consecutive_failures: usize,
}

impl TurnState {
    /// Создаёт начальное состояние хода.
    pub fn new(turn_id: Uuid) -> Self {
        Self {
            turn_id,
            session_id: None,
            workspace_id: None,
            project_id: None,
            text: String::new(),
            unsaved_text: String::new(),
            unsaved_thinking: String::new(),
            unsaved_thinking_signature: None,
            attempts: Vec::new(),
            usage: None,
            last_input_tokens: None,
            model: None,
            served_model: None,
            deadline: None,
            tool_calls: 0,
            iterations: 0,
            current_iteration: 0,
            prior_active_elapsed_ms: 0,
            run_started: Instant::now(),
            resumed_from_waiting: false,
            lease_owner: None,
            result: TURN_FAILED.to_string(),
            last_failure_sig: None,
            consecutive_failures: 0,
        }
    }

    /// Возвращает накопленное активное время хода в мс (без простоя в `waiting_human`).
    pub fn current_active_ms(&self) -> i32 {
        let delta_ms = self.run_started.elapsed().as_millis().min(i32::MAX as u128) as i32;
        self.prior_active_elapsed_ms.saturating_add(delta_ms)
    }
}

/// Детектор зацикливания: 3 одинаковых подряд падающих одиночных вызова тулза завершают ход лимитом.
pub fn detect_failure_loop(state: &mut TurnState, outcomes: &[ToolCallOutput]) -> bool {
    if outcomes.is_empty() {
        return false;
    }
    if outcomes.iter().all(|o| !o.is_error) {
        state.last_failure_sig = None;
        state.consecutive_failures = 0;
        return false;
    }
    if outcomes.len() == 1 && outcomes[0].is_error {
        let item = &outcomes[0];
        let prefix: String = item.content.chars().take(120).collect();
        let sig = (
            item.name.clone(),
            item.error_code
                .clone()
                .unwrap_or_else(|| "error".to_string()),
            prefix,
        );
        if state.last_failure_sig.as_ref() == Some(&sig) {
            state.consecutive_failures += 1;
        } else {
            state.last_failure_sig = Some(sig);
            state.consecutive_failures = 1;
        }
        return state.consecutive_failures >= MAX_IDENTICAL_FAILING_CALLS;
    }
    state.last_failure_sig = None;
    state.consecutive_failures = 0;
    false
}

/// Исполняет или возобновляет ход агента (`agent.run_turn` и `agent.resume_turn`)
/// и возвращает итоговый статус хода.
pub async fn execute_turn(config: &TurnExecutionConfig, req: ExecuteTurnRequest) -> Result<String> {
    let mut state = TurnState::new(req.turn_id);
    let started = Instant::now();

    let claimed = begin_turn(
        config,
        &mut state,
        req.job_id,
        req.attempt,
        req.worker_id.as_deref(),
    )
    .await?;

    if !claimed {
        record_turn_metric(&state.result, started.elapsed().as_secs_f64());
        return Ok(state.result);
    }

    // Активный бюджет времени: вычитаем уже потраченное активное время до пауз в `waiting_human`.
    let remaining_secs = (config.settings.agent_turn_timeout_seconds
        - f64::from(state.prior_active_elapsed_ms) / 1000.0)
        .max(0.1);
    let remaining_duration = Duration::from_secs_f64(remaining_secs);
    state.deadline =
        Some(Utc::now() + chrono::Duration::milliseconds((remaining_secs * 1000.0) as i64));

    let cancel_triggered = Arc::new(AtomicBool::new(false));
    let turn_cancel = CancellationToken::new();
    let stop_watcher = CancellationToken::new();

    let watcher_handle = tokio::spawn(watch_turn_cancel(
        config.db.pool().clone(),
        req.turn_id,
        turn_cancel.clone(),
        cancel_triggered.clone(),
        stop_watcher.clone(),
    ));

    let run_outcome = tokio::select! {
        biased;
        _ = turn_cancel.cancelled() => RunOutcome::UserCancelled,
        _ = req.external_cancel.cancelled() => RunOutcome::ExternalCancelled,
        res = tokio::time::timeout(
            remaining_duration,
            run_turn_inner(
                config,
                &mut state,
                req.system_prompt_override.as_deref(),
                turn_cancel.clone(),
            ),
        ) => match res {
            Ok(Ok(status)) => RunOutcome::Completed(status),
            Ok(Err(LoopFailure::Provider(err))) => RunOutcome::Failed(err.code.as_str().to_string()),
            Ok(Err(LoopFailure::Compaction(_))) => RunOutcome::Failed(COMPACTION_FAILED_CODE.to_string()),
            Ok(Err(LoopFailure::Internal(err))) => {
                stop_watcher.cancel();
                let _ = watcher_handle.await;
                return Err(err);
            }
            Err(_) => RunOutcome::Failed(TURN_TIMEOUT_CODE.to_string()),
        }
    };

    stop_watcher.cancel();
    let _ = watcher_handle.await;

    state.result = match run_outcome {
        RunOutcome::Completed(status) => status,
        RunOutcome::UserCancelled => finish_turn(config, &mut state, None, true).await?,
        RunOutcome::Failed(code) => finish_turn(config, &mut state, Some(&code), false).await?,
        RunOutcome::ExternalCancelled => {
            if cancel_triggered.load(Ordering::SeqCst) {
                finish_turn(config, &mut state, None, true).await?
            } else {
                // Graceful drain или потеря lease воркера: не помечаем ход пользовательской отменой.
                TURN_RUNNING.to_string()
            }
        }
    };

    let duration_secs = started.elapsed().as_secs_f64();
    record_turn_metric(&state.result, duration_secs);
    tracing::info!(
        turn_id = %req.turn_id,
        result = %state.result,
        attempts = state.attempts.len(),
        tool_calls = state.tool_calls,
        iterations = state.iterations,
        active_elapsed_ms = state.current_active_ms(),
        duration_ms = (duration_secs * 1000.0).round(),
        "agent.turn_finished"
    );

    Ok(state.result)
}

enum RunOutcome {
    Completed(String),
    UserCancelled,
    ExternalCancelled,
    Failed(String),
}

pub(crate) enum LoopFailure {
    Provider(ProviderError),
    Compaction(CompactionError),
    Internal(berry_core::AppError),
}

async fn run_turn_inner(
    config: &TurnExecutionConfig,
    state: &mut TurnState,
    system_prompt_override: Option<&str>,
    cancel: CancellationToken,
) -> std::result::Result<String, LoopFailure> {
    let prepared = prepare_turn(config, state, system_prompt_override)
        .await
        .map_err(LoopFailure::Internal)?;
    let Some((chain, conversation, system_prompt, role_context)) = prepared else {
        return Ok(TURN_FAILED.to_string());
    };
    if chain.is_empty() {
        return finish_turn(config, state, Some(MODEL_NOT_CONFIGURED_CODE), false)
            .await
            .map_err(LoopFailure::Internal);
    }

    let executor = if let (Some(ws), Some(proj), Some(sid)) =
        (state.workspace_id, state.project_id, state.session_id)
    {
        config
            .hooks
            .build_tool_executor(TurnExecutorBuildRequest {
                workspace_id: ws,
                project_id: proj,
                session_id: sid,
                turn_id: state.turn_id,
                role_context,
                deadline: state.deadline,
                is_subagent: false,
                allowed_tools: None,
            })
            .await
            .map_err(LoopFailure::Internal)?
    } else {
        None
    };

    let usage_target = UsageTarget {
        session_id: state.session_id.unwrap_or(state.turn_id),
        turn_id: Some(state.turn_id),
        purpose: USAGE_PURPOSE_TURN.to_string(),
        subagent_session_id: None,
    };

    let loop_res = run_turn_loop(
        config,
        state,
        &chain,
        conversation,
        &system_prompt,
        executor.as_deref(),
        &usage_target,
        config.settings.agent_max_tool_iterations,
        true,
        cancel,
    )
    .await;

    let suspended = matches!(&loop_res, Ok(status) if status == TURN_WAITING_HUMAN);
    if !suspended
        && let Some(exec) = executor.as_deref()
        && let Err(err) = exec.close().await
    {
        tracing::warn!(
            turn_id = %state.turn_id,
            error = %err.code,
            "agent.tool_executor_close_failed"
        );
    }

    loop_res
}

/// Основной многошаговый цикл хода (используется и основным рантаймом, и саб-агентами).
#[allow(clippy::too_many_arguments)]
pub(crate) async fn run_turn_loop(
    config: &TurnExecutionConfig,
    state: &mut TurnState,
    chain: &[ResolvedModel],
    mut conversation: Conversation,
    system_prompt: &str,
    executor: Option<&dyn TurnToolExecutor>,
    usage_target: &UsageTarget,
    max_iterations: usize,
    allow_durable_suspend: bool,
    cancel: CancellationToken,
) -> std::result::Result<String, LoopFailure> {
    let mut tool_iterations = state.current_iteration;

    // При возобновлении из `waiting_human` доигрываем прерванный батч без повтора `0..k-1`.
    if state.resumed_from_waiting {
        state.resumed_from_waiting = false;
        let Some(exec) = executor else {
            return finish_turn(config, state, Some(UNEXPECTED_TOOL_CALL_CODE), false)
                .await
                .map_err(LoopFailure::Internal);
        };
        let existing_calls =
            load_turn_iteration_tool_calls(config.db.pool(), state.turn_id, tool_iterations)
                .await
                .map_err(LoopFailure::Internal)?;

        if !existing_calls.is_empty() {
            let batch = exec
                .resume_batch(
                    existing_calls,
                    tool_iterations,
                    allow_durable_suspend,
                    cancel.clone(),
                )
                .await
                .map_err(LoopFailure::Internal)?;

            state.tool_calls += batch.executed_count;
            if let Some(trigger) = batch.suspended {
                perform_two_phase_suspend(config, state, exec, &trigger, tool_iterations)
                    .await
                    .map_err(LoopFailure::Internal)?;
                return Ok(TURN_WAITING_HUMAN.to_string());
            }
            if batch.cancelled || cancel.is_cancelled() {
                return finish_turn(config, state, None, true)
                    .await
                    .map_err(LoopFailure::Internal);
            }
            if let Some(code) = batch.failure_code {
                let mapped = if APPROVAL_EXPIRED_CODES.contains(&code.as_str()) {
                    APPROVAL_TIMEOUT_CODE
                } else {
                    code.as_str()
                };
                return finish_turn(config, state, Some(mapped), false)
                    .await
                    .map_err(LoopFailure::Internal);
            }
            if detect_failure_loop(state, &batch.outputs) {
                return finish_turn(config, state, Some(TOOL_ITERATION_LIMIT_CODE), false)
                    .await
                    .map_err(LoopFailure::Internal);
            }
            save_tool_results_message(config.db.pool(), state, &batch.outputs)
                .await
                .map_err(LoopFailure::Internal)?;
            conversation = reload_conversation(config.db.pool(), state, system_prompt)
                .await
                .map_err(LoopFailure::Internal)?;
        }
    }

    let tool_defs: Vec<ToolDefinition> = executor.map(|e| e.definitions()).unwrap_or_default();

    loop {
        if cancel.is_cancelled() || is_cancel_flag_set(config.db.pool(), state.turn_id).await {
            return finish_turn(config, state, None, true)
                .await
                .map_err(LoopFailure::Internal);
        }

        // Инжекция live steering-заметок перед следующей итерацией модели.
        conversation = deliver_steering_notes(config, state, conversation, system_prompt)
            .await
            .map_err(LoopFailure::Internal)?;

        // Mid-turn компактизация перед каждой итерацией (Слой 1 $0 + Слой 2 LLM rolling summary).
        conversation = compact_conversation(
            config,
            state,
            chain,
            conversation,
            system_prompt,
            &tool_defs,
            state.last_input_tokens,
        )
        .await?;

        state.iterations += 1;
        let step = run_model_step(
            config,
            state,
            chain,
            &conversation,
            system_prompt,
            &tool_defs,
            usage_target,
            cancel.clone(),
        )
        .await?;

        if step.cancelled {
            return finish_turn(config, state, None, true)
                .await
                .map_err(LoopFailure::Internal);
        }

        if step.tool_calls.is_empty() {
            return finish_turn(config, state, None, false)
                .await
                .map_err(LoopFailure::Internal);
        }

        let Some(exec) = executor else {
            return finish_turn(config, state, Some(UNEXPECTED_TOOL_CALL_CODE), false)
                .await
                .map_err(LoopFailure::Internal);
        };
        if tool_defs.is_empty() {
            return finish_turn(config, state, Some(UNEXPECTED_TOOL_CALL_CODE), false)
                .await
                .map_err(LoopFailure::Internal);
        }

        tool_iterations += 1;
        state.current_iteration = tool_iterations;
        if (tool_iterations as usize) > max_iterations {
            return finish_turn(config, state, Some(TOOL_ITERATION_LIMIT_CODE), false)
                .await
                .map_err(LoopFailure::Internal);
        }

        // Сохраняем структурированное сообщение ассистента ДО исполнения тулзов.
        save_assistant_tool_turn_message(
            config.db.pool(),
            state,
            &step.text,
            &step.thinking,
            step.thinking_signature.as_deref(),
            &step.tool_calls,
        )
        .await
        .map_err(LoopFailure::Internal)?;

        let call_inputs: Vec<ToolCallInput> = step
            .tool_calls
            .into_iter()
            .enumerate()
            .map(|(idx, tc)| ToolCallInput {
                provider_call_id: tc.provider_call_id,
                name: tc.name,
                arguments: tc.arguments,
                iteration: tool_iterations,
                position: (idx + 1) as i32,
                arguments_error: tc.arguments_error,
            })
            .collect();

        let batch = exec
            .execute_batch(
                call_inputs,
                tool_iterations,
                allow_durable_suspend,
                cancel.clone(),
            )
            .await
            .map_err(LoopFailure::Internal)?;

        state.tool_calls += batch.executed_count;
        if let Some(trigger) = batch.suspended {
            perform_two_phase_suspend(config, state, exec, &trigger, tool_iterations)
                .await
                .map_err(LoopFailure::Internal)?;
            return Ok(TURN_WAITING_HUMAN.to_string());
        }
        if batch.cancelled || cancel.is_cancelled() {
            return finish_turn(config, state, None, true)
                .await
                .map_err(LoopFailure::Internal);
        }
        if let Some(code) = batch.failure_code {
            let mapped = if APPROVAL_EXPIRED_CODES.contains(&code.as_str()) {
                APPROVAL_TIMEOUT_CODE
            } else {
                code.as_str()
            };
            return finish_turn(config, state, Some(mapped), false)
                .await
                .map_err(LoopFailure::Internal);
        }
        if let Some(expired_output) = batch.outputs.iter().find(|o| {
            o.error_code
                .as_deref()
                .is_some_and(|c| APPROVAL_EXPIRED_CODES.contains(&c))
        }) {
            let _ = expired_output;
            return finish_turn(config, state, Some(APPROVAL_TIMEOUT_CODE), false)
                .await
                .map_err(LoopFailure::Internal);
        }
        if detect_failure_loop(state, &batch.outputs) {
            return finish_turn(config, state, Some(TOOL_ITERATION_LIMIT_CODE), false)
                .await
                .map_err(LoopFailure::Internal);
        }

        save_tool_results_message(config.db.pool(), state, &batch.outputs)
            .await
            .map_err(LoopFailure::Internal)?;
        conversation = reload_conversation(config.db.pool(), state, system_prompt)
            .await
            .map_err(LoopFailure::Internal)?;
    }
}

struct ModelStepResult {
    text: String,
    thinking: String,
    thinking_signature: Option<String>,
    tool_calls: Vec<CollectedToolCall>,
    cancelled: bool,
}

struct CollectedToolCall {
    provider_call_id: String,
    name: String,
    arguments: Value,
    arguments_error: Option<String>,
}

#[allow(clippy::too_many_arguments)]
async fn run_model_step(
    config: &TurnExecutionConfig,
    state: &mut TurnState,
    chain: &[ResolvedModel],
    conversation: &Conversation,
    system_prompt: &str,
    tools: &[ToolDefinition],
    usage_target: &UsageTarget,
    cancel: CancellationToken,
) -> std::result::Result<ModelStepResult, LoopFailure> {
    let mut step_text = String::new();
    let mut step_thinking = String::new();
    let mut thinking_signature: Option<String> = None;
    let mut tool_calls: Vec<CollectedToolCall> = Vec::new();
    let mut cancelled = false;

    let mut batcher = DeltaBatcher::new(config.settings.agent_stream_batch_ms);
    let pool = config.db.pool().clone();
    let turn_id = state.turn_id;
    let session_header = state.session_id.map(|id| id.to_string());

    // Для перепроверки компактизации при переключении на fallback-модель с меньшим окном.
    let mut fallback_conv = conversation.clone();
    let fallback_state_turn_id = state.turn_id;
    let fallback_state_session_id = state.session_id;
    let fallback_last_input = state.last_input_tokens;

    let call_res = call_model_with_fallback(
        chain,
        conversation.messages.clone(),
        tools,
        session_header.clone(),
        &config.settings,
        &config.keyring,
        config.adapter_factory.as_ref(),
        |resolved, _msgs| {
            let cfg = config.clone();
            let res_clone = resolved.clone();
            let conv_clone = fallback_conv.clone();
            let sys = system_prompt.to_string();
            let tools_vec = tools.to_vec();
            async move {
                let mut temp_state = TurnState::new(fallback_state_turn_id);
                temp_state.session_id = fallback_state_session_id;
                temp_state.last_input_tokens = fallback_last_input;
                match compact_conversation(
                    &cfg,
                    &mut temp_state,
                    std::slice::from_ref(&res_clone),
                    conv_clone,
                    &sys,
                    &tools_vec,
                    fallback_last_input,
                )
                .await
                {
                    Ok(recompacted) => Ok(recompacted.messages),
                    Err(LoopFailure::Compaction(c)) => Err(ProviderError::new(
                        crate::errors::ProviderErrorCode::ContextTooLarge,
                    )
                    .with_message(c.message)),
                    Err(LoopFailure::Provider(p)) => Err(p),
                    Err(_) => Err(ProviderError::new(
                        crate::errors::ProviderErrorCode::ProviderUnavailable,
                    )),
                }
            }
        },
        |event| {
            let pool_ref = pool.clone();
            let cancel_ref = cancel.clone();
            let ready_batches: Vec<_> = match &event {
                ModelStreamEvent::ThinkingDelta { text, signature } => {
                    if let Some(sig) = signature {
                        thinking_signature = Some(sig.clone());
                        state.unsaved_thinking_signature = Some(sig.clone());
                    }
                    if !text.is_empty() {
                        step_thinking.push_str(text);
                        state.unsaved_thinking.push_str(text);
                        batcher.push(STREAM_THINKING_DELTA, text)
                    } else {
                        Vec::new()
                    }
                }
                ModelStreamEvent::TextDelta { text } => {
                    step_text.push_str(text);
                    state.text.push_str(text);
                    state.unsaved_text.push_str(text);
                    batcher.push(STREAM_DELTA, text)
                }
                ModelStreamEvent::ToolCall {
                    provider_call_id,
                    name,
                    arguments,
                    arguments_error,
                    ..
                } => {
                    tool_calls.push(CollectedToolCall {
                        provider_call_id: provider_call_id.clone(),
                        name: name.clone(),
                        arguments: arguments.clone(),
                        arguments_error: arguments_error.clone(),
                    });
                    Vec::new()
                }
                ModelStreamEvent::Usage(_) | ModelStreamEvent::Done { .. } => Vec::new(),
            };

            async move {
                if cancel_ref.is_cancelled() {
                    return Ok(StreamControl::Stop);
                }
                for batch in ready_batches {
                    match DeltaBatcher::write_batch_to_db(&pool_ref, turn_id, &batch, false).await {
                        Ok(true) => {}
                        Ok(false) => return Ok(StreamControl::Stop),
                        Err(_) => {}
                    }
                }
                Ok(StreamControl::Continue)
            }
        },
    )
    .await;

    // Сбрасываем оставшийся буфер дельт в поток.
    if let Some(pending) = batcher.take_pending() {
        let ignore_cancel = call_res.is_err() || cancel.is_cancelled();
        match DeltaBatcher::write_batch_to_db(&pool, turn_id, &pending, ignore_cancel).await {
            Ok(false) if !ignore_cancel => cancelled = true,
            _ => {}
        }
    }

    let _ = &mut fallback_conv;

    match call_res {
        Ok(outcome) => {
            state.attempts.extend(outcome.attempts);
            state.model = Some(outcome.resolved.clone());
            if outcome.served_model.is_some() {
                state.served_model = outcome.served_model.clone();
            }
            if outcome.stopped_early || cancel.is_cancelled() {
                cancelled = true;
            }
            if let Some(usage) = outcome.usage {
                state.last_input_tokens = Some(usage.input_tokens);
                state.usage = Some(match &state.usage {
                    Some(prev) => prev.add(&usage),
                    None => usage.clone(),
                });
                record_step_usage(
                    config,
                    usage_target,
                    &outcome.resolved,
                    usage,
                    outcome.served_model.as_deref(),
                )
                .await
                .map_err(LoopFailure::Internal)?;
            }
            Ok(ModelStepResult {
                text: step_text,
                thinking: step_thinking,
                thinking_signature,
                tool_calls,
                cancelled,
            })
        }
        Err(fb_err) => {
            state.attempts.extend(fb_err.attempts);
            if let Some(last) = fb_err.last_resolved {
                state.model = Some(*last);
            }
            if fb_err.last_served_model.is_some() {
                state.served_model = fb_err.last_served_model;
            }
            if cancel.is_cancelled() || is_cancel_flag_set(&pool, turn_id).await {
                return Ok(ModelStepResult {
                    text: step_text,
                    thinking: step_thinking,
                    thinking_signature,
                    tool_calls,
                    cancelled: true,
                });
            }
            Err(LoopFailure::Provider(fb_err.error))
        }
    }
}

/// Двухуровневая mid-turn компактизация: Слой 1 ($0 collapse) -> Слой 2 (LLM rolling summary).
pub(crate) async fn compact_conversation(
    config: &TurnExecutionConfig,
    state: &mut TurnState,
    chain: &[ResolvedModel],
    conversation: Conversation,
    system_prompt: &str,
    tools: &[ToolDefinition],
    last_input_tokens: Option<i32>,
) -> std::result::Result<Conversation, LoopFailure> {
    let Some(first) = chain.first() else {
        return Ok(conversation);
    };

    if !needs_compaction(
        &conversation,
        first.model.context_window,
        config.settings.agent_compaction_threshold,
        tools,
        first.model.max_output_tokens,
        last_input_tokens,
    ) {
        return Ok(conversation);
    }

    // Слой 1 ($0 in-memory): сворачиваем старые крупные `tool_result`.
    let (collapsed, did_collapse) = collapse_old_tool_results(
        &conversation,
        COLLAPSE_KEEP_RECENT_GROUPS,
        COLLAPSE_TOOL_RESULT_MIN_CHARS,
        COLLAPSE_TOOL_RESULT_PREVIEW_CHARS,
    );
    if did_collapse
        && !needs_compaction(
            &collapsed,
            first.model.context_window,
            config.settings.agent_compaction_threshold,
            tools,
            first.model.max_output_tokens,
            None,
        )
    {
        return Ok(collapsed);
    }

    // Слой 2 (LLM rolling summary): атомарные группы + чанкинг + fallback-цепочка.
    let plan: CompactionPlan = compaction_plan(
        &conversation,
        config.settings.agent_compaction_keep_messages,
    );
    if plan.messages.is_empty() {
        return Ok(if did_collapse {
            collapsed
        } else {
            conversation
        });
    }

    let summary_input = build_summary_input(
        &plan.messages,
        &plan.tool_calls,
        conversation.summary.as_ref(),
    );

    let (used_model, summary_text, usage, served_model) = summarize_with_fallback(
        chain,
        &summary_input,
        &config.settings,
        &config.keyring,
        config.adapter_factory.as_ref(),
        state.session_id.map(|id| id.to_string()),
    )
    .await
    .map_err(LoopFailure::Compaction)?;

    let kept_history = conversation.history[plan.messages.len()..].to_vec();
    let kept_calls: Vec<AgentToolCall> = conversation
        .tool_calls
        .iter()
        .filter(|c| c.seq > plan.covers_through_seq)
        .cloned()
        .collect();

    let Some(session_id) = state.session_id else {
        return Ok(conversation);
    };

    let mut tx = config
        .db
        .pool()
        .begin()
        .await
        .map_err(|e| LoopFailure::Internal(e.into()))?;
    let turn_opt = get_turn_opt(&mut tx, state.turn_id)
        .await
        .map_err(LoopFailure::Internal)?;
    let session_opt = get_session_by_id(&mut tx, session_id)
        .await
        .map_err(LoopFailure::Internal)?;
    let (Some(turn), Some(agent_session)) = (turn_opt, session_opt) else {
        tx.commit()
            .await
            .map_err(|e| LoopFailure::Internal(e.into()))?;
        return Ok(conversation);
    };

    let summary_msg = store_summary(
        &mut tx,
        &agent_session,
        &turn,
        &used_model.model,
        &used_model.provider.provider_type,
        &summary_text,
        plan.covers_through_seq,
        plan.kept_messages,
        usage,
        served_model.as_deref(),
        Some(config.hooks.as_ref()),
    )
    .await
    .map_err(LoopFailure::Internal)?;
    tx.commit()
        .await
        .map_err(|e| LoopFailure::Internal(e.into()))?;

    state.last_input_tokens = None;
    Ok(rebuild_conversation(
        system_prompt,
        summary_msg,
        kept_history,
        kept_calls,
    ))
}

async fn perform_two_phase_suspend(
    config: &TurnExecutionConfig,
    state: &TurnState,
    executor: &dyn TurnToolExecutor,
    trigger: &SuspendTrigger,
    iteration: i32,
) -> Result<()> {
    // Фаза 1 (вне транзакции БД): снимок WIP и остановка песочницы / MCP.
    let wip_ref = executor.snapshot_wip().await?;
    executor.suspend_resources().await?;

    // Фаза 2 (одна атомарная транзакция БД): Approval/Question + pending_approval + waiting_human.
    let active_ms = state.current_active_ms();
    let Some(session_id) = state.session_id else {
        return Ok(());
    };

    let mut tx = config.db.pool().begin().await?;
    let Some(mut turn) = get_turn_opt(&mut tx, state.turn_id).await? else {
        tx.commit().await?;
        return Ok(());
    };
    let Some(agent_session) = get_session_by_id(&mut tx, session_id).await? else {
        tx.commit().await?;
        return Ok(());
    };

    let waiting = config
        .hooks
        .on_turn_waiting_human(&mut tx, &agent_session, &turn, trigger)
        .await?;

    #[derive(sqlx::FromRow)]
    struct PendingCallRow {
        id: Uuid,
        name: String,
        kind: String,
        iteration: i32,
        position: i32,
        started_at: Option<DateTime<Utc>>,
    }

    let now = Utc::now();
    let call_row: Option<PendingCallRow> = sqlx::query_as(
        "SELECT id, name, kind, iteration, \"position\", started_at \
         FROM agent_tool_calls WHERE id = $1",
    )
    .bind(trigger.tool_call_id)
    .fetch_optional(&mut *tx)
    .await?;

    if let Some(row) = call_row {
        let already_started = row.started_at.is_some();
        sqlx::query(
            "UPDATE agent_tool_calls \
             SET status = $2, \
                 approval_id = COALESCE($3, approval_id), \
                 started_at = COALESCE(started_at, $4) \
             WHERE id = $1",
        )
        .bind(row.id)
        .bind(TOOL_CALL_PENDING_APPROVAL)
        .bind(waiting.approval_id)
        .bind(now)
        .execute(&mut *tx)
        .await?;

        if !already_started {
            let ev = PublishInput::new(
                EVENT_TOOL_CALL_STARTED,
                format!("tool_call:{}:started", row.id),
                json!({
                    "entity_type": "tool_call",
                    "entity_id": row.id.to_string(),
                    "session_id": session_id.to_string(),
                    "turn_id": state.turn_id.to_string(),
                    "name": row.name,
                    "kind": row.kind,
                    "iteration": row.iteration,
                    "position": row.position,
                }),
            )
            .with_workspace_id(agent_session.workspace_id)
            .with_project_id(agent_session.project_id)
            .with_task_id_opt(agent_session.task_id);
            let _ = publish_event(&mut tx, &ev).await?;

            let _ = append_stream_event(
                &mut tx,
                session_id,
                state.turn_id,
                STREAM_TOOL_CALL_STARTED,
                tool_call_started_data(
                    row.id,
                    state.turn_id,
                    &row.name,
                    &row.kind,
                    row.iteration,
                    Some(TOOL_CALL_PENDING_APPROVAL),
                ),
            )
            .await?;
        }
    }

    let model_id = state.model.as_ref().map(|m| m.model.id).or(turn.model_id);
    let served_model = state.served_model.clone().or(turn.served_model.clone());
    sqlx::query(
        "UPDATE agent_turns \
         SET attempts = $2, model_id = $3, served_model = $4 \
         WHERE id = $1",
    )
    .bind(turn.id)
    .bind(sqlx::types::Json(&state.attempts))
    .bind(model_id)
    .bind(&served_model)
    .execute(&mut *tx)
    .await?;
    turn.attempts = state.attempts.clone();
    turn.model_id = model_id;
    turn.served_model = served_model;

    let _ = suspend_turn(
        &mut tx,
        &turn,
        agent_session.workspace_id,
        iteration,
        active_ms,
        wip_ref.as_deref(),
        waiting.approval_id,
        Some(trigger.tool_call_id),
    )
    .await?;

    let mut stream_data = Map::new();
    stream_data.insert("turn_id".to_string(), json!(state.turn_id.to_string()));
    stream_data.insert("wait_kind".to_string(), json!(trigger.kind));
    stream_data.insert(
        "tool_call_id".to_string(),
        json!(trigger.tool_call_id.to_string()),
    );
    stream_data.insert("tool_name".to_string(), json!(trigger.tool_name));
    stream_data.insert("iteration".to_string(), json!(iteration));
    if let Some(aid) = waiting.approval_id {
        stream_data.insert("approval_id".to_string(), json!(aid.to_string()));
    }
    if let Some(qid) = waiting.question_id {
        stream_data.insert("question_id".to_string(), json!(qid.to_string()));
    }

    let _ = append_stream_event(
        &mut tx,
        session_id,
        state.turn_id,
        STREAM_TURN_WAITING_HUMAN,
        Value::Object(stream_data),
    )
    .await?;

    tx.commit().await?;
    Ok(())
}

async fn begin_turn(
    config: &TurnExecutionConfig,
    state: &mut TurnState,
    job_id: Option<Uuid>,
    attempt: i32,
    worker_id: Option<&str>,
) -> Result<bool> {
    let now = Utc::now();
    let short_id = Uuid::new_v4().simple().to_string();
    let lease_owner = worker_id
        .map(str::to_string)
        .unwrap_or_else(|| format!("runtime-{}", &short_id[..8]));
    let lease_expires_at =
        now + chrono::Duration::seconds(config.settings.worker_lease_seconds.max(1));

    let mut tx = config.db.pool().begin().await?;
    let Some(turn) = get_turn_opt(&mut tx, state.turn_id).await? else {
        tx.commit().await?;
        return Ok(false);
    };
    state.session_id = Some(turn.session_id);
    let agent_session = get_session_by_id(&mut tx, turn.session_id).await?;
    if let Some(ref s) = agent_session {
        state.workspace_id = Some(s.workspace_id);
        state.project_id = Some(s.project_id);
    }

    if FINAL_TURN_STATUSES.contains(&turn.status.as_str()) {
        state.result = turn.status;
        tx.commit().await?;
        return Ok(false);
    }

    if turn.status == TURN_RUNNING && is_lease_lost(&turn, job_id, attempt) {
        fail_interrupted_turn(&mut tx, &turn).await?;
        state.result = TURN_FAILED.to_string();
        tx.commit().await?;
        return Ok(false);
    }

    if turn.status == TURN_RUNNING
        && let Some(exp) = turn.lease_expires_at
    {
        if exp >= now {
            state.result = TURN_RUNNING.to_string();
            tx.commit().await?;
            return Ok(false);
        }
        let partial = collect_turn_text(&mut tx, turn.id).await?;
        if !partial.trim().is_empty() {
            fail_interrupted_turn(&mut tx, &turn).await?;
            state.result = TURN_FAILED.to_string();
            tx.commit().await?;
            return Ok(false);
        }
    }

    if turn.cancel_requested {
        if let Some(ref s) = agent_session {
            let _ = cancel_turn(&mut tx, &turn, s.workspace_id, None, 0, None).await?;
        }
        let _ = append_stream_event(
            &mut tx,
            turn.session_id,
            turn.id,
            STREAM_TURN_CANCELLED,
            json!({ "turn_id": turn.id.to_string() }),
        )
        .await?;
        state.result = TURN_CANCELLED.to_string();
        tx.commit().await?;
        return Ok(false);
    }

    let was_queued = turn.status == TURN_QUEUED;
    let was_waiting_human = turn.status == TURN_WAITING_HUMAN;

    // Атомарный условный захват хода одним UPDATE.
    let claim_sql = format!(
        "UPDATE agent_turns \
         SET status = $2, \
             lease_owner = $3, \
             lease_expires_at = $4, \
             started_at = COALESCE(started_at, $5), \
             updated_at = $5 \
         WHERE id = $1 \
           AND cancel_requested = false \
           AND ( \
               status IN ($6, $7) \
               OR (status = $2 AND (lease_expires_at IS NULL OR lease_expires_at < $5)) \
           ) \
         RETURNING {TURN_COLUMNS}"
    );

    let claimed: Option<AgentTurn> = sqlx::query_as(&claim_sql)
        .bind(state.turn_id)
        .bind(TURN_RUNNING)
        .bind(&lease_owner)
        .bind(lease_expires_at)
        .bind(now)
        .bind(TURN_QUEUED)
        .bind(TURN_WAITING_HUMAN)
        .fetch_optional(&mut *tx)
        .await?;

    let Some(claimed_turn) = claimed else {
        state.result = TURN_RUNNING.to_string();
        tx.commit().await?;
        return Ok(false);
    };

    state.prior_active_elapsed_ms = claimed_turn.active_elapsed_ms.max(0);
    state.current_iteration = claimed_turn.current_iteration;
    state.resumed_from_waiting = was_waiting_human;
    state.lease_owner = Some(lease_owner);
    state.run_started = Instant::now();

    if was_waiting_human {
        config.hooks.on_turn_resumed(&mut tx, state.turn_id).await?;
    }

    if was_queued && let Some(ref s) = agent_session {
        let ev =
            build_turn_started_event(&claimed_turn, s.workspace_id, Some(s.project_id), s.task_id);
        let _ = publish_event(&mut tx, &ev).await?;

        let _ = append_stream_event(
            &mut tx,
            claimed_turn.session_id,
            claimed_turn.id,
            STREAM_TURN_STARTED,
            json!({ "turn_id": claimed_turn.id.to_string() }),
        )
        .await?;
    }

    tx.commit().await?;
    Ok(true)
}

fn is_lease_lost(turn: &AgentTurn, job_id: Option<Uuid>, attempt: i32) -> bool {
    if attempt > 1 {
        return true;
    }
    matches!((job_id, turn.job_id), (Some(a), Some(b)) if a != b)
}

async fn prepare_turn(
    config: &TurnExecutionConfig,
    state: &mut TurnState,
    system_prompt_override: Option<&str>,
) -> Result<Option<(Vec<ResolvedModel>, Conversation, String, RoleContext)>> {
    let Some(session_id) = state.session_id else {
        return Ok(None);
    };

    let mut conn = config.db.pool().acquire().await?;
    let Some(agent_session) = get_session_by_id(&mut conn, session_id).await? else {
        return Ok(None);
    };

    state.workspace_id = Some(agent_session.workspace_id);
    state.project_id = Some(agent_session.project_id);

    let role_context = config
        .hooks
        .resolve_role_context(&mut conn, &agent_session)
        .await?;
    let effective_role_input = role_context
        .role_key
        .as_deref()
        .or(agent_session.role_key.as_deref());
    let (canonical_role, mut fallback_roles) = config.hooks.role_aliases(effective_role_input);
    for extra in &role_context.fallback_role_keys {
        if !fallback_roles.contains(extra) {
            fallback_roles.push(extra.clone());
        }
    }

    let chain = resolve_chain(
        &mut conn,
        agent_session.workspace_id,
        Some(agent_session.project_id),
        canonical_role.as_deref(),
        &fallback_roles,
    )
    .await?;

    let system_prompt = if let Some(explicit) = system_prompt_override {
        explicit.to_string()
    } else if let Some(ref role_prompt) = role_context.system_prompt {
        role_prompt.clone()
    } else {
        let project_name: Option<String> =
            sqlx::query_scalar("SELECT name FROM projects WHERE id = $1")
                .bind(agent_session.project_id)
                .fetch_optional(&mut *conn)
                .await?;
        build_system_prompt(project_name.as_deref().unwrap_or("проект"))
    };

    let conversation = load_conversation(&mut conn, agent_session.id, &system_prompt).await?;
    Ok(Some((chain, conversation, system_prompt, role_context)))
}

async fn deliver_steering_notes(
    config: &TurnExecutionConfig,
    state: &TurnState,
    conversation: Conversation,
    system_prompt: &str,
) -> Result<Conversation> {
    let Some(session_id) = state.session_id else {
        return Ok(conversation);
    };

    let mut tx = config.db.pool().begin().await?;
    let notes = config
        .hooks
        .pop_steering_notes(&mut tx, state.turn_id)
        .await?;
    if notes.is_empty() {
        tx.commit().await?;
        return Ok(conversation);
    }
    let Some(agent_session) = get_session_by_id(&mut tx, session_id).await? else {
        tx.commit().await?;
        return Ok(conversation);
    };
    for note in notes {
        let _ = add_message(
            &mut tx,
            &agent_session,
            MESSAGE_ROLE_USER,
            &format!("[Направление от участника]: {note}"),
            None,
            None,
            Some(state.turn_id),
            None,
        )
        .await?;
    }
    tx.commit().await?;
    reload_conversation(config.db.pool(), state, system_prompt).await
}

async fn save_assistant_tool_turn_message(
    pool: &PgPool,
    state: &mut TurnState,
    text: &str,
    thinking: &str,
    thinking_signature: Option<&str>,
    tool_calls: &[CollectedToolCall],
) -> Result<()> {
    let Some(session_id) = state.session_id else {
        return Ok(());
    };
    let mut blocks = Vec::new();
    if !thinking.is_empty() {
        blocks.push(ContentBlock::Thinking {
            thinking: thinking.to_string(),
            signature: thinking_signature.map(str::to_string),
        });
    }
    if !text.is_empty() {
        blocks.push(ContentBlock::Text {
            text: text.to_string(),
        });
    }
    for tc in tool_calls {
        blocks.push(ContentBlock::ToolUse {
            id: tc.provider_call_id.clone(),
            name: tc.name.clone(),
            arguments: tc.arguments.clone(),
            execution_id: None,
        });
    }
    if blocks.is_empty() {
        return Ok(());
    }

    let mut tx = pool.begin().await?;
    if let Some(agent_session) = get_session_by_id(&mut tx, session_id).await? {
        let _ = add_message(
            &mut tx,
            &agent_session,
            MESSAGE_ROLE_ASSISTANT,
            text,
            Some(serialize_blocks(&blocks)),
            None,
            Some(state.turn_id),
            None,
        )
        .await?;
    }
    tx.commit().await?;

    state.unsaved_text.clear();
    state.unsaved_thinking.clear();
    state.unsaved_thinking_signature = None;
    Ok(())
}

async fn save_tool_results_message(
    pool: &PgPool,
    state: &TurnState,
    outputs: &[ToolCallOutput],
) -> Result<()> {
    let Some(session_id) = state.session_id else {
        return Ok(());
    };
    if outputs.is_empty() {
        return Ok(());
    }
    let records: Vec<ToolResultRecord> = outputs
        .iter()
        .map(|o| ToolResultRecord {
            tool_call_id: o.tool_call_id,
            provider_call_id: Some(o.provider_call_id.clone()),
            name: o.name.clone(),
            content: o.content.clone(),
            is_error: o.is_error,
            error_code: o.error_code.clone(),
        })
        .collect();

    let mut tx = pool.begin().await?;
    if let Some(agent_session) = get_session_by_id(&mut tx, session_id).await? {
        let _ =
            add_tool_result_message(&mut tx, &agent_session, &records, Some(state.turn_id)).await?;
    }
    tx.commit().await?;
    Ok(())
}

async fn reload_conversation(
    pool: &PgPool,
    state: &TurnState,
    system_prompt: &str,
) -> Result<Conversation> {
    let Some(session_id) = state.session_id else {
        return Ok(Conversation {
            messages: Vec::new(),
            history: Vec::new(),
            summary: None,
            tool_calls: Vec::new(),
        });
    };
    let mut conn = pool.acquire().await?;
    load_conversation(&mut conn, session_id, system_prompt).await
}

async fn load_turn_iteration_tool_calls(
    pool: &PgPool,
    turn_id: Uuid,
    iteration: i32,
) -> Result<Vec<AgentToolCall>> {
    let rows: Vec<AgentToolCall> = sqlx::query_as(
        "SELECT id, session_id, turn_id, seq, iteration, \"position\", provider_call_id, \
                name, kind, arguments, arguments_redacted, status, result, is_error, \
                error_code, duration_ms, approval_id, sandbox_run_id, subagent_session_id, \
                mcp_server_id, started_at, finished_at, created_at \
         FROM agent_tool_calls \
         WHERE turn_id = $1 AND iteration = $2 \
         ORDER BY \"position\" ASC",
    )
    .bind(turn_id)
    .bind(iteration)
    .fetch_all(pool)
    .await?;
    Ok(rows)
}

async fn record_step_usage(
    config: &TurnExecutionConfig,
    usage_target: &UsageTarget,
    resolved: &ResolvedModel,
    usage: TokenUsage,
    served_model: Option<&str>,
) -> Result<()> {
    let mut tx = config.db.pool().begin().await?;
    let Some(agent_session) = get_session_by_id(&mut tx, usage_target.session_id).await? else {
        tx.commit().await?;
        return Ok(());
    };
    let turn = match usage_target.turn_id {
        Some(tid) => get_turn_opt(&mut tx, tid).await?,
        None => None,
    };
    let input = RecordUsageInput {
        agent_session: &agent_session,
        turn: turn.as_ref(),
        model: &resolved.model,
        provider_type: &resolved.provider.provider_type,
        usage,
        purpose: &usage_target.purpose,
        served_model,
        subagent_session_id: usage_target.subagent_session_id,
    };
    let _ = record_usage(&mut tx, &input, Some(config.hooks.as_ref())).await?;
    tx.commit().await?;
    Ok(())
}

async fn finish_turn(
    config: &TurnExecutionConfig,
    state: &mut TurnState,
    error_code: Option<&str>,
    cancelled: bool,
) -> Result<String> {
    let Some(session_id) = state.session_id else {
        return Ok(TURN_FAILED.to_string());
    };

    let active_ms = state.current_active_ms();

    let mut tx = config.db.pool().begin().await?;
    let Some(mut turn) = get_turn_opt(&mut tx, state.turn_id).await? else {
        tx.commit().await?;
        return Ok(TURN_FAILED.to_string());
    };
    let Some(agent_session) = get_session_by_id(&mut tx, session_id).await? else {
        tx.commit().await?;
        return Ok(TURN_FAILED.to_string());
    };
    let project_id = agent_session.project_id;

    if FINAL_TURN_STATUSES.contains(&turn.status.as_str()) {
        tx.commit().await?;
        return Ok(turn.status);
    }

    let wip_ref_to_clean = turn.wip_ref.take();
    let model_id = state.model.as_ref().map(|m| m.model.id).or(turn.model_id);
    let served_model = state.served_model.clone().or(turn.served_model.clone());

    sqlx::query(
        "UPDATE agent_turns \
         SET wip_ref = NULL, active_elapsed_ms = $2, current_iteration = $3, \
             attempts = $4, model_id = $5, served_model = $6 \
         WHERE id = $1",
    )
    .bind(turn.id)
    .bind(active_ms)
    .bind(state.current_iteration)
    .bind(sqlx::types::Json(&state.attempts))
    .bind(model_id)
    .bind(&served_model)
    .execute(&mut *tx)
    .await?;

    turn.active_elapsed_ms = active_ms;
    turn.current_iteration = state.current_iteration;
    turn.attempts = state.attempts.clone();
    turn.model_id = model_id;
    turn.served_model = served_model;

    let mut message_id: Option<Uuid> = None;
    let content_length = state.text.chars().count();
    if !state.unsaved_text.trim().is_empty() {
        let mut blocks = Vec::new();
        if !state.unsaved_thinking.is_empty() {
            blocks.push(ContentBlock::Thinking {
                thinking: std::mem::take(&mut state.unsaved_thinking),
                signature: state.unsaved_thinking_signature.take(),
            });
        }
        let remaining = std::mem::take(&mut state.unsaved_text);
        blocks.push(ContentBlock::Text {
            text: remaining.clone(),
        });
        let added = add_message(
            &mut tx,
            &agent_session,
            MESSAGE_ROLE_ASSISTANT,
            &remaining,
            Some(serialize_blocks(&blocks)),
            None,
            Some(turn.id),
            None,
        )
        .await?;
        message_id = Some(added.message.id);
    }

    let final_status = if cancelled {
        config
            .hooks
            .on_turn_cancelled_cleanup(
                &mut tx,
                agent_session.workspace_id,
                agent_session.id,
                turn.id,
                Utc::now(),
            )
            .await?;
        let updated = cancel_turn(
            &mut tx,
            &turn,
            agent_session.workspace_id,
            message_id,
            content_length,
            Some(i64::from(active_ms)),
        )
        .await?;
        let _ = append_stream_event(
            &mut tx,
            turn.session_id,
            turn.id,
            STREAM_TURN_CANCELLED,
            json!({
                "turn_id": turn.id.to_string(),
                "message_id": message_id.map(|id| id.to_string()),
            }),
        )
        .await?;
        turn = updated;
        TURN_CANCELLED
    } else if let Some(code) = error_code {
        let updated = fail_turn(
            &mut tx,
            &turn,
            agent_session.workspace_id,
            code,
            None,
            content_length,
            Some(i64::from(active_ms)),
        )
        .await?;
        let _ = append_stream_event(
            &mut tx,
            turn.session_id,
            turn.id,
            STREAM_TURN_FAILED,
            json!({
                "turn_id": turn.id.to_string(),
                "message_id": message_id.map(|id| id.to_string()),
                "error_code": code,
            }),
        )
        .await?;
        turn = updated;
        TURN_FAILED
    } else {
        let usage_payload = build_turn_usage_stream_payload(&mut tx, state).await?;
        let updated = complete_turn(
            &mut tx,
            &turn,
            agent_session.workspace_id,
            message_id,
            content_length,
            Some(i64::from(active_ms)),
        )
        .await?;

        let mut data = Map::new();
        data.insert("turn_id".to_string(), json!(turn.id.to_string()));
        data.insert(
            "message_id".to_string(),
            json!(message_id.map(|id| id.to_string())),
        );
        if let Value::Object(u_map) = usage_payload {
            data.extend(u_map);
        }
        if let Value::Object(tc_map) =
            turn_completed_data(Some(state.tool_calls), Some(state.iterations))
        {
            data.extend(tc_map);
        }

        let _ = append_stream_event(
            &mut tx,
            turn.session_id,
            turn.id,
            STREAM_TURN_COMPLETED,
            Value::Object(data),
        )
        .await?;
        turn = updated;
        TURN_SUCCEEDED
    };

    config
        .hooks
        .on_turn_finished(&mut tx, &agent_session, &turn, final_status)
        .await?;
    tx.commit().await?;

    if let Some(wip) = wip_ref_to_clean
        && let Err(err) = config.hooks.cleanup_wip_snapshot(project_id, &wip).await
    {
        tracing::warn!(
            turn_id = %state.turn_id,
            error = %err.code,
            "turn.wip_cleanup_failed"
        );
    }

    Ok(final_status.to_string())
}

async fn build_turn_usage_stream_payload(
    conn: &mut PgConnection,
    state: &TurnState,
) -> Result<Value> {
    let totals = get_turn_usage_totals(conn, state.turn_id).await?;
    let has_usage = totals.input_tokens > 0
        || totals.output_tokens > 0
        || totals.cached_tokens > 0
        || totals.cache_creation_tokens > 0
        || totals.reasoning_tokens > 0
        || !totals.costs.is_empty();
    if !has_usage && state.usage.is_none() {
        return Ok(json!({}));
    }

    let mut map = Map::new();
    map.insert("input_tokens".to_string(), json!(totals.input_tokens));
    map.insert("output_tokens".to_string(), json!(totals.output_tokens));
    map.insert("cached_tokens".to_string(), json!(totals.cached_tokens));
    map.insert(
        "cache_creation_tokens".to_string(),
        json!(totals.cache_creation_tokens),
    );
    map.insert(
        "reasoning_tokens".to_string(),
        json!(totals.reasoning_tokens),
    );
    if let Some(ref resolved) = state.model {
        map.insert(
            "model_identifier".to_string(),
            json!(resolved.model.model_id),
        );
        map.insert("served_model".to_string(), json!(state.served_model));
        map.insert(
            "provider_type".to_string(),
            json!(resolved.provider.provider_type),
        );
    }
    if let Some((primary_cur, primary_amt)) = totals
        .costs
        .get("USD")
        .map(|v| ("USD".to_string(), *v))
        .or_else(|| totals.costs.iter().next().map(|(k, v)| (k.clone(), *v)))
    {
        map.insert("cost".to_string(), json!(primary_amt.to_string()));
        map.insert("currency".to_string(), json!(primary_cur));
        let costs_obj: Map<String, Value> = totals
            .costs
            .into_iter()
            .map(|(k, v)| (k, Value::String(v.to_string())))
            .collect();
        map.insert("costs".to_string(), Value::Object(costs_obj));
    } else {
        map.insert("cost".to_string(), Value::Null);
        map.insert("currency".to_string(), Value::Null);
    }
    Ok(Value::Object(map))
}

async fn watch_turn_cancel(
    pool: PgPool,
    turn_id: Uuid,
    turn_cancel: CancellationToken,
    cancel_triggered: Arc<AtomicBool>,
    stop: CancellationToken,
) {
    let target = turn_id.to_string();
    let mut listener = match PgListener::connect_with(&pool).await {
        Ok(mut l) => {
            if l.listen(TURN_CANCEL_CHANNEL).await.is_ok() {
                Some(l)
            } else {
                None
            }
        }
        Err(_) => None,
    };

    loop {
        if stop.is_cancelled() {
            return;
        }
        if let Some(ref mut l) = listener {
            tokio::select! {
                _ = stop.cancelled() => return,
                res = l.recv() => {
                    match res {
                        Ok(notif) => {
                            if notif.payload() == target {
                                cancel_triggered.store(true, Ordering::SeqCst);
                                turn_cancel.cancel();
                                return;
                            }
                        }
                        Err(_) => {
                            listener = None;
                        }
                    }
                }
                _ = tokio::time::sleep(CANCEL_FALLBACK_POLL_INTERVAL) => {
                    if is_cancel_flag_set(&pool, turn_id).await {
                        cancel_triggered.store(true, Ordering::SeqCst);
                        turn_cancel.cancel();
                        return;
                    }
                }
            }
        } else {
            tokio::select! {
                _ = stop.cancelled() => return,
                _ = tokio::time::sleep(CANCEL_FALLBACK_POLL_INTERVAL) => {
                    if is_cancel_flag_set(&pool, turn_id).await {
                        cancel_triggered.store(true, Ordering::SeqCst);
                        turn_cancel.cancel();
                        return;
                    }
                }
            }
        }
    }
}

async fn is_cancel_flag_set(pool: &PgPool, turn_id: Uuid) -> bool {
    sqlx::query_scalar::<_, bool>("SELECT cancel_requested FROM agent_turns WHERE id = $1")
        .bind(turn_id)
        .fetch_optional(pool)
        .await
        .ok()
        .flatten()
        .unwrap_or(false)
}

/// Завершает ход, потерявший lease воркера: сохраняет полученный частичный текст и переводит в `failed`.
pub async fn fail_interrupted_turn(conn: &mut PgConnection, turn: &AgentTurn) -> Result<()> {
    let text = collect_turn_text(conn, turn.id).await?;
    let agent_session = get_session_by_id(conn, turn.session_id).await?;
    let mut message_id: Option<Uuid> = None;

    if let Some(ref s) = agent_session
        && !text.trim().is_empty()
    {
        let added = add_message(
            conn,
            s,
            MESSAGE_ROLE_ASSISTANT,
            &text,
            None,
            None,
            Some(turn.id),
            None,
        )
        .await?;
        message_id = Some(added.message.id);
    }

    if let Some(ref s) = agent_session {
        let _ = fail_turn(
            conn,
            turn,
            s.workspace_id,
            WORKER_INTERRUPTED_CODE,
            Some("Исполнитель хода потерял lease"),
            text.chars().count(),
            None,
        )
        .await?;
    }

    let _ = append_stream_event(
        conn,
        turn.session_id,
        turn.id,
        STREAM_TURN_FAILED,
        json!({
            "turn_id": turn.id.to_string(),
            "error_code": WORKER_INTERRUPTED_CODE,
            "message_id": message_id.map(|id| id.to_string()),
        }),
    )
    .await?;

    Ok(())
}

/// Восстанавливает зависшие в `running` ходы с истёкшим `lease_expires_at` (`FOR UPDATE SKIP LOCKED`).
/// Возвращает список `(project_id, wip_ref)` для пост-коммитной очистки WIP-снимков.
pub async fn recover_expired_turns(
    conn: &mut PgConnection,
    hooks: &dyn TurnRuntimeHooks,
    now: Option<DateTime<Utc>>,
) -> Result<(usize, Vec<(Uuid, String)>)> {
    let moment = now.unwrap_or_else(Utc::now);
    let sql = format!(
        "SELECT {TURN_COLUMNS} FROM agent_turns \
         WHERE status = $1 \
           AND lease_expires_at IS NOT NULL \
           AND lease_expires_at < $2 \
         LIMIT 50 \
         FOR UPDATE SKIP LOCKED"
    );
    let stale_turns: Vec<AgentTurn> = sqlx::query_as(&sql)
        .bind(TURN_RUNNING)
        .bind(moment)
        .fetch_all(&mut *conn)
        .await?;

    let mut recovered = 0usize;
    let mut wip_cleanups = Vec::new();

    for turn in stale_turns {
        let wip_ref = turn.wip_ref.clone();
        sqlx::query("UPDATE agent_turns SET wip_ref = NULL WHERE id = $1")
            .bind(turn.id)
            .execute(&mut *conn)
            .await?;

        fail_interrupted_turn(conn, &turn).await?;
        if let Some(agent_session) = get_session_by_id(conn, turn.session_id).await? {
            hooks
                .on_turn_cancelled_cleanup(
                    conn,
                    agent_session.workspace_id,
                    agent_session.id,
                    turn.id,
                    moment,
                )
                .await?;
            if let Some(wip) = wip_ref {
                wip_cleanups.push((agent_session.project_id, wip));
            }
        }
        recovered += 1;
    }

    Ok((recovered, wip_cleanups))
}

/// Обработчик задач воркера `agent.run_turn` и `agent.resume_turn`.
#[derive(Clone)]
pub struct RunTurnJobHandler {
    keyring: Arc<CryptoKeyring>,
    hooks: Arc<dyn TurnRuntimeHooks>,
    adapter_factory: Arc<dyn AdapterFactory>,
}

impl RunTurnJobHandler {
    /// Создаёт обработчик ходов для регистрации в `berry_worker::WorkerRegistry`.
    pub fn new(keyring: Arc<CryptoKeyring>, hooks: Arc<dyn TurnRuntimeHooks>) -> Self {
        Self {
            keyring,
            hooks,
            adapter_factory: Arc::new(DefaultAdapterFactory),
        }
    }

    /// Подменяет фабрику адаптеров (для тестов и evals).
    pub fn with_adapter_factory(mut self, factory: Arc<dyn AdapterFactory>) -> Self {
        self.adapter_factory = factory;
        self
    }
}

#[async_trait]
impl JobHandler for RunTurnJobHandler {
    async fn handle(&self, ctx: JobContext) -> Result<()> {
        let Some(turn_id) = ctx.job.payload_turn_id() else {
            tracing::warn!(job_id = %ctx.job.id, "agent.turn_job_missing_turn_id");
            return Ok(());
        };
        let config = TurnExecutionConfig {
            db: ctx.db,
            settings: ctx.settings,
            keyring: self.keyring.clone(),
            hooks: self.hooks.clone(),
            adapter_factory: self.adapter_factory.clone(),
        };
        let req = ExecuteTurnRequest {
            turn_id,
            job_id: Some(ctx.job.id),
            attempt: ctx.job.attempts,
            worker_id: Some(ctx.worker_id),
            system_prompt_override: None,
            external_cancel: ctx.cancel,
        };
        let _ = execute_turn(&config, req).await?;
        Ok(())
    }
}

/// Dead-letter хук для `agent.run_turn` / `agent.resume_turn`: финализирует зависший ход.
#[derive(Debug, Default, Clone, Copy)]
pub struct TurnDeadLetterHook;

#[async_trait]
impl DeadLetterHook for TurnDeadLetterHook {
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
        fail_interrupted_turn(conn, &turn).await
    }
}

fn record_turn_metric(result: &str, duration_secs: f64) {
    let reg = metrics();
    reg.inc_counter("agent_turns_total", &[("result", result)]);
    reg.observe_histogram("agent_turn_duration_seconds", &[], duration_secs.max(0.0));
}

#[cfg(test)]
mod tests {
    use super::*;

    fn err_output(name: &str, code: &str, content: &str) -> ToolCallOutput {
        ToolCallOutput {
            tool_call_id: Uuid::new_v4(),
            provider_call_id: "c1".to_string(),
            name: name.to_string(),
            status: "failed".to_string(),
            content: content.to_string(),
            is_error: true,
            error_code: Some(code.to_string()),
            duration_ms: Some(10),
            approval_id: None,
            sandbox_run_id: None,
            subagent_session_id: None,
            mcp_server_id: None,
        }
    }

    #[test]
    fn failure_loop_detector_triggers_on_three_identical_failures_and_resets_on_success() {
        let mut state = TurnState::new(Uuid::new_v4());
        assert!(!detect_failure_loop(
            &mut state,
            &[err_output("shell", "exit_1", "boom")]
        ));
        assert!(!detect_failure_loop(
            &mut state,
            &[err_output("shell", "exit_1", "boom")]
        ));
        assert!(detect_failure_loop(
            &mut state,
            &[err_output("shell", "exit_1", "boom")]
        ));

        let ok = ToolCallOutput {
            is_error: false,
            error_code: None,
            ..err_output("shell", "exit_1", "ok")
        };
        assert!(!detect_failure_loop(&mut state, &[ok]));
        assert_eq!(state.consecutive_failures, 0);
    }
}
