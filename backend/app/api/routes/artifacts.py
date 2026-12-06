"""Заглушка маршрутов артефактов офиса.

Маршруты `GET /tasks/{task_id}/artifacts` и `GET /artifacts/{artifact_id}` реализует
задача 7.3 `tasks.md` change `office-core` (D13). До тех пор модуль пуст: подключение
в `app/main.py` не меняется на середине change.
"""

from __future__ import annotations

from fastapi import APIRouter

from app.api.transactions import TransactionalRoute

router = APIRouter(route_class=TransactionalRoute, tags=["office"])
