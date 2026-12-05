"""Учёт стоимости вызова: цены модели, кэшированные токены и отсутствие цен."""

from __future__ import annotations

from decimal import Decimal

from app.agent.adapters import Usage
from app.agent.models import ProviderModel
from app.agent.usage import calculate_cost


def _model(
    *,
    input_price: str | None = None,
    output_price: str | None = None,
    cached_price: str | None = None,
) -> ProviderModel:
    return ProviderModel(
        model_id="gpt-4o-mini",
        display_name="GPT",
        context_window=1000,
        max_output_tokens=100,
        input_price_per_million=Decimal(input_price) if input_price else None,
        output_price_per_million=Decimal(output_price) if output_price else None,
        cached_price_per_million=Decimal(cached_price) if cached_price else None,
        currency="USD",
    )


def test_cost_uses_input_output_and_cached_prices() -> None:
    cost = calculate_cost(
        _model(input_price="3", output_price="15", cached_price="0.3"),
        Usage(input_tokens=1000, output_tokens=500, cached_tokens=200),
    )

    assert cost is not None
    # 800 обычных входных по 3, 200 кэшированных по 0.3 и 500 выходных по 15 за миллион.
    assert cost.amount == Decimal("0.00996")
    assert cost.currency == "USD"


def test_cost_without_prices_is_none() -> None:
    cost = calculate_cost(_model(), Usage(input_tokens=1000, output_tokens=500, cached_tokens=0))

    assert cost is None


def test_cost_requires_both_input_and_output_prices() -> None:
    assert calculate_cost(_model(input_price="3"), Usage(input_tokens=10, output_tokens=1)) is None
    assert (
        calculate_cost(_model(output_price="15"), Usage(input_tokens=10, output_tokens=1)) is None
    )


def test_cached_tokens_use_input_price_when_cache_price_missing() -> None:
    cost = calculate_cost(
        _model(input_price="3", output_price="15"),
        Usage(input_tokens=1000, output_tokens=500, cached_tokens=200),
    )

    assert cost is not None
    # Кэшированные токены тарифицируются по цене входа: 1000 * 3 + 500 * 15.
    assert cost.amount == Decimal("0.0105")


def test_cached_tokens_never_exceed_input() -> None:
    cost = calculate_cost(
        _model(input_price="3", output_price="15", cached_price="0.3"),
        Usage(input_tokens=100, output_tokens=0, cached_tokens=500),
    )

    assert cost is not None
    assert cost.amount == Decimal("0.00003")


def test_cost_is_rounded_half_up_to_six_decimals() -> None:
    cost = calculate_cost(
        _model(input_price="0.5", output_price="0"),
        Usage(input_tokens=1, output_tokens=0),
    )

    assert cost is not None
    assert cost.amount == Decimal("0.000001")
