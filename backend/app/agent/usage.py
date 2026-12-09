"""Учёт использования моделей: токены, кэшированные токены и стоимость по ценам модели.

Стоимость считается по ценам модели за миллион токенов; без цен входа и выхода стоимость
не сохраняется, а токены сохраняются всегда. Событие `agent.usage_recorded` публикуется в
той же транзакции, что и запись `agent_usage` (D3, D10).
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.adapters import Usage
from app.agent.events import AGENT_USAGE_RECORDED
from app.agent.models import (
    USAGE_PURPOSE_COMPACTION,
    USAGE_PURPOSE_SUBAGENT,
    USAGE_PURPOSE_TURN,
    AgentSession,
    AgentTurn,
    AgentUsage,
    ProviderModel,
)
from app.core.errors import ValidationError
from app.events.publisher import publish

TOKENS_PER_PRICE_UNIT = Decimal(1_000_000)
COST_QUANTUM = Decimal("0.000001")
USAGE_PURPOSES = (USAGE_PURPOSE_TURN, USAGE_PURPOSE_COMPACTION, USAGE_PURPOSE_SUBAGENT)

UsageRecordedHook = Callable[
    [AsyncSession, AgentSession, AgentTurn | None, AgentUsage], Awaitable[None]
]
_usage_hooks: list[UsageRecordedHook] = []


def register_usage_hook(hook: UsageRecordedHook) -> None:
    """Регистрирует хук, вызываемый в той же транзакции при записи `AgentUsage` (v2, D12)."""

    if hook not in _usage_hooks:
        _usage_hooks.append(hook)


def clear_usage_hooks() -> None:
    """Очищает зарегистрированные хуки учёта расхода (для тестов)."""

    _usage_hooks.clear()


@dataclass(frozen=True, slots=True)
class Cost:
    """Стоимость вызова: сумма в валюте модели."""

    amount: Decimal
    currency: str


@dataclass(frozen=True, slots=True)
class TurnUsageTotals:
    """Точная сводка расхода по всем записям `AgentUsage` одного хода (включая саб-агентов)."""

    input_tokens: int
    output_tokens: int
    cached_tokens: int
    cache_creation_tokens: int
    reasoning_tokens: int
    costs: dict[str, Decimal]


def calculate_cost(model: ProviderModel, usage: Usage) -> Cost | None:
    """Стоимость вызова по ценам модели (v2, D8): cache_read, cache_creation и reasoning.

    `usage.input_tokens` включает кэшированные токены (`cached_tokens` и
    `cache_creation_tokens`), `usage.output_tokens` включает `reasoning_tokens` —
    так входные и выходные токены никогда не тарифицируются дважды.
    """

    if model.input_price_per_million is None or model.output_price_per_million is None:
        return None
    cached_price = (
        model.cached_price_per_million
        if model.cached_price_per_million is not None
        else model.input_price_per_million
    )
    cache_creation_price = (
        model.cache_creation_price_per_million
        if model.cache_creation_price_per_million is not None
        else model.input_price_per_million
    )
    reasoning_price = (
        model.reasoning_price_per_million
        if model.reasoning_price_per_million is not None
        else model.output_price_per_million
    )
    cached_read = min(max(usage.cached_tokens, 0), max(usage.input_tokens, 0))
    remaining_input = max(usage.input_tokens - cached_read, 0)
    cache_create = min(max(usage.cache_creation_tokens, 0), remaining_input)
    fresh_input = max(remaining_input - cache_create, 0)

    reasoning = min(max(usage.reasoning_tokens, 0), max(usage.output_tokens, 0))
    regular_output = max(usage.output_tokens - reasoning, 0)

    total = (
        Decimal(fresh_input) * model.input_price_per_million
        + Decimal(cached_read) * cached_price
        + Decimal(cache_create) * cache_creation_price
        + Decimal(regular_output) * model.output_price_per_million
        + Decimal(reasoning) * reasoning_price
    ) / TOKENS_PER_PRICE_UNIT
    return Cost(
        amount=total.quantize(COST_QUANTUM, rounding=ROUND_HALF_UP),
        currency=model.currency,
    )


async def turn_usage_totals(session: AsyncSession, *, turn_id: uuid.UUID) -> TurnUsageTotals:
    """Суммирует токены и точные десятичные стоимости всех вызовов хода (включая саб-агентов)."""

    tokens = (
        await session.execute(
            select(
                func.coalesce(func.sum(AgentUsage.input_tokens), 0),
                func.coalesce(func.sum(AgentUsage.output_tokens), 0),
                func.coalesce(func.sum(AgentUsage.cached_tokens), 0),
                func.coalesce(func.sum(AgentUsage.cache_creation_tokens), 0),
                func.coalesce(func.sum(AgentUsage.reasoning_tokens), 0),
            ).where(AgentUsage.turn_id == turn_id)
        )
    ).one()
    cost_rows = await session.execute(
        select(AgentUsage.currency, func.sum(AgentUsage.cost))
        .where(
            AgentUsage.turn_id == turn_id,
            AgentUsage.cost.is_not(None),
            AgentUsage.currency.is_not(None),
        )
        .group_by(AgentUsage.currency)
    )
    costs: dict[str, Decimal] = {}
    for currency, total in cost_rows.all():
        if currency is not None and total is not None:
            costs[str(currency)] = Decimal(total).quantize(COST_QUANTUM, rounding=ROUND_HALF_UP)
    return TurnUsageTotals(
        input_tokens=int(tokens[0]),
        output_tokens=int(tokens[1]),
        cached_tokens=int(tokens[2]),
        cache_creation_tokens=int(tokens[3]),
        reasoning_tokens=int(tokens[4]),
        costs=costs,
    )


async def list_usage(session: AsyncSession, *, agent_session: AgentSession) -> list[AgentUsage]:
    """Вызовы моделей сессии в порядке записи: токены и стоимость каждого ответа."""

    result = await session.execute(
        select(AgentUsage)
        .where(AgentUsage.session_id == agent_session.id)
        .order_by(AgentUsage.created_at, AgentUsage.id)
    )
    return list(result.scalars().all())


async def record_usage(
    session: AsyncSession,
    *,
    agent_session: AgentSession,
    turn: AgentTurn | None,
    model: ProviderModel,
    provider_type: str,
    usage: Usage,
    purpose: str = USAGE_PURPOSE_TURN,
    served_model: str | None = None,
    subagent_session_id: uuid.UUID | None = None,
) -> AgentUsage:
    """Сохраняет токены и стоимость вызова и публикует событие использования.

    `served_model` — идентификатор модели, которую провайдер обслужил на самом деле
    (D15): он может отличаться от настроенного, если шлюз маршрутизировал диалог.
    Расход саб-агента пишется в сессию родителя со ссылкой на дочернюю сессию (D9).
    """

    if purpose not in USAGE_PURPOSES:
        raise ValidationError(f"Недопустимое назначение использования: {purpose}")
    cost = calculate_cost(model, usage)
    row = AgentUsage(
        session_id=agent_session.id,
        turn_id=turn.id if turn is not None else None,
        model_id=model.id,
        provider_type=provider_type,
        model_identifier=model.model_id,
        served_model_identifier=served_model,
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        cached_tokens=usage.cached_tokens,
        cache_creation_tokens=usage.cache_creation_tokens,
        reasoning_tokens=usage.reasoning_tokens,
        cost=cost.amount if cost is not None else None,
        currency=cost.currency if cost is not None else None,
        purpose=purpose,
        subagent_session_id=subagent_session_id,
    )
    session.add(row)
    await session.flush()
    for hook in list(_usage_hooks):
        await hook(session, agent_session, turn, row)
    await publish(
        session,
        event_type=AGENT_USAGE_RECORDED,
        payload={
            "entity_id": str(row.id),
            "session_id": str(agent_session.id),
            "turn_id": str(turn.id) if turn is not None else None,
            "model_id": str(model.id),
            "provider_type": provider_type,
            "model_identifier": model.model_id,
            "served_model_identifier": served_model,
            "input_tokens": usage.input_tokens,
            "output_tokens": usage.output_tokens,
            "cached_tokens": usage.cached_tokens,
            "cache_creation_tokens": usage.cache_creation_tokens,
            "reasoning_tokens": usage.reasoning_tokens,
            # Стоимость — точная десятичная строка: float потерял бы разряды цены.
            "cost": str(cost.amount) if cost is not None else None,
            "currency": cost.currency if cost is not None else None,
            "purpose": purpose,
        },
        idempotency_key=f"agent_usage:{row.id}:recorded",
        workspace_id=agent_session.workspace_id,
    )
    return row
