"""Каталог типов нод плана и схемы плана (D3).

Каталог задан кодом и не меняется в рантайме: четыре типа нод, их параметры и pydantic-схемы
плана. План версии — JSON-документ: ноды, рёбра с условиями, лимиты и ключ стартовой ноды (D2).
Содержимое плана в события, метрики и спаны не попадает (D14).
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.office.contracts import ARTIFACT_KINDS
from app.workflow.contracts import (
    NODE_TYPE_AGENT,
    NODE_TYPE_GATE,
    NODE_TYPE_HUMAN_APPROVAL,
    NODE_TYPE_QUESTION,
    NODE_TYPES,
)

# Проверки ноды gate: фиксированный набор без модели (D9).
GATE_CHECK_ARTIFACT_EXISTS = "artifact_exists"
GATE_CHECK_ARTIFACT_COUNT_MIN = "artifact_count_min"
GATE_CHECK_KINDS = (GATE_CHECK_ARTIFACT_EXISTS, GATE_CHECK_ARTIFACT_COUNT_MIN)

# Условие ребра: исход попытки ноды (D4).
EdgeCondition = Literal["success", "rework", "failure", "human_reject"]


class PlanModel(BaseModel):
    """База схем плана: лишние поля отклоняются, поэтому план не принимает неизвестное."""

    model_config = ConfigDict(extra="forbid")


class GateCheck(PlanModel):
    """Проверка ноды gate: вид проверки, вид артефакта и минимальное число."""

    kind: Literal["artifact_exists", "artifact_count_min"]
    # None — артефакт любого вида.
    artifact_kind: str | None = Field(default=None)
    min_count: int = Field(default=1, ge=1)

    @field_validator("artifact_kind")
    @classmethod
    def _known_artifact_kind(cls, value: str | None) -> str | None:
        if value is not None and value not in ARTIFACT_KINDS:
            raise ValueError(f"Неизвестный вид артефакта: {value}")
        return value


class NodeBase(PlanModel):
    """Общие поля ноды: ключ, название и предел попыток."""

    key: str = Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_]*$")
    title: str = Field(min_length=1, max_length=200)
    # None — предел настройки BERRY_WORKFLOW_MAX_ATTEMPTS.
    max_attempts: int | None = Field(default=None, ge=1)


class AgentNode(NodeBase):
    """Нода агента: роль и её ход (D3)."""

    type: Literal["agent"] = NODE_TYPE_AGENT
    role: str = Field(min_length=1, max_length=32)


class HumanApprovalNode(NodeBase):
    """Нода приёмки: решение человека по задаче (D3, D6)."""

    type: Literal["human_approval"] = NODE_TYPE_HUMAN_APPROVAL


class GateNode(NodeBase):
    """Нода автоматических проверок без модели (D3, D9)."""

    type: Literal["gate"] = NODE_TYPE_GATE
    checks: list[GateCheck] = Field(min_length=1)


class QuestionNode(NodeBase):
    """Нода вопроса человеку без модели (D3, D9)."""

    type: Literal["question"] = NODE_TYPE_QUESTION
    question: str = Field(min_length=1, max_length=4000)
    context: str | None = Field(default=None, max_length=4000)


PlanNode = Annotated[
    AgentNode | HumanApprovalNode | GateNode | QuestionNode,
    Field(discriminator="type"),
]


class PlanEdge(PlanModel):
    """Ребро плана: из ноды в ноду по условию исхода (D4)."""

    from_key: str = Field(min_length=1, max_length=64)
    to_key: str = Field(min_length=1, max_length=64)
    condition: EdgeCondition


class PlanLimits(PlanModel):
    """Лимиты плана: план может только снизить лимиты настроек (D12)."""

    cost_usd: float | None = Field(default=None, gt=0)
    tokens: int | None = Field(default=None, ge=1)
    max_iterations: int | None = Field(default=None, ge=1)
    max_rework: int | None = Field(default=None, ge=1)


class PlanDefinition(PlanModel):
    """План версии: стартовая нода, ноды, рёбра и лимиты (D2)."""

    start: str = Field(min_length=1, max_length=64)
    nodes: list[PlanNode] = Field(min_length=1)
    edges: list[PlanEdge] = Field(default_factory=list)
    limits: PlanLimits = Field(default_factory=PlanLimits)

    def node(self, key: str) -> PlanNode | None:
        """Нода по ключу; None, если ноды нет."""

        for node in self.nodes:
            if node.key == key:
                return node
        return None

    def node_keys(self) -> tuple[str, ...]:
        return tuple(node.key for node in self.nodes)

    def edge_for(self, node_key: str, condition: str) -> PlanEdge | None:
        """Ребро из ноды по условию; из ноды выходит не более одного ребра на условие (D4)."""

        for edge in self.edges:
            if edge.from_key == node_key and edge.condition == condition:
                return edge
        return None


# Модель типа ноды и его параметры: каталог не меняется в рантайме (D3).
NODE_MODELS: dict[str, type[NodeBase]] = {
    NODE_TYPE_AGENT: AgentNode,
    NODE_TYPE_HUMAN_APPROVAL: HumanApprovalNode,
    NODE_TYPE_GATE: GateNode,
    NODE_TYPE_QUESTION: QuestionNode,
}
NODE_PARAMETERS: dict[str, tuple[str, ...]] = {
    NODE_TYPE_AGENT: ("role",),
    NODE_TYPE_HUMAN_APPROVAL: (),
    NODE_TYPE_GATE: ("checks",),
    NODE_TYPE_QUESTION: ("question", "context"),
}
# Обязательные параметры типа: без них нода не проходит схему.
NODE_REQUIRED_PARAMETERS: dict[str, tuple[str, ...]] = {
    NODE_TYPE_AGENT: ("role",),
    NODE_TYPE_HUMAN_APPROVAL: (),
    NODE_TYPE_GATE: ("checks",),
    NODE_TYPE_QUESTION: ("question",),
}


def node_types() -> tuple[str, ...]:
    """Типы нод каталога."""

    return NODE_TYPES


def node_model(node_type: str) -> type[NodeBase] | None:
    """Модель типа ноды; None для неизвестного типа."""

    return NODE_MODELS.get(node_type)


def plan_json_schema() -> dict[str, Any]:
    """JSON Schema плана: её получает модель роли планирования."""

    schema: dict[str, Any] = PlanDefinition.model_json_schema()
    return schema
