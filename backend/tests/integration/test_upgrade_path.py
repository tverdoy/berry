"""Проверка пути «предыдущий релиз → текущий» (задача 7.3).

Скрипт собирает состояние предыдущего релиза, применяет миграции текущего кода,
проверяет расхождение моделей и миграций, сверяет данные и запускает полный
e2e-сценарий. Любое расхождение останавливает проверку.

База готовится на ревизии предыдущего релиза: так проверяется настоящий путь
обновления, а не повторное применение миграций к схеме текущего релиза.

Полный e2e-сценарий запускается только по требованию (--require-e2e): без флага шаг
пропускается, поэтому проверка не тянет браузерный прогон.
"""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest
from scripts.upgrade_check import (
    E2E_RUNNER,
    FIXTURE_DIR,
    STATUS_FAILED,
    STATUS_OK,
    STATUS_SKIPPED,
    VERSIONS_DIR,
    StepResult,
    compare_snapshots,
    run_alembic,
    run_upgrade_path,
)

MANIFEST = json.loads((FIXTURE_DIR / "manifest.json").read_text(encoding="utf-8"))
PREVIOUS_RELEASE_REVISION = str(MANIFEST["schema_revision"])


def _database_url() -> str:
    return os.environ["BERRY_DATABASE_URL"]


def _step(results: list[StepResult], name: str) -> StepResult:
    for result in results:
        if result.name == name:
            return result
    raise AssertionError(f"Шаг {name} не выполнен")


@pytest.fixture
def previous_release_database() -> Iterator[None]:
    """База на ревизии предыдущего релиза; после теста возвращается к текущей."""

    url = _database_url()
    head = run_alembic(("upgrade", "head"), url)
    assert head.returncode == 0, head.stderr
    downgrade = run_alembic(("downgrade", PREVIOUS_RELEASE_REVISION), url)
    assert downgrade.returncode == 0, downgrade.stderr
    yield
    upgrade = run_alembic(("upgrade", "head"), url)
    assert upgrade.returncode == 0, upgrade.stderr


async def test_upgrade_path_passes_on_the_test_database(
    previous_release_database: None,
) -> None:
    results = await run_upgrade_path(
        database_url=_database_url(),
        fixture=FIXTURE_DIR / "v0011_approvals.sql",
        versions_dir=VERSIONS_DIR,
        require_e2e=False,
    )

    assert not [result for result in results if result.failed]
    assert _step(results, "previous_state").status == STATUS_OK
    assert _step(results, "migrations").status == STATUS_OK
    assert _step(results, "upgrade").status == STATUS_OK
    assert _step(results, "alembic_check").status == STATUS_OK
    assert _step(results, "data").status == STATUS_OK
    assert _step(results, "e2e_scenario").status == STATUS_SKIPPED


async def test_upgrade_path_requires_the_full_e2e_scenario_when_asked(
    previous_release_database: None,
    tmp_path: Path,
) -> None:
    results = await run_upgrade_path(
        database_url=_database_url(),
        fixture=FIXTURE_DIR / "v0011_approvals.sql",
        versions_dir=VERSIONS_DIR,
        require_e2e=True,
        # Раннера нет: по требованию это нарушение, а не пропущенный шаг.
        e2e_runner=tmp_path / "e2e_scenario.py",
    )

    e2e = _step(results, "e2e_scenario")

    assert e2e.status == STATUS_FAILED
    assert "e2e" in e2e.detail


def test_full_e2e_scenario_runner_is_shipped() -> None:
    """Полный сценарий поставляется вместе с кодом: раннер зовёт проверка апгрейда."""

    assert E2E_RUNNER.exists()
    assert E2E_RUNNER.name == "e2e_scenario.py"


async def test_upgrade_path_runs_the_scenario_runner(
    previous_release_database: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Раннер зовётся как scripts/e2e_scenario.py, его код возврата решает исход."""

    calls: list[tuple[str, str]] = []

    def fake_run_scenario(runner: Path, database_url: str) -> subprocess.CompletedProcess[str]:
        calls.append((runner.name, database_url))
        return subprocess.CompletedProcess(
            args=[runner.name],
            returncode=0,
            stdout="Полный сценарий пройден",
            stderr="",
        )

    monkeypatch.setattr("scripts.upgrade_check._run_scenario", fake_run_scenario)

    results = await run_upgrade_path(
        database_url=_database_url(),
        fixture=FIXTURE_DIR / "v0011_approvals.sql",
        versions_dir=VERSIONS_DIR,
        require_e2e=True,
    )

    e2e = _step(results, "e2e_scenario")

    assert e2e.status == STATUS_OK
    assert calls == [("e2e_scenario.py", _database_url())]


async def test_upgrade_path_fails_when_the_scenario_runner_fails(
    previous_release_database: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Падение сценария останавливает проверку апгрейда."""

    def fake_run_scenario(runner: Path, database_url: str) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=[runner.name],
            returncode=3,
            stdout="ПОЛНЫЙ СЦЕНАРИЙ НЕ ПРОЙДЕН: код 3",
            stderr="",
        )

    monkeypatch.setattr("scripts.upgrade_check._run_scenario", fake_run_scenario)

    results = await run_upgrade_path(
        database_url=_database_url(),
        fixture=FIXTURE_DIR / "v0011_approvals.sql",
        versions_dir=VERSIONS_DIR,
        require_e2e=True,
    )

    e2e = _step(results, "e2e_scenario")

    assert e2e.status == STATUS_FAILED
    assert "3" in e2e.detail


async def test_upgrade_path_reports_fixture_revision_mismatch(tmp_path: Path) -> None:
    manifest = json.loads((FIXTURE_DIR / "manifest.json").read_text(encoding="utf-8"))
    manifest["schema_revision"] = "0001_foundation"
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    fixture = tmp_path / "v0011_approvals.sql"
    fixture.write_text(
        (FIXTURE_DIR / "v0011_approvals.sql").read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    results = await run_upgrade_path(
        database_url=_database_url(),
        fixture=fixture,
        versions_dir=VERSIONS_DIR,
        require_e2e=False,
    )

    state = _step(results, "previous_state")

    assert state.status == STATUS_FAILED
    assert "0001_foundation" in state.detail


def test_data_comparison_reports_lost_rows() -> None:
    before = {"events": {"count": 10, "checksum": "abc"}}
    after = {"events": {"count": 9, "checksum": "def"}}

    divergences = compare_snapshots(before, after)

    assert len(divergences) == 2
    assert any("строк было 10, стало 9" in item for item in divergences)
    assert any("контрольная сумма" in item for item in divergences)


def test_data_comparison_is_silent_for_equal_snapshots() -> None:
    snapshot: dict[str, dict[str, object]] = {"events": {"count": 10, "checksum": "abc"}}

    assert compare_snapshots(snapshot, dict(snapshot)) == []
