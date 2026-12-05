"""Eval-набор рантайма агента: инварианты на фиктивном провайдере и на реальном API.

Настройки окружения задаются здесь, до первого вызова `get_settings()`: фиктивный
провайдер работает на приватном адресе, а ключи провайдеров шифруются мастер-ключом.
"""

from __future__ import annotations

import os

os.environ.setdefault("BERRY_ENVIRONMENT", "test")
os.environ.setdefault("BERRY_LOG_LEVEL", "WARNING")
os.environ.setdefault("BERRY_OTEL_ENABLED", "false")
os.environ.setdefault("BERRY_AGENT_ALLOW_PRIVATE_PROVIDER_URLS", "true")
