//! `berry-agent` — реестр провайдеров LLM, SSRF-безопасные адаптеры (`openai_compatible` и
//! `anthropic`), структурированный транскрипт, двухуровневая компактизация, точный `Decimal`-учёт
//! стоимости, поток событий сессии, рантайм ходов с durable suspend/resume и саб-агенты.

pub mod adapters;
pub mod assignments;
pub mod context;
pub mod errors;
pub mod models;
pub mod providers;
pub mod runtime;
pub mod sessions;
pub mod sse;
pub mod stream;
pub mod subagents;
pub mod tool_contract;
pub mod transcript;
pub mod turns;
pub mod urls;
pub mod usage;

pub use adapters::{
    ATTEMPT_RESULT_ERROR, ATTEMPT_RESULT_SUCCESS, AdapterConfig, AdapterFactory, AnthropicAdapter,
    AnthropicStreamParser, BASE_RETRY_BACKOFF_SECONDS, DefaultAdapterFactory, FallbackCallError,
    MAX_RETRY_AFTER_SECONDS, ModelAdapter, ModelCallOutcome, ModelRequest, ModelStreamEvent,
    OpenAICompatibleAdapter, OpenAiStreamParser, StreamControl, TokenUsage,
    build_adapter_for_resolved, call_model_with_fallback, parse_retry_after,
    parse_tool_arguments_safe, record_fallback_metric, retry_delay_seconds,
};
pub use assignments::{
    AssignmentChange, delete_assignment, find_assignment, get_assignment, list_chain,
    list_chain_with_providers, replace_chain, resolve_chain, scope_of, validate_chain_ids,
};
pub use context::{
    CHARS_PER_TOKEN, CHUNK_CONTEXT_RATIO, COLLAPSE_KEEP_RECENT_GROUPS,
    COLLAPSE_TOOL_RESULT_MIN_CHARS, COLLAPSE_TOOL_RESULT_PREVIEW_CHARS, COMPACTION_SYSTEM_PROMPT,
    CompactionPlan, Conversation, MESSAGE_OVERHEAD_TOKENS, SUMMARY_PREFIX, build_request_messages,
    build_summary_input, build_system_prompt, chunk_messages_for_window, collapse_old_tool_results,
    compaction_plan, estimate_text_tokens, estimate_tokens, estimate_tools_tokens,
    load_conversation, merge_context, needs_compaction, rebuild_conversation, split_atomic_groups,
    store_summary, summarize_history, summarize_with_fallback, tool_results_text,
};
pub use errors::{
    APPROVAL_TIMEOUT_CODE, COMPACTION_FAILED_CODE, CompactionError, MODEL_NOT_CONFIGURED_CODE,
    ProviderError, ProviderErrorCode, SESSION_ARCHIVED_CODE, STREAM_CURSOR_EXPIRED_CODE,
    SUBAGENT_TIMEOUT_CODE, TOOL_ITERATION_LIMIT_CODE, TURN_ACTIVE_CODE, TURN_TIMEOUT_CODE,
    UNEXPECTED_TOOL_CALL_CODE, WORKER_INTERRUPTED_CODE, error_code_for_failure,
    error_code_for_status, mentions_context_limit, model_not_configured_error,
    session_archived_error, stream_cursor_expired_error, turn_active_error,
};
pub use models::{
    ACTIVE_TURN_STATUSES, ASSISTANT_MODE_COORDINATOR, ASSISTANT_MODE_PAIR, ASSISTANT_MODES,
    AgentMessage, AgentSession, AgentStreamEvent, AgentToolCall, AgentTurn, AgentUsage,
    CURRENCY_USD, EVENT_AGENT_CONTEXT_COMPACTED, EVENT_AGENT_MESSAGE_ADDED,
    EVENT_AGENT_SESSION_ARCHIVED, EVENT_AGENT_SESSION_CREATED, EVENT_AGENT_TURN_CANCELLED,
    EVENT_AGENT_TURN_COMPLETED, EVENT_AGENT_TURN_FAILED, EVENT_AGENT_TURN_STARTED,
    EVENT_AGENT_TURN_WAITING_HUMAN, EVENT_AGENT_USAGE_RECORDED, EVENT_MODEL_ASSIGNMENT_UPDATED,
    EVENT_PROVIDER_CREATED, EVENT_PROVIDER_DELETED, EVENT_PROVIDER_MODEL_CREATED,
    EVENT_PROVIDER_MODEL_DELETED, EVENT_PROVIDER_MODEL_UPDATED, EVENT_PROVIDER_UPDATED,
    EVENT_SUBAGENT_COMPLETED, EVENT_SUBAGENT_STARTED, EVENT_TOOL_CALL_STARTED, FINAL_TURN_STATUSES,
    MAX_CHAIN_LENGTH, MESSAGE_ROLE_ASSISTANT, MESSAGE_ROLE_SUMMARY, MESSAGE_ROLE_TOOL,
    MESSAGE_ROLE_USER, MESSAGE_ROLES, ModelAssignment, ModelAssignmentTarget, ModelProvider,
    PROVIDER_TYPE_ANTHROPIC, PROVIDER_TYPE_OPENAI_COMPATIBLE, PROVIDER_TYPES, ProviderModel,
    ResolvedModel, SCOPE_PROJECT, SCOPE_ROLE, SCOPE_WORKSPACE, SESSION_ACTIVE, SESSION_ARCHIVED,
    SESSION_KIND_MAIN, SESSION_KIND_ROLE, SESSION_KIND_SUBAGENT, SESSION_KINDS,
    STREAM_APPROVAL_REQUESTED, STREAM_APPROVAL_RESOLVED, STREAM_DELTA, STREAM_EVENT_TYPES,
    STREAM_QUESTION_ANSWERED, STREAM_QUESTION_ASKED, STREAM_SUBAGENT_COMPLETED,
    STREAM_SUBAGENT_STARTED, STREAM_SURFACE_OPEN, STREAM_THINKING_DELTA,
    STREAM_TOOL_CALL_COMPLETED, STREAM_TOOL_CALL_STARTED, STREAM_TOOL_OUTPUT_CHUNK,
    STREAM_TURN_CANCELLED, STREAM_TURN_COMPLETED, STREAM_TURN_FAILED, STREAM_TURN_STARTED,
    STREAM_TURN_WAITING_HUMAN, SessionTotals, TERMINAL_TOOL_CALL_STATUSES, TOOL_CALL_CANCELLED,
    TOOL_CALL_DENIED, TOOL_CALL_FAILED, TOOL_CALL_PENDING_APPROVAL, TOOL_CALL_QUEUED,
    TOOL_CALL_RUNNING, TOOL_CALL_SUCCEEDED, TURN_CANCELLED, TURN_FAILED, TURN_QUEUED, TURN_RUNNING,
    TURN_SUCCEEDED, TURN_WAITING_HUMAN, TurnAttemptRecord, USAGE_PURPOSE_COMPACTION,
    USAGE_PURPOSE_SUBAGENT, USAGE_PURPOSE_TURN, USAGE_PURPOSES,
};
pub use providers::{
    ANTHROPIC_VERSION, ConnectionCheck, CreateModelInput, CreateProviderInput,
    FORBIDDEN_PROVIDER_HEADERS, MAX_TOKENS_PARAMS, ModelUpdateResult, ProviderUpdateResult,
    UpdateModelInput, UpdateProviderInput, anthropic_endpoint, check_provider_connection,
    create_model, create_provider, delete_model, delete_provider, get_model, get_provider,
    list_models, list_providers, provider_api_key, provider_legacy_v1_aad, provider_proxy_url,
    provider_proxy_v2_aad, provider_v2_aad, update_model, update_provider, validate_extra_headers,
    validate_max_tokens_param, validate_model_limits, validate_model_prices,
    validate_provider_type, validate_provider_urls_dns,
};
pub use runtime::{
    ExecuteTurnRequest, MAX_IDENTICAL_FAILING_CALLS, RunTurnJobHandler, TurnDeadLetterHook,
    TurnExecutionConfig, TurnState, UsageTarget, detect_failure_loop, execute_turn,
    fail_interrupted_turn, recover_expired_turns,
};
pub use sessions::{
    AddedMessage, DEFAULT_MESSAGE_PAGE_SIZE, DEFAULT_ROLE_SESSION_TITLE, DEFAULT_SESSION_PAGE_SIZE,
    DEFAULT_SESSION_TITLE, MAX_CLIENT_MESSAGE_ID_LENGTH, MAX_MESSAGE_PAGE_SIZE,
    MAX_SESSION_PAGE_SIZE, MAX_SESSION_TITLE_LENGTH, MAX_TOOL_CALL_PAGE_SIZE, MessagePage,
    PatchSessionInput, ToolResultRecord, add_message, add_tool_result_message, archive_session,
    create_role_session, create_session, create_subagent_session, find_message_by_client_id,
    get_session, get_session_by_id, list_messages, list_session_tool_calls, list_sessions,
    next_session_seq, patch_session, validate_assistant_mode, validate_session_title,
};
pub use sse::{MAX_SSE_FRAME_BYTES, MAX_SSE_LINE_BYTES, SseFrame, SseParser, parse_sse_stream};
pub use stream::{
    BatchedDelta, CLEANUP_STREAM_JOB, DeltaBatcher, MAX_DELTA_BATCH_CHARS, MIN_DELTA_BATCH_MS,
    StreamCleanupHandler, append_stream_event, approval_requested_data, approval_resolved_data,
    cleanup_old_stream_events, collect_turn_text, oldest_stream_seq, question_answered_data,
    question_asked_data, read_stream_events, stream_cursor_expired, subagent_completed_data,
    subagent_started_data, surface_open_data, tool_call_completed_data, tool_call_started_data,
    tool_output_chunk_data, turn_completed_data,
};
pub use subagents::{
    MAX_ALLOWED_TOOLS, MAX_SUBAGENT_SUMMARY_CHARS, SUBAGENT_EMPTY_ANSWER, SUBAGENT_TITLE,
    SUBAGENT_TOOL_NAME, SubagentOutcome, SubagentRequest, filter_subagent_tool_definitions,
    run_subagent, truncate_subagent_output,
};
pub use tool_contract::{
    EmptyToolExecutor, NoopRuntimeHooks, RoleContext, SuspendTrigger, ToolBatchOutcome,
    ToolCallInput, ToolCallOutput, ToolDefinition, ToolKind, ToolMode, ToolSpec,
    TurnExecutorBuildRequest, TurnRuntimeHooks, TurnToolExecutor, WaitingHumanRecord,
    default_cancel_turn_artifacts,
};
pub use transcript::{
    ContentBlock, INTERRUPTED_TOOL_ERROR_CODE, INTERRUPTED_TOOL_MESSAGE,
    SYNTHETIC_CONTINUE_USER_MESSAGE, TranscriptDialect, TranscriptMessage, TranscriptRole,
    deserialize_blocks, sanitize_transcript, serialize_blocks,
};
pub use turns::{
    PendingWipCleanup, RESUME_TURN_JOB, RUN_TURN_JOB, SendMessageResult, TURN_CANCEL_CHANNEL,
    cancel_turn, complete_turn, create_step_turn, enqueue_resume_turn, fail_turn, find_active_turn,
    get_turn, get_turn_opt, is_turn_cancelled, mark_running, request_cancel, request_cancel_pool,
    send_message, start_child_turn, suspend_turn, validate_turn_transition,
};
pub use urls::{
    ParsedBaseUrl, ParsedProxyUrl, ProviderHttpTimeouts, ValidatedTargetUrl,
    build_pinned_http_client, is_blocked_address, is_blocked_proxy_address, is_global_ipv4,
    is_global_ipv6, mask_proxy_url, parse_base_url_syntax, parse_proxy_url,
    resolve_and_validate_host, resolve_and_validate_proxy_host, resolve_host, unwrap_ipv4_mapped,
    validate_and_resolve_provider_url, validate_provider_base_url,
    validate_provider_base_url_syntax, validate_provider_proxy_url,
    validate_provider_proxy_url_syntax,
};
pub use usage::{
    COST_SCALE, Cost, RecordUsageInput, TOKENS_PER_PRICE_UNIT, TurnUsageTotals, calculate_cost,
    get_session_totals, get_turn_usage_totals, list_session_usage, quantize_cost, record_usage,
};
