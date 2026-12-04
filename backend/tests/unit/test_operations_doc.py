"""Эндпоинты, упомянутые в docs/OPERATIONS.md, существуют в приложении."""

from __future__ import annotations

import re
from pathlib import Path

from app.main import app

OPERATIONS_DOC = Path(__file__).resolve().parents[3] / "docs" / "OPERATIONS.md"
ENDPOINT_PATTERN = re.compile(r"`(/(?:api|health|metrics)[^`\s?]*)")


def _known_paths() -> set[str]:
    """Пути приложения: схема OpenAPI плюс маршруты верхнего уровня (например, /metrics)."""

    paths = {getattr(route, "path", "") for route in app.routes}
    paths.update(app.openapi().get("paths", {}))
    return paths


def test_documented_endpoints_exist() -> None:
    text = OPERATIONS_DOC.read_text(encoding="utf-8")
    documented = set(ENDPOINT_PATTERN.findall(text))
    assert documented

    routes = _known_paths()
    for path in documented:
        normalized = re.sub(r"<([^>]+)>", r"{\1}", path)
        assert normalized in routes, path
