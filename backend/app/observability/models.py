"""ORM-модели слоя наблюдаемости и эксплуатации: учёт прогонов бэкапа и проверок восстановления."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import CheckConstraint, DateTime, Float, Index, String, Text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base


def _utcnow() -> datetime:
    return datetime.now(UTC)


class OpsBackupRun(Base):
    """Запись о выполнении бэкапа или проверки восстановления в БД (вместо 0600 state.json)."""

    __tablename__ = "ops_backup_runs"
    __table_args__ = (
        CheckConstraint("kind IN ('backup', 'restore_check')", name="ops_backup_runs_kind"),
        CheckConstraint("status IN ('succeeded', 'failed')", name="ops_backup_runs_status"),
        Index("ix_ops_backup_runs_kind_finished", "kind", "finished_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )
    finished_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )
    duration_seconds: Mapped[float] = mapped_column(
        Float, nullable=False, default=0.0, server_default="0"
    )
    manifest_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)
