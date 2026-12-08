"""Таблица переменных окружения в docs/DEVELOPMENT.md не расходится с Settings."""

from __future__ import annotations

import re
from pathlib import Path

from app.core.config import Settings

DOC = Path(__file__).resolve().parents[3] / "docs" / "DEVELOPMENT.md"

# Переменные, которые читает не Settings, а тестовый раннер, eval-набор, фронтенд
# или Docker Compose.
EXTERNAL_VARIABLES = frozenset(
    {
        "BERRY_DOCKER_GID",
        "BERRY_TEST_DATABASE_URL",
        "BERRY_E2E_FAKE_PROVIDER_URL",
        "BERRY_E2E_FRONTEND_PORT",
        "BERRY_EVAL_BASE_URL",
        "BERRY_EVAL_API_KEY",
        "BERRY_EVAL_MODEL",
        "BERRY_EVAL_PROVIDER_TYPE",
        "BERRY_EVAL_FALLBACK_MODEL",
    }
)

_VARIABLE = re.compile(r"`(BERRY_[A-Z0-9_]+)`")


def documented_variables() -> set[str]:
    return set(_VARIABLE.findall(DOC.read_text(encoding="utf-8")))


def test_every_documented_variable_is_read_by_settings() -> None:
    fields = {f"BERRY_{name.upper()}" for name in Settings.model_fields}
    documented = documented_variables()

    assert documented, "в docs/DEVELOPMENT.md не найдено ни одной переменной BERRY_*"
    missing = documented - fields - EXTERNAL_VARIABLES
    assert not missing, f"Задокументированы, но не читаются Settings: {sorted(missing)}"
