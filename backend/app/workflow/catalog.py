"""Каталог типов нод DAG-плана и схемы плана (v2, D3).

Восемь типов узлов:
- `agent` — модельный узел профиля агента с опциональной `output_schema` и инструкциями;
- `gate` — детерминированные проверки артефактов без модели;
- `command_gate` — детерминированный прогон shell-команд в песочнице на ветке задачи без LLM;
- `question` — безмодельный узел вопроса человеку;
- `human_approval` — опциональный безмодельный узел приёмки человеком;
- `parallel_fanout` — запуск нескольких параллельных веток с общим `fanout_group_id`;
- `join` — синхронизация веток текущего `fanout_group_id` (`all_succeeded` | `fail_fast`);
- `merge` — слияние веток через `git merge-tree --write-tree` (исходы `success` | `conflict`).
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.office.contracts import ARTIFACT_KINDS
from app.workflow.contracts import (
    JOIN_MODE_ALL_SUCCEEDED,
    NODE_TYPE_AGENT,
    NODE_TYPE_COMMAND_GATE,
    NODE_TYPE_GATE,
    NODE_TYPE_HUMAN_APPROVAL,
    NODE_TYPE_JOIN,
    NODE_TYPE_MERGE,
    NODE_TYPE_PARALLEL_FANOUT,
    NODE_TYPE_QUESTION,
    NODE_TYPES,
)

# Проверки ноды gate: фиксированный набор без модели (D9).
GATE_CHECK_ARTIFACT_EXISTS = "artifact_exists"
GATE_CHECK_ARTIFACT_COUNT_MIN = "artifact_count_min"
GATE_CHECK_KINDS = (GATE_CHECK_ARTIFACT_EXISTS, GATE_CHECK_ARTIFACT_COUNT_MIN)

# Условие ребра: исход исполнения узла (D4, v2).
EdgeCondition = Literal["success", "rework", "failure", "human_reject", "conflict"]
JoinMode = Literal["all_succeeded", "fail_fast"]
CommandGateFailOutcome = Literal["rework", "failure"]
MergeStrategy = Literal["ort", "three_way"]


class PlanModel(BaseModel):
    """База схем плана: лишние поля отклоняются."""

    model_config = ConfigDict(extra="forbid")


class GateCheck(PlanModel):
    """Проверка ноды gate: вид проверки, вид артефакта и минимальное число."""

    kind: Literal["artifact_exists", "artifact_count_min"]
    artifact_kind: str | None = Field(default=None)
    min_count: int = Field(default=1, ge=1)

    @field_validator("artifact_kind")
    @classmethod
    def _known_artifact_kind(cls, value: str | None) -> str | None:
        if value is not None and value not in ARTIFACT_KINDS:
            raise ValueError(f"Неизвестный вид артефакта: {value}")
        return value


class NodeBase(PlanModel):
    """Общие поля узла: ключ, название, предел попыток и ретраев внутри визита."""

    key: str = Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_]*$")
    title: str = Field(min_length=1, max_length=200)
    # Историческое поле (сохранено для совместимости): предел попыток/ретраев.
    max_attempts: int | None = Field(default=None, ge=1)
    # Предел транзиентных ретраев внутри одного визита (v2, D3).
    max_retries: int | None = Field(default=None, ge=0)


class AgentNode(NodeBase):
    """Узел агента: профиль, опциональные инструкции и JSON Schema выхода (v2, D3)."""

    type: Literal["agent"] = NODE_TYPE_AGENT
    role: str = Field(min_length=1, max_length=32)
    instructions: str | None = Field(default=None, max_length=4000)
    output_schema: dict[str, Any] | None = Field(default=None)


class HumanApprovalNode(NodeBase):
    """Опциональный безмодельный узел приёмки человеком (D3, D6)."""

    type: Literal["human_approval"] = NODE_TYPE_HUMAN_APPROVAL
    summary: str | None = Field(default=None, max_length=4000)


class GateNode(NodeBase):
    """Узел автоматических проверок артефактов без модели (D3, D9)."""

    type: Literal["gate"] = NODE_TYPE_GATE
    checks: list[GateCheck] = Field(min_length=1)


class CommandGateNode(NodeBase):
    """Детерминированный узел проверки командами в песочнице без LLM (v2, D3)."""

    type: Literal["command_gate"] = NODE_TYPE_COMMAND_GATE
    commands: list[str] = Field(min_length=1)
    timeout_seconds: int = Field(default=300, ge=1, le=3600)
    cwd: str | None = Field(default=None, max_length=512)
    fail_outcome: CommandGateFailOutcome = Field(default="rework")

    @field_validator("commands")
    @classmethod
    def _non_empty_commands(cls, value: list[str]) -> list[str]:
        cleaned = [item.strip() for item in value if item and item.strip()]
        if not cleaned:
            raise ValueError("Список команд command_gate не может быть пустым")
        return cleaned


class QuestionNode(NodeBase):
    """Безмодельный узел вопроса человеку (D3, D9)."""

    type: Literal["question"] = NODE_TYPE_QUESTION
    question: str = Field(min_length=1, max_length=4000)
    context: str | None = Field(default=None, max_length=4000)


class ParallelFanoutNode(NodeBase):
    """Узел параллельного разветвления на несколько веток (v2, D3)."""

    type: Literal["parallel_fanout"] = NODE_TYPE_PARALLEL_FANOUT
    branches: list[str] = Field(min_length=1)


class JoinNode(NodeBase):
    """Узел синхронизации веток текущего `fanout_group_id` (v2, D3)."""

    type: Literal["join"] = NODE_TYPE_JOIN
    mode: JoinMode = Field(default=JOIN_MODE_ALL_SUCCEEDED)
    fanout_key: str | None = Field(default=None, min_length=1, max_length=64)


class MergeNode(NodeBase):
    """Узел слияния параллельных веток через `git merge-tree --write-tree` (v2, D3)."""

    type: Literal["merge"] = NODE_TYPE_MERGE
    strategy: MergeStrategy = Field(default="ort")
    target_branch: str | None = Field(default=None, max_length=256)


PlanNode = Annotated[
    AgentNode
    | HumanApprovalNode
    | GateNode
    | CommandGateNode
    | QuestionNode
    | ParallelFanoutNode
    | JoinNode
    | MergeNode,
    Field(discriminator="type"),
]


class PlanEdge(PlanModel):
    """Ребро плана: из узла в узел по условию исхода (D4)."""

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
    """План версии: стартовый узел, узлы, рёбра и лимиты (D2)."""

    start: str = Field(min_length=1, max_length=64)
    nodes: list[PlanNode] = Field(min_length=1)
    edges: list[PlanEdge] = Field(default_factory=list)
    limits: PlanLimits = Field(default_factory=PlanLimits)

    def node(self, key: str) -> PlanNode | None:
        """Узел по ключу; None, если узла нет."""

        for node in self.nodes:
            if node.key == key:
                return node
        return None

    def node_keys(self) -> tuple[str, ...]:
        return tuple(node.key for node in self.nodes)

    def edge_for(self, node_key: str, condition: str) -> PlanEdge | None:
        """Ребро из узла по условию."""

        for edge in self.edges:
            if edge.from_key == node_key and edge.condition == condition:
                return edge
        return None

    def outgoing_edges(self, node_key: str) -> tuple[PlanEdge, ...]:
        """Все исходящие рёбра узла."""

        return tuple(edge for edge in self.edges if edge.from_key == node_key)

    def allowed_agent_outcomes(self, node_key: str) -> tuple[str, ...]:
        """Допустимые исходы handoff для модельного узла из активного графа."""

        outgoing = [
            edge.condition
            for edge in self.edges
            if edge.from_key == node_key and edge.condition in ("success", "rework", "failure")
        ]
        if not outgoing:
            # Терминальный узел без исходящих рёбер завершается успехом или отказом.
            return ("success", "failure")
        # Сохраняем детерминированный порядок без дубликатов.
        ordered: list[str] = []
        for item in outgoing:
            if item not in ordered:
                ordered.append(item)
        return tuple(ordered)


NODE_MODELS: dict[str, type[NodeBase]] = {
    NODE_TYPE_AGENT: AgentNode,
    NODE_TYPE_HUMAN_APPROVAL: HumanApprovalNode,
    NODE_TYPE_GATE: GateNode,
    NODE_TYPE_COMMAND_GATE: CommandGateNode,
    NODE_TYPE_QUESTION: QuestionNode,
    NODE_TYPE_PARALLEL_FANOUT: ParallelFanoutNode,
    NODE_TYPE_JOIN: JoinNode,
    NODE_TYPE_MERGE: MergeNode,
}
NODE_PARAMETERS: dict[str, tuple[str, ...]] = {
    NODE_TYPE_AGENT: ("role", "instructions", "output_schema"),
    NODE_TYPE_HUMAN_APPROVAL: ("summary",),
    NODE_TYPE_GATE: ("checks",),
    NODE_TYPE_COMMAND_GATE: ("commands", "timeout_seconds", "cwd", "fail_outcome"),
    NODE_TYPE_QUESTION: ("question", "context"),
    NODE_TYPE_PARALLEL_FANOUT: ("branches",),
    NODE_TYPE_JOIN: ("mode", "fanout_key"),
    NODE_TYPE_MERGE: ("strategy", "target_branch"),
}
NODE_REQUIRED_PARAMETERS: dict[str, tuple[str, ...]] = {
    NODE_TYPE_AGENT: ("role",),
    NODE_TYPE_HUMAN_APPROVAL: (),
    NODE_TYPE_GATE: ("checks",),
    NODE_TYPE_COMMAND_GATE: ("commands",),
    NODE_TYPE_QUESTION: ("question",),
    NODE_TYPE_PARALLEL_FANOUT: ("branches",),
    NODE_TYPE_JOIN: (),
    NODE_TYPE_MERGE: (),
}


def node_types() -> tuple[str, ...]:
    return NODE_TYPES


def node_model(node_type: str) -> type[NodeBase] | None:
    return NODE_MODELS.get(node_type)


def plan_json_schema() -> dict[str, Any]:
    """JSON Schema плана: её получает модель роли планирования."""

    schema: dict[str, Any] = PlanDefinition.model_json_schema()
    return schema
