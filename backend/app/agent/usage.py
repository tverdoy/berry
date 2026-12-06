"""Учёт использования моделей: токены, кэшированные токены и стоимость по ценам модели.

Стоимость считается по ценам модели за миллион токенов; без цен входа и выхода стоимость
не сохраняется, а токены сохраняются всегда. Событие `agent.usage_recorded` публикуется в
той же транзакции, что и запись `agent_usage` (D3, D10).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select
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


@dataclass(frozen=True, slots=True)
class Cost:
    """Стоимость вызова: сумма в валюте модели."""

    amount: Decimal
    currency: str


def calculate_cost(model: ProviderModel, usage: Usage) -> Cost | None:
    """Стоимость вызова по ценам модели; без цен входа и выхода стоимости нет.

    `usage.input_tokens` включает кэшированные токены: они тарифицируются по цене кэша,
    а если она не задана — по цене входа. Так входные токены не считаются дважды.
    """

    if model.input_price_per_million is None or model.output_price_per_million is None:
        return None
    cached_price = model.cached_price_per_million
    if cached_price is None:
        cached_price = model.input_price_per_million
    cached = min(usage.cached_tokens, usage.input_tokens)
    fresh = usage.input_tokens - cached
    total = (
        Decimal(fresh) * model.input_price_per_million
        + Decimal(cached) * cached_price
        + Decimal(usage.output_tokens) * model.output_price_per_million
    ) / TOKENS_PER_PRICE_UNIT
    return Cost(
        amount=total.quantize(COST_QUANTUM, rounding=ROUND_HALF_UP),
        currency=model.currency,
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
        cost=cost.amount if cost is not None else None,
        currency=cost.currency if cost is not None else None,
        purpose=purpose,
        subagent_session_id=subagent_session_id,
    )
    session.add(row)
    await session.flush()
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
            # Стоимость — точная десятичная строка: float потерял бы разряды цены.
            "cost": str(cost.amount) if cost is not None else None,
            "currency": cost.currency if cost is not None else None,
            "purpose": purpose,
        },
        idempotency_key=f"agent_usage:{row.id}:recorded",
        workspace_id=agent_session.workspace_id,
    )
    return row
