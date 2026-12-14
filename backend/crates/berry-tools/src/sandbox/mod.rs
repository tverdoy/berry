//! Подсистема контейнерной песочницы, хостового git-зеркала и проектных сред (`sandbox`).

pub mod agent_client;
pub mod daemon;
pub mod environments;
pub mod git_mirror;
pub mod manager;

pub use agent_client::{
    AGENT_BINARY_NAME, AGENT_CONTAINER_PATH, AGENT_DEFAULT_WORKSPACE_ROOT, AGENT_VOLUME_PREFIX,
    AgentApplyPatchResult, AgentDeleteFileResult, AgentEditFileResult, AgentGitCommitEntry,
    AgentGitCommitResult, AgentGitDiffResult, AgentGitLogResult, AgentGitStatusResult,
    AgentGlobFilesResult, AgentGrepMatch, AgentGrepSearchResult, AgentMoveFileResult,
    AgentReadFileResult, AgentShellExecResult, AgentWriteFileResult,
    DEFAULT_SHELL_MAX_OUTPUT_BYTES, DEFAULT_SHELL_TIMEOUT_SECS, MAX_SHELL_TIMEOUT_SECS,
    MIN_SHELL_TIMEOUT_SECS, SandboxAgentClient, agent_volume_name, build_agent_tar,
    ensure_agent_volume, find_agent_binary, truncate_head_tail, validate_workspace_relative_path,
};
pub use daemon::{
    CONTAINER_PREFIX, ContainerExecResult, DAEMON_TIMEOUT_SECS, DaemonStatus, DockerCli,
    MANAGED_LABEL, NETWORK_PREFIX, RESOURCE_KIND_AGENT_BINARY, RESOURCE_KIND_CACHE,
    RESOURCE_KIND_ENV_IMAGE, RESOURCE_KIND_INTERNAL_NETWORK, RESOURCE_KIND_LABEL,
    RESOURCE_KIND_MCP_STDIO, RESOURCE_KIND_SANDBOX, RESOURCE_KIND_SIDECAR,
    RESOURCE_KIND_WORKSPACE_VOLUME, RUN_ID_LABEL, SANDBOX_LABEL, SandboxContainerSpec,
    SandboxDaemon, VOLUME_PREFIX, check_daemon,
};
pub use environments::{
    EnvironmentBuildResult, MAX_BUILD_LOG_CHARS, ProjectEnvironment, SIDECAR_READY_TIMEOUT_SECS,
    SidecarConfig, UpsertEnvironmentInput, build_environment, build_sidecar_run_args,
    get_environment, list_project_environments, start_environment_sidecars, upsert_environment,
};
pub use git_mirror::{
    DEFAULT_GIT_MAX_BUNDLE_BYTES, GIT_TIMEOUT_SECS, HostGitService, HostRepositoryConfig,
    MergeTreeOutcome, PROTECTED_BRANCH_EXACT, PROTECTED_BRANCH_PREFIXES, WIP_MAX_ENTRIES,
    WIP_MAX_TARBALL_BYTES, WIP_MAX_UNCOMPRESSED_BYTES, WIP_REF_PREFIX, WIP_TARBALL_PREFIX,
    WorktreeInfo, build_git_hardening_args, has_dangerous_git_url_syntax, has_embedded_credentials,
    is_agent_owned_branch, is_local_url, is_protected_branch, repository_aad, restore_wip_tarball,
    restore_wip_tarball_with_limits, session_branch, snapshot_wip_tarball, task_branch,
    validate_branch_name, webhook_secret_aad,
};
pub use manager::{
    CleanupResult, NewSandboxRun, REASON_ORPHANED, REASON_TURN_FINISHED, REASON_WAITING_HUMAN,
    SandboxManagerImpl, SandboxRun, SandboxRunInfo, cleanup_orphan_sandboxes, create_sandbox_run,
    get_latest_session_sandbox, seed_container_workspace_from_bundle, stop_sandbox_run,
};
