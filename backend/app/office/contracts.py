"""Контракты офисного слоя Phase 4: статусы, виды, коды ошибок и контекст роли.

Модуль нейтрален: в нём нет импортов `app.agent`, `app.tools` и `app.identity`,
поэтому его можно импортировать из любого слоя офиса и из слоя тулзов (D1).

Через эти структуры не передаются тексты задач, вопросов, ответов и значения payload
handoff: в журнал событий, метрики и спаны попадают только идентификаторы, статусы,
роли и длины (D11).
"""

from __future__ import annotations

from dataclasses import dataclass, field

# Статусы задачи на доске (board).
TASK_NEW = "new"
TASK_IN_PROGRESS = "in_progress"
TASK_BLOCKED_ON_HUMAN = "blocked_on_human"
TASK_AWAITING_ACCEPTANCE = "awaiting_acceptance"
TASK_BLOCKED = "blocked"
TASK_DONE = "done"
TASK_CANCELLED = "cancelled"
TASK_STATUSES = (
    TASK_NEW,
    TASK_IN_PROGRESS,
    TASK_BLOCKED_ON_HUMAN,
    TASK_AWAITING_ACCEPTANCE,
    TASK_BLOCKED,
    TASK_DONE,
    TASK_CANCELLED,
)
# Итоговые статусы: из них переход запрещён (board).
TASK_FINAL_STATUSES = (TASK_DONE, TASK_CANCELLED)

# Статусы шага задачи (office-runner).
STEP_QUEUED = "queued"
STEP_RUNNING = "running"
STEP_WAITING_HUMAN = "waiting_human"
STEP_SUCCEEDED = "succeeded"
STEP_FAILED = "failed"
STEP_CANCELLED = "cancelled"
STEP_STATUSES = (
    STEP_QUEUED,
    STEP_RUNNING,
    STEP_WAITING_HUMAN,
    STEP_SUCCEEDED,
    STEP_FAILED,
    STEP_CANCELLED,
)
# Активный шаг: у задачи не больше одного такого шага (D3).
STEP_ACTIVE_STATUSES = (STEP_QUEUED, STEP_RUNNING, STEP_WAITING_HUMAN)

# Источник шага: передача от роли или запуск человеком (D3).
STEP_SOURCE_AGENT = "agent"
STEP_SOURCE_HUMAN = "human"
STEP_SOURCES = (STEP_SOURCE_AGENT, STEP_SOURCE_HUMAN)

# Статусы вопроса человеку (questions).
QUESTION_PENDING = "pending"
QUESTION_ANSWERED = "answered"
QUESTION_EXPIRED = "expired"
QUESTION_CANCELLED = "cancelled"
QUESTION_STATUSES = (
    QUESTION_PENDING,
    QUESTION_ANSWERED,
    QUESTION_EXPIRED,
    QUESTION_CANCELLED,
)

# Статусы подтверждения (approvals).
APPROVAL_PENDING = "pending"
APPROVAL_APPROVED = "approved"
APPROVAL_DENIED = "denied"
APPROVAL_EXPIRED = "expired"
APPROVAL_CANCELLED = "cancelled"
APPROVAL_STATUSES = (
    APPROVAL_PENDING,
    APPROVAL_APPROVED,
    APPROVAL_DENIED,
    APPROVAL_EXPIRED,
    APPROVAL_CANCELLED,
)

# Виды подтверждения: вызов тулза, приёмка задачи и смена версии плана (D6).
APPROVAL_KIND_TOOL_CALL = "tool_call"
APPROVAL_KIND_TASK_ACCEPTANCE = "task_acceptance"
APPROVAL_KIND_PLAN_CHANGE = "plan_change"
APPROVAL_KINDS = (
    APPROVAL_KIND_TOOL_CALL,
    APPROVAL_KIND_TASK_ACCEPTANCE,
    APPROVAL_KIND_PLAN_CHANGE,
)

# Виды артефактов задачи (artifacts).
ARTIFACT_SPEC = "spec"
ARTIFACT_REPORT = "report"
ARTIFACT_DIFF = "diff"
ARTIFACT_PULL_REQUEST = "pull_request"
ARTIFACT_LINK = "link"
ARTIFACT_FILE = "file"
ARTIFACT_KINDS = (
    ARTIFACT_SPEC,
    ARTIFACT_REPORT,
    ARTIFACT_DIFF,
    ARTIFACT_PULL_REQUEST,
    ARTIFACT_LINK,
    ARTIFACT_FILE,
)

# Режимы основной сессии ассистента проекта (v2, D1).
ASSISTANT_MODE_COORDINATOR = "coordinator"
ASSISTANT_MODE_PAIR = "pair"
ASSISTANT_MODES = (ASSISTANT_MODE_COORDINATOR, ASSISTANT_MODE_PAIR)

# Виды уведомлений участникам (notifications).
NOTIFICATION_QUESTION_ASKED = "question_asked"
NOTIFICATION_ACCEPTANCE_REQUESTED = "acceptance_requested"
NOTIFICATION_APPROVAL_REQUESTED = "approval_requested"
NOTIFICATION_TASK_BLOCKED = "task_blocked"
NOTIFICATION_TASK_DONE = "task_done"
NOTIFICATION_IMP_PROPOSED = "imp_proposed"
NOTIFICATION_KINDS = (
    NOTIFICATION_QUESTION_ASKED,
    NOTIFICATION_ACCEPTANCE_REQUESTED,
    NOTIFICATION_APPROVAL_REQUESTED,
    NOTIFICATION_TASK_BLOCKED,
    NOTIFICATION_TASK_DONE,
    NOTIFICATION_IMP_PROPOSED,
)

# Коды ошибок офиса: модель получает их в результате тулза, а запись вызова их хранит.
ERROR_HANDOFF_NOT_ALLOWED = "handoff_not_allowed"
ERROR_INVALID_HANDOFF_PAYLOAD = "invalid_handoff_payload"
ERROR_HANDOFF_ALREADY_DONE = "handoff_already_done"
ERROR_TASK_BUSY = "task_busy"
ERROR_STEP_LIMIT_REACHED = "step_limit_reached"
ERROR_NO_HANDOFF = "no_handoff"
ERROR_QUESTION_ALREADY_PENDING = "question_already_pending"
ERROR_QUESTION_TIMEOUT = "question_timeout"
ERROR_ACCEPTANCE_DENIED = "acceptance_denied"
ERROR_APPROVAL_TIMEOUT = "approval_timeout"
ERROR_INVALID_SURFACE = "invalid_surface"
OFFICE_ERROR_CODES = (
    ERROR_HANDOFF_NOT_ALLOWED,
    ERROR_INVALID_HANDOFF_PAYLOAD,
    ERROR_HANDOFF_ALREADY_DONE,
    ERROR_TASK_BUSY,
    ERROR_STEP_LIMIT_REACHED,
    ERROR_NO_HANDOFF,
    ERROR_QUESTION_ALREADY_PENDING,
    ERROR_QUESTION_TIMEOUT,
    ERROR_ACCEPTANCE_DENIED,
    ERROR_APPROVAL_TIMEOUT,
    ERROR_INVALID_SURFACE,
)


@dataclass(frozen=True, slots=True)
class RoleContext:
    """Контекст роли сессии: набор тулзов, доступ к MCP и цели handoff (D1, D2).

    Сборка хода получает его снаружи, поэтому `app.agent` не импортирует офис.
    Секретов проекта в контексте нет: инструкция роли их не содержит.
    """

    role_key: str
    name: str
    instructions: str
    tool_names: frozenset[str] = field(default_factory=frozenset)
    allow_mcp: bool = False
    handoff_targets: frozenset[str] = field(default_factory=frozenset)
    can_request_acceptance: bool = False
