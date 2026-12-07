"""Состояние бэкапа между процессами: процедура пишет файл, экспортер читает (D13).

Бэкап и проверка восстановления выполняются отдельным процессом (CLI), поэтому метрики,
выставленные внутри процедуры, в экспортере API и воркера не видны: без общего состояния
алерты `BackupStale` и `RestoreCheckFailed` не срабатывают никогда. Процедура пишет
состояние в файл `BERRY_BACKUP_STATE_PATH`, а экспортер читает его перед отдачей метрик.

Файл не содержит секретов: только время последнего успешного бэкапа, длительность операции,
число отказов проверки восстановления и время последней успешной проверки.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.core.logging import get_logger

log = get_logger(__name__)

# Версия формата файла: читатель понимает только эту версию и молча игнорирует остальные.
STATE_VERSION = 1

# Права файла состояния: чтение и запись только владельцу.
FILE_MODE = 0o600


@dataclass(frozen=True, slots=True)
class BackupState:
    """Свежесть бэкапа, длительность операции и отказы проверки восстановления."""

    last_success_timestamp: float = 0.0
    last_duration_seconds: float = 0.0
    restore_check_failures: int = 0
    restore_check_last_success_timestamp: float = 0.0


def _number(raw: Mapping[str, Any], key: str) -> float:
    """Число из файла состояния; мусор и отсутствие поля считаются нулём."""

    value = raw.get(key, 0)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    return float(value)


def read_state(path: Path) -> BackupState:
    """Состояние из файла; отсутствующий или повреждённый файл — нулевое состояние."""

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return BackupState()
    if not isinstance(raw, Mapping):
        return BackupState()
    return BackupState(
        last_success_timestamp=_number(raw, "last_success_timestamp"),
        last_duration_seconds=_number(raw, "last_duration_seconds"),
        restore_check_failures=int(_number(raw, "restore_check_failures")),
        restore_check_last_success_timestamp=_number(raw, "restore_check_last_success_timestamp"),
    )


def write_state(path: Path, **updates: float | int) -> BackupState:
    """Обновляет поля состояния в файле: остальные поля сохраняются, запись атомарна.

    Ошибка записи не прерывает процедуру: бэкап уже сделан, а состояние — вспомогательное.
    """

    current = read_state(path)
    merged = BackupState(
        last_success_timestamp=float(
            updates.get("last_success_timestamp", current.last_success_timestamp)
        ),
        last_duration_seconds=float(
            updates.get("last_duration_seconds", current.last_duration_seconds)
        ),
        restore_check_failures=int(
            updates.get("restore_check_failures", current.restore_check_failures)
        ),
        restore_check_last_success_timestamp=float(
            updates.get(
                "restore_check_last_success_timestamp",
                current.restore_check_last_success_timestamp,
            )
        ),
    )
    payload = {
        "version": STATE_VERSION,
        "last_success_timestamp": merged.last_success_timestamp,
        "last_duration_seconds": merged.last_duration_seconds,
        "restore_check_failures": merged.restore_check_failures,
        "restore_check_last_success_timestamp": merged.restore_check_last_success_timestamp,
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle_fd, temporary = tempfile.mkstemp(
            dir=str(path.parent), prefix=".backup-state-", suffix=".json"
        )
        with os.fdopen(handle_fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False)
        os.replace(temporary, path)
        os.chmod(path, FILE_MODE)
    except OSError as exc:
        log.warning("backup.state_write_failed", error=str(exc))
        return current
    return merged


def bump_restore_check_failures(path: Path) -> int:
    """Увеличивает счётчик отказов проверки восстановления в файле и возвращает его."""

    state = read_state(path)
    updated = write_state(path, restore_check_failures=state.restore_check_failures + 1)
    return updated.restore_check_failures
