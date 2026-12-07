"""Состояние бэкапа между процессами: файл, слияние полей и метрики экспортера (D13)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from app.core.config import Settings
from app.observability import metrics
from app.observability.backup_state import (
    BackupState,
    bump_restore_check_failures,
    read_state,
    write_state,
)


def _value(text: str, name: str) -> float:
    for line in text.splitlines():
        if line.startswith(name + " "):
            return float(line.split(" ", 1)[1])
    raise AssertionError(f"метрика {name} не найдена")


def test_missing_file_is_zero_state(tmp_path: Path) -> None:
    assert read_state(tmp_path / "absent.json") == BackupState()


def test_corrupt_file_is_zero_state(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    path.write_text("{не json", encoding="utf-8")

    assert read_state(path) == BackupState()


def test_non_object_file_is_zero_state(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    path.write_text("[1, 2, 3]", encoding="utf-8")

    assert read_state(path) == BackupState()


def test_write_merges_fields(tmp_path: Path) -> None:
    path = tmp_path / "state.json"

    write_state(path, last_success_timestamp=100.0, last_duration_seconds=5.5)
    write_state(path, restore_check_last_success_timestamp=200.0)
    state = read_state(path)

    assert state.last_success_timestamp == 100.0
    assert state.last_duration_seconds == 5.5
    assert state.restore_check_last_success_timestamp == 200.0
    assert state.restore_check_failures == 0


def test_bump_counts_restore_check_failures(tmp_path: Path) -> None:
    path = tmp_path / "state.json"

    assert bump_restore_check_failures(path) == 1
    assert bump_restore_check_failures(path) == 2
    assert read_state(path).restore_check_failures == 2


def test_state_file_carries_only_numbers(tmp_path: Path) -> None:
    path = tmp_path / "state.json"

    write_state(path, last_success_timestamp=1.0)
    raw = json.loads(path.read_text(encoding="utf-8"))

    assert raw["version"] == 1
    assert set(raw) == {
        "version",
        "last_success_timestamp",
        "last_duration_seconds",
        "restore_check_failures",
        "restore_check_last_success_timestamp",
    }


def test_exporter_reflects_state_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "state.json"
    write_state(
        path,
        last_success_timestamp=1700000000.0,
        last_duration_seconds=7.5,
        restore_check_failures=3,
        restore_check_last_success_timestamp=1700000100.0,
    )
    monkeypatch.setattr(metrics, "get_settings", lambda: Settings(backup_state_path=str(path)))

    text = metrics.render_metrics()[0].decode("utf-8")

    assert _value(text, "backup_last_success_timestamp_seconds") == 1700000000.0
    assert _value(text, "backup_last_duration_seconds") == 7.5
    assert _value(text, "restore_check_failures_total") == 3.0
    assert _value(text, "restore_check_last_success_timestamp_seconds") == 1700000100.0


def test_exporter_keeps_process_metrics_without_state_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(metrics, "get_settings", lambda: Settings(backup_state_path=None))
    metrics.record_backup_success(duration=2.0, timestamp=1700000200.0)

    text = metrics.render_metrics()[0].decode("utf-8")

    assert _value(text, "backup_last_success_timestamp_seconds") == 1700000200.0
    assert _value(text, "backup_last_duration_seconds") == 2.0


def test_procedure_writes_state_for_the_exporter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Процедура бэкапа и проверки восстановления пишет состояние в файл."""

    from scripts import backup_restore

    path = tmp_path / "state.json"
    monkeypatch.setattr(
        backup_restore, "get_settings", lambda: Settings(backup_state_path=str(path))
    )

    backup_restore.record_backup_state(duration=3.5, timestamp=1700000300.0)
    backup_restore.record_restore_check_state(success=False, timestamp=1700000400.0)
    state = read_state(path)

    assert state.last_success_timestamp == 1700000300.0
    assert state.last_duration_seconds == 3.5
    assert state.restore_check_failures == 1
    assert state.restore_check_last_success_timestamp == 0.0

    backup_restore.record_restore_check_state(success=True, timestamp=1700000500.0)

    assert read_state(path).restore_check_last_success_timestamp == 1700000500.0


def test_procedure_without_setting_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Без BERRY_BACKUP_STATE_PATH процедура не создаёт файла состояния."""

    from scripts import backup_restore

    monkeypatch.setattr(backup_restore, "get_settings", lambda: Settings(backup_state_path=None))

    backup_restore.record_backup_state(duration=1.0, timestamp=1700000600.0)
    backup_restore.record_restore_check_state(success=False, timestamp=1700000700.0)

    assert list(tmp_path.iterdir()) == []
