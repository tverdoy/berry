//! `berry-workflow` — единый durable DAG-движок задач: контракты, модели БД,
//! статический валидатор планов и `plan_change`, каталог из 4 встроенных плейбуков,
//! управление версиями планов, бюджеты/лимиты/circuit breaker, live `steering`,
//! рантайм исполнения узлов (`agent`, `gate`, `command_gate`, `question`, `human_approval`,
//! `parallel_fanout`, `join`, `merge`), цикл восстановления `execution.recover`,
//! обработчики `berry-worker` и провайдер тулзов `WorkflowToolProvider`.

pub mod budgets;
pub mod contracts;
pub mod engine;
pub mod models;
pub mod plans;
pub mod playbooks;
pub mod recover;
pub mod steering;
pub mod tools;
pub mod validation;

pub use budgets::{
    BudgetCheckResult, BudgetUpdateInput, CircuitBreakerStatus, EffectiveLimits,
    IterationCheckResult, LIMIT_COST_USD, LIMIT_KEYS, LIMIT_MAX_ITERATIONS, LIMIT_MAX_REWORK,
    LIMIT_TOKENS, ReworkCheckResult, RunSpend, check_circuit_breaker, check_iteration_limit,
    check_rework_limit, check_task_budgets, compute_task_spend, effective_run_limits,
    evaluate_budget, evaluate_circuit_breaker, increment_run_spend_for_turn, publish_stop_event,
    record_run_usage, resolve_limits, settings_limits, update_run_budget,
};
pub use contracts::{
    CommandGateFailOutcome, EDGE_CONDITIONS, ERROR_APPROVAL_TIMEOUT, ERROR_BUDGET_EXHAUSTED,
    ERROR_CANCELLED, ERROR_CIRCUIT_BREAKER_OPEN, ERROR_COMMAND_GATE_FORBIDDEN, ERROR_EXECUTOR_LOST,
    ERROR_HANDOFF_NOT_IN_PLAN, ERROR_INVALID_HANDOFF_PAYLOAD, ERROR_INVALID_PLAN,
    ERROR_ITERATION_LIMIT_REACHED, ERROR_MERGE_CONFLICT, ERROR_MODEL_NOT_CONFIGURED,
    ERROR_NO_HANDOFF, ERROR_NO_ROUTE, ERROR_NODE_EXECUTION_ERROR, ERROR_NODE_TIMEOUT,
    ERROR_OUTCOME_REQUIRED, ERROR_PLAN_CHANGE_CONFLICT, ERROR_PLAN_NOT_FOUND,
    ERROR_QUESTION_TIMEOUT, ERROR_REWORK_LIMIT_REACHED, ERROR_TOOL_ITERATION_LIMIT,
    ERROR_TURN_TIMEOUT, ERROR_UNEXPECTED_TOOL_CALL, ERROR_WORKER_INTERRUPTED,
    EVENT_PLAYBOOK_CREATED, EVENT_PLAYBOOK_DELETED, EVENT_PLAYBOOK_UPDATED,
    EVENT_WORKFLOW_BUDGET_CHANGED, EVENT_WORKFLOW_BUDGET_EXHAUSTED, EVENT_WORKFLOW_LIMITS_REACHED,
    EVENT_WORKFLOW_NODE_FINISHED, EVENT_WORKFLOW_NODE_STARTED, EVENT_WORKFLOW_PLAN_CREATED,
    EVENT_WORKFLOW_PLAN_VERSION_ACTIVATED, EVENT_WORKFLOW_RUN_CANCELLED,
    EVENT_WORKFLOW_RUN_FINISHED, EVENT_WORKFLOW_RUN_STARTED, EVENT_WORKFLOW_STEERING_SENT,
    EVENT_WORKFLOW_VERSION_APPROVED, EVENT_WORKFLOW_VERSION_CREATED,
    EVENT_WORKFLOW_VERSION_EXPIRED, EVENT_WORKFLOW_VERSION_REJECTED, EdgeCondition,
    GATE_CHECK_ARTIFACT_COUNT_MIN, GATE_CHECK_ARTIFACT_EXISTS, GateCheck, GateCheckKind,
    JOIN_MODE_ALL_SUCCEEDED, JOIN_MODE_FAIL_FAST, JoinMode, LocSegment, MergeStrategy,
    NODE_EXEC_ACTIVE_STATUSES, NODE_EXEC_CANCELLED, NODE_EXEC_FAILED, NODE_EXEC_FINAL_STATUSES,
    NODE_EXEC_QUEUED, NODE_EXEC_RUNNING, NODE_EXEC_STATUSES, NODE_EXEC_SUCCEEDED,
    NODE_EXEC_WAITING_HUMAN, NODE_TYPE_AGENT, NODE_TYPE_COMMAND_GATE, NODE_TYPE_GATE,
    NODE_TYPE_HUMAN_APPROVAL, NODE_TYPE_JOIN, NODE_TYPE_MERGE, NODE_TYPE_PARALLEL_FANOUT,
    NODE_TYPE_QUESTION, NODE_TYPES, NON_RETRYABLE_ERROR_CODES, NodeExecStatus, NodeType,
    OUTCOME_CONFLICT, OUTCOME_FAILURE, OUTCOME_HUMAN_REJECT, OUTCOME_REWORK, OUTCOME_SUCCESS,
    PROVIDER_ERROR_CODES, PlanDefinition, PlanEdge, PlanLimits, PlanNode, PlanProblem,
    RETRYABLE_ERROR_CODES, REWORK_CONDITIONS, RUN_ACTIVE_STATUSES, RUN_CANCELLED, RUN_COMPLETED,
    RUN_FAILED, RUN_FINAL_STATUSES, RUN_RUNNING, RUN_STATUSES, RUN_STOP_CODES, RUN_WAITING_HUMAN,
    RunStatus, STOP_EVENT_CODES, VERSION_ACTIVE, VERSION_EXPIRED, VERSION_PENDING_APPROVAL,
    VERSION_REJECTED, VERSION_STATUSES, VERSION_SUPERSEDED, VersionStatus, is_retryable_error,
    is_rework_condition, plan_json_schema,
};
pub use engine::{
    COMMAND_GATE_OUTPUT_MAX_BYTES, CreateRunInput, EXECUTION_CANCEL_JOB, EXECUTION_RUN_NODE_JOB,
    EXECUTION_TICK_JOB, LEGACY_WORKFLOW_ADVANCE_JOB, LEGACY_WORKFLOW_CANCEL_JOB,
    LEGACY_WORKFLOW_NODE_JOB, MAX_ADVANCE_ROUNDS, WorkflowNodeRunnerConfig,
    WorkflowTaskExecutionStarter, WorkflowTurnHooks, active_executions, build_budget_response,
    build_run_view, cancel_execution_run, cancel_node_execution, claim_node_execution,
    complete_run, create_run, enqueue_node, enqueue_tick, expire_node_execution, fail_run,
    fanout_branch_name, find_active_run, finish_execution_by_turn, finish_node_execution,
    gate_check_passed, get_execution_opt, get_latest_run, get_run_opt, get_task_workflow_run,
    heartbeat_node_execution, list_run_executions, lose_node_executor, mark_node_waiting_human,
    max_retries_for, recompute_run_and_task_status, restart_run, restart_task_workflow_run,
    run_node_execution, should_retry, start_run_for_version, start_task_execution,
    tick_execution_run,
};
pub use models::{
    ExecutionRun, NodeExecution, NodeExecutionView, NodeSteeringNote, PlanSummaryView,
    PlaybookTemplate, ResolvedPlaybook, SteeringNoteView, WorkflowBudgetResponse, WorkflowPlan,
    WorkflowPlanResponse, WorkflowRunResponse, WorkflowRunView, WorkflowVersion,
    WorkflowVersionView,
};
pub use plans::{
    SaveWorkflowVersionInput, TaskPlan, WorkflowPlanChangeHandler, decide_version, expire_version,
    get_active_version, get_plan, get_task_workflow_plan, get_version_opt, save_workflow_version,
};
pub use playbooks::{
    BUILTIN_PLAYBOOK_SLUGS, CreatePlaybookInput, PLAYBOOK_CODE_REVIEW, PLAYBOOK_FEATURE_DELIVERY,
    PLAYBOOK_PARALLEL_FULLSTACK, PLAYBOOK_QUICK_FIX, UpdatePlaybookInput, builtin_playbook,
    builtin_playbooks, create_playbook, delete_project_playbook, ensure_playbook_events_registered,
    list_project_playbooks, resolve_playbook, resolved_from_row, single_role_plan_definition,
    upsert_project_playbook, validate_playbook_slug,
};
pub use recover::{
    EXECUTION_RECOVER_JOB, ExecutionCancelHandler, ExecutionRecoverHandler,
    ExecutionRunNodeHandler, ExecutionTickHandler, LEGACY_WORKFLOW_RECOVER_JOB,
    RECOVER_INTERVAL_SECONDS, RecoveryReport, WorkflowNodeDeadLetterHook, recover_executions,
    register_workflow_handlers,
};
pub use steering::{
    MAX_STEERING_CONTENT_CHARS, create_steering_note, list_task_steering_notes,
    pop_pending_steering_notes_for_turn,
};
pub use tools::{
    ActiveWorkflowNodeContext, DEFAULT_HANDOFF_OUTCOMES, WORKFLOW_HANDOFF_TOOL_NAME,
    WORKFLOW_PLAN_TOOL_NAME, WorkflowHandoffTool, WorkflowPlanTool, WorkflowToolProvider,
    build_workflow_handoff_spec, resolve_active_node_context, validate_handoff_envelope,
    workflow_plan_spec,
};
pub use validation::{
    PROBLEM_AMBIGUOUS_EDGES, PROBLEM_COMMAND_GATE_FORBIDDEN, PROBLEM_DUPLICATE_NODE_KEY,
    PROBLEM_INVALID_FANOUT, PROBLEM_INVALID_JOIN, PROBLEM_INVALID_START_NODE,
    PROBLEM_INVALID_STRUCTURE, PROBLEM_LIMIT_ABOVE_DEFAULT, PROBLEM_NO_TERMINAL_PATH,
    PROBLEM_PLAN_TOO_LARGE, PROBLEM_UNBOUNDED_CYCLE, PROBLEM_UNKNOWN_EDGE_SOURCE,
    PROBLEM_UNKNOWN_EDGE_TARGET, PROBLEM_UNKNOWN_NODE_TYPE, PROBLEM_UNKNOWN_ROLE,
    PROBLEM_UNREACHABLE_NODE, PlanValidation, allowed_agent_outcomes, find_plan_change_conflicts,
    invalid_plan_error, validate_plan_change, validate_plan_definition, validate_plan_raw,
};
