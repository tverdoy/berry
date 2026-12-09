#!/usr/bin/env python3
"""Дашборд заполнения контекстных бюджетов файлов AGENTS.md и memory-bank/ в berry.

Запуск:
    python3 scripts/ai/memory_status.py
    python3 scripts/ai/memory_status.py --json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

AI_DIR = Path(__file__).resolve().parent
if str(AI_DIR) not in sys.path:
    sys.path.insert(0, str(AI_DIR))

from ai_budgets import BudgetUsage, measure_budgets  # noqa: E402


def _status_badge(usage: BudgetUsage) -> str:
    if not usage.exists:
        return "MISSING"
    if usage.exceeded:
        return "OVER"
    if usage.ratio >= 0.85:
        return "WARN"
    return "OK"


def build_report(repo_root: Path) -> dict[str, Any]:
    """Собирает структурированный отчёт по бюджетам памяти, потокам и ADR."""
    usages = measure_budgets(repo_root)
    adr_dir = repo_root / "docs" / "adr"
    adrs = (
        sorted(p.name for p in adr_dir.glob("*.md") if not p.name.startswith("0000-"))
        if adr_dir.is_dir()
        else []
    )

    items: list[dict[str, Any]] = []
    total_tokens = 0
    total_bytes = 0
    exceeded_count = 0

    for u in usages:
        total_tokens += u.est_tokens
        total_bytes += u.size_bytes
        if u.exceeded:
            exceeded_count += 1
        items.append(
            {
                "file": u.budget.rel_path,
                "tier": u.budget.tier,
                "exists": u.exists,
                "lines": u.lines,
                "max_lines": u.budget.max_lines,
                "bytes": u.size_bytes,
                "max_bytes": u.budget.max_bytes,
                "est_tokens": u.est_tokens,
                "fill_pct": round(u.ratio * 100, 1),
                "status": _status_badge(u),
            }
        )

    return {
        "repo_root": str(repo_root),
        "total_bytes": total_bytes,
        "total_est_tokens": total_tokens,
        "exceeded_count": exceeded_count,
        "adr_count": len(adrs),
        "adrs": adrs,
        "files": items,
    }


def render_table(report: dict[str, Any]) -> str:
    """Форматирует человекочитаемую таблицу контекстных бюджетов."""
    header = f"{'Файл':<42} {'Строки':>11} {'Байты':>13} {'~Токены':>8} {'Лимит%':>7} {'Статус':>8}"
    sep = "-" * len(header)
    lines = [
        "Контекстный бюджет ИИ-контура berry (AGENTS.md + memory-bank/)",
        sep,
        header,
        sep,
    ]
    for item in report["files"]:
        line_col = f"{item['lines']}/{item['max_lines']}"
        byte_col = f"{item['bytes']}/{item['max_bytes']}"
        pct_col = f"{item['fill_pct']:.0f}%"
        lines.append(
            f"{item['file']:<42} {line_col:>11} {byte_col:>13} "
            f"{item['est_tokens']:>8} {pct_col:>7} {item['status']:>8}"
        )
    lines.append(sep)
    lines.append(
        f"Итого: {report['total_bytes']} байт (~{report['total_est_tokens']} токенов) | "
        f"Действующих ADR: {report['adr_count']} | Превышений: {report['exceeded_count']}"
    )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """Точка входа CLI отчёта контекстного бюджета."""
    parser = argparse.ArgumentParser(description="Отчёт о контекстном бюджете berry.")
    parser.add_argument("--json", action="store_true", help="Вывести отчёт в формате JSON.")
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Вернуть код 1 при превышении бюджета любого файла.",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        help="Путь к корню репозитория.",
    )
    args = parser.parse_args(argv)
    repo_root = (
        args.repo_root.resolve()
        if args.repo_root is not None
        else Path(__file__).resolve().parents[2]
    )

    report = build_report(repo_root)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render_table(report))

    if args.strict and report["exceeded_count"] > 0:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
