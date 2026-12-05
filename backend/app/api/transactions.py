"""Граница транзакции запроса: коммит до отправки ответа клиенту."""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from typing import Any

from fastapi import Request, Response
from fastapi.routing import APIRoute

from app.core.db import current_request_session


class TransactionalRoute(APIRoute):
    """Маршрут, который коммитит транзакцию запроса до отправки ответа.

    Зависимость `get_db_session` коммитит в teardown, а FastAPI закрывает стек зависимостей
    уже после отправки ответа. Клиент, который сразу после записи читает результат на другом
    соединении (вход -> список workspaces, выпуск приглашения -> регистрация), успевал
    получить 401 или 404. Коммит здесь делает запись видимой до того, как клиент увидит
    ответ, а ошибка коммита превращается в 500 вместо тихой потери данных после ответа 2xx.
    """

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        original = super().get_route_handler()

        async def handler(request: Request) -> Response:
            response = await original(request)
            session = current_request_session()
            if session is not None:
                await session.commit()
            return response

        return handler
