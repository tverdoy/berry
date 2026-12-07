"""Слой движка workflow Phase 5: планы, версии, прогоны, попытки нод и бюджет.

Импорт пакета регистрирует типы событий журнала и подключает таблицы движка к
метаданным SQLAlchemy: без этого alembic check не видел бы новых таблиц (D1, D14).
Таблицы офиса импортируются вместе с таблицами движка: планы, прогоны и попытки
ссылаются на задачи и шаги офиса.
"""

from app.office import models as office_models
from app.workflow import models
from app.workflow.events import register_workflow_events

register_workflow_events()

__all__ = ["models", "office_models", "register_workflow_events"]
