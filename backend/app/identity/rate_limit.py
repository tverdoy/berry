"""Rate limit и временная блокировка попыток входа: три независимые корзины.

Проверяются три корзины:
1. `(username, ip)` — порог `login_rate_limit_attempts` (по умолчанию 5);
2. `ip` — порог `login_ip_rate_limit_attempts` (по умолчанию 20, защита от password spraying);
3. `username` — порог `login_user_rate_limit_attempts` (по умолчанию 10, защита от перебора).

Окно выборки расширяется до `max(window, lockout)`, чтобы 15-минутная блокировка не
исчезала преждевременно по истечении 5-минутного окна подсчёта попыток.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.identity.models import LoginAttempt


@dataclass(frozen=True, slots=True)
class LockoutState:
    attempts: int
    blocked_until: datetime | None
    bucket: str | None = None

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


def _evaluate_timestamps(
    timestamps: list[datetime],
    *,
    limit: int,
    window_seconds: int,
    lockout_seconds: int,
    now: datetime,
) -> tuple[int, datetime | None]:
    """Оценивает серию неудачных попыток (по убыванию времени): полный срок `lockout`."""

    if not timestamps:
        return 0, None
    window = timedelta(seconds=window_seconds)
    lockout = timedelta(seconds=lockout_seconds)

    # Проверяем, была ли в пределах `lockout` от `now` точка с >= limit отказами за `window`.
    recent_window_count = sum(1 for ts in timestamps if ts >= now - window)
    for idx, ts in enumerate(timestamps):
        blocked_until = ts + lockout
        if blocked_until <= now:
            break
        burst_start = ts - window
        burst_count = 0
        for earlier in timestamps[idx:]:
            if earlier >= burst_start:
                burst_count += 1
            else:
                break
        if burst_count >= limit:
            return max(recent_window_count, burst_count), blocked_until
    return recent_window_count, None


async def recent_failures(
    session: AsyncSession,
    *,
    username: str,
    source: str,
    window_seconds: int,
    now: datetime | None = None,
) -> tuple[int, datetime | None]:
    """Число неудачных попыток пары `(username, source)` за окно и время последней из них."""

    moment = now or _now()
    since = moment - timedelta(seconds=window_seconds)
    rows = list(
        (
            await session.execute(
                select(LoginAttempt.attempted_at)
                .where(
                    LoginAttempt.username == username,
                    LoginAttempt.source == source,
                    LoginAttempt.succeeded.is_(False),
                    LoginAttempt.attempted_at >= since,
                )
                .order_by(LoginAttempt.attempted_at.desc())
            )
        )
        .scalars()
        .all()
    )
    if not rows:
        return 0, None
    return len(rows), rows[0]


async def _bucket_failures(
    session: AsyncSession,
    *,
    lookback_since: datetime,
    username: str | None = None,
    source: str | None = None,
) -> list[datetime]:
    stmt = (
        select(LoginAttempt.attempted_at)
        .where(
            LoginAttempt.succeeded.is_(False),
            LoginAttempt.attempted_at >= lookback_since,
        )
        .order_by(LoginAttempt.attempted_at.desc())
    )
    if username is not None:
        stmt = stmt.where(LoginAttempt.username == username)
    if source is not None:
        stmt = stmt.where(LoginAttempt.source == source)
    return list((await session.execute(stmt)).scalars().all())


async def lockout_state(
    session: AsyncSession,
    *,
    username: str,
    source: str,
    now: datetime | None = None,
    limit: int | None = None,
    window_seconds: int | None = None,
    lockout_seconds: int | None = None,
    ip_limit: int | None = None,
    user_limit: int | None = None,
) -> LockoutState:
    """Возвращает состояние блокировки по трём независимым корзинам: `(user, ip)`, `ip`, `user`."""

    settings = get_settings()
    moment = now or _now()
    pair_limit = limit if limit is not None else settings.login_rate_limit_attempts
    resolved_ip_limit = (
        ip_limit if ip_limit is not None else max(pair_limit, settings.login_ip_rate_limit_attempts)
    )
    resolved_user_limit = (
        user_limit
        if user_limit is not None
        else max(pair_limit, settings.login_user_rate_limit_attempts)
    )
    window = (
        window_seconds if window_seconds is not None else settings.login_rate_limit_window_seconds
    )
    lockout = lockout_seconds if lockout_seconds is not None else settings.login_lockout_seconds
    # Выборку делаем за `max(window, lockout) + window`, чтобы серия внутри окна,
    # начавшаяся до `now - lockout`, корректно держала блокировку весь срок `lockout`.
    lookback_since = moment - timedelta(seconds=max(window, lockout) + window)

    pair_ts = await _bucket_failures(
        session, lookback_since=lookback_since, username=username, source=source
    )
    pair_attempts, pair_until = _evaluate_timestamps(
        pair_ts, limit=pair_limit, window_seconds=window, lockout_seconds=lockout, now=moment
    )

    ip_ts = await _bucket_failures(session, lookback_since=lookback_since, source=source)
    ip_attempts, ip_until = _evaluate_timestamps(
        ip_ts, limit=resolved_ip_limit, window_seconds=window, lockout_seconds=lockout, now=moment
    )

    user_ts = await _bucket_failures(session, lookback_since=lookback_since, username=username)
    user_attempts, user_until = _evaluate_timestamps(
        user_ts,
        limit=resolved_user_limit,
        window_seconds=window,
        lockout_seconds=lockout,
        now=moment,
    )

    candidates: list[tuple[datetime, int, str]] = []
    if pair_until is not None:
        candidates.append((pair_until, pair_attempts, "pair"))
    if ip_until is not None:
        candidates.append((ip_until, ip_attempts, "ip"))
    if user_until is not None:
        candidates.append((user_until, user_attempts, "user"))
    if candidates:
        blocked_until, attempts, bucket = max(candidates, key=lambda item: item[0])
        return LockoutState(attempts=attempts, blocked_until=blocked_until, bucket=bucket)
    return LockoutState(attempts=pair_attempts, blocked_until=None)


async def cleanup_attempts(
    session: AsyncSession, *, older_than_days: int = 30, now: datetime | None = None
) -> int:
    """Удаляет старые попытки входа. Возвращает число удалённых строк."""

    cutoff = (now or _now()) - timedelta(days=older_than_days)
    result = await session.execute(delete(LoginAttempt).where(LoginAttempt.attempted_at < cutoff))
    return result.rowcount if isinstance(result, CursorResult) else 0
