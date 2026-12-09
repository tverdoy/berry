"""Типы событий движка workflow Phase 5: планы, версии, прогоны, попытки и бюджет.

Payload — только идентификаторы, статусы, коды, счётчики и суммы. Содержимое нод плана,
значения payload попыток и описания изменений плана в журнал не попадают: модели payload
запрещают лишние поля, поэтому публикация с содержимым отклоняется целиком (D14).
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from app.events.registry import EventDefinition, register

PLAN_CREATED = "workflow.plan_created"
VERSION_CREATED = "workflow.version_created"
VERSION_APPROVED = "workflow.version_approved"
VERSION_REJECTED = "workflow.version_rejected"
VERSION_EXPIRED = "workflow.version_expired"
PLAN_VERSION_ACTIVATED = "workflow.plan_version_activated"
RUN_STARTED = "workflow.run_started"
RUN_FINISHED = "workflow.run_finished"
RUN_CANCELLED = "workflow.run_cancelled"
ATTEMPT_STARTED = "workflow.attempt_started"
ATTEMPT_FINISHED = "workflow.attempt_finished"
NODE_STARTED = "workflow.node_started"
NODE_FINISHED = "workflow.node_finished"
STEERING_SENT = "workflow.steering_sent"
BUDGET_CHANGED = "workflow.budget_changed"
BUDGET_EXHAUSTED = "workflow.budget_exhausted"
LIMITS_REACHED = "workflow.limits_reached"

# Лимиты прогона: бюджет по стоимости и токенам, число итераций и переходов rework.
Limits = dict[str, float | int]


class WorkflowPayload(BaseModel):
    """База payload движка: лишние поля отклоняются, поэтому содержимое в журнал не попадёт."""

    model_config = ConfigDict(extra="forbid")


class PlanCreatedPayload(WorkflowPayload):
    entity_type: str = "workflow_plan"
    entity_id: str
    workspace_id: str
    project_id: str
    task_id: str


class VersionCreatedPayload(WorkflowPayload):
    entity_type: str = "workflow_version"
    entity_id: str
    workspace_id: str
    project_id: str
    task_id: str
    plan_id: str
    version: int = Field(ge=1)
    status: str
    # Размер плана вместо содержимого нод и рёбер.
    node_count: int = Field(default=0, ge=0)
    edge_count: int = Field(default=0, ge=0)
    created_by_step_id: str | None = None
    created_by_user_id: str | None = None
    approval_id: str | None = None


class VersionDecidedPayload(WorkflowPayload):
    entity_type: str = "workflow_version"
    entity_id: str
    workspace_id: str
    project_id: str
    task_id: str
    plan_id: str
    version: int = Field(ge=1)
    status: str
    approval_id: str | None = None
    decided_by: str | None = None
    previous_version_id: str | None = None


class RunStartedPayload(WorkflowPayload):
    entity_type: str = "workflow_run"
    entity_id: str
    workspace_id: str
    project_id: str
    task_id: str
    run_id: str
    plan_id: str
    version_id: str
    status: str
    start_node_key: str
    limits: Limits


class RunFinishedPayload(WorkflowPayload):
    entity_type: str = "workflow_run"
    entity_id: str
    workspace_id: str
    project_id: str
    task_id: str
    run_id: str
    plan_id: str
    version_id: str
    status: str
    error_code: str | None = None
    iterations: int = Field(default=0, ge=0)
    rework_count: int = Field(default=0, ge=0)
    spent_cost_usd: float = Field(default=0.0, ge=0)
    spent_tokens: int = Field(default=0, ge=0)


class RunCancelledPayload(WorkflowPayload):
    entity_type: str = "workflow_run"
    entity_id: str
    workspace_id: str
    project_id: str
    task_id: str
    run_id: str
    plan_id: str
    version_id: str
    status: str
    cancelled_by: str | None = None
    iterations: int = Field(default=0, ge=0)
    rework_count: int = Field(default=0, ge=0)


class AttemptStartedPayload(WorkflowPayload):
    entity_type: str = "node_attempt"
    entity_id: str
    workspace_id: str
    project_id: str
    task_id: str
    run_id: str
    node_key: str
    node_type: str
    role_key: str | None = None
    attempt_number: int = Field(ge=1)
    status: str
    # Размер входного payload вместо его значений.
    payload_size: int = Field(default=0, ge=0)


class AttemptFinishedPayload(WorkflowPayload):
    entity_type: str = "node_attempt"
    entity_id: str
    workspace_id: str
    project_id: str
    task_id: str
    run_id: str
    node_key: str
    node_type: str
    attempt_number: int = Field(ge=1)
    status: str
    outcome: str | None = None
    error_code: str | None = None
    duration_ms: int | None = Field(default=None, ge=0)
    payload_size: int = Field(default=0, ge=0)


class PlanVersionActivatedPayload(WorkflowPayload):
    """Атомарное переключение активного прогона на новую версию плана (v2, D3)."""

    entity_type: str = "execution_run"
    entity_id: str
    workspace_id: str
    project_id: str
    task_id: str
    run_id: str
    plan_id: str
    previous_version_id: str | None = None
    version_id: str
    version: int = Field(ge=1)


class NodeStartedPayload(WorkflowPayload):
    """Каноническое событие запуска узла единого DAG-движка v2."""

    entity_type: str = "node_execution"
    entity_id: str
    workspace_id: str
    project_id: str
    task_id: str
    run_id: str
    node_key: str
    node_type: str
    profile_key: str | None = None
    visit_seq: int = Field(default=1, ge=1)
    retry_seq: int = Field(default=0, ge=0)
    fanout_group_id: str | None = None
    status: str
    payload_size: int = Field(default=0, ge=0)


class SteeringSentPayload(WorkflowPayload):
    """Отправка направляющей заметки `steering` активному узлу (без текста в журнале)."""

    entity_type: str = "node_steering_note"
    entity_id: str
    workspace_id: str
    project_id: str
    task_id: str
    run_id: str
    node_execution_id: str
    author_id: str | None = None
    content_length: int = Field(default=0, ge=0)


class NodeFinishedPayload(WorkflowPayload):
    """Каноническое событие завершения узла единого DAG-движка v2 (D1, D10)."""

    entity_type: str = "node_execution"
    entity_id: str
    workspace_id: str
    project_id: str
    task_id: str
    run_id: str
    node_key: str
    node_type: str
    profile_key: str | None = None
    visit_seq: int = Field(default=1, ge=1)
    retry_seq: int = Field(default=0, ge=0)
    status: str
    outcome: str | None = None
    error_code: str | None = None
    duration_ms: int | None = Field(default=None, ge=0)
    payload_size: int = Field(default=0, ge=0)


class BudgetChangedPayload(WorkflowPayload):
    entity_type: str = "workflow_run"
    entity_id: str
    workspace_id: str
    project_id: str
    task_id: str
    previous_limits: Limits
    limits: Limits
    spent_cost_usd: float = Field(default=0.0, ge=0)
    spent_tokens: int = Field(default=0, ge=0)
    changed_by: str | None = None


class BudgetExhaustedPayload(WorkflowPayload):
    entity_type: str = "workflow_run"
    entity_id: str
    workspace_id: str
    project_id: str
    task_id: str
    reason: str
    spent_cost_usd: float = Field(default=0.0, ge=0)
    spent_tokens: int = Field(default=0, ge=0)
    limits: Limits


class LimitsReachedPayload(WorkflowPayload):
    entity_type: str = "workflow_run"
    entity_id: str
    workspace_id: str
    project_id: str
    task_id: str
    reason: str
    iterations: int = Field(default=0, ge=0)
    rework_count: int = Field(default=0, ge=0)
    limits: Limits


DEFINITIONS: tuple[EventDefinition, ...] = (
    EventDefinition(
        type=PLAN_CREATED,
        payload_model=PlanCreatedPayload,
        description="Создание плана задачи",
    ),
    EventDefinition(
        type=VERSION_CREATED,
        payload_model=VersionCreatedPayload,
        description="Создание версии плана",
    ),
    EventDefinition(
        type=VERSION_APPROVED,
        payload_model=VersionDecidedPayload,
        retention_class="audit",
        description="Подтверждение новой версии плана человеком",
    ),
    EventDefinition(
        type=VERSION_REJECTED,
        payload_model=VersionDecidedPayload,
        retention_class="audit",
        description="Отклонение новой версии плана человеком",
    ),
    EventDefinition(
        type=VERSION_EXPIRED,
        payload_model=VersionDecidedPayload,
        retention_class="audit",
        description="Истечение срока подтверждения новой версии плана",
    ),
    EventDefinition(
        type=PLAN_VERSION_ACTIVATED,
        payload_model=PlanVersionActivatedPayload,
        retention_class="audit",
        description="Атомарное переключение прогона на новую версию плана",
    ),
    EventDefinition(
        type=RUN_STARTED,
        payload_model=RunStartedPayload,
        description="Запуск прогона плана",
    ),
    EventDefinition(
        type=RUN_FINISHED,
        payload_model=RunFinishedPayload,
        retention_class="metrics",
        description="Завершение прогона",
    ),
    EventDefinition(
        type=RUN_CANCELLED,
        payload_model=RunCancelledPayload,
        retention_class="metrics",
        description="Отмена прогона",
    ),
    EventDefinition(
        type=ATTEMPT_STARTED,
        payload_model=AttemptStartedPayload,
        description="Создание попытки ноды",
    ),
    EventDefinition(
        type=ATTEMPT_FINISHED,
        payload_model=AttemptFinishedPayload,
        retention_class="metrics",
        description="Завершение попытки ноды",
    ),
    EventDefinition(
        type=NODE_STARTED,
        payload_model=NodeStartedPayload,
        description="Запуск исполнения узла DAG",
    ),
    EventDefinition(
        type=NODE_FINISHED,
        payload_model=NodeFinishedPayload,
        retention_class="metrics",
        description="Завершение исполнения узла DAG",
    ),
    EventDefinition(
        type=STEERING_SENT,
        payload_model=SteeringSentPayload,
        description="Направляющая заметка в активный узел",
    ),
    EventDefinition(
        type=BUDGET_CHANGED,
        payload_model=BudgetChangedPayload,
        retention_class="audit",
        description="Изменение бюджета прогона человеком",
    ),
    EventDefinition(
        type=BUDGET_EXHAUSTED,
        payload_model=BudgetExhaustedPayload,
        description="Исчерпание бюджета прогона",
    ),
    EventDefinition(
        type=LIMITS_REACHED,
        payload_model=LimitsReachedPayload,
        description="Достижение лимита итераций или rework",
    ),
)


def register_workflow_events() -> None:
    """Регистрирует типы событий движка workflow."""

    for definition in DEFINITIONS:
        try:
            register(definition)
        except ValueError:
            # Повторный импорт модуля не должен ломать регистрацию.
            continue
