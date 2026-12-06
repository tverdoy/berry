"""Заглушка маршрутов вопросов офиса.

Маршруты `GET /projects/{project_id}/questions` и `POST /questions/{question_id}/answer`
реализует задача 6.2 `tasks.md` change `office-core` (D13). До тех пор модуль пуст:
подключение в `app/main.py` не меняется на середине change.
"""

from __future__ import annotations

from fastapi import APIRouter

from app.api.transactions import TransactionalRoute

router = APIRouter(route_class=TransactionalRoute, tags=["office"])
