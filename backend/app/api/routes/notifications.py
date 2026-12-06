"""Заглушка маршрутов уведомлений офиса.

Маршруты `GET /notifications`, `GET /notifications/unread-count`,
`POST /notifications/{notification_id}/read` и `POST /notifications/read-all` реализует
задача 4.2 `tasks.md` change `office-core` (D13). До тех пор модуль пуст: подключение
в `app/main.py` не меняется на середине change.
"""

from __future__ import annotations

from fastapi import APIRouter

from app.api.transactions import TransactionalRoute

router = APIRouter(route_class=TransactionalRoute, tags=["office"])
