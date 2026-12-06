"""Заглушка маршрутов каталога ролей офиса.

Маршрут `GET /projects/{project_id}/roles` и назначение модели на роль
(`GET` и `PUT /projects/{project_id}/roles/{role_key}/assignment`) появляются вместе
с каталогом ролей и назначением в группе 2 `tasks.md` change `office-core` (D2, D8, D13).
До тех пор модуль пуст: подключение в `app/main.py` не меняется на середине change.
"""

from __future__ import annotations

from fastapi import APIRouter

from app.api.transactions import TransactionalRoute

router = APIRouter(route_class=TransactionalRoute, tags=["office"])
