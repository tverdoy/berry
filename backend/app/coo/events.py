"""Типы событий слоя COO: анализы, находки и предложения улучшения.

Payload — только идентификаторы, виды, статусы, коды, числа, окно, `base_seq` и
`consistency`. Тексты IMP, названия задач, тексты вопросов и содержимое метрик в журнал не
попадают: модели payload запрещают лишние поля, поэтому публикация с текстом отклоняется
целиком (D16).

Классы удержания: `imp.decided` и `imp.converted` — `audit`, `coo.*` —
`metrics`, `imp.created` — `default` (D10, D16).
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from app.events.registry import EventDefinition, register

COO_ANALYSIS_STARTED = "coo.analysis_started"
COO_ANALYSIS_FINISHED = "coo.analysis_finished"
COO_FINDING_DETECTED = "coo.finding_detected"
IMP_CREATED = "imp.created"
IMP_DECIDED = "imp.decided"
IMP_CONVERTED = "imp.converted"


class CooPayload(BaseModel):
    """База payload COO: лишние поля отклоняются, поэтому текст в журнал не попадёт."""

    model_config = ConfigDict(extra="forbid")


class AnalysisStartedPayload(CooPayload):
    entity_type: str = "coo_analysis"
    entity_id: str
    workspace_id: str
    project_id: str
    window_start: datetime
    window_end: datetime
    trigger: str


class AnalysisFinishedPayload(CooPayload):
    entity_type: str = "coo_analysis"
    entity_id: str
    workspace_id: str
    project_id: str
    window_start: datetime
    window_end: datetime
    status: str
    trigger: str
    findings_count: int = Field(default=0, ge=0)
    consistency: str
    base_seq: int | None = None


class FindingDetectedPayload(CooPayload):
    entity_type: str = "coo_finding"
    entity_id: str
    workspace_id: str
    project_id: str
    analysis_id: str
    kind: str
    severity: str
    subject_type: str
    subject_id: str
    task_id: str | None = None
    run_id: str | None = None
    metric_key: str | None = None
    observed_value: float | None = None
    baseline_value: float | None = None
    threshold: float | None = None
    tentative: bool = False


class ImpCreatedPayload(CooPayload):
    entity_type: str = "improvement"
    entity_id: str
    workspace_id: str
    project_id: str
    analysis_id: str | None = None
    status: str
    severity: str
    findings_count: int = Field(default=0, ge=0)
    consistency: str | None = None
    base_seq: int | None = None
    # Длина названия вместо самого названия, сводки и описания проблемы.
    title_length: int = Field(default=0, ge=0)


class ImpDecidedPayload(CooPayload):
    entity_type: str = "improvement"
    entity_id: str
    workspace_id: str
    project_id: str
    status: str
    decision: str
    decided_by: str | None = None
    # Длина комментария решения вместо самого комментария.
    comment_length: int = Field(default=0, ge=0)


class ImpConvertedPayload(CooPayload):
    entity_type: str = "improvement"
    entity_id: str
    workspace_id: str
    project_id: str
    status: str
    result_task_id: str


DEFINITIONS: tuple[EventDefinition, ...] = (
    EventDefinition(
        type=COO_ANALYSIS_STARTED,
        payload_model=AnalysisStartedPayload,
        retention_class="metrics",
        description="Запуск анализа проекта",
    ),
    EventDefinition(
        type=COO_ANALYSIS_FINISHED,
        payload_model=AnalysisFinishedPayload,
        retention_class="metrics",
        description="Завершение анализа проекта",
    ),
    EventDefinition(
        type=COO_FINDING_DETECTED,
        payload_model=FindingDetectedPayload,
        retention_class="metrics",
        description="Находка правила детекции",
    ),
    EventDefinition(
        type=IMP_CREATED,
        payload_model=ImpCreatedPayload,
        description="Предложение улучшения создано",
    ),
    EventDefinition(
        type=IMP_DECIDED,
        payload_model=ImpDecidedPayload,
        retention_class="audit",
        description="Решение человека по предложению улучшения",
    ),
    EventDefinition(
        type=IMP_CONVERTED,
        payload_model=ImpConvertedPayload,
        retention_class="audit",
        description="Предложение улучшения превращено в задачу",
    ),
)


def register_coo_events() -> None:
    """Регистрирует типы событий слоя COO."""

    for definition in DEFINITIONS:
        try:
            register(definition)
        except ValueError:
            # Повторный импорт модуля не должен ломать регистрацию.
            continue
