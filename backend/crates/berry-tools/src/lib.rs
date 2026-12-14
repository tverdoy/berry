//! `berry-tools` — каталог базовых тулзов, политики проектов, `Berry Egress Proxy`,
//! контейнерная песочница Docker, хостовое git-зеркало, git-провайдеры, MCP `2025-03-26`
//! и исполнитель батча вызовов тулзов (`ToolExecutorImpl` -> `berry_agent::TurnToolExecutor`).

pub mod builtin;
pub mod catalog;
pub mod contracts;
pub mod egress_proxy;
pub mod executor;
pub mod git;
pub mod mcp;
pub mod policy;
pub mod sandbox;

pub use builtin::{
    ApplyPatchTool, CoreToolProvider, DeleteFileTool, EditFileTool, FsListTool, FsReadTool,
    FsSearchTool, FsWriteTool, GitCommitTool, GitDiffTool, GitLogTool, GitOpenPrTool, GitPushTool,
    GitStatusTool, GlobFilesTool, GrepSearchTool, MoveFileTool, ReadFileTool, ShellExecTool,
    SubagentSpawnTool, WriteFileTool, core_builtin_handlers, format_shell_output,
};
pub use catalog::{
    SHELL_EXEC_TOOL_NAME, SUBAGENT_TOOL_NAME, ToolCategory, apply_patch_spec, core_builtin_specs,
    delete_file_spec, edit_file_spec, find_core_spec, fs_list_spec, fs_read_spec, fs_search_spec,
    fs_write_spec, git_commit_spec, git_diff_spec, git_log_spec, git_open_pr_spec, git_push_spec,
    git_status_spec, glob_files_spec, grep_search_spec, move_file_spec, read_file_spec,
    shell_exec_spec, subagent_spawn_spec, tool_category, write_file_spec,
};
pub use contracts::{
    APPROVAL_APPROVED, APPROVAL_CANCELLED, APPROVAL_DENIED, APPROVAL_EXPIRED, APPROVAL_PENDING,
    APPROVAL_STATUSES, ApprovalBackend, ApprovalDecision, CommandRules, ENV_BUILD_BUILDING,
    ENV_BUILD_FAILED, ENV_BUILD_IDLE, ENV_BUILD_READY, ENV_BUILD_STATUSES, EVENT_ENVIRONMENT_BUILT,
    EVENT_ENVIRONMENT_CONFIGURED, EVENT_GIT_PULL_REQUEST_OPENED, EVENT_GIT_PULL_REQUEST_UPDATED,
    EVENT_MCP_SERVER_CREATED, EVENT_MCP_SERVER_DELETED, EVENT_MCP_SERVER_UPDATED,
    EVENT_REPOSITORY_CONFIGURED, EVENT_REPOSITORY_REMOVED, EVENT_REPOSITORY_UPDATED,
    EVENT_SANDBOX_RUN_FAILED, EVENT_SANDBOX_RUN_STARTED, EVENT_SANDBOX_RUN_STOPPED,
    EVENT_TOOL_CALL_COMPLETED, EVENT_TOOL_CALL_STARTED, EVENT_TOOL_POLICY_UPDATED,
    GIT_PROVIDER_GITEA, GIT_PROVIDER_GITHUB, GIT_PROVIDER_GITLAB, GIT_PROVIDERS,
    LIVE_SANDBOX_STATUSES, MAX_COMMAND_PATTERN_LENGTH, MAX_COMMAND_PATTERNS_PER_BUCKET,
    MCP_NETWORK_EGRESS_PROXY, MCP_NETWORK_MODES, MCP_NETWORK_NONE, MCP_TRANSPORT_HTTP,
    MCP_TRANSPORT_STDIO, MCP_TRANSPORTS, OutputChunkSink, QuestionDecision, SANDBOX_CREATING,
    SANDBOX_DOCKER_MODE_LOCAL_ROOTFUL, SANDBOX_DOCKER_MODE_PROXY, SANDBOX_DOCKER_MODE_REMOTE,
    SANDBOX_DOCKER_MODE_ROOTLESS, SANDBOX_DOCKER_MODE_UNKNOWN, SANDBOX_DOCKER_MODES,
    SANDBOX_FAILED, SANDBOX_RUNNING, SANDBOX_STATUSES, SANDBOX_STOPPED, SANDBOX_STOPPING,
    SubagentSpawner, SuspendRequest, TaskGitHook, ToolApprovalRequest, ToolBinding,
    ToolBootstrapContext, ToolExecContext, ToolExecResult, ToolHandler, ToolProvider,
    ToolRegistryBuilder, ToolServices, evaluate_command_mode, has_redos_nested_quantifier,
};
pub use egress_proxy::{
    DEFAULT_ALLOW_PORTS, DEFAULT_BIND_HOST, DEFAULT_MAX_CONNECTIONS, DEFAULT_PORT,
    ENV_EGRESS_POLICY_SECRET, ENV_SANDBOX_EGRESS_POLICY_SECRET_ALIAS, EgressError, EgressPolicy,
    EgressProxyConfig, POLICY_WILDCARD_SENTINEL, ParsedRequestHead, PolicyResolver,
    bind_egress_proxy, build_policy_proxy_url, default_policy_resolver, derive_egress_policy_key,
    encode_policy_proxy_credential, extract_body_framing, filter_hop_by_hop, is_domain_allowed,
    is_public_ip, parse_allow_ports, parse_allowed_domains, parse_connect_authority, parse_headers,
    parse_proxy_authorization_policy, parse_request_head, proxy_env, proxy_env_with_domains,
    resolve_and_validate, resolve_and_validate_with, resolve_effective_policy,
    resolve_egress_policy_secret, serve_egress_proxy,
};
pub use executor::{
    BatchGroup, ERROR_APPROVAL_DENIED, ERROR_APPROVAL_TIMEOUT, ERROR_CODE_FALLBACK,
    ERROR_INVALID_ARGUMENTS, ERROR_INVALID_JSON_ARGUMENTS, ERROR_QUESTION_TIMEOUT,
    ERROR_SUBAGENT_APPROVAL_NOT_SUPPORTED, ERROR_TOOL_DISABLED, ERROR_TOOL_FAILED,
    ERROR_TOOL_NOT_FOUND, MAX_SPILL_BYTES, MAX_STREAM_CHUNK_CHARS, MIN_SECRET_LENGTH,
    ToolExecutorBuildInput, ToolExecutorImpl, TurnToolRegistry, cancel_open_tool_calls,
    collect_project_secrets, index_specs, partition_parallel_batches, redact_arguments,
    sanitize_error_code, spill_output_to_disk, tool_metric_label, truncate_result_explicit,
    validate_arguments,
};
pub use git::{
    DEFAULT_GITEA_API_URL, DEFAULT_GITHUB_API_URL, DEFAULT_GITLAB_API_URL, DEFAULT_LOG_LIMIT,
    GITHUB_API_VERSION, GitHubProvider, GitLabProvider, GitProvider, GitToolService, GiteaProvider,
    MAX_LOG_LIMIT, PROVIDER_TIMEOUT_SECONDS, PULL_REQUEST_OPEN, ProjectRepository, PullRequest,
    PullRequestRef, PullRequestStatusSync, PullRequestSyncSummary, RepositoryCheckResult,
    RepositorySettings, SaveRepositoryInput, UpsertPullRequestInput, build_git_provider,
    check_repository_connection, decrypt_repository_config, decrypt_webhook_secret,
    default_api_base_url, delete_repository, find_open_pull_request, get_repository,
    get_repository_settings, list_pull_requests, normalize_ci_state, repository_slug,
    save_repository, sync_open_pull_requests, update_pull_request_sync, upsert_pull_request_record,
    validate_api_base_url, validate_repository_url, validate_repository_url_dns,
    validate_safe_https_url, verify_webhook_signature,
};
pub use mcp::{
    CreateMcpServerInput, FORBIDDEN_HTTP_HEADERS, HttpMcpTransport, JSONRPC_VERSION,
    MAX_HTTP_RESPONSE_BYTES, MAX_MCP_MAP_ENTRIES, MAX_MCP_VALUE_BYTES, MAX_TOOL_DESCRIPTION_CHARS,
    MAX_TOOL_SCHEMA_BYTES, MAX_TOOLS_LIST_PAGES, MCP_CONTAINER_PREFIX, MCP_ERROR,
    MCP_FORBIDDEN_ADDRESS, MCP_ISOLATED_WORKDIR, MCP_PROTOCOL_VERSION, MCP_SESSION_HEADER,
    MCP_TIMEOUT, MCP_UNAVAILABLE, McpCheckResult, McpClient, McpServer, McpServerPublic, McpTool,
    McpToolDescriptor, McpToolService, McpTransport, StdioMcpTransport, TOOL_NAME_MAX_LENGTH,
    UpdateMcpServerInput, build_mcp_tool_name, check_mcp_server, create_mcp_server,
    decrypt_server_env, decrypt_server_headers, delete_mcp_server, discover_mcp_tools_detached,
    env_aad, get_mcp_server, headers_aad, list_mcp_servers, mcp_tool_binding, open_mcp_client,
    result_to_text, sanitize_tool_description, sanitize_tool_schema, save_discovered_tools,
    serialize_discovered_tools, truncate_mcp_text, update_mcp_server, validate_env_names,
    validate_header_names, validate_mcp_image, validate_mcp_url_dns, validate_mcp_url_syntax,
};
pub use policy::{
    ProjectToolItem, ProjectToolPolicy, ToolPolicyDecision, effective_policies,
    ensure_mode_allowed, find_project_tool_spec, list_project_tools, load_project_policies,
    parse_tool_mode, project_mcp_tool_specs, resolve_effective_mode, resolve_policy_from_cache,
    resolve_shell_mode, set_project_tool_policy,
};
pub use sandbox::{
    AGENT_BINARY_NAME, AGENT_CONTAINER_PATH, AGENT_DEFAULT_WORKSPACE_ROOT, AGENT_VOLUME_PREFIX,
    AgentApplyPatchResult, AgentDeleteFileResult, AgentEditFileResult, AgentGitCommitEntry,
    AgentGitCommitResult, AgentGitDiffResult, AgentGitLogResult, AgentGitStatusResult,
    AgentGlobFilesResult, AgentGrepMatch, AgentGrepSearchResult, AgentMoveFileResult,
    AgentReadFileResult, AgentShellExecResult, AgentWriteFileResult, CleanupResult,
    ContainerExecResult, DAEMON_TIMEOUT_SECS, DEFAULT_GIT_MAX_BUNDLE_BYTES,
    DEFAULT_SHELL_MAX_OUTPUT_BYTES, DEFAULT_SHELL_TIMEOUT_SECS, DaemonStatus, DockerCli,
    EnvironmentBuildResult, GIT_TIMEOUT_SECS, HostGitService, HostRepositoryConfig,
    MAX_BUILD_LOG_CHARS, MAX_SHELL_TIMEOUT_SECS, MIN_SHELL_TIMEOUT_SECS, MergeTreeOutcome,
    NewSandboxRun, PROTECTED_BRANCH_EXACT, PROTECTED_BRANCH_PREFIXES, ProjectEnvironment,
    REASON_ORPHANED, REASON_TURN_FINISHED, REASON_WAITING_HUMAN, SIDECAR_READY_TIMEOUT_SECS,
    SandboxAgentClient, SandboxContainerSpec, SandboxDaemon, SandboxManagerImpl, SandboxRun,
    SandboxRunInfo, SidecarConfig, UpsertEnvironmentInput, WIP_MAX_ENTRIES, WIP_MAX_TARBALL_BYTES,
    WIP_MAX_UNCOMPRESSED_BYTES, WIP_REF_PREFIX, WIP_TARBALL_PREFIX, WorktreeInfo,
    agent_volume_name, build_agent_tar, build_environment, build_git_hardening_args,
    build_sidecar_run_args, check_daemon, cleanup_orphan_sandboxes, create_sandbox_run,
    ensure_agent_volume, find_agent_binary, get_environment, get_latest_session_sandbox,
    has_dangerous_git_url_syntax, has_embedded_credentials, is_agent_owned_branch, is_local_url,
    is_protected_branch, list_project_environments, repository_aad, restore_wip_tarball,
    restore_wip_tarball_with_limits, seed_container_workspace_from_bundle, session_branch,
    snapshot_wip_tarball, start_environment_sidecars, stop_sandbox_run, task_branch,
    truncate_head_tail, upsert_environment, validate_branch_name, validate_workspace_relative_path,
    webhook_secret_aad,
};
