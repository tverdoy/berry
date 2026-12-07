"""Бюджет прогона, лимиты итераций и rework, circuit breaker (D12).

Бюджет прогона — лимиты по стоимости и токенам плюс пределы числа итераций и
переходов rework. Лимиты задаются настройками; план может только снизить их, а
участник с правом `workflow.write` меняет бюджет активного прогона.

Расход считается по записям `agent_usage` ходов попыток прогона, а не по оценке:
стоимость и токены берутся из фактических записей расхода. Перезапуск сохраняет
накопленный расход: расход нового прогона включает расход прежних прогонов
задачи, поэтому перезапуск не обходит бюджет.

В журнал, метрики и спаны попадают только идентификаторы, коды, счётчики и суммы:
содержимое плана и значения payload попыток не публикуются (D14).
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.models import AgentUsage
from app.core.config import Settings, get_settings
from app.core.errors import AppError, ValidationError
from app.events.publisher import publish
from app.observability.metrics import record_workflow_budget_exhausted
from app.workflow.contracts import (
    ATTEMPT_FAILED,
    ERROR_BUDGET_EXHAUSTED,
    ERROR_CIRCUIT_BREAKER_OPEN,
    ERROR_ITERATION_LIMIT_REACHED,
    ERROR_REWORK_LIMIT_REACHED,
)
from app.workflow.events import BUDGET_CHANGED, BUDGET_EXHAUSTED, LIMITS_REACHED
from app.workflow.models import NodeAttempt, WorkflowRun

# Ключи лимитов прогона: они же хранятся в `workflow_runs.limits` (D12).
LIMIT_COST_USD = "cost_usd"
LIMIT_TOKENS = "tokens"
LIMIT_MAX_ITERATIONS = "max_iterations"
LIMIT_MAX_REWORK = "max_rework"
LIMIT_KEYS: tuple[str, ...] = (
    LIMIT_COST_USD,
    LIMIT_TOKENS,
    LIMIT_MAX_ITERATIONS,
    LIMIT_MAX_REWORK,
)


class WorkflowStopError(AppError):
    """Остановка прогона по причине: код причины хранится в `code` (D12).

    Ошибка поднимается перед созданием попытки: вызывающий переводит прогон в
    итоговый статус, публикует событие остановки и уведомляет участников.
    """

    status_code = 409
    code = "workflow_stopped"
    message = "Прогон остановлен"


class BudgetExhaustedError(WorkflowStopError):
    """Бюджет прогона исчерпан: новая попытка не создаётся (D12)."""

    code = ERROR_BUDGET_EXHAUSTED
    message = "Бюджет прогона исчерпан"


class IterationLimitReachedError(WorkflowStopError):
    """Достигнут лимит итераций прогона: новая попытка не создаётся (D12)."""

    code = ERROR_ITERATION_LIMIT_REACHED
    message = "Достигнут лимит итераций прогона"


@dataclass(frozen=True, slots=True)
class RunSpend:
    """Расход прогона: стоимость и токены по записям расхода ходов."""

    cost_usd: Decimal
    tokens: int


@dataclass(frozen=True, slots=True)
class BudgetStatus:
    """Итог проверки бюджета: расход, лимиты и признак исчерпания."""

    spend: RunSpend
    limits: dict[str, float | int | None]
    exhausted: bool
    reason: str | None


@dataclass(frozen=True, slots=True)
class LimitsStatus:
    """Итог проверки лимитов итераций и rework."""

    iterations: int
    rework_count: int
    limits: dict[str, float | int | None]
    iteration_limit_reached: bool
    rework_limit_reached: bool


@dataclass(frozen=True, slots=True)
class BreakerStatus:
    """Состояние circuit breaker: повторяющийся код отказа и число отказов подряд."""

    code: str | None
    repeats: int
    threshold: int
    opened: bool


def settings_limits(settings: Settings | None = None) -> dict[str, float | int]:
    """Лимиты по умолчанию из настроек (D12)."""

    config = settings if settings is not None else get_settings()
    return {
        LIMIT_COST_USD: float(config.workflow_budget_cost_usd),
        LIMIT_TOKENS: int(config.workflow_budget_tokens),
        LIMIT_MAX_ITERATIONS: int(config.workflow_max_iterations),
        LIMIT_MAX_REWORK: int(config.workflow_max_rework),
    }


def resolve_limits(
    plan_limits: Mapping[str, Any] | None,
    settings: Settings | None = None,
) -> dict[str, float | int | None]:
    """Лимиты прогона: настройки, сниженные планом (D12).

    План может только снизить лимит настройки: большее значение игнорируется, а
    проверка плана отклоняет такой план раньше.
    """

    defaults = settings_limits(settings)
    resolved: dict[str, float | int | None] = {}
    for key in LIMIT_KEYS:
        default = defaults[key]
        value = (plan_limits or {}).get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            resolved[key] = default
        elif value < default:
            resolved[key] = value
        else:
            resolved[key] = default
    return resolved


def run_limits(run: WorkflowRun) -> dict[str, float | int | None]:
    """Лимиты прогона: сохранённые значения, снятый лимит — `None` (D12).

    Ключ со значением `null` — лимит снят участником: настройка не подставляется.
    Отсутствующий ключ — лимит настройки: так читаются прогоны, созданные до снятия
    лимита. Испорченное значение тоже даёт лимит настройки.
    """

    stored = run.limits or {}
    defaults = settings_limits()
    limits: dict[str, float | int | None] = {}
    for key in LIMIT_KEYS:
        value = stored.get(key)
        if key in stored and value is None:
            limits[key] = None
        elif isinstance(value, bool) or not isinstance(value, (int, float)):
            limits[key] = defaults[key]
        else:
            limits[key] = value
    return limits


def event_limits(limits: Mapping[str, float | int | None]) -> dict[str, float | int]:
    """Лимиты для журнала: без пустых значений (D14)."""

    return {key: value for key, value in limits.items() if value is not None}


async def attempt_spend(session: AsyncSession, *, attempt: NodeAttempt) -> RunSpend:
    """Расход попытки: записи `agent_usage` её хода."""

    if attempt.turn_id is None:
        return RunSpend(cost_usd=Decimal("0"), tokens=0)
    return await _usage_sum(session, turn_ids=[attempt.turn_id])


async def run_spend(session: AsyncSession, *, run: WorkflowRun) -> RunSpend:
    """Расход прогона: записи `agent_usage` ходов его попыток (D12).

    Учитываются и прежние прогоны задачи: перезапуск сохраняет накопленный
    расход, поэтому повторные перезапуски не обходят бюджет.
    """

    run_ids = [run.id, *await _prior_run_ids(session, run=run)]
    stmt = (
        select(AgentUsage.cost, AgentUsage.input_tokens, AgentUsage.output_tokens)
        .join(NodeAttempt, NodeAttempt.turn_id == AgentUsage.turn_id)
        .where(NodeAttempt.run_id.in_(run_ids))
    )
    rows = (await session.execute(stmt)).all()
    cost = Decimal("0")
    tokens = 0
    for row_cost, input_tokens, output_tokens in rows:
        if row_cost is not None:
            cost += Decimal(row_cost)
        tokens += int(input_tokens) + int(output_tokens)
    return RunSpend(cost_usd=cost, tokens=tokens)


async def refresh_run_spend(session: AsyncSession, *, run: WorkflowRun) -> RunSpend:
    """Пересчитывает накопленный расход прогона и сохраняет его."""

    spend = await run_spend(session, run=run)
    run.spent_cost_usd = spend.cost_usd
    run.spent_tokens = spend.tokens
    await session.flush()
    return spend


async def check_budget(session: AsyncSession, *, run: WorkflowRun) -> BudgetStatus:
    """Проверяет бюджет прогона перед созданием попытки (D12).

    Бюджет исчерпан, когда накопленный расход достиг лимита стоимости или токенов.
    """

    limits = run_limits(run)
    spend = await run_spend(session, run=run)
    exhausted = False
    cost_limit = limits.get(LIMIT_COST_USD)
    token_limit = limits.get(LIMIT_TOKENS)
    if cost_limit is not None and spend.cost_usd >= Decimal(str(cost_limit)):
        exhausted = True
    if token_limit is not None and spend.tokens >= int(token_limit):
        exhausted = True
    return BudgetStatus(
        spend=spend,
        limits=limits,
        exhausted=exhausted,
        reason=ERROR_BUDGET_EXHAUSTED if exhausted else None,
    )


def check_limits(run: WorkflowRun) -> LimitsStatus:
    """Проверяет лимиты числа итераций и переходов rework прогона (D12)."""

    limits = run_limits(run)
    iterations = int(run.iterations)
    rework_count = int(run.rework_count)
    max_iterations = limits.get(LIMIT_MAX_ITERATIONS)
    max_rework = limits.get(LIMIT_MAX_REWORK)
    iteration_reached = max_iterations is not None and iterations >= int(max_iterations)
    rework_reached = max_rework is not None and rework_count >= int(max_rework)
    return LimitsStatus(
        iterations=iterations,
        rework_count=rework_count,
        limits=limits,
        iteration_limit_reached=iteration_reached,
        rework_limit_reached=rework_reached,
    )


async def circuit_breaker_status(
    session: AsyncSession,
    *,
    run: WorkflowRun,
    threshold: int | None = None,
) -> BreakerStatus:
    """Состояние circuit breaker: одинаковый код отказа подряд (D12).

    Счётчик считает отказы подряд с одним кодом: успешная попытка и смена кода
    отказа обнуляют его.
    """

    limit = threshold if threshold is not None else int(get_settings().workflow_breaker_threshold)
    stmt = (
        select(NodeAttempt.status, NodeAttempt.error_code)
        .where(NodeAttempt.run_id == run.id)
        .order_by(NodeAttempt.created_at, NodeAttempt.node_key, NodeAttempt.attempt)
    )
    rows = (await session.execute(stmt)).all()
    code: str | None = None
    repeats = 0
    for status, error_code in reversed(rows):
        if status != ATTEMPT_FAILED or error_code is None:
            break
        if code is None:
            code = error_code
        elif error_code != code:
            break
        repeats += 1
    return BreakerStatus(code=code, repeats=repeats, threshold=limit, opened=repeats >= limit)


async def change_budget(
    session: AsyncSession,
    *,
    run: WorkflowRun,
    limits: Mapping[str, Any] | None = None,
    changed_by: uuid.UUID | None = None,
) -> WorkflowRun:
    """Меняет лимиты активного прогона и публикует `workflow.budget_changed` (D12).

    Ключ в `limits` — «применить», отсутствующий ключ — «не менять», а `null` —
    «снять лимит»: снятый лимит сохраняется в `run.limits` как `None` и больше не
    ограничивает прогон. Снятие лимита — осознанное действие участника с правом
    `workflow.write`, настройки его не ограничивают.

    Накопленный расход не меняется: лимит ниже расхода допустим, но новые попытки
    не создаются, пока лимит не поднимут. Лимит может быть и выше значения
    настройки: настройка ограничивает план, а не участника.
    """

    previous = run_limits(run)
    updated = dict(previous)
    for key in LIMIT_KEYS:
        if limits is None or key not in limits:
            continue
        value = limits[key]
        if value is None:
            updated[key] = None
        elif key == LIMIT_COST_USD:
            updated[key] = _positive_float(value, LIMIT_COST_USD)
        else:
            updated[key] = _positive_int(value, key)

    run.limits = {key: updated[key] for key in LIMIT_KEYS}
    await session.flush()
    await publish(
        session,
        event_type=BUDGET_CHANGED,
        payload={
            "entity_id": str(run.id),
            "workspace_id": str(run.workspace_id),
            "project_id": str(run.project_id),
            "task_id": str(run.task_id),
            "previous_limits": event_limits(previous),
            "limits": event_limits(updated),
            "spent_cost_usd": float(run.spent_cost_usd),
            "spent_tokens": int(run.spent_tokens),
            "changed_by": str(changed_by) if changed_by is not None else None,
        },
        idempotency_key=f"workflow_run:{run.id}:budget:{uuid.uuid4()}",
        workspace_id=run.workspace_id,
    )
    return run


async def publish_stop(session: AsyncSession, *, run: WorkflowRun, error_code: str) -> None:
    """Публикует событие и метрику остановки прогона по бюджету или лимиту (D12).

    Исчерпание бюджета даёт `workflow.budget_exhausted`, достижение лимита и
    срабатывание circuit breaker — `workflow.limits_reached`. Причина остановки
    попадает и в метрику.
    """

    limits = run_limits(run)
    if error_code == ERROR_BUDGET_EXHAUSTED:
        await publish(
            session,
            event_type=BUDGET_EXHAUSTED,
            payload={
                "entity_id": str(run.id),
                "workspace_id": str(run.workspace_id),
                "project_id": str(run.project_id),
                "task_id": str(run.task_id),
                "reason": error_code,
                "spent_cost_usd": float(run.spent_cost_usd),
                "spent_tokens": int(run.spent_tokens),
                "limits": event_limits(limits),
            },
            idempotency_key=f"workflow_run:{run.id}:stop:{error_code}",
            workspace_id=run.workspace_id,
        )
    elif error_code in (
        ERROR_ITERATION_LIMIT_REACHED,
        ERROR_REWORK_LIMIT_REACHED,
        ERROR_CIRCUIT_BREAKER_OPEN,
    ):
        await publish(
            session,
            event_type=LIMITS_REACHED,
            payload={
                "entity_id": str(run.id),
                "workspace_id": str(run.workspace_id),
                "project_id": str(run.project_id),
                "task_id": str(run.task_id),
                "reason": error_code,
                "iterations": int(run.iterations),
                "rework_count": int(run.rework_count),
                "limits": event_limits(limits),
            },
            idempotency_key=f"workflow_run:{run.id}:stop:{error_code}",
            workspace_id=run.workspace_id,
        )
    else:
        # Остановка по другой причине описывается событием `workflow.run_finished`.
        return
    record_workflow_budget_exhausted(reason=error_code)


async def _prior_run_ids(session: AsyncSession, *, run: WorkflowRun) -> list[uuid.UUID]:
    """Прежние прогоны задачи: их расход входит в расход текущего прогона (D12)."""

    stmt = select(WorkflowRun.id).where(
        WorkflowRun.task_id == run.task_id,
        (WorkflowRun.created_at < run.created_at)
        | ((WorkflowRun.created_at == run.created_at) & (WorkflowRun.id < run.id)),
    )
    return list((await session.execute(stmt)).scalars().all())


async def _usage_sum(session: AsyncSession, *, turn_ids: list[uuid.UUID]) -> RunSpend:
    """Сумма записей расхода по ходам."""

    if not turn_ids:
        return RunSpend(cost_usd=Decimal("0"), tokens=0)
    stmt = select(AgentUsage.cost, AgentUsage.input_tokens, AgentUsage.output_tokens).where(
        AgentUsage.turn_id.in_(turn_ids)
    )
    rows = (await session.execute(stmt)).all()
    cost = Decimal("0")
    tokens = 0
    for row_cost, input_tokens, output_tokens in rows:
        if row_cost is not None:
            cost += Decimal(row_cost)
        tokens += int(input_tokens) + int(output_tokens)
    return RunSpend(cost_usd=cost, tokens=tokens)


def _positive_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValidationError(f"Лимит {name} должен быть числом")
    if value <= 0:
        raise ValidationError(f"Лимит {name} должен быть положительным")
    return float(value)


def _positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValidationError(f"Лимит {name} должен быть числом")
    if isinstance(value, float) and not value.is_integer():
        raise ValidationError(f"Лимит {name} должен быть целым числом")
    number = int(value)
    if number < 1:
        raise ValidationError(f"Лимит {name} должен быть не меньше единицы")
    return number
