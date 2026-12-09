"""Единая таблица контекстных бюджетов файлов правил и рабочей памяти berry.

Используется одновременно в session_brief.py, memory_status.py и check_harness.py.
Совместима с системным Python 3.9+ и проектной средой Python 3.12.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class FileBudget:
    """Верхняя граница размера контекстного файла в строках и байтах."""

    rel_path: str
    max_lines: int
    max_bytes: int
    tier: str
    remediation: str


STATIC_BUDGETS: tuple[FileBudget, ...] = (
    FileBudget(
        rel_path="AGENTS.md",
        max_lines=150,
        max_bytes=10_240,
        tier="Tier 0 (root rules)",
        remediation="Вынесите доменные детали во вложенные AGENTS.md или .agents/skills/.",
    ),
    FileBudget(
        rel_path="backend/AGENTS.md",
        max_lines=90,
        max_bytes=6_144,
        tier="Tier 0 (backend rules)",
        remediation="Перенесите пошаговые процедуры в .agents/skills/office-*/SKILL.md.",
    ),
    FileBudget(
        rel_path="frontend/AGENTS.md",
        max_lines=90,
        max_bytes=6_144,
        tier="Tier 0 (frontend rules)",
        remediation="Перенесите справочники дизайн-системы и поверхностей в скил office-frontend.",
    ),
    FileBudget(
        rel_path="openspec/AGENTS.md",
        max_lines=90,
        max_bytes=6_144,
        tier="Tier 0 (openspec rules)",
        remediation="Оставьте только контракт спецификаций, ADR и правила архивации потоков.",
    ),
    FileBudget(
        rel_path="memory-bank/activeContext.md",
        max_lines=120,
        max_bytes=8_192,
        tier="Tier 1 (hot RAM)",
        remediation=(
            "Вынесите заметки ветки в memory-bank/streams/<slug>.md, "
            "а историю завершённых фаз — в docs/history/."
        ),
    ),
    FileBudget(
        rel_path="memory-bank/lessons.md",
        max_lines=220,
        max_bytes=15_360,
        tier="Tier 1 (lessons)",
        remediation=(
            "Удалите уроки, уже автоматизированные в check_arch.py или постоянных тестах."
        ),
    ),
    FileBudget(
        rel_path="memory-bank/projectbrief.md",
        max_lines=90,
        max_bytes=5_120,
        tier="Tier 1 (card)",
        remediation="Оставьте только миссию, продуктовые границы и критерии успеха.",
    ),
    FileBudget(
        rel_path="memory-bank/productContext.md",
        max_lines=90,
        max_bytes=5_120,
        tier="Tier 1 (card)",
        remediation="Оставьте только персоны, операционную модель и ожидания пользователя.",
    ),
    FileBudget(
        rel_path="memory-bank/systemPatterns.md",
        max_lines=90,
        max_bytes=5_120,
        tier="Tier 1 (card)",
        remediation="Вынесите подробные обоснования решений в docs/adr/NNNN-*.md.",
    ),
    FileBudget(
        rel_path="memory-bank/techContext.md",
        max_lines=90,
        max_bytes=5_120,
        tier="Tier 1 (card)",
        remediation="Оставьте только стек, матрицу баз данных и особенности окружения.",
    ),
)

STREAM_MAX_LINES = 160
STREAM_MAX_BYTES = 10_240

SKILL_MAX_LINES = 100


@dataclass(frozen=True)
class BudgetUsage:
    """Фактическое заполнение бюджета конкретного файла."""

    budget: FileBudget
    exists: bool
    lines: int
    size_bytes: int
    est_tokens: int

    @property
    def over_lines(self) -> bool:
        return self.exists and self.lines > self.budget.max_lines

    @property
    def over_bytes(self) -> bool:
        return self.exists and self.size_bytes > self.budget.max_bytes

    @property
    def exceeded(self) -> bool:
        return self.over_lines or self.over_bytes

    @property
    def ratio(self) -> float:
        if not self.exists:
            return 0.0
        line_ratio = self.lines / self.budget.max_lines if self.budget.max_lines else 0.0
        byte_ratio = self.size_bytes / self.budget.max_bytes if self.budget.max_bytes else 0.0
        return max(line_ratio, byte_ratio)


def estimate_tokens(text: str, size_bytes: int) -> int:
    """Консервативная оценка числа токенов для смешанного русско-английского Markdown."""
    # Кириллица в UTF-8 занимает 2 байта на символ; ~3.2 символа на токен в среднем.
    if not text:
        return 0
    by_chars = max(1, round(len(text) / 3.2))
    by_bytes = max(1, round(size_bytes / 4.5))
    return max(by_chars, by_bytes)


def collect_budgets(repo_root: Path) -> list[FileBudget]:
    """Возвращает полный список бюджетов, включая активные файлы memory-bank/streams/*.md."""
    budgets: list[FileBudget] = list(STATIC_BUDGETS)
    streams_dir = repo_root / "memory-bank" / "streams"
    if streams_dir.is_dir():
        for stream_file in sorted(streams_dir.glob("*.md")):
            if stream_file.name == "_TEMPLATE.md":
                continue
            rel = f"memory-bank/streams/{stream_file.name}"
            budgets.append(
                FileBudget(
                    rel_path=rel,
                    max_lines=STREAM_MAX_LINES,
                    max_bytes=STREAM_MAX_BYTES,
                    tier="Tier 1 (stream)",
                    remediation=("Сожмите заметки потока или удалите файл при архивации change."),
                )
            )
    return budgets


def measure_budgets(repo_root: Path) -> list[BudgetUsage]:
    """Измеряет все контролируемые файлы относительно корня репозитория."""
    results: list[BudgetUsage] = []
    for budget in collect_budgets(repo_root):
        path = repo_root / budget.rel_path
        if not path.is_file():
            results.append(
                BudgetUsage(
                    budget=budget,
                    exists=False,
                    lines=0,
                    size_bytes=0,
                    est_tokens=0,
                )
            )
            continue
        raw = path.read_bytes()
        text = raw.decode("utf-8", errors="replace")
        line_count = len(text.splitlines())
        size_bytes = len(raw)
        results.append(
            BudgetUsage(
                budget=budget,
                exists=True,
                lines=line_count,
                size_bytes=size_bytes,
                est_tokens=estimate_tokens(text, size_bytes),
            )
        )
    return results
