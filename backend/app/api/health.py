"""Health и readiness: живость процесса и готовность к приёму трафика."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.transactions import TransactionalRoute
from app.core.db import get_db_session
from app.core.migrations import get_current_revision, get_expected_head

router = APIRouter(
    route_class=TransactionalRoute,
    tags=["health"],
)


@router.get("/health/live")
async def liveness() -> dict[str, str]:
    """Проверка живости: процесс жив и способен отвечать."""

    return {"status": "ok"}


@router.get("/health/ready")
async def readiness(
    response: Response,
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Проверка готовности: БД доступна и схема соответствует требуемой версии."""

    checks: dict[str, str] = {"database": "ok", "migrations": "ok"}
    try:
        await session.execute(text("SELECT 1"))
    except Exception as exc:  # БД недоступна — readiness неуспешен, liveness остаётся успешной
        checks["database"] = f"unavailable: {type(exc).__name__}"
        checks["migrations"] = "skipped"
        response.status_code = 503
        return {"status": "not_ready", "checks": checks}

    expected = get_expected_head()
    current = await get_current_revision(session)
    if expected is not None and current != expected:
        checks["migrations"] = f"outdated: current={current}, expected={expected}"
        response.status_code = 503
        return {"status": "not_ready", "checks": checks}

    return {"status": "ready", "checks": checks, "revision": current}
