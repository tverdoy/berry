//! `berry-identity` — слой идентификации, сессий, PAT, приглашений, tenancy (workspaces/projects),
//! трёхкорзинного rate limit входа, RBAC policy-слоя и аудита доступа.

pub mod auth;
pub mod events;
pub mod models;
pub mod passwords;
pub mod policy;
pub mod rate_limit;
pub mod roles;
pub mod secrets;
pub mod workspaces;

pub use auth::{
    BOOTSTRAP_LOCK_KEY, BootstrapResult, ChangePasswordResult, DeactivateUserResult, IssuedPat,
    LAST_SEEN_THROTTLE_SECONDS, LAST_USED_THROTTLE_SECONDS, LoginResult, RegisterWithInviteResult,
    authenticate_pat, authenticate_session, bootstrap_initial_admin, bootstrap_status,
    change_password, create_token, deactivate_user, list_tokens, login, logout,
    register_with_invite, revoke_own_session, revoke_token,
};
pub use events::{
    ACCESS_PASSWORD_CHANGED, ACCESS_USER_DEACTIVATED, IDENTITY_ACCESS_DENIED,
    IDENTITY_BOOTSTRAP_COMPLETED, IDENTITY_INVITE_ACCEPTED, IDENTITY_INVITE_ISSUED,
    IDENTITY_INVITE_REVOKED, IDENTITY_LOGIN_BLOCKED, IDENTITY_LOGIN_FAILED,
    IDENTITY_LOGIN_SUCCEEDED, IDENTITY_LOGOUT, IDENTITY_MEMBERSHIP_REMOVED, IDENTITY_ROLE_CHANGED,
    IDENTITY_SESSION_REVOKED, IDENTITY_TOKEN_ISSUED, IDENTITY_TOKEN_REVOKED, PROJECT_CREATED,
    PROJECT_DELETED, PROJECT_MEMBER_ADDED, PROJECT_MEMBER_REMOVED, PROJECT_UPDATED,
    WORKSPACE_CREATED, WORKSPACE_DELETED, WORKSPACE_UPDATED, audit_key, publish_audit,
    publish_audit_for_project,
};
pub use models::{
    AuthActor, InviteRecord, InviteStatus, MemberWithUser, Membership, PatRecord, Project,
    ProjectMember, ProjectMemberWithUser, PublicInviteInfo, SessionRecord, User, Workspace,
    WorkspaceSessionRecord, WorkspaceWithRole,
};
pub use passwords::{
    ARGON2_MEMORY_COST_KIB, ARGON2_OUTPUT_LEN, ARGON2_PARALLELISM, ARGON2_SALT_LEN,
    ARGON2_TIME_COST, MAX_PASSWORD_LENGTH, MIN_PASSWORD_LENGTH, USERNAME_REGEX_PATTERN,
    hash_password, hash_password_sync, needs_rehash, normalize_username,
    validate_password_strength, validate_username, verify_password, verify_password_or_dummy,
    verify_password_sync,
};
pub use policy::{
    ALL_TOKEN_SCOPES, Action, AuthorizationDecision, authorize, authorize_superadmin,
    authorize_superadmin_resource, authorize_token_scope, authorize_token_scope_resource,
    build_event_scope, build_event_scope_audited, is_valid_scope, project_recipients,
    refresh_event_scope_silent, role_allows, scope_allows, validate_token_scopes, verify_csrf,
    visible_project_ids,
};
pub use rate_limit::{
    LockoutState, check_login_rate_limit, cleanup_old_login_attempts, evaluate_lockout,
    evaluate_timestamps, record_login_attempt,
};
pub use roles::{ProjectVisibility, Role};
pub use secrets::{PAT_PREFIX, TOKEN_BYTES, constant_time_eq, generate_token, hash_token};
pub use workspaces::{
    IssuedInvite, add_project_member, create_invite, create_project, create_workspace,
    delete_project, delete_workspace, get_project, get_public_invite, get_workspace, list_invites,
    list_members, list_project_members, list_user_workspaces, list_visible_projects,
    list_workspace_sessions, list_workspaces_for_user_id, make_slug, remove_member,
    remove_project_member, resolve_project_workspace_id, revoke_invite, revoke_workspace_session,
    update_member_role, update_project, update_workspace,
};
