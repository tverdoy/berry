"""Рабочая память синхронизирована с фактическим состоянием репозитория (задача 11.4)."""

from __future__ import annotations

import re
from pathlib import Path

from app.core.config import Settings

REPOSITORY_ROOT = Path(__file__).resolve().parents[3]
BACKEND_ROOT = REPOSITORY_ROOT / "backend"
MEMORY_BANK = REPOSITORY_ROOT / "memory-bank"
MEMORY_FILES = ("activeContext.md", "progress.md", "techContext.md")
TASKS_FILE = REPOSITORY_ROOT / "openspec" / "changes" / "office-hardening" / "tasks.md"

# Пути, отсчитываемые от корня репозитория.
ROOT_PREFIXES = (
    "backend/",
    "frontend/",
    "deploy/",
    "docs/",
    "openspec/",
    "memory-bank/",
    ".github/",
)
# Пути, отсчитываемые от каталога backend.
BACKEND_PREFIXES = ("app/", "scripts/", "tests/", "migrations/", "evals/")

# `backend/scripts/load_event_log.py` переименован в `backend/scripts/load_test.py`
# (задача 9.1), поэтому в памяти он остаётся только как история переименования.
KNOWN_MISSING_PATHS = frozenset({"backend/scripts/load_event_log.py"})

# Настройки, которых нет в `Settings`: удалённая настройка и переменная только для CI.
KNOWN_EXTERNAL_SETTINGS = frozenset({"BERRY_CSRF_TTL_SECONDS", "BERRY_TEST_DATABASE_URL"})

# Задачи change, которые нельзя закрыть без человека или без движка workflow Phase 5.
UNFINISHED_TASK_IDS = ("4.5", "10.1", "10.2", "10.3", "11.5")

# Ключевые факты Phase 8, которые должны быть отражены в рабочей памяти.
PHASE8_MARKERS = (
    "office-hardening",
    "local_rootful",
    "rootless",
    "remote",
    "proxy",
    "0017_hardening",
    "sandbox.run_started",
    "docker_mode",
    "worker_waiting_pool_saturated_total",
    "worker_turn_wait_seconds",
    "BERRY_AGENT_MAX_CONCURRENT_WAITING_TURNS",
    "BERRY_BACKUP_STATE_PATH",
    "deploy/prometheus/alerts.yml",
    "backend/scripts/backup_restore.py",
    "backend/scripts/verify_install.py",
    "backend/scripts/upgrade_check.py",
    "backend/scripts/load_test.py",
    "docs/INSTALL.md",
    "docs/RELEASE.md",
    "backup-restore",
    "install-clean-server",
    "upgrade-path",
    "load-test",
)

CODE_SPAN = re.compile(r"`([^`\n]+)`")
CODE_FENCE = re.compile(r"```.*?```", re.DOTALL)
PATH_TOKEN = re.compile(r"^[A-Za-z0-9_./-]+$")
SETTING_NAME = re.compile(r"^(BERRY_[A-Z0-9_]+)")
TASK_RANGE = re.compile(r"(\d+)\.(\d+)\s*[\u2013\u2014-]\s*(\d+)\.(\d+)")
TASK_ID = re.compile(r"(?<![\d.])(\d+\.\d+)(?![\d.])")
OPEN_TASK = re.compile(r"^- \[ \] (\d+\.\d+)")


def _strip_fences(text: str) -> str:
    """Текст без блоков кода: в них пути не упоминаются."""
    return CODE_FENCE.sub("", text)


def _memory_text() -> str:
    """Склеенный текст трёх файлов рабочей памяти."""
    chunks = [(MEMORY_BANK / name).read_text(encoding="utf-8") for name in MEMORY_FILES]
    return "\n".join(chunks)


def _code_spans(text: str) -> list[str]:
    """Содержимое всех обратных кавычек в тексте."""
    return [span.strip() for span in CODE_SPAN.findall(_strip_fences(text))]


def _path_tokens(text: str) -> list[str]:
    """Пути, упомянутые в тексте в обратных кавычках."""
    tokens: list[str] = []
    for span in _code_spans(text):
        if "/" not in span or not PATH_TOKEN.match(span):
            continue
        if span.startswith(ROOT_PREFIXES) or span.startswith(BACKEND_PREFIXES):
            tokens.append(span)
    return tokens


def _resolve(token: str) -> Path:
    """Путь в файловой системе по упоминанию в памяти."""
    if token.startswith(ROOT_PREFIXES):
        return REPOSITORY_ROOT / token
    return BACKEND_ROOT / token


def _setting_names(text: str) -> set[str]:
    """Имена настроек `BERRY_*`, упомянутых в тексте."""
    names: set[str] = set()
    for span in _code_spans(text):
        if "*" in span:
            continue
        match = SETTING_NAME.match(span)
        if match is not None:
            names.add(match.group(1))
    return names


def _mentioned_task_ids(text: str) -> set[str]:
    """Номера задач, упомянутые в тексте, с учётом диапазонов вида `10.1–10.3`."""
    ids = set(TASK_ID.findall(text))
    for start_major, start_minor, end_major, end_minor in TASK_RANGE.findall(text):
        start = (int(start_major), int(start_minor))
        end = (int(end_major), int(end_minor))
        if end < start:
            continue
        major, minor = start
        while (major, minor) <= end:
            ids.add(f"{major}.{minor}")
            minor += 1
            if minor > 99:
                major += 1
                minor = 1
    return ids


def _open_task_ids() -> set[str]:
    """Номера незакрытых задач change `office-hardening`."""
    text = TASKS_FILE.read_text(encoding="utf-8")
    ids: set[str] = set()
    for line in text.splitlines():
        match = OPEN_TASK.match(line)
        if match is not None:
            ids.add(match.group(1))
    return ids


def test_memory_bank_files_exist() -> None:
    """Три файла рабочей памяти существуют и не пусты."""
    for name in MEMORY_FILES:
        path = MEMORY_BANK / name
        assert path.exists(), name
        assert path.read_text(encoding="utf-8").strip(), name


def test_every_memory_file_refers_to_phase8() -> None:
    """Каждый файл рабочей памяти описывает состояние Phase 8."""
    for name in MEMORY_FILES:
        text = (MEMORY_BANK / name).read_text(encoding="utf-8")
        assert "Phase 8" in text, name


def test_referenced_paths_exist() -> None:
    """Пути, упомянутые в рабочей памяти, есть в репозитории."""
    tokens = _path_tokens(_memory_text())
    assert tokens

    missing = sorted(
        token
        for token in set(tokens)
        if token not in KNOWN_MISSING_PATHS and not _resolve(token).exists()
    )
    assert not missing, missing


def test_referenced_settings_exist() -> None:
    """Настройки `BERRY_*` из рабочей памяти есть в `Settings`."""
    fields = set(Settings.model_fields)
    names = _setting_names(_memory_text())
    assert names

    unknown = sorted(
        name
        for name in names
        if name not in KNOWN_EXTERNAL_SETTINGS and name.removeprefix("BERRY_").lower() not in fields
    )
    assert not unknown, unknown


def test_phase8_facts_are_documented() -> None:
    """Ключевые факты Phase 8 отражены в рабочей памяти."""
    text = _memory_text()
    missing = [marker for marker in PHASE8_MARKERS if marker not in text]
    assert not missing, missing


def test_unfinished_tasks_are_reflected() -> None:
    """Каждая незакрытая задача change упомянута в рабочей памяти."""
    open_ids = _open_task_ids()
    assert open_ids

    mentioned = _mentioned_task_ids(_memory_text())
    missing = sorted(task_id for task_id in open_ids if task_id not in mentioned)
    assert not missing, missing


def test_unfinished_tasks_are_not_claimed_as_done() -> None:
    """Незакрытые задачи не помечены в памяти как выполненные."""
    text = _memory_text()
    for task_id in UNFINISHED_TASK_IDS:
        for match in re.finditer(re.escape(task_id), text):
            context = text[match.end() : match.end() + 40]
            assert not re.search(r"\bзакрыт", context), task_id
            assert not re.search(r"\bвыполнен", context), task_id


def test_blocked_tasks_report_the_blocker() -> None:
    """Блокировка задач 10.1–10.3 объяснена в рабочей памяти."""
    text = _memory_text()
    assert "заблокирован" in text
    assert "feat/office-workflow-engine" in text
    assert "не является предком" in text


def test_human_review_is_pending() -> None:
    """Задачи 4.5 и 11.5 отражены как работа человека."""
    text = _memory_text()
    assert "4.5" in text
    assert "11.5" in text
    assert "подтверждением человека" in text
