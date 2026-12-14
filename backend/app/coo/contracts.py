"""Контракты слоя COO / Engineering Ops: статусы, наблюдения, виды метрик и коды ошибок (v2, D12).

Модуль нейтрален: в нём нет импортов `app.agent`, `app.tools`, `app.identity`, `app.office`
и `app.workflow`, поэтому его можно импортировать из любого слоя (D1).

Через эти структуры не передаются тексты задач, вопросов, ответов, значения payload handoff
и содержимое планов: в журнал событий, метрики и спаны попадают только идентификаторы, виды,
статусы, коды и числа (D7, D16).
"""

from __future__ import annotations

# Статусы предложения улучшения (IMP).
IMP_PROPOSED = "proposed"
IMP_ACCEPTED = "accepted"
IMP_REJECTED = "rejected"
IMP_CONVERTED = "converted"
IMP_STATUSES = (IMP_PROPOSED, IMP_ACCEPTED, IMP_REJECTED, IMP_CONVERTED)
# Открытые IMP: по проекту и теме не создаётся второе предложение, пока первое не закрыто.
IMP_OPEN_STATUSES = (IMP_PROPOSED, IMP_ACCEPTED)
# Решения человека по IMP (D8).
DECISIONS = (IMP_ACCEPTED, IMP_REJECTED)

# Категории предложений улучшения (v2, D12).
IMP_CATEGORY_PROMPT = "prompt"
IMP_CATEGORY_PLAYBOOK = "playbook"
IMP_CATEGORY_MODEL = "model"
IMP_CATEGORY_ENVIRONMENT = "environment"
IMP_CATEGORY_POLICY = "policy"
IMP_CATEGORY_PROCESS = "process"
IMP_CATEGORIES = (
    IMP_CATEGORY_PROMPT,
    IMP_CATEGORY_PLAYBOOK,
    IMP_CATEGORY_MODEL,
    IMP_CATEGORY_ENVIRONMENT,
    IMP_CATEGORY_POLICY,
    IMP_CATEGORY_PROCESS,
)

# Статусы замкнутой проверки эффекта внедрённого улучшения (v2, D12).
IMPACT_PENDING = "pending"
IMPACT_IMPROVED = "improved"
IMPACT_NO_CHANGE = "no_change"
IMPACT_REGRESSED = "regressed"
IMPACT_INSUFFICIENT_DATA = "insufficient_data"
IMPACT_STATUSES = (
    IMPACT_PENDING,
    IMPACT_IMPROVED,
    IMPACT_NO_CHANGE,
    IMPACT_REGRESSED,
    IMPACT_INSUFFICIENT_DATA,
)

# Виды наблюдений таблицы фактов `coo_observations` (v2, D12).
OBS_KIND_NODE = "node"
OBS_KIND_RUN = "run"
OBS_KIND_RUN_CANCELLED = "run_cancelled"
OBS_KIND_HUMAN_WAIT = "human_wait"
OBS_KIND_USAGE = "usage"
OBSERVATION_KINDS = (
    OBS_KIND_NODE,
    OBS_KIND_RUN,
    OBS_KIND_RUN_CANCELLED,
    OBS_KIND_HUMAN_WAIT,
    OBS_KIND_USAGE,
)

# Статусы находки.
FINDING_OPEN = "open"
FINDING_CONVERTED = "converted"
FINDING_DISMISSED = "dismissed"
FINDING_STATUSES = (FINDING_OPEN, FINDING_CONVERTED, FINDING_DISMISSED)

# Виды находок: застревание, аномалии базового окна и задержка триажа (D5, D6, D8).
FINDING_KIND_STUCK = "stuck"
FINDING_KIND_CYCLE_TIME_OUTLIER = "cycle_time_outlier"
FINDING_KIND_REWORK_SPIKE = "rework_spike"
FINDING_KIND_HUMAN_WAIT_OVERRUN = "human_wait_overrun"
FINDING_KIND_COST_OVERRUN = "cost_overrun"
FINDING_KIND_FAILURE_CLUSTER = "failure_cluster"
FINDING_KIND_IMP_TRIAGE_STALLED = "imp_triage_stalled"
FINDING_KINDS = (
    FINDING_KIND_STUCK,
    FINDING_KIND_CYCLE_TIME_OUTLIER,
    FINDING_KIND_REWORK_SPIKE,
    FINDING_KIND_HUMAN_WAIT_OVERRUN,
    FINDING_KIND_COST_OVERRUN,
    FINDING_KIND_FAILURE_CLUSTER,
    FINDING_KIND_IMP_TRIAGE_STALLED,
)

# Виды метрик (D2, D12).
METRIC_CYCLE_TIME = "cycle_time"
METRIC_STEP_CYCLE_TIME = "step_cycle_time"
METRIC_REWORK_RATE = "rework_rate"
METRIC_HUMAN_WAIT = "human_wait"
METRIC_TASK_COST = "task_cost"
METRIC_FAILURE_REASON = "failure_reason"
METRIC_KEYS = (
    METRIC_CYCLE_TIME,
    METRIC_STEP_CYCLE_TIME,
    METRIC_REWORK_RATE,
    METRIC_HUMAN_WAIT,
    METRIC_TASK_COST,
    METRIC_FAILURE_REASON,
)

# Виды ожидания человека: вопрос, приёмка задачи и смена версии плана (A8).
WAIT_KIND_QUESTION = "question"
WAIT_KIND_TASK_ACCEPTANCE = "task_acceptance"
WAIT_KIND_PLAN_CHANGE = "plan_change"
WAIT_KINDS = (WAIT_KIND_QUESTION, WAIT_KIND_TASK_ACCEPTANCE, WAIT_KIND_PLAN_CHANGE)

# Уровни серьёзности находки и IMP.
SEVERITY_INFO = "info"
SEVERITY_WARNING = "warning"
SEVERITY_CRITICAL = "critical"
SEVERITIES = (SEVERITY_INFO, SEVERITY_WARNING, SEVERITY_CRITICAL)

# Объекты, к которым относится находка.
SUBJECT_TASK = "task"
SUBJECT_RUN = "run"
SUBJECT_ATTEMPT = "attempt"
SUBJECT_QUESTION = "question"
SUBJECT_APPROVAL = "approval"
SUBJECT_NODE_TYPE = "node_type"
SUBJECT_ROLE = "role"
SUBJECT_NODE = "node"
SUBJECT_MODEL = "model"
SUBJECT_PROJECT = "project"
SUBJECT_IMP = "imp"
SUBJECT_TYPES = (
    SUBJECT_TASK,
    SUBJECT_RUN,
    SUBJECT_ATTEMPT,
    SUBJECT_QUESTION,
    SUBJECT_APPROVAL,
    SUBJECT_NODE_TYPE,
    SUBJECT_ROLE,
    SUBJECT_NODE,
    SUBJECT_MODEL,
    SUBJECT_PROJECT,
    SUBJECT_IMP,
)

# Статусы анализа и источник запуска (D11).
ANALYSIS_RUNNING = "running"
ANALYSIS_SUCCEEDED = "succeeded"
ANALYSIS_FAILED = "failed"
ANALYSIS_STATUSES = (ANALYSIS_RUNNING, ANALYSIS_SUCCEEDED, ANALYSIS_FAILED)
TRIGGER_PERIODIC = "periodic"
TRIGGER_MANUAL = "manual"
TRIGGERS = (TRIGGER_PERIODIC, TRIGGER_MANUAL)

# Согласованность чтения метрик и причина предварительности (D4).
CONSISTENCY_CURRENT = "current"
CONSISTENCY_EVENTUAL = "eventual"
CONSISTENCIES = (CONSISTENCY_CURRENT, CONSISTENCY_EVENTUAL)
REASON_PROJECTION_LAGGED = "projection_lagged"

# Коды ошибок COO: модель получает их в результате тулза, маршрут — в ответе (D13).
ERROR_INVALID_FINDINGS = "invalid_findings"
ERROR_TOO_MANY_FINDINGS = "too_many_findings"
# Дубль открытого предложения по теме: частичный уникальный индекс (D7).
ERROR_IMP_ALREADY_OPEN = "imp_already_open"
# Повтор отклонённого предложения в период cooldown (v2, D12).
ERROR_IMP_COOLDOWN_ACTIVE = "imp_cooldown_active"
# Проекция метрик отстаёт сильнее порога: генерация IMP заблокирована (v2, D12).
ERROR_PROJECTION_LAGGED = "projection_lagged"
# Доказательства с текстовыми полями: в доказательствах только числа и ссылки (D7).
ERROR_INVALID_EVIDENCE = "invalid_evidence"
ERROR_IMP_NOT_ACCEPTED = "imp_not_accepted"
ERROR_IMP_ALREADY_CONVERTED = "imp_already_converted"
ERROR_IMP_ALREADY_DECIDED = "imp_already_decided"
COO_ERROR_CODES = (
    ERROR_INVALID_FINDINGS,
    ERROR_TOO_MANY_FINDINGS,
    ERROR_IMP_ALREADY_OPEN,
    ERROR_IMP_COOLDOWN_ACTIVE,
    ERROR_PROJECTION_LAGGED,
    ERROR_INVALID_EVIDENCE,
    ERROR_IMP_NOT_ACCEPTED,
    ERROR_IMP_ALREADY_CONVERTED,
    ERROR_IMP_ALREADY_DECIDED,
)
