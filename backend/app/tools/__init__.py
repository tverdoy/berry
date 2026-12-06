"""Слой тулзов Phase 3: контракты, таблицы состояния и типы событий.

Импорт пакета регистрирует типы событий журнала и подключает таблицы Phase 3 к
метаданным SQLAlchemy: без этого `alembic check` не видел бы новых таблиц (D10).
"""

from app.tools import models
from app.tools.events import register_tool_events

register_tool_events()

__all__ = ["models", "register_tool_events"]
