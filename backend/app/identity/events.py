"""Типы событий идентификации, доступа и tenancy.

Все события доступа относятся к классу аудита (хранение не менее 365 дней).
Глобальные типы доступа могут публиковаться без workspace.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from app.events.registry import EventDefinition, register

GLOBAL_LOGIN = "identity.login_succeeded"
GLOBAL_LOGIN_FAILED = "identity.login_failed"
GLOBAL_LOGIN_BLOCKED = "identity.login_blocked"
GLOBAL_LOGOUT = "identity.logout"
GLOBAL_SESSION_REVOKED = "identity.session_revoked"
GLOBAL_TOKEN_ISSUED = "identity.token_issued"  # noqa: S105 - имя типа события, не секрет
GLOBAL_TOKEN_REVOKED = "identity.token_revoked"  # noqa: S105 - имя типа события, не секрет
ACCESS_DENIED = "identity.access_denied"
BOOTSTRAP_COMPLETED = "identity.bootstrap_completed"
INVITE_ISSUED = "identity.invite_issued"
INVITE_REVOKED = "identity.invite_revoked"
INVITE_ACCEPTED = "identity.invite_accepted"
ROLE_CHANGED = "identity.role_changed"
MEMBERSHIP_REMOVED = "identity.membership_removed"
WORKSPACE_CREATED = "workspace.created"
WORKSPACE_UPDATED = "workspace.updated"
WORKSPACE_DELETED = "workspace.deleted"
PROJECT_CREATED = "project.created"
PROJECT_UPDATED = "project.updated"
PROJECT_DELETED = "project.deleted"
PROJECT_MEMBER_ADDED = "project.member_added"
PROJECT_MEMBER_REMOVED = "project.member_removed"
USER_DEACTIVATED = "access.user_deactivated"
PASSWORD_CHANGED = "access.password_changed"  # noqa: S105 - имя типа события, не секрет


class LoginSucceededPayload(BaseModel):
    username: str
    session_id: str
    source: str = "api"


class LoginFailedPayload(BaseModel):
    username: str
    source: str = "api"
    reason: str


class LoginBlockedPayload(BaseModel):
    username: str
    source: str = "api"
    attempts: int
    lockout_seconds: int


class LogoutPayload(BaseModel):
    session_id: str


class SessionRevokedPayload(BaseModel):
    entity_type: str = "session"
    entity_id: str
    user_id: str
    reason: str
    workspace_id: str | None = None


class TokenIssuedPayload(BaseModel):
    entity_type: str = "token"
    entity_id: str
    name: str
    scopes: list[str] = Field(default_factory=list)
    expires_at: str | None = None


class TokenRevokedPayload(BaseModel):
    entity_type: str = "token"
    entity_id: str


class AccessDeniedPayload(BaseModel):
    action: str
    resource_type: str
    resource_id: str | None = None
    reason: str
    role: str | None = None


class BootstrapCompletedPayload(BaseModel):
    entity_type: str = "user"
    entity_id: str
    username: str
    workspace_id: str


class InviteIssuedPayload(BaseModel):
    entity_type: str = "invite"
    entity_id: str
    role: str
    expires_at: str


class InviteRevokedPayload(BaseModel):
    entity_type: str = "invite"
    entity_id: str


class InviteAcceptedPayload(BaseModel):
    entity_type: str = "invite"
    entity_id: str
    user_id: str
    role: str


class RoleChangedPayload(BaseModel):
    entity_type: str = "membership"
    entity_id: str
    user_id: str
    previous_role: str
    new_role: str


class MembershipRemovedPayload(BaseModel):
    entity_type: str = "membership"
    entity_id: str
    user_id: str
    role: str


class WorkspaceCreatedPayload(BaseModel):
    entity_type: str = "workspace"
    entity_id: str
    name: str
    slug: str


class WorkspaceUpdatedPayload(BaseModel):
    entity_type: str = "workspace"
    entity_id: str
    name: str


class WorkspaceDeletedPayload(BaseModel):
    entity_type: str = "workspace"
    entity_id: str
    name: str


class ProjectCreatedPayload(BaseModel):
    entity_type: str = "project"
    entity_id: str
    name: str
    visibility: str


class ProjectUpdatedPayload(BaseModel):
    entity_type: str = "project"
    entity_id: str
    name: str
    visibility: str


class ProjectDeletedPayload(BaseModel):
    entity_type: str = "project"
    entity_id: str
    name: str


class ProjectMemberPayload(BaseModel):
    entity_type: str = "project_member"
    entity_id: str
    project_id: str
    user_id: str


class UserDeactivatedPayload(BaseModel):
    entity_type: str = "user"
    entity_id: str
    username: str
    sessions_revoked: int = 0
    tokens_revoked: int = 0


class PasswordChangedPayload(BaseModel):
    entity_type: str = "user"
    entity_id: str
    sessions_revoked: int = 0
    tokens_revoked: int = 0


DEFINITIONS: tuple[EventDefinition, ...] = (
    EventDefinition(
        type=GLOBAL_LOGIN,
        payload_model=LoginSucceededPayload,
        workspace_scope="optional",
        retention_class="audit",
        description="Успешный вход",
    ),
    EventDefinition(
        type=GLOBAL_LOGIN_FAILED,
        payload_model=LoginFailedPayload,
        workspace_scope="optional",
        retention_class="audit",
        description="Неудачная попытка входа",
    ),
    EventDefinition(
        type=GLOBAL_LOGIN_BLOCKED,
        payload_model=LoginBlockedPayload,
        workspace_scope="optional",
        retention_class="audit",
        description="Временная блокировка попыток входа",
    ),
    EventDefinition(
        type=GLOBAL_LOGOUT,
        payload_model=LogoutPayload,
        workspace_scope="optional",
        retention_class="audit",
        description="Выход пользователя",
    ),
    EventDefinition(
        type=GLOBAL_SESSION_REVOKED,
        payload_model=SessionRevokedPayload,
        workspace_scope="optional",
        retention_class="audit",
        description="Отзыв сессии",
    ),
    EventDefinition(
        type=GLOBAL_TOKEN_ISSUED,
        payload_model=TokenIssuedPayload,
        workspace_scope="optional",
        retention_class="audit",
        description="Выпуск personal access token",
    ),
    EventDefinition(
        type=GLOBAL_TOKEN_REVOKED,
        payload_model=TokenRevokedPayload,
        workspace_scope="optional",
        retention_class="audit",
        description="Отзыв personal access token",
    ),
    EventDefinition(
        type=ACCESS_DENIED,
        payload_model=AccessDeniedPayload,
        workspace_scope="optional",
        retention_class="audit",
        description="Отказ в доступе",
    ),
    EventDefinition(
        type=BOOTSTRAP_COMPLETED,
        payload_model=BootstrapCompletedPayload,
        workspace_scope="required",
        retention_class="audit",
        description="Создание первого пользователя установки",
    ),
    EventDefinition(
        type=INVITE_ISSUED,
        payload_model=InviteIssuedPayload,
        retention_class="audit",
        description="Выпуск приглашения",
    ),
    EventDefinition(
        type=INVITE_REVOKED,
        payload_model=InviteRevokedPayload,
        retention_class="audit",
        description="Отзыв приглашения",
    ),
    EventDefinition(
        type=INVITE_ACCEPTED,
        payload_model=InviteAcceptedPayload,
        retention_class="audit",
        description="Принятие приглашения",
    ),
    EventDefinition(
        type=ROLE_CHANGED,
        payload_model=RoleChangedPayload,
        retention_class="audit",
        description="Изменение роли участника",
    ),
    EventDefinition(
        type=MEMBERSHIP_REMOVED,
        payload_model=MembershipRemovedPayload,
        retention_class="audit",
        description="Удаление участника из workspace",
    ),
    EventDefinition(
        type=WORKSPACE_CREATED,
        payload_model=WorkspaceCreatedPayload,
        description="Создание workspace",
    ),
    EventDefinition(
        type=WORKSPACE_UPDATED,
        payload_model=WorkspaceUpdatedPayload,
        description="Изменение workspace",
    ),
    EventDefinition(
        type=WORKSPACE_DELETED,
        payload_model=WorkspaceDeletedPayload,
        description="Удаление workspace",
    ),
    EventDefinition(
        type=PROJECT_CREATED,
        payload_model=ProjectCreatedPayload,
        description="Создание проекта",
    ),
    EventDefinition(
        type=PROJECT_UPDATED,
        payload_model=ProjectUpdatedPayload,
        description="Изменение проекта",
    ),
    EventDefinition(
        type=PROJECT_DELETED,
        payload_model=ProjectDeletedPayload,
        description="Удаление проекта",
    ),
    EventDefinition(
        type=PROJECT_MEMBER_ADDED,
        payload_model=ProjectMemberPayload,
        retention_class="audit",
        description="Выдача доступа к закрытому проекту",
    ),
    EventDefinition(
        type=PROJECT_MEMBER_REMOVED,
        payload_model=ProjectMemberPayload,
        retention_class="audit",
        description="Отзыв доступа к закрытому проекту",
    ),
    EventDefinition(
        type=USER_DEACTIVATED,
        payload_model=UserDeactivatedPayload,
        workspace_scope="optional",
        retention_class="audit",
        description="Деактивация пользователя суперадминистратором",
    ),
    EventDefinition(
        type=PASSWORD_CHANGED,
        payload_model=PasswordChangedPayload,
        workspace_scope="optional",
        retention_class="audit",
        description="Смена пароля пользователя",
    ),
)


def register_identity_events() -> None:
    """Регистрирует типы событий идентификации и tenancy."""

    for definition in DEFINITIONS:
        try:
            register(definition)
        except ValueError:
            # Повторный импорт модуля не должен ломать регистрацию.
            continue
