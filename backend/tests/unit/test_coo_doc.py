"""Документ docs/COO.md описывает метрики, окна, перцентили и совпадает с расчётом."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
from app.coo.contracts import METRIC_KEYS, WAIT_KINDS
from app.coo.metrics import COST_SOURCE_AGENT_USAGE, COST_SOURCE_RUN, percentile

COO_DOC = Path(__file__).resolve().parents[3] / "docs" / "COO.md"


def _text() -> str:
    return COO_DOC.read_text(encoding="utf-8")


def _example() -> dict[str, Any]:
    blocks = re.findall(r"```json\n(.*?)```", _text(), flags=re.DOTALL)
    assert blocks, "docs/COO.md должен содержать пример расчёта в блоке json"
    example: dict[str, Any] = json.loads(blocks[0])
    return example


def test_doc_lists_every_metric_and_wait_kind() -> None:
    text = _text()

    for metric_key in METRIC_KEYS:
        assert f"`{metric_key}`" in text, metric_key
    for wait_kind in WAIT_KINDS:
        assert f"`{wait_kind}`" in text, wait_kind


def test_doc_describes_windows_freshness_and_cost_sources() -> None:
    text = _text()

    for word in ("consistency", "lag_events", "base_seq", "p50", "p90", "days"):
        assert f"`{word}`" in text, word
    assert f"`{COST_SOURCE_RUN}`" in text
    assert f"`{COST_SOURCE_AGENT_USAGE}`" in text
    assert "закрыт" in text.lower()


def test_doc_example_matches_percentile_calculation() -> None:
    example = _example()
    histogram = {"bounds": example["bounds"], "counts": example["counts"]}

    assert sum(example["counts"]) == 3
    assert percentile(histogram, 0.5) == pytest.approx(example["p50"])
    assert percentile(histogram, 0.9) == pytest.approx(example["p90"])
