#!/usr/bin/env python3
"""Менеджер изолированных параллельных git worktree и персональных БД Postgres для агентов berry.

Подкоманды:
    python3 scripts/ai/worktree.py new <slug> [--base trunk] [--no-db] [--port-offset N]
    python3 scripts/ai/worktree.py list [--json]
    python3 scripts/ai/worktree.py rm <slug> [--force] [--no-db] [--keep-stream]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

SLUG_CLEAN_RE = re.compile(r"[^a-z0-9]+")
DEFAULT_DB_BASE = "postgresql+asyncpg://berry:berry@localhost:5433/berry"


@dataclass(frozen=True)
class WorktreeSpec:
    """Нормализованные параметры изолированного рабочего дерева задачи."""

    kebab_slug: str
    snake_slug: str
    branch: str
    worktree_dir: Path
    stream_file: Path
    main_db: str
    eval_db: str


def normalize_slug(raw_slug: str) -> tuple[str, str]:
    """Преобразует произвольный идентификатор задачи в (kebab-slug, snake_slug)."""
    lowered = raw_slug.strip().lower()
    for prefix in ("feat/", "fix/", "chore/", "docs/", "refactor/", "test/", "agent/"):
        if lowered.startswith(prefix):
            lowered = lowered[len(prefix) :]
            break
    parts = [p for p in SLUG_CLEAN_RE.split(lowered) if p]
    if not parts:
        raise ValueError(f"Некорректный идентификатор задачи: {raw_slug!r}")
    kebab = "-".join(parts)[:48].strip("-")
    snake = "_".join(parts)[:48].strip("_")
    return kebab, snake


def build_worktree_spec(
    repo_root: Path, raw_slug: str, *, branch: str | None = None
) -> WorktreeSpec:
    """Строит спецификацию путей, ветки и имён БД для задачи."""
    kebab, snake = normalize_slug(raw_slug)
    resolved_branch = branch.strip() if branch else f"feat/{kebab}"
    return WorktreeSpec(
        kebab_slug=kebab,
        snake_slug=snake,
        branch=resolved_branch,
        worktree_dir=repo_root / ".worktrees" / kebab,
        stream_file=repo_root / "memory-bank" / "streams" / f"{kebab}.md",
        main_db=f"berry_wt_{snake}",
        eval_db=f"berry_eval_wt_{snake}",
    )


def replace_db_name_in_url(db_url: str, new_db_name: str) -> str:
    """Подменяет имя базы данных в PostgreSQL URL, сохраняя хост, порт и учётные данные."""
    parsed = urlsplit(db_url.strip())
    if not parsed.scheme or not parsed.netloc:
        return f"postgresql+asyncpg://berry:berry@localhost:5433/{new_db_name}"
    return urlunsplit(
        (parsed.scheme, parsed.netloc, f"/{new_db_name}", parsed.query, parsed.fragment)
    )


def render_isolated_dotenv(
    base_env_text: str,
    spec: WorktreeSpec,
    *,
    port_offset: int = 0,
) -> str:
    """Формирует содержимое изолированного .env для рабочего дерева агента."""
    lines = base_env_text.splitlines()
    existing_db_url = DEFAULT_DB_BASE
    has_master_key = False

    for raw in lines:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        k, v = stripped.split("=", 1)
        key = k.strip()
        val = v.strip().strip("'\"")
        if key == "BERRY_DATABASE_URL" and val:
            existing_db_url = val
        elif key == "BERRY_MASTER_KEY" and val and "change-me" not in val.lower():
            has_master_key = True

    main_url = replace_db_name_in_url(existing_db_url, spec.main_db)
    eval_url = replace_db_name_in_url(existing_db_url, spec.eval_db)

    overrides: dict[str, str] = {
        "BERRY_DATABASE_URL": main_url,
        "EVAL_DATABASE_URL": eval_url,
        "BERRY_TEST_DATABASE_URL": main_url,
    }
    if not has_master_key:
        overrides["BERRY_MASTER_KEY"] = secrets.token_hex(32)
    if port_offset > 0:
        overrides["BERRY_API_PORT"] = str(8000 + port_offset)
        overrides["BERRY_FRONTEND_PORT"] = str(5173 + port_offset)
        overrides["BERRY_WORKER_METRICS_PORT"] = str(9000 + port_offset)

    seen: set[str] = set()
    out_lines: list[str] = [
        f"# Автоматически сгенерировано scripts/ai/worktree.py для потока {spec.kebab_slug}",
    ]
    for raw in lines:
        stripped = raw.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
            if key in overrides:
                out_lines.append(f"{key}={overrides[key]}")
                seen.add(key)
                continue
        out_lines.append(raw)

    for key, val in overrides.items():
        if key not in seen:
            out_lines.append(f"{key}={val}")

    return "\n".join(out_lines).rstrip() + "\n"


def render_stream_card(template_text: str, spec: WorktreeSpec) -> str:
    """Заполняет шаблон memory-bank/streams/<slug>.md для нового потока."""
    if not template_text.strip():
        return (
            f"# Stream: {spec.kebab_slug}\n\n"
            f"- **Ветка / Worktree:** `{spec.branch}` (`.worktrees/{spec.kebab_slug}`)\n"
            f"- **Изолированные БД:** `{spec.main_db}`, `{spec.eval_db}`\n"
            "- **Статус:** In Progress\n"
        )
    return (
        template_text.replace("<slug>", spec.kebab_slug)
        .replace("<snake_slug>", spec.snake_slug)
        .replace(f"feat/{spec.kebab_slug}", spec.branch)
    )


def _compose_cmd(repo_root: Path) -> list[str]:
    cmd = ["docker", "compose", "-f", str(repo_root / "deploy" / "compose.yaml")]
    root_env = repo_root / ".env"
    if root_env.is_file():
        cmd.extend(["--env-file", str(root_env)])
    return cmd


def _is_postgres_running(repo_root: Path) -> bool:
    try:
        proc = subprocess.run(  # noqa: S603
            [*_compose_cmd(repo_root), "ps", "--status", "running", "--services", "postgres"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return proc.returncode == 0 and "postgres" in proc.stdout.split()
    except (OSError, subprocess.SubprocessError):
        return False


def _ensure_postgres_databases(repo_root: Path, spec: WorktreeSpec) -> bool:
    """Создаёт и мигрирует персональные БД потока, если контейнер postgres запущен."""
    if not _is_postgres_running(repo_root):
        return False

    compose = _compose_cmd(repo_root)
    for db_name in (spec.main_db, spec.eval_db):
        if not re.fullmatch(r"berry_(?:eval_)?wt_[a-z0-9_]+", db_name):
            raise ValueError(f"Недопустимое имя БД worktree: {db_name}")
        query = f"SELECT 1 FROM pg_database WHERE datname = '{db_name}'"  # noqa: S608
        exists_proc = subprocess.run(  # noqa: S603
            [
                *compose,
                "exec",
                "-T",
                "postgres",
                "psql",
                "-U",
                "berry",
                "-d",
                "postgres",
                "-tAc",
                query,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if "1" not in exists_proc.stdout.split():
            subprocess.run(  # noqa: S603
                [
                    *compose,
                    "exec",
                    "-T",
                    "postgres",
                    "psql",
                    "-U",
                    "berry",
                    "-d",
                    "postgres",
                    "-c",
                    f"CREATE DATABASE {db_name}",
                ],
                check=True,
            )

    backend_dir = spec.worktree_dir / "backend"
    if not backend_dir.is_dir():
        backend_dir = repo_root / "backend"

    base_env = (spec.worktree_dir / ".env").read_text(encoding="utf-8")
    urls: dict[str, str] = {}
    for line in base_env.splitlines():
        if line.startswith(("BERRY_DATABASE_URL=", "EVAL_DATABASE_URL=")):
            k, v = line.split("=", 1)
            urls[k] = v.strip()

    for key in ("BERRY_DATABASE_URL", "EVAL_DATABASE_URL"):
        url = urls.get(key)
        if not url:
            continue
        env = dict(os.environ, BERRY_DATABASE_URL=url)
        subprocess.run(
            ["uv", "run", "alembic", "upgrade", "head"],  # noqa: S607
            cwd=str(backend_dir),
            env=env,
            check=True,
        )
    return True


def _drop_postgres_databases(repo_root: Path, spec: WorktreeSpec) -> bool:
    """Безопасно удаляет только изолированные базы berry_wt_* / berry_eval_wt_*."""
    if not _is_postgres_running(repo_root):
        return False

    compose = _compose_cmd(repo_root)
    for db_name in (spec.main_db, spec.eval_db):
        if not re.fullmatch(r"berry_(?:eval_)?wt_[a-z0-9_]+", db_name):
            raise ValueError(f"Отказ удаления не-worktree базы данных: {db_name}")
        subprocess.run(  # noqa: S603
            [
                *compose,
                "exec",
                "-T",
                "postgres",
                "psql",
                "-U",
                "berry",
                "-d",
                "postgres",
                "-c",
                f"DROP DATABASE IF EXISTS {db_name} WITH (FORCE)",
            ],
            check=False,
            capture_output=True,
        )
    return True


def _branch_exists(repo_root: Path, branch: str) -> bool:
    proc = subprocess.run(  # noqa: S603
        ["git", "-C", str(repo_root), "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],  # noqa: S607
        check=False,
    )
    return proc.returncode == 0


def cmd_new(repo_root: Path, args: argparse.Namespace) -> int:
    """Создаёт изолированный git worktree, .env, карточку потока и БД."""
    spec = build_worktree_spec(repo_root, args.slug, branch=args.branch)
    if spec.worktree_dir.exists():
        print(f"Ошибка: каталог worktree уже существует: {spec.worktree_dir}", file=sys.stderr)
        return 1

    spec.worktree_dir.parent.mkdir(parents=True, exist_ok=True)
    if _branch_exists(repo_root, spec.branch):
        git_cmd = [
            "git",
            "-C",
            str(repo_root),
            "worktree",
            "add",
            str(spec.worktree_dir),
            spec.branch,
        ]
    else:
        git_cmd = [
            "git",
            "-C",
            str(repo_root),
            "worktree",
            "add",
            "-b",
            spec.branch,
            str(spec.worktree_dir),
            args.base,
        ]
    subprocess.run(git_cmd, check=True)  # noqa: S603

    base_env_path = (
        repo_root / ".env"
        if (repo_root / ".env").is_file()
        else (repo_root / "deploy" / ".env.example")
    )
    base_env_text = base_env_path.read_text(encoding="utf-8") if base_env_path.is_file() else ""
    rendered_env = render_isolated_dotenv(base_env_text, spec, port_offset=args.port_offset)
    wt_env_path = spec.worktree_dir / ".env"
    wt_env_path.write_text(rendered_env, encoding="utf-8")
    os.chmod(wt_env_path, 0o600)

    tpl_path = repo_root / "memory-bank" / "streams" / "_TEMPLATE.md"
    tpl_text = tpl_path.read_text(encoding="utf-8") if tpl_path.is_file() else ""
    card_text = render_stream_card(tpl_text, spec)
    for target_stream in (
        spec.stream_file,
        spec.worktree_dir / "memory-bank" / "streams" / f"{spec.kebab_slug}.md",
    ):
        if not target_stream.exists():
            target_stream.parent.mkdir(parents=True, exist_ok=True)
            target_stream.write_text(card_text, encoding="utf-8")

    db_ready = False
    if not args.no_db:
        db_ready = _ensure_postgres_databases(repo_root, spec)

    print(f"Worktree готов: {spec.worktree_dir}")
    print(f"  Ветка:  {spec.branch}")
    print(f"  Поток:  memory-bank/streams/{spec.kebab_slug}.md")
    print(f"  БД:     {spec.main_db}, {spec.eval_db} ({'мигрированы' if db_ready else 'отложены'})")
    return 0


def parse_porcelain_worktrees(porcelain: str) -> list[dict[str, str]]:
    """Разбирает вывод `git worktree list --porcelain`."""
    entries: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in porcelain.splitlines():
        if not line.strip():
            if current:
                entries.append(current)
                current = {}
            continue
        parts = line.split(" ", 1)
        key = parts[0]
        val = parts[1] if len(parts) > 1 else "true"
        current[key] = val
    if current:
        entries.append(current)
    return entries


def cmd_list(repo_root: Path, args: argparse.Namespace) -> int:
    """Показывает список активных git worktree и привязанных к ним баз Postgres."""
    proc = subprocess.run(  # noqa: S603
        ["git", "-C", str(repo_root), "worktree", "list", "--porcelain"],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
    )
    items: list[dict[str, str]] = []
    for entry in parse_porcelain_worktrees(proc.stdout):
        wt_path = Path(entry.get("worktree", ""))
        branch = entry.get("branch", "detached").removeprefix("refs/heads/")
        db_name = "-"
        env_file = wt_path / ".env"
        if env_file.is_file():
            for line in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("BERRY_DATABASE_URL="):
                    raw_url = line.split("=", 1)[1].strip()
                    db_name = urlsplit(raw_url).path.lstrip("/") or "-"
                    break
        items.append({"path": str(wt_path), "branch": branch, "database": db_name})

    if args.json:
        print(json.dumps(items, ensure_ascii=False, indent=2))
        return 0

    print(f"{'Ветка':<34} {'База Postgres':<28} Путь")
    print("-" * 96)
    for it in items:
        print(f"{it['branch']:<34} {it['database']:<28} {it['path']}")
    return 0


def cmd_rm(repo_root: Path, args: argparse.Namespace) -> int:
    """Удаляет git worktree и очищает его временные базы Postgres."""
    spec = build_worktree_spec(repo_root, args.slug)
    if spec.worktree_dir.exists():
        git_cmd = ["git", "-C", str(repo_root), "worktree", "remove"]
        if args.force:
            git_cmd.append("--force")
        git_cmd.append(str(spec.worktree_dir))
        subprocess.run(git_cmd, check=True)  # noqa: S603

    subprocess.run(  # noqa: S603
        ["git", "-C", str(repo_root), "worktree", "prune"],  # noqa: S607
        check=False,
    )

    dropped = False
    if not args.no_db:
        dropped = _drop_postgres_databases(repo_root, spec)

    if not args.keep_stream and spec.stream_file.is_file():
        spec.stream_file.unlink()

    print(
        f"Worktree '{spec.kebab_slug}' удалён "
        f"(временные БД: {'удалены' if dropped else 'пропущены'})."
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    """Точка входа CLI менеджера параллельных git worktree."""
    parser = argparse.ArgumentParser(
        description="Управление изолированными git worktree для berry."
    )
    parser.add_argument("--repo-root", type=Path, default=None, help="Корень репозитория.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_new = sub.add_parser("new", help="Создать изолированный worktree + .env + БД.")
    p_new.add_argument("slug", help="Короткий идентификатор задачи (например, auth-hardening).")
    p_new.add_argument("--base", default="trunk", help="Базовая ветка (по умолчанию trunk).")
    p_new.add_argument("--branch", default=None, help="Явное имя ветки (по умолчанию feat/<slug>).")
    p_new.add_argument(
        "--no-db", action="store_true", help="Не создавать и не мигрировать БД в Postgres."
    )
    p_new.add_argument("--port-offset", type=int, default=0, help="Сдвиг портов API/UI/метрик.")

    p_list = sub.add_parser("list", help="Показать список активных worktree и их БД.")
    p_list.add_argument("--json", action="store_true", help="Вывести в формате JSON.")

    p_rm = sub.add_parser("rm", help="Удалить worktree и его временные базы Postgres.")
    p_rm.add_argument("slug", help="Короткий идентификатор задачи.")
    p_rm.add_argument("--force", action="store_true", help="Принудительно удалить worktree.")
    p_rm.add_argument("--no-db", action="store_true", help="Не обращаться к Postgres при удалении.")
    p_rm.add_argument(
        "--keep-stream",
        action="store_true",
        help="Не удалять файл memory-bank/streams/<slug>.md в корневом дереве.",
    )

    args = parser.parse_args(argv)
    repo_root = (
        args.repo_root.resolve()
        if args.repo_root is not None
        else Path(__file__).resolve().parents[2]
    )

    if args.command == "new":
        return cmd_new(repo_root, args)
    if args.command == "list":
        return cmd_list(repo_root, args)
    if args.command == "rm":
        return cmd_rm(repo_root, args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
