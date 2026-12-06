"""Офисный слой Phase 4: задачи, роли, handoff, шаги, вопросы, подтверждения, артефакты.

Импорт пакета регистрирует типы событий журнала и подключает таблицы офиса к
метаданным SQLAlchemy: без этого alembic check не видел бы новых таблиц (D11).
"""

from app.office import models
from app.office.events import register_office_events

register_office_events()

__all__ = ["models", "register_office_events"]
