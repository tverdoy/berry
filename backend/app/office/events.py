"""Типы событий офиса Phase 4: задачи, шаги, handoff, вопросы, подтверждения, артефакты.

Payload — только идентификаторы, статусы, роли, сроки и длины. Тексты задач, комментариев,
вопросов, ответов, описание результата приёмки, значения payload handoff и содержимое
артефактов в журнал не попадают: модели payload запрещают лишние поля, поэтому публикация
с текстом отклоняется целиком (D11).
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from app.events.registry import EventDefinition, register

TASK_CREATED = "task.created"
TASK_STATUS_CHANGED = "task.status_changed"
TASK_COMMENT_ADDED = "task.comment_added"
TASK_CANCELLED = "task.cancelled"
TASK_STEP_STARTED = "task.step_started"
TASK_STEP_FINISHED = "task.step_finished"
TASK_STEP_RESUMED = "task.step_resumed"
TASK_STEP_STATUS_CHANGED = "task.step_status_changed"
HANDOFF_CREATED = "handoff.created"
QUESTION_ASKED = "question.asked"
QUESTION_ANSWERED = "question.answered"
QUESTION_EXPIRED = "question.expired"
QUESTION_CANCELLED = "question.cancelled"
APPROVAL_REQUESTED = "approval.requested"
APPROVAL_APPROVED = "approval.approved"
APPROVAL_DENIED = "approval.denied"
APPROVAL_EXPIRED = "approval.expired"
APPROVAL_CANCELLED = "approval.cancelled"
ARTIFACT_CREATED = "artifact.created"
ARTIFACT_UPDATED = "artifact.updated"
NOTIFICATION_CREATED = "notification.created"


class OfficePayload(BaseModel):
    """База payload офиса: лишние поля отклоняются, поэтому текст в журнал не попадёт."""

    model_config = ConfigDict(extra="forbid")


class TaskCreatedPayload(OfficePayload):
    entity_type: str = "task"
    entity_id: str
    workspace_id: str
    project_id: str
    status: str
    created_by: str | None = None
    # Длина названия вместо самого названия и описания.
    title_length: int = Field(default=0, ge=0)


class TaskStatusChangedPayload(OfficePayload):
    entity_type: str = "task"
    entity_id: str
    workspace_id: str
    project_id: str
    previous_status: str
    status: str
    current_role: str | None = None


class TaskCommentAddedPayload(OfficePayload):
    entity_type: str = "task_comment"
    entity_id: str
    workspace_id: str
    project_id: str
    task_id: str
    author_id: str | None = None
    # Длина текста комментария вместо самого текста.
    content_length: int = Field(default=0, ge=0)


class TaskCancelledPayload(OfficePayload):
    entity_type: str = "task"
    entity_id: str
    workspace_id: str
    project_id: str
    previous_status: str
    status: str
    cancelled_by: str | None = None


class TaskStepStartedPayload(OfficePayload):
    entity_type: str = "task_step"
    entity_id: str
    workspace_id: str
    project_id: str
    task_id: str
    seq: int = Field(ge=1)
    role_key: str
    from_role: str | None = None
    source: str


class TaskStepFinishedPayload(OfficePayload):
    entity_type: str = "task_step"
    entity_id: str
    workspace_id: str
    project_id: str
    task_id: str
    seq: int = Field(ge=1)
    role_key: str
    status: str
    error_code: str | None = None
    duration_ms: int | None = Field(default=None, ge=0)


class TaskStepResumedPayload(OfficePayload):
    """Возврат шага в работу после ожидания человека: `waiting_human` -> `running` (D5)."""

    entity_type: str = "task_step"
    entity_id: str
    workspace_id: str
    project_id: str
    task_id: str
    seq: int = Field(ge=1)
    role_key: str
    previous_status: str
    status: str


class TaskStepStatusChangedPayload(OfficePayload):
    """Смена статуса активного шага: старт хода и ожидание человека (D3, D5)."""

    entity_type: str = "task_step"
    entity_id: str
    workspace_id: str
    project_id: str
    task_id: str
    seq: int = Field(ge=1)
    role_key: str
    previous_status: str
    status: str
    # Причина перехода: старт хода, вопрос человеку или приёмка задачи.
    reason: str | None = None


class HandoffCreatedPayload(OfficePayload):
    entity_type: str = "handoff"
    entity_id: str
    workspace_id: str
    project_id: str
    task_id: str
    run_id: str | None = None
    from_node_execution_id: str | None = None
    from_step_id: str | None = None
    to_step_id: str | None = None
    from_node_key: str | None = None
    to_node_key: str | None = None
    outcome: str | None = None
    from_role: str | None = None
    to_role: str | None = None
    # Размер payload вместо его значений.
    payload_size: int = Field(default=0, ge=0)


class QuestionAskedPayload(OfficePayload):
    entity_type: str = "question"
    entity_id: str
    workspace_id: str
    project_id: str
    task_id: str
    step_id: str | None = None
    node_execution_id: str | None = None
    session_id: str | None = None
    turn_id: str | None = None
    status: str
    expires_at: str


class QuestionAnsweredPayload(OfficePayload):
    entity_type: str = "question"
    entity_id: str
    workspace_id: str
    project_id: str
    task_id: str
    step_id: str | None = None
    node_execution_id: str | None = None
    session_id: str | None = None
    turn_id: str | None = None
    status: str
    answered_by: str | None = None
    # Длина ответа вместо самого ответа.
    answer_length: int = Field(default=0, ge=0)


class QuestionClosedPayload(OfficePayload):
    entity_type: str = "question"
    entity_id: str
    workspace_id: str
    project_id: str
    task_id: str
    step_id: str | None = None
    node_execution_id: str | None = None
    session_id: str | None = None
    turn_id: str | None = None
    status: str


class ApprovalRequestedPayload(OfficePayload):
    entity_type: str = "approval"
    entity_id: str
    kind: str
    workspace_id: str
    project_id: str | None = None
    session_id: str | None = None
    turn_id: str | None = None
    tool_call_id: str | None = None
    tool_name: str | None = None
    task_id: str | None = None
    step_id: str | None = None
    node_execution_id: str | None = None
    run_id: str | None = None
    plan_version_id: str | None = None
    status: str
    expires_at: str


class ApprovalResolvedPayload(OfficePayload):
    entity_type: str = "approval"
    entity_id: str
    kind: str
    workspace_id: str
    project_id: str | None = None
    session_id: str | None = None
    turn_id: str | None = None
    tool_call_id: str | None = None
    tool_name: str | None = None
    task_id: str | None = None
    step_id: str | None = None
    node_execution_id: str | None = None
    run_id: str | None = None
    plan_version_id: str | None = None
    status: str
    decided_by: str | None = None
    # Длина комментария вместо самого комментария.
    comment_length: int = Field(default=0, ge=0)


class ArtifactCreatedPayload(OfficePayload):
    entity_type: str = "artifact"
    entity_id: str
    workspace_id: str
    project_id: str | None = None
    task_id: str
    step_id: str | None = None
    node_execution_id: str | None = None
    kind: str
    # Размер содержимого вместо самого содержимого.
    content_length: int = Field(default=0, ge=0)


class ArtifactUpdatedPayload(OfficePayload):
    entity_type: str = "artifact"
    entity_id: str
    workspace_id: str
    project_id: str | None = None
    task_id: str
    kind: str
    version: int = Field(ge=1)
    edited_by: str | None = None
    content_length: int = Field(default=0, ge=0)


class NotificationCreatedPayload(OfficePayload):
    entity_type: str = "notification"
    entity_id: str
    workspace_id: str
    project_id: str | None = None
    user_id: str
    kind: str
    task_id: str | None = None
    question_id: str | None = None
    approval_id: str | None = None
    # Уведомление о предложении улучшения ссылается на предложение (D17).
    imp_id: str | None = None


DEFINITIONS: tuple[EventDefinition, ...] = (
    EventDefinition(
        type=TASK_CREATED,
        payload_model=TaskCreatedPayload,
        description="Создание задачи проекта",
    ),
    EventDefinition(
        type=TASK_STATUS_CHANGED,
        payload_model=TaskStatusChangedPayload,
        description="Переход статуса задачи",
    ),
    EventDefinition(
        type=TASK_COMMENT_ADDED,
        payload_model=TaskCommentAddedPayload,
        description="Комментарий к задаче",
    ),
    EventDefinition(
        type=TASK_CANCELLED,
        payload_model=TaskCancelledPayload,
        description="Отмена задачи человеком",
    ),
    EventDefinition(
        type=TASK_STEP_STARTED,
        payload_model=TaskStepStartedPayload,
        description="Запуск шага задачи",
    ),
    EventDefinition(
        type=TASK_STEP_FINISHED,
        payload_model=TaskStepFinishedPayload,
        description="Завершение шага задачи",
    ),
    EventDefinition(
        type=TASK_STEP_RESUMED,
        payload_model=TaskStepResumedPayload,
        description="Возврат шага в работу после ожидания человека",
    ),
    EventDefinition(
        type=TASK_STEP_STATUS_CHANGED,
        payload_model=TaskStepStatusChangedPayload,
        description="Смена статуса активного шага",
    ),
    EventDefinition(
        type=HANDOFF_CREATED,
        payload_model=HandoffCreatedPayload,
        description="Передача задачи другой роли",
    ),
    EventDefinition(
        type=QUESTION_ASKED,
        payload_model=QuestionAskedPayload,
        retention_class="metrics",
        description="Вопрос роли человеку",
    ),
    EventDefinition(
        type=QUESTION_ANSWERED,
        payload_model=QuestionAnsweredPayload,
        retention_class="metrics",
        description="Ответ человека на вопрос роли",
    ),
    EventDefinition(
        type=QUESTION_EXPIRED,
        payload_model=QuestionClosedPayload,
        retention_class="metrics",
        description="Истечение срока ожидания ответа",
    ),
    EventDefinition(
        type=QUESTION_CANCELLED,
        payload_model=QuestionClosedPayload,
        retention_class="metrics",
        description="Отмена вопроса",
    ),
    EventDefinition(
        type=APPROVAL_REQUESTED,
        payload_model=ApprovalRequestedPayload,
        retention_class="audit",
        description="Запрос подтверждения",
    ),
    EventDefinition(
        type=APPROVAL_APPROVED,
        payload_model=ApprovalResolvedPayload,
        retention_class="audit",
        description="Подтверждение",
    ),
    EventDefinition(
        type=APPROVAL_DENIED,
        payload_model=ApprovalResolvedPayload,
        retention_class="audit",
        description="Отклонение",
    ),
    EventDefinition(
        type=APPROVAL_EXPIRED,
        payload_model=ApprovalResolvedPayload,
        retention_class="audit",
        description="Истечение срока ожидания подтверждения",
    ),
    EventDefinition(
        type=APPROVAL_CANCELLED,
        payload_model=ApprovalResolvedPayload,
        retention_class="audit",
        description="Отмена подтверждения",
    ),
    EventDefinition(
        type=ARTIFACT_CREATED,
        payload_model=ArtifactCreatedPayload,
        description="Создание артефакта задачи",
    ),
    EventDefinition(
        type=ARTIFACT_UPDATED,
        payload_model=ArtifactUpdatedPayload,
        description="Редактирование артефакта задачи человеком",
    ),
    EventDefinition(
        type=NOTIFICATION_CREATED,
        payload_model=NotificationCreatedPayload,
        description="Уведомление участнику",
    ),
)


def register_office_events() -> None:
    """Регистрирует типы событий офиса."""

    for definition in DEFINITIONS:
        try:
            register(definition)
        except ValueError:
            # Повторный импорт модуля не должен ломать регистрацию.
            continue
