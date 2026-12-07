"""Слой COO Phase 7: метрики офиса, находки и предложения улучшения.

Импорт пакета регистрирует типы событий журнала и подключает таблицы слоя к метаданным
SQLAlchemy: без этого alembic check не видел бы новых таблиц (D1).
"""

from app.coo import models
from app.coo.events import register_coo_events

register_coo_events()

__all__ = ["models", "register_coo_events"]
