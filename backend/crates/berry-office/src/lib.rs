//! `berry-office` — доменный слой офиса задач: контракты, модели БД, профили и навыки
//! агентов, системные промпты с редакцией секретов, реестр 10 поверхностей, персональные
//! уведомления, артефакты и ревизии, вопросы, единая очередь подтверждений, очереди человека,
//! задачи/карточки/отмена, сигналы DAG-движку, `OfficeApprovalBackend`, `OfficeTaskGitHook`
//! и `OfficeToolProvider`.

pub mod approvals;
pub mod artifacts;
pub mod contracts;
pub mod models;
pub mod notifications;
pub mod profiles;
pub mod questions;
pub mod queues;
pub mod roles;
pub mod surfaces;
pub mod tasks;
pub mod tools;
pub mod workflow_signals;

pub use approvals::{
    APPROVAL_STATUS_ALL, ApprovalListFilter, DEFAULT_APPROVAL_LIMIT, DecideApprovalInput,
    MAX_APPROVAL_LIMIT, OfficeApprovalBackend, RequestApprovalInput, approval_expiry,
    cancel_approval, cancel_node_approvals, cancel_pending_turn_approvals, cancel_task_approvals,
    decide_approval, default_approval_timeout, expire_approval, expire_overdue_approvals,
    get_approval_opt, get_approval_with_scope, list_approvals, list_task_approvals,
    request_approval, validate_approval_links,
};
pub use artifacts::{
    ArtifactDetail, ArtifactRevisionView, CreateArtifactInput, DEFAULT_SURFACE_ARTIFACT_MAX_BYTES,
    MAX_ARTIFACT_CONTENT_BYTES, MAX_ARTIFACT_TITLE_LENGTH, MAX_ARTIFACT_URL_LENGTH,
    PULL_REQUEST_KEYS, artifact_content_length, clean_artifact_metadata, create_artifact,
    diff_line_counts, enrich_view_metadata, get_artifact, get_artifact_raw,
    list_artifact_revisions, list_task_artifacts, to_artifact_detail, to_revision_view,
    truncate_utf8_bytes, update_spec_artifact, validate_artifact_title, validate_content_and_url,
    validate_external_url,
};
pub use contracts::{
    ACTION_APPROVAL_DECIDE, ACTION_APPROVAL_READ, ACTION_ARTIFACT_READ, ACTION_COO_READ,
    ACTION_IMP_READ, ACTION_IMP_TRIAGE, ACTION_QUESTION_ANSWER, ACTION_QUESTION_READ,
    ACTION_SURFACE_READ, ACTION_TASK_READ, ACTION_TASK_WRITE, ACTION_TOOL_READ,
    ACTION_WORKFLOW_READ, APPROVAL_APPROVED, APPROVAL_CANCELLED, APPROVAL_DECISIONS,
    APPROVAL_DENIED, APPROVAL_EXPIRED, APPROVAL_KIND_PLAN_CHANGE, APPROVAL_KIND_TASK_ACCEPTANCE,
    APPROVAL_KIND_TOOL_CALL, APPROVAL_KINDS, APPROVAL_PENDING, APPROVAL_STATUSES, ARTIFACT_DIFF,
    ARTIFACT_FILE, ARTIFACT_KINDS, ARTIFACT_LINK, ARTIFACT_PULL_REQUEST, ARTIFACT_REPORT,
    ARTIFACT_SPEC, ApprovalDecision, ApprovalKind, ApprovalStatus, ArtifactKind, DECISION_APPROVE,
    DECISION_DENY, ERROR_ACCEPTANCE_DENIED, ERROR_APPROVAL_TIMEOUT, ERROR_HANDOFF_ALREADY_DONE,
    ERROR_HANDOFF_NOT_ALLOWED, ERROR_INVALID_ARGUMENTS, ERROR_INVALID_HANDOFF_PAYLOAD,
    ERROR_INVALID_SURFACE, ERROR_NO_HANDOFF, ERROR_QUESTION_ALREADY_PENDING,
    ERROR_QUESTION_TIMEOUT, ERROR_STEP_LIMIT_REACHED, ERROR_TASK_BUSY, EVENT_APPROVAL_APPROVED,
    EVENT_APPROVAL_CANCELLED, EVENT_APPROVAL_DENIED, EVENT_APPROVAL_EXPIRED,
    EVENT_APPROVAL_REQUESTED, EVENT_ARTIFACT_CREATED, EVENT_ARTIFACT_UPDATED,
    EVENT_HANDOFF_CREATED, EVENT_NOTIFICATION_CREATED, EVENT_PROFILE_CREATED,
    EVENT_PROFILE_DELETED, EVENT_PROFILE_UPDATED, EVENT_QUESTION_ANSWERED, EVENT_QUESTION_ASKED,
    EVENT_QUESTION_CANCELLED, EVENT_QUESTION_EXPIRED, EVENT_ROLE_UPDATED, EVENT_SKILL_CREATED,
    EVENT_SKILL_DELETED, EVENT_SKILL_UPDATED, EVENT_TASK_CANCELLED, EVENT_TASK_COMMENT_ADDED,
    EVENT_TASK_CREATED, EVENT_TASK_STATUS_CHANGED, EVENT_TASK_STEP_FINISHED,
    EVENT_TASK_STEP_RESUMED, EVENT_TASK_STEP_STARTED, EVENT_TASK_STEP_STATUS_CHANGED,
    EVENT_WORKFLOW_PLAN_VERSION_ACTIVATED, EVENT_WORKFLOW_VERSION_APPROVED,
    EVENT_WORKFLOW_VERSION_EXPIRED, EVENT_WORKFLOW_VERSION_REJECTED,
    NOTIFICATION_ACCEPTANCE_REQUESTED, NOTIFICATION_APPROVAL_REQUESTED, NOTIFICATION_IMP_PROPOSED,
    NOTIFICATION_KINDS, NOTIFICATION_QUESTION_ASKED, NOTIFICATION_TASK_BLOCKED,
    NOTIFICATION_TASK_DONE, NotificationKind, OFFICE_ERROR_CODES, PlanChangeHandler,
    QUESTION_ANSWERED, QUESTION_CANCELLED, QUESTION_EXPIRED, QUESTION_PENDING, QUESTION_STATUSES,
    QuestionStatus, RecipientResolver, RecipientSurfaceAuthorizer, STEP_ACTIVE_STATUSES,
    STEP_CANCELLED, STEP_FAILED, STEP_FINAL_STATUSES, STEP_QUEUED, STEP_REASON_ACCEPTANCE,
    STEP_REASON_QUESTION, STEP_REASON_TURN_STARTED, STEP_RUNNING, STEP_SOURCE_AGENT,
    STEP_SOURCE_HUMAN, STEP_SOURCES, STEP_STATUSES, STEP_SUCCEEDED, STEP_WAITING_HUMAN,
    StartTaskExecutionInput, StartedTaskExecution, StepStatus, SurfaceAuthorizer,
    TASK_AWAITING_ACCEPTANCE, TASK_BLOCKED, TASK_BLOCKED_ON_HUMAN, TASK_CANCELLED, TASK_DONE,
    TASK_FINAL_STATUSES, TASK_IN_PROGRESS, TASK_NEW, TASK_STATUSES, TaskExecutionStarter,
    TaskStatus, TurnWaitingHumanHooks,
};
pub use models::{
    ActionStatuses, AgentProfile, Approval, ApprovalQueueEntry, Artifact, ArtifactRevision,
    HandoffEntry, HumanQueues, Notification, ProjectSkill, Question, QueueCounts, Task, TaskCard,
    TaskComment, TaskStep, TaskSummary, TimelineEntry,
};
pub use notifications::{
    CreateNotificationInput, FanoutNotificationInput, MAX_NOTIFICATIONS_LIMIT, create_notification,
    fanout_notifications, list_notifications, mark_all_notifications_read, mark_notification_read,
    unread_count, validate_notification_links,
};
pub use profiles::{
    ArtifactContext, CreateProfileInput, CreateSkillInput, DEFAULT_TASK_TITLE, GraphNodeContext,
    HandoffInput, MAX_REPO_RULE_FILE_BYTES, QuestionAnswer, REPO_RULE_FILES, ResolvedProfile,
    RoleContextBuildOptions, SkillContext, SystemPromptInput, UpdateProfileInput, UpdateSkillInput,
    build_role_context, build_system_prompt, create_profile, create_skill, delete_project_profile,
    delete_skill, ensure_profile_events_registered, known_profile_keys, list_project_profiles,
    list_project_skills, load_repo_rules_for_project, load_repo_rules_from_dir, load_skills_by_ids,
    resolve_profile, resolve_profile_precedence, resolve_project_mirror_dir, split_handoff_input,
    update_skill, upsert_project_profile, validate_role_key, validate_skill_slug,
    validate_tool_groups,
};
pub use questions::{
    AskQuestionInput, DEFAULT_QUESTIONS_LIMIT, MAX_QUESTIONS_LIMIT, answer_question, ask_question,
    cancel_node_questions, cancel_pending_turn_questions, cancel_question, cancel_task_questions,
    expire_overdue_questions, expire_question, get_question, list_project_questions,
    question_expiry, validate_question_text,
};
pub use queues::{
    effective_queue_limit, get_action_statuses, get_workspace_queues, pending_approvals,
    pending_questions,
};
pub use roles::{
    ALL_ROLE_KEYS, BuiltinRoleDefinition, CANONICAL_ROLE_KEYS, COORDINATOR_TOOLS, GIT_WRITE_TOOLS,
    LEGACY_ROLE_KEYS, OFFICE_ACCEPTANCE_TOOLS, OFFICE_CORE_TOOLS, OFFICE_TOOL_ARTIFACT_CREATE,
    OFFICE_TOOL_ARTIFACT_LIST, OFFICE_TOOL_ASK_HUMAN, OFFICE_TOOL_HANDOFF, OFFICE_TOOL_NAMES,
    OFFICE_TOOL_OPEN_SURFACE, OFFICE_TOOL_REQUEST_ACCEPTANCE, OFFICE_TOOL_TASK_COMMENT,
    OFFICE_TOOL_TASK_CREATE, OPS_TOOLS, PAIR_MODE_TOOLS, REPO_READ_TOOLS, REPO_WRITE_TOOLS,
    ROLE_ANALYST, ROLE_CEO, ROLE_COO, ROLE_COORDINATOR, ROLE_DEVELOPER, ROLE_ENGINEER, ROLE_OPS,
    ROLE_PLANNER, ROLE_QA_E2E, ROLE_REVIEWER, ROLE_TEAM_LEAD, ROLE_TESTER, SHELL_TOOLS,
    SUBAGENTS_TOOLS, TOOL_APPLY_PATCH, TOOL_COO_LIST_IMPROVEMENTS, TOOL_COO_LIST_INCIDENT_SAMPLES,
    TOOL_COO_QUERY_METRICS, TOOL_COO_READ_PROFILE_CONFIG, TOOL_COO_READ_WORKFLOW_PLAN,
    TOOL_DELETE_FILE, TOOL_EDIT_FILE, TOOL_FS_LIST, TOOL_FS_READ, TOOL_FS_SEARCH, TOOL_FS_WRITE,
    TOOL_GIT_COMMIT, TOOL_GIT_DIFF, TOOL_GIT_LOG, TOOL_GIT_OPEN_PR, TOOL_GIT_PUSH, TOOL_GIT_STATUS,
    TOOL_GLOB_FILES, TOOL_GREP_SEARCH, TOOL_GROUP_GIT_WRITE, TOOL_GROUP_NAMES,
    TOOL_GROUP_OFFICE_ACCEPTANCE, TOOL_GROUP_OFFICE_CORE, TOOL_GROUP_OPS, TOOL_GROUP_REPO_READ,
    TOOL_GROUP_REPO_WRITE, TOOL_GROUP_SHELL, TOOL_GROUP_SUBAGENTS, TOOL_GROUP_WORKFLOW_PLAN,
    TOOL_GROUPS, TOOL_IMP_CREATE, TOOL_MOVE_FILE, TOOL_READ_FILE, TOOL_SHELL_EXEC,
    TOOL_SUBAGENT_SPAWN, TOOL_WORKFLOW_PLAN, TOOL_WRITE_FILE, WORKFLOW_PLAN_TOOLS,
    builtin_role_exists, builtin_tool_groups, canonical_role_key, get_builtin_role, is_office_tool,
    is_pair_assistant_mode, is_valid_assistant_mode, is_valid_tool_group,
    pair_mode_role_definition, pair_mode_session_branch, resolve_tool_names, reverse_role_aliases,
    role_alias_candidates, role_aliases_for_chain, tool_group_tools,
};
pub use surfaces::{
    PLACEHOLDER_ARTIFACT, PLACEHOLDER_IMP, PLACEHOLDER_PROJECT, PLACEHOLDER_TASK,
    PLACEHOLDER_WORKSPACE, SETTINGS_SECTIONS, SURFACE_DESCRIPTORS, SURFACE_KEYS,
    SURFACE_SCOPE_PROJECT, SURFACE_SCOPE_WORKSPACE, SurfaceDescriptor, ValidatedSurfaceOpen,
    is_surface_key, surface_descriptor, surface_path, validate_surface_open,
};
pub use tasks::{
    CreateTaskInput, MAX_TASK_TITLE_LENGTH, OfficeTaskGitHook, TIMELINE_APPROVAL,
    TIMELINE_ARTIFACT, TIMELINE_COMMENT, TIMELINE_HANDOFF, TIMELINE_QUESTION, TIMELINE_STEP,
    add_task_comment, build_handoffs, build_timeline, cancel_step, cancel_task, change_task_status,
    create_step, create_task, finish_step, get_task, get_task_by_id, get_task_card,
    list_project_tasks, resume_step, validate_task_title, validate_task_transition,
    wait_step_for_human,
};
pub use tools::{
    ArtifactCreateTool, ArtifactListTool, AskHumanTool, HandoffTool, OfficeToolProvider,
    OpenSurfaceTool, RequestAcceptanceTool, TaskCommentTool, TaskCreateTool, artifact_create_spec,
    artifact_list_spec, ask_human_spec, handoff_spec, office_tool_specs, open_surface_spec,
    request_acceptance_spec, task_comment_spec, task_create_spec,
};
pub use workflow_signals::{
    SIGNAL_MAX_ATTEMPTS, SIGNAL_QUEUE, TaskRun, WORKFLOW_ADVANCE_JOB, WORKFLOW_CANCEL_JOB,
    active_run_id, latest_run_status, signal_advance, signal_cancel, task_run,
};
