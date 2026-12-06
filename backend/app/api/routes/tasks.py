"""Заглушка маршрутов задач и шагов офиса.

Маршруты `GET` и `POST /projects/{project_id}/tasks`, `GET /tasks/{task_id}`,
`POST /tasks/{task_id}/comments`, `POST /tasks/{task_id}/cancel` и
`POST /tasks/{task_id}/steps` реализует задача 3.5 `tasks.md` change `office-core` (D13).
До тех пор модуль пуст: подключение в `app/main.py` не меняется на середине change.
"""

from __future__ import annotations

from fastapi import APIRouter

from app.api.transactions import TransactionalRoute

router = APIRouter(route_class=TransactionalRoute, tags=["office"])
