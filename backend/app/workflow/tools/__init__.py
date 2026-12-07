"""Тулзы движка workflow: планирование по плану и handoff по ребру (D5, D7).

Пакет лежит в слое движка: слой тулзов подключает реализации к сборке хода, а движок
не знает о слое тулзов — наоборот (D1).

Handoff реэкспортируется лениво: модуль handoff берёт спеку тулза из каталога
`app.tools.catalog`, а каталог импортирует план из этого пакета — обычный импорт
замкнул бы круг. Ленивый реэкспорт сохраняет публичное имя без цикла.
"""

from __future__ import annotations

from typing import Any

from app.workflow.tools.plan import WORKFLOW_PLAN_SPEC, WorkflowPlanTool

__all__ = ["WORKFLOW_PLAN_SPEC", "WorkflowHandoffTool", "WorkflowPlanTool"]


def __getattr__(name: str) -> Any:
    """Ленивый реэкспорт handoff по плану: импорт не создаёт цикл (D5)."""

    if name == "WorkflowHandoffTool":
        from app.workflow.tools.handoff import WorkflowHandoffTool

        return WorkflowHandoffTool
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
