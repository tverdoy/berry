"""Health и readiness: живость процесса и готовность к приёму трафика.

Роутер намеренно не использует `TransactionalRoute`: при недоступности БД
`/health/ready` должен гарантированно вернуть честный статус 503 без 500-ошибки
на уровне middleware/зависимостей.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Response
from sqlalchemy import text

from app.core.db import get_session_factory
from app.core.migrations import get_current_revision, get_expected_head
from app.observability.metrics import record_migrations_pending

router = APIRouter(tags=["health"])


@router.get("/health/live")
async def liveness() -> dict[str, str]:
    """Проверка живости: процесс жив и способен отвечать."""

    return {"status": "ok"}


@router.get("/health/ready")
async def readiness(response: Response) -> dict[str, Any]:
    """Проверка готовности: БД доступна, схема соответствует head, метрика обновлена."""

    checks: dict[str, str] = {"database": "ok", "migrations": "ok"}
    expected = get_expected_head()
    try:
        factory = get_session_factory()
        async with factory() as session:
            await session.execute(text("SELECT 1"))
            current = await get_current_revision(session)
    except Exception as exc:
        checks["database"] = f"unavailable: {type(exc).__name__}"
        checks["migrations"] = "skipped"
        response.status_code = 503
        return {"status": "not_ready", "checks": checks}

    if expected is not None and current != expected:
        record_migrations_pending(1)
        checks["migrations"] = f"outdated: current={current}, expected={expected}"
        response.status_code = 503
        return {"status": "not_ready", "checks": checks}

    record_migrations_pending(0)
    return {"status": "ready", "checks": checks, "revision": current}
