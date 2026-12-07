"""Релизный чеклист: у каждого критерия есть машинная проверка, а задания CI существуют.

Документ `docs/RELEASE.md` сопоставляет критерии готовности из `docs/ROADMAP.md` с
проверками, которые их доказывают. Ссылка на проверку — путь к тесту backend
(`tests/...py` или `tests/...py::test_name`) либо к браузерному сценарию
(`frontend/e2e/....spec.ts`); ссылка на задание CI — `ci:имя-задания`, и такое задание
должно существовать в `.github/workflows/`.
"""

from __future__ import annotations

import re
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[3]
BACKEND_DIR = REPOSITORY_ROOT / "backend"
RELEASE_DOC = REPOSITORY_ROOT / "docs" / "RELEASE.md"
ROADMAP_DOC = REPOSITORY_ROOT / "docs" / "ROADMAP.md"
WORKFLOWS_DIR = REPOSITORY_ROOT / ".github" / "workflows"

CHECK_PATTERN = re.compile(r"`(tests/[\w/]+\.py)(?:::([\w]+))?`")
FRONTEND_CHECK_PATTERN = re.compile(r"`(frontend/[\w/.\-]+\.ts)`")
CI_JOB_PATTERN = re.compile(r"`ci:([a-z0-9-]+)`")
JOB_KEY_PATTERN = re.compile(r"^  ([A-Za-z0-9_-]+):\s*$")


def _release_text() -> str:
    """Текст релизного чеклиста."""

    return RELEASE_DOC.read_text(encoding="utf-8")


def _roadmap_criteria() -> list[str]:
    """Критерии ready to release из ROADMAP: пункты раздела."""

    text = ROADMAP_DOC.read_text(encoding="utf-8")
    section = text.split("## Критерии ready to release", 1)[1].split("\n## ", 1)[0]
    return [
        line.removeprefix("- ").rstrip(".").strip()
        for line in section.splitlines()
        if line.startswith("- ")
    ]


def _phase_eight_criterion() -> str:
    """Критерий готовности Phase 8 из таблицы фаз ROADMAP."""

    text = ROADMAP_DOC.read_text(encoding="utf-8")
    for line in text.splitlines():
        if line.startswith("| 8 |"):
            cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
            return cells[-1]
    raise AssertionError("в docs/ROADMAP.md нет строки Phase 8")


def _criteria_rows(text: str) -> list[str]:
    """Строки таблиц чеклиста: начинаются с номера критерия."""

    return [line for line in text.splitlines() if line.startswith("| ") and line[2:3].isdigit()]


def _ci_jobs() -> set[str]:
    """Имена заданий CI из workflow: ключи блока jobs."""

    jobs: set[str] = set()
    for workflow in sorted(WORKFLOWS_DIR.glob("*.y*ml")):
        inside = False
        for line in workflow.read_text(encoding="utf-8").splitlines():
            if line.startswith("jobs:"):
                inside = True
                continue
            if not inside:
                continue
            if not line.strip():
                continue
            if not line.startswith("  "):
                break
            match = JOB_KEY_PATTERN.match(line)
            if match:
                jobs.add(match.group(1))
    return jobs


def test_release_doc_exists() -> None:
    """Релизный чеклист существует и не пуст."""

    assert RELEASE_DOC.exists()
    assert len(_release_text().splitlines()) > 10


def test_every_roadmap_criterion_is_in_release_checklist() -> None:
    """Каждый критерий ready to release из ROADMAP есть в релизном чеклисте."""

    release = _release_text().lower()

    for criterion in _roadmap_criteria():
        assert criterion.lower() in release, criterion


def test_phase_eight_criterion_is_in_release_checklist() -> None:
    """Критерий готовности Phase 8 из ROADMAP есть в релизном чеклисте."""

    assert _phase_eight_criterion().lower() in _release_text().lower()


def test_every_criterion_has_machine_check_and_ci_job() -> None:
    """У каждого критерия есть ссылка на проверку и на задание CI."""

    rows = _criteria_rows(_release_text())

    assert len(rows) >= len(_roadmap_criteria())
    for row in rows:
        assert CHECK_PATTERN.search(row) or FRONTEND_CHECK_PATTERN.search(row), row
        assert CI_JOB_PATTERN.search(row), row
        cells = [cell.strip() for cell in row.strip().strip("|").split("|")]
        assert cells[-1], row


def test_referenced_checks_exist() -> None:
    """Названные в чеклисте тесты и браузерные сценарии существуют."""

    text = _release_text()

    for path, name in CHECK_PATTERN.findall(text):
        file = BACKEND_DIR / path
        assert file.exists(), path
        if name:
            assert f"def {name}(" in file.read_text(encoding="utf-8"), (path, name)
    for path in FRONTEND_CHECK_PATTERN.findall(text):
        assert (REPOSITORY_ROOT / path).exists(), path


def test_referenced_ci_jobs_exist() -> None:
    """Каждое упомянутое в чеклисте задание CI есть в workflow."""

    jobs = _ci_jobs()

    assert jobs
    for job in CI_JOB_PATTERN.findall(_release_text()):
        assert job in jobs, job
