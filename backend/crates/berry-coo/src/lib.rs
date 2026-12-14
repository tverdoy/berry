//! `berry-coo` — слой Engineering Ops (COO) и замкнутого цикла улучшений:
//! контракты и доменные ошибки, модели `sqlx::FromRow` и DTO, идемпотентная проекция
//! телеметрии `coo_metrics` (`coo_observations`), точные `percentile_cont(0.5/0.9)` метрики
//! с 1-го дня, детерминированный read-only монитор здоровья доски, двухуровневая детекция
//! аномалий (Tier 1 / Tier 2), строгий allowlist доказательств находок и предложений (IMP),
//! атомарный триаж (`FOR UPDATE`) с cooldown и оценкой эффекта, цикл анализа с обработчиками
//! `berry-worker` и провайдер 6 COO-тулзов `CooToolProvider`.

pub mod analysis;
pub mod contracts;
pub mod detection;
pub mod findings;
pub mod health;
pub mod improvements;
pub mod metrics;
pub mod models;
pub mod projection;
pub mod tools;
pub mod triage;

pub use analysis::{
    AnalysisOutcome, COO_ANALYZE_JOB, COO_ANALYZE_PROJECT_JOB, COO_SESSION_TITLE,
    CooAnalyzeFanoutHandler, CooAnalyzeProjectHandler, RESULT_REUSED, RESULT_SUCCEEDED,
    RunAnalysisInput, build_analysis_context, fanout_coo_analyses, finalize_analysis_by_turn,
    register_coo_handlers, run_project_analysis,
};
pub use contracts::{
    ALLOWED_CODE_KEYS, ALLOWED_EVIDENCE_KEYS, ALLOWED_TIME_KEYS, ANALYSIS_FAILED, ANALYSIS_RUNNING,
    ANALYSIS_STATUSES, ANALYSIS_SUCCEEDED, AnalysisStatus, AnalysisTrigger, CONSISTENCIES,
    CONSISTENCY_CURRENT, CONSISTENCY_EVENTUAL, COO_ERROR_CODES, Consistency, CooError, DECISIONS,
    ERROR_FINDING_NOT_OPEN, ERROR_IMP_ALREADY_CONVERTED, ERROR_IMP_ALREADY_DECIDED,
    ERROR_IMP_ALREADY_OPEN, ERROR_IMP_COOLDOWN_ACTIVE, ERROR_IMP_NOT_ACCEPTED,
    ERROR_INVALID_ARGUMENTS, ERROR_INVALID_EVIDENCE, ERROR_INVALID_FINDINGS,
    ERROR_PROJECTION_LAGGED, ERROR_TOO_MANY_FINDINGS, EVENT_AGENT_USAGE_RECORDED,
    EVENT_APPROVAL_APPROVED, EVENT_APPROVAL_DENIED, EVENT_APPROVAL_EXPIRED,
    EVENT_APPROVAL_REQUESTED, EVENT_COO_ANALYSIS_FINISHED, EVENT_COO_ANALYSIS_STARTED,
    EVENT_COO_FINDING_DETECTED, EVENT_IMP_CONVERTED, EVENT_IMP_CREATED, EVENT_IMP_DECIDED,
    EVENT_QUESTION_ANSWERED, EVENT_QUESTION_ASKED, EVENT_QUESTION_EXPIRED,
    EVENT_TASK_STEP_FINISHED, EVENT_WORKFLOW_ATTEMPT_FINISHED, EVENT_WORKFLOW_NODE_FINISHED,
    EVENT_WORKFLOW_RUN_CANCELLED, EVENT_WORKFLOW_RUN_FINISHED, EVIDENCE_FINDING_KEYS,
    EVIDENCE_METRIC_KEYS, EVIDENCE_TOP_KEYS, EVIDENCE_WINDOW_KEYS, FINDING_CONVERTED,
    FINDING_DISMISSED, FINDING_KIND_COST_OVERRUN, FINDING_KIND_CYCLE_TIME_OUTLIER,
    FINDING_KIND_FAILURE_CLUSTER, FINDING_KIND_HUMAN_WAIT_OVERRUN, FINDING_KIND_IMP_TRIAGE_STALLED,
    FINDING_KIND_REWORK_SPIKE, FINDING_KIND_STUCK, FINDING_KINDS, FINDING_OPEN, FINDING_STATUSES,
    FindingKind, FindingSeverity, FindingStatus, IMP_ACCEPTED, IMP_ALLOWED_EVIDENCE_KEYS,
    IMP_CATEGORIES, IMP_CATEGORY_ENVIRONMENT, IMP_CATEGORY_MODEL, IMP_CATEGORY_PLAYBOOK,
    IMP_CATEGORY_POLICY, IMP_CATEGORY_PROCESS, IMP_CATEGORY_PROMPT, IMP_CONVERTED,
    IMP_OPEN_STATUSES, IMP_PROPOSED, IMP_REJECTED, IMP_STATUSES, IMPACT_IMPROVED,
    IMPACT_INSUFFICIENT_DATA, IMPACT_NO_CHANGE, IMPACT_PENDING, IMPACT_REGRESSED, IMPACT_STATUSES,
    ImpCategory, ImpDecision, ImpStatus, ImpactStatus, METRIC_CYCLE_TIME, METRIC_FAILURE_REASON,
    METRIC_HUMAN_WAIT, METRIC_KEYS, METRIC_REWORK_RATE, METRIC_STEP_CYCLE_TIME, METRIC_TASK_COST,
    MetricKey, OBS_KIND_HUMAN_WAIT, OBS_KIND_NODE, OBS_KIND_RUN, OBS_KIND_RUN_CANCELLED,
    OBS_KIND_USAGE, OBSERVATION_KINDS, ObservationKind, REASON_PROJECTION_LAGGED, SEVERITIES,
    SEVERITY_CRITICAL, SEVERITY_INFO, SEVERITY_WARNING, SOURCE_EVENT_TYPES, SUBJECT_APPROVAL,
    SUBJECT_ATTEMPT, SUBJECT_IMP, SUBJECT_MODEL, SUBJECT_NODE, SUBJECT_NODE_TYPE, SUBJECT_PROJECT,
    SUBJECT_QUESTION, SUBJECT_ROLE, SUBJECT_RUN, SUBJECT_TASK, SUBJECT_TYPES, SubjectType,
    TRIGGER_MANUAL, TRIGGER_PERIODIC, TRIGGERS, WAIT_KIND_PLAN_CHANGE, WAIT_KIND_QUESTION,
    WAIT_KIND_TASK_ACCEPTANCE, WAIT_KINDS, coo_code_of, is_source_event_type,
};
pub use detection::{
    AnomalyBaseline, DetectedFinding, DetectionThresholds, baseline_window, compute_baseline,
    detect_anomalies, detect_stuck, evaluate_cost, evaluate_cycle_time, evaluate_failures,
    evaluate_human_wait, evaluate_rework, median, merged_median, share, threshold_from_delta,
    threshold_from_factor,
};
pub use findings::{
    DEFAULT_FINDINGS_LIMIT, FindingListFilter, MAX_FINDINGS_LIMIT, RecordFindingInput,
    RecordedFinding, list_project_findings, record_finding, validate_evidence,
};
pub use health::{
    HEALTH_ACTIVE_RUN_STATUSES, HEALTH_TASK_STATUSES, NON_PROGRESS_EVENT_TYPES,
    get_project_board_health, is_imp_triage_stalled, is_run_stalled, is_task_stalled,
};
pub use improvements::{
    CreateImprovementInput, MAX_DEDUP_KEY_LENGTH, MAX_IMP_TITLE_LENGTH, build_metric_snapshot,
    compose_evidence, compute_dedup_key, create_improvement, extract_metric_value, load_findings,
    max_severity, parse_finding_ids, select_matching_series, validate_improvement_evidence,
};
pub use metrics::{
    COST_SOURCE_AGENT_USAGE, COST_SOURCE_RUN, MAX_WINDOW_DAYS, MetricsQueryFilter, P50, P90,
    TaskCost, closed_window, exact_percentile, get_project_metrics, metrics_freshness, read_series,
    read_task_costs_in_window, rolling_window, task_cost,
};
pub use models::{
    BoardHealthReport, CooAnalysis, CooAnalysisSummary, CooFinding, CooMetricsResponse,
    CooObservation, FindingBrief, HealthAlert, Improvement, ImprovementCard, ImprovementSummary,
    MetricSeries,
};
pub use projection::{
    COO_METRICS_PROJECTION_NAME, COST_BOUNDS, CooMetricsProjection, DURATION_BOUNDS,
    NewObservation, REWORK_OUTCOMES, WaitLookupSpec, bucket_start, build_human_wait_observation,
    build_node_observation, build_run_observation, build_usage_observation, checkpoint_cursor_conn,
    project_freshness, wait_lookup_spec,
};
pub use tools::{
    CooListImprovementsTool, CooListIncidentSamplesTool, CooQueryMetricsTool,
    CooReadProfileConfigTool, CooReadWorkflowPlanTool, CooToolProvider, DIAGNOSTIC_TOOL_NAMES,
    ERROR_TOOL_FAILED, ImpCreateTool, coo_list_improvements_spec, coo_list_incident_samples_spec,
    coo_query_metrics_spec, coo_read_profile_config_spec, coo_read_workflow_plan_spec,
    coo_tool_specs, diagnostic_tool_specs, imp_create_spec,
};
pub use triage::{
    DEFAULT_IMPROVEMENTS_LIMIT, IMPACT_CHANGE_TOLERANCE, IMPACT_MIN_SAMPLES, ImprovementListFilter,
    MAX_IMPROVEMENTS_LIMIT, build_converted_task_description, check_pending_impacts,
    classify_impact, convert_improvement_to_task, decide_improvement, evaluate_improvement_impact,
    get_improvement, get_improvement_card, list_improvements, list_task_improvements,
    load_improvement_findings,
};
