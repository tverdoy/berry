"""Rate limit и временная блокировка попыток входа по username и источнику."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, func, select
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.identity.models import LoginAttempt


@dataclass(frozen=True, slots=True)
class LockoutState:
    attempts: int
    blocked_until: datetime | None

    @property
    def is_blocked(self) -> bool:
        return self.blocked_until is not None


def _now() -> datetime:
    return datetime.now(UTC)


async def record_attempt(
    session: AsyncSession, *, username: str, source: str, succeeded: bool
) -> LoginAttempt:
    attempt = LoginAttempt(username=username, source=source, succeeded=succeeded)
    session.add(attempt)
    await session.flush()
    return attempt


async def recent_failures(
    session: AsyncSession,
    *,
    username: str,
    source: str,
    window_seconds: int,
    now: datetime | None = None,
) -> tuple[int, datetime | None]:
    """Число неудачных попыток за окно и время последней из них."""

    moment = now or _now()
    since = moment - timedelta(seconds=window_seconds)
    result = await session.execute(
        select(func.count(), func.max(LoginAttempt.attempted_at)).where(
            LoginAttempt.username == username,
            LoginAttempt.source == source,
            LoginAttempt.succeeded.is_(False),
            LoginAttempt.attempted_at >= since,
        )
    )
    row = result.one()
    count = int(row[0] or 0)
    last = row[1]
    return count, (last if isinstance(last, datetime) else None)


async def lockout_state(
    session: AsyncSession,
    *,
    username: str,
    source: str,
    now: datetime | None = None,
    limit: int | None = None,
    window_seconds: int | None = None,
    lockout_seconds: int | None = None,
) -> LockoutState:
    """Возвращает состояние блокировки: превышен ли лимит и до какого момента."""

    settings = get_settings()
    moment = now or _now()
    attempts_limit = limit if limit is not None else settings.login_rate_limit_attempts
    window = (
        window_seconds if window_seconds is not None else settings.login_rate_limit_window_seconds
    )
    lockout = lockout_seconds if lockout_seconds is not None else settings.login_lockout_seconds

    count, last_failure = await recent_failures(
        session, username=username, source=source, window_seconds=window, now=moment
    )
    if count < attempts_limit or last_failure is None:
        return LockoutState(attempts=count, blocked_until=None)
    blocked_until = last_failure + timedelta(seconds=lockout)
    if blocked_until <= moment:
        return LockoutState(attempts=count, blocked_until=None)
    return LockoutState(attempts=count, blocked_until=blocked_until)


async def cleanup_attempts(
    session: AsyncSession, *, older_than_days: int = 30, now: datetime | None = None
) -> int:
    """Удаляет старые попытки входа. Возвращает число удалённых строк."""

    cutoff = (now or _now()) - timedelta(days=older_than_days)
    result = await session.execute(delete(LoginAttempt).where(LoginAttempt.attempted_at < cutoff))
    return result.rowcount if isinstance(result, CursorResult) else 0
