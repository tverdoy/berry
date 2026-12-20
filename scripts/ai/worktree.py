#!/usr/bin/env python3
"""Менеджер изолированных параллельных git worktree, портов, Compose и БД для агентов berry.

Подкоманды:
    python3 scripts/ai/worktree.py new <slug> [--base trunk] [--no-db] [--db-mode shared|isolated]
                                              [--port-offset auto|N] [--no-bootstrap]
    python3 scripts/ai/worktree.py list [--json]
    python3 scripts/ai/worktree.py rm <slug> [--force] [--no-db] [--keep-stream]
    python3 scripts/ai/worktree.py lock [--owner NAME] [--reason TEXT] [--force]
    python3 scripts/ai/worktree.py unlock [--owner NAME] [--force]
    python3 scripts/ai/worktree.py env-get <KEY> [--default VALUE]
    python3 scripts/ai/worktree.py ensure-eval-db
    python3 scripts/ai/worktree.py run-eval [--provider fake|real] [--case NAME]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

SLUG_CLEAN_RE = re.compile(r"[^a-z0-9]+")
DEFAULT_DB_BASE = "postgresql+asyncpg://berry:berry@localhost:5433/berry"
PRIMARY_LOCK_FILENAME = "berry-primary-tree.lock"

# Базовые порты корневого дерева (offset = 0).
# Автоподбор использует шаг 10 (10..490), чтобы не пересекать смежные 8000..8003
# и не залезать в диапазон 8500..8503 раннера backend/scripts/e2e_scenario.py.
BASE_PORTS: dict[str, int] = {
    "BERRY_POSTGRES_PORT": 5433,
    "BERRY_API_PORT": 8000,
    "BERRY_FAKE_PROVIDER_PORT": 8001,
    "BERRY_FAKE_GIT_HOST_PORT": 8002,
    "BERRY_FAKE_MCP_PORT": 8003,
    "BERRY_FRONTEND_PORT": 5173,
    "BERRY_FRONTEND_PREVIEW_PORT": 4173,
    "BERRY_WORKER_METRICS_PORT": 9000,
}
AUTO_OFFSET_START = 10
AUTO_OFFSET_STEP = 10
AUTO_OFFSET_MAX = 490

PORT_KEYS: frozenset[str] = frozenset({*BASE_PORTS.keys(), "BERRY_E2E_FRONTEND_PORT"})
URL_KEYS: frozenset[str] = frozenset(
    {
        "BERRY_API_URL",
        "BERRY_E2E_BASE_URL",
        "BERRY_E2E_FAKE_GIT_HOST_URL",
    }
)
SAFE_ENV_KEYS: frozenset[str] = (
    PORT_KEYS
    | URL_KEYS
    | frozenset(
        {
            "COMPOSE_PROJECT_NAME",
            "POSTGRES_DB",
            "POSTGRES_USER",
            "BERRY_SANDBOX_EGRESS_NETWORK",
        }
    )
)
SAFE_QUERY_KEYS: frozenset[str] = SAFE_ENV_KEYS | frozenset({"EVAL_DB"})

COMPOSE_PROJECT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
WORKTREE_COMPOSE_PROJECT_RE = re.compile(r"^berry-wt-[a-z0-9][a-z0-9-]{0,47}$")
PG_IDENT_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]{0,62}$")
EVAL_DB_RE = re.compile(r"^berry_eval(?:_wt_[a-z0-9_]+)?$")
WORKTREE_DB_RE = re.compile(r"^berry_(?:eval_)?wt_[a-z0-9_]+$")
NETWORK_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$")
SAFE_HTTP_URL_RE = re.compile(r"^https?://[a-zA-Z0-9._:-]+(?:/[a-zA-Z0-9._/-]*)?$")
SAFE_GIT_REF_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._/-]{0,127}$")
SAFE_CASE_RE = re.compile(r"^[a-zA-Z0-9_.-]{1,128}$")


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
    compose_project: str


def validate_safe_env_value(key: str, raw_value: str) -> str | None:
    """Валидирует значение несекретного ключа по строгому шаблону, исключая инъекции."""
    val = raw_value.strip().strip("'\"")
    if not val:
        return None
    if key in PORT_KEYS:
        if val.isascii() and val.isdigit() and 1 <= int(val) <= 65535:
            return val
        return None
    if key == "COMPOSE_PROJECT_NAME":
        return val if COMPOSE_PROJECT_RE.fullmatch(val) else None
    if key in ("POSTGRES_DB", "POSTGRES_USER", "EVAL_DB"):
        return val if PG_IDENT_RE.fullmatch(val) else None
    if key == "BERRY_SANDBOX_EGRESS_NETWORK":
        return val if NETWORK_NAME_RE.fullmatch(val) else None
    if key in URL_KEYS:
        return val if SAFE_HTTP_URL_RE.fullmatch(val) else None
    return None


def validate_git_ref_name(ref: str, *, label: str) -> str:
    """Проверяет имя ветки/ref против ведущих `-`, `..`, `@{` и некорректных символов."""
    cleaned = ref.strip()
    if (
        not cleaned
        or cleaned.startswith("-")
        or not SAFE_GIT_REF_RE.fullmatch(cleaned)
        or ".." in cleaned
        or "@{" in cleaned
        or "//" in cleaned
        or cleaned.endswith(("/", ".", ".lock"))
    ):
        raise ValueError(f"Некорректное имя {label}: {ref!r}")
    return cleaned


def _extract_safe_db_name(raw_url: str) -> str | None:
    """Извлекает имя БД из PostgreSQL URL, отбрасывая пути с кредами или спецсимволами."""
    cleaned = raw_url.strip().strip("'\"")
    if not cleaned:
        return None
    parsed = urlsplit(cleaned)
    if not parsed.scheme or not parsed.netloc or not parsed.path.startswith("/"):
        return None
    db_name = parsed.path[1:]
    if not PG_IDENT_RE.fullmatch(db_name):
        return None
    return db_name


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
    """Строит спецификацию путей, ветки, Compose-проекта и имён БД для задачи."""
    kebab, snake = normalize_slug(raw_slug)
    resolved_branch = validate_git_ref_name(branch, label="ветки") if branch else f"feat/{kebab}"
    wt_dir = repo_root / ".worktrees" / kebab
    return WorktreeSpec(
        kebab_slug=kebab,
        snake_slug=snake,
        branch=resolved_branch,
        worktree_dir=wt_dir,
        stream_file=wt_dir / "memory-bank" / "streams" / f"{kebab}.md",
        main_db=f"berry_wt_{snake}",
        eval_db=f"berry_eval_wt_{snake}",
        compose_project=f"berry-wt-{kebab}",
    )


def compute_ports(port_offset: int) -> dict[str, int]:
    """Вычисляет карту всех 8 портов worktree для заданного смещения."""
    if port_offset < 0:
        raise ValueError(f"Смещение портов не может быть отрицательным: {port_offset}")
    return {key: base + port_offset for key, base in BASE_PORTS.items()}


def replace_db_name_in_url(db_url: str, new_db_name: str) -> str:
    """Подменяет имя базы данных в PostgreSQL URL, сохраняя хост, порт и учётные данные."""
    parsed = urlsplit(db_url.strip())
    if not parsed.scheme or not parsed.netloc:
        return f"postgresql+asyncpg://berry:berry@localhost:5433/{new_db_name}"
    return urlunsplit(
        (parsed.scheme, parsed.netloc, f"/{new_db_name}", parsed.query, parsed.fragment)
    )


def replace_db_port_in_url(db_url: str, new_port: int) -> str:
    """Подменяет порт в PostgreSQL URL, сохраняя учётные данные, хост и имя БД."""
    parsed = urlsplit(db_url.strip())
    if not parsed.scheme or not parsed.netloc:
        return f"postgresql+asyncpg://berry:berry@localhost:{new_port}/berry"
    userinfo, sep, hostport = parsed.netloc.rpartition("@")
    host = hostport
    if hostport.startswith("["):
        end_bracket = hostport.find("]")
        if end_bracket != -1:
            host = hostport[: end_bracket + 1]
    elif ":" in hostport:
        host = hostport.rsplit(":", 1)[0]
    new_netloc = f"{userinfo}{sep}{host}:{new_port}"
    return urlunsplit((parsed.scheme, new_netloc, parsed.path, parsed.query, parsed.fragment))


def read_safe_env_metadata(env_path: Path) -> dict[str, str]:
    """Читает из .env только валидированные несекретные поля (порты, Compose и имена БД)."""
    meta: dict[str, str] = {}
    if not env_path.is_file():
        return meta
    try:
        raw_text = env_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return meta
    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key_raw, val_raw = stripped.split("=", 1)
        key = key_raw.strip()
        if key in SAFE_ENV_KEYS:
            validated = validate_safe_env_value(key, val_raw)
            if validated is not None:
                meta[key] = validated
        elif key == "BERRY_DATABASE_URL":
            db_name = _extract_safe_db_name(val_raw)
            if db_name is not None:
                meta["_database_name"] = db_name
        elif key == "EVAL_DATABASE_URL":
            eval_name = _extract_safe_db_name(val_raw)
            if eval_name is not None:
                meta["EVAL_DB"] = eval_name
    return meta


def resolve_git_common_dir(repo_root: Path) -> Path:
    """Находит общий каталог `.git` (git-common-dir) без запуска подпроцесса git."""
    current = repo_root.resolve()
    for candidate in (current, *current.parents):
        dot_git = candidate / ".git"
        if dot_git.is_dir():
            return dot_git.resolve()
        if dot_git.is_file():
            text = dot_git.read_text(encoding="utf-8", errors="replace").strip()
            if text.startswith("gitdir:"):
                raw_gitdir = text.split(":", 1)[1].strip()
                gitdir = Path(raw_gitdir)
                if not gitdir.is_absolute():
                    gitdir = (candidate / gitdir).resolve()
                commondir_file = gitdir / "commondir"
                if commondir_file.is_file():
                    raw_common = commondir_file.read_text(
                        encoding="utf-8", errors="replace"
                    ).strip()
                    common = Path(raw_common)
                    if not common.is_absolute():
                        common = (gitdir / common).resolve()
                    return common
                return gitdir.resolve()
    return (current / ".git").resolve()


def resolve_primary_repo_root(repo_root: Path) -> Path:
    """Возвращает корень основного рабочего дерева (из корня или из любого linked worktree)."""
    common_dir = resolve_git_common_dir(repo_root)
    if common_dir.name == ".git":
        return common_dir.parent.resolve()
    return repo_root.resolve()


def primary_lock_path(repo_root: Path) -> Path:
    """Путь к локальному файлу блокировки корневого дерева (внутри .git/, вне git-индекса)."""
    return resolve_git_common_dir(repo_root) / PRIMARY_LOCK_FILENAME


def read_primary_lock(repo_root: Path) -> dict[str, Any] | None:
    """Читает JSON-метаданные активной блокировки корневого дерева (или None)."""
    lock_file = primary_lock_path(repo_root)
    if not lock_file.is_file():
        return None
    try:
        parsed = json.loads(lock_file.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _write_secret_file_atomic(path: Path, content: str) -> None:
    """Создаёт или перезаписывает секретный файл атомарно с правами 0o600 (без TOCTOU-окна)."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(str(path), flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = -1
            handle.write(content)
    finally:
        if fd >= 0:
            os.close(fd)


def is_tcp_port_free(port: int, host: str = "127.0.0.1") -> bool:
    """Проверяет, свободен ли TCP-порт на локальном интерфейсе без SO_REUSEADDR."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind((host, port))
        except OSError:
            return False
    return True


def _discover_worktree_dirs(repo_root: Path) -> list[Path]:
    """Собирает каталоги активных worktree (через git worktree list и .worktrees/*)."""
    found: list[Path] = []
    seen: set[Path] = set()
    try:
        proc = subprocess.run(  # noqa: S603
            ["git", "-C", str(repo_root), "worktree", "list", "--porcelain"],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0:
            for entry in parse_porcelain_worktrees(proc.stdout):
                raw_path = entry.get("worktree", "")
                if raw_path:
                    resolved = Path(raw_path).resolve()
                    if resolved not in seen:
                        seen.add(resolved)
                        found.append(resolved)
    except (OSError, subprocess.SubprocessError):
        pass

    wt_parent = resolve_primary_repo_root(repo_root) / ".worktrees"
    if wt_parent.is_dir():
        for child in sorted(wt_parent.iterdir()):
            if child.is_dir():
                resolved = child.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    found.append(resolved)
    return found


def collect_reserved_ports(repo_root: Path) -> set[int]:
    """Собирает все порты, уже зарезервированные в `.env` других worktree."""
    primary_root = resolve_primary_repo_root(repo_root)
    reserved: set[int] = set()
    for wt_dir in _discover_worktree_dirs(repo_root):
        if wt_dir == primary_root:
            continue
        meta = read_safe_env_metadata(wt_dir / ".env")
        for key in BASE_PORTS:
            raw_port = meta.get(key)
            if raw_port and raw_port.isascii() and raw_port.isdigit():
                reserved.add(int(raw_port))
    return reserved


def find_free_port_offset(
    repo_root: Path,
    *,
    reserved_ports: set[int] | None = None,
    port_probe: Callable[[int], bool] | None = None,
) -> int:
    """Подбирает наименьшее свободное смещение портов (10, 20, ..., 490)."""
    occupied = collect_reserved_ports(repo_root) if reserved_ports is None else set(reserved_ports)
    probe = is_tcp_port_free if port_probe is None else port_probe

    for offset in range(AUTO_OFFSET_START, AUTO_OFFSET_MAX + 1, AUTO_OFFSET_STEP):
        candidate_ports = tuple(compute_ports(offset).values())
        if any(port in occupied for port in candidate_ports):
            continue
        if all(probe(port) for port in candidate_ports):
            return offset

    raise RuntimeError(
        "Не удалось подобрать свободное смещение портов в диапазоне "
        f"{AUTO_OFFSET_START}..{AUTO_OFFSET_MAX} (шаг {AUTO_OFFSET_STEP}). "
        "Укажите --port-offset явно или удалите неиспользуемые worktree."
    )


def render_isolated_dotenv(
    base_env_text: str,
    spec: WorktreeSpec,
    *,
    port_offset: int = 0,
    db_mode: str = "shared",
) -> str:
    """Формирует содержимое изолированного .env для рабочего дерева агента."""
    if db_mode not in ("shared", "isolated"):
        raise ValueError(f"Недопустимый режим БД: {db_mode!r} (ожидается 'shared' или 'isolated')")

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

    ports = compute_ports(port_offset)
    main_url = replace_db_name_in_url(existing_db_url, spec.main_db)
    eval_url = replace_db_name_in_url(existing_db_url, spec.eval_db)
    if db_mode == "isolated" and port_offset > 0:
        pg_port = ports["BERRY_POSTGRES_PORT"]
        main_url = replace_db_port_in_url(main_url, pg_port)
        eval_url = replace_db_port_in_url(eval_url, pg_port)

    sandbox_dir = str((spec.worktree_dir / ".berry-sandbox").resolve())
    overrides: dict[str, str] = {
        "COMPOSE_PROJECT_NAME": spec.compose_project,
        "POSTGRES_DB": spec.main_db,
        "BERRY_DATABASE_URL": main_url,
        "EVAL_DATABASE_URL": eval_url,
        "BERRY_TEST_DATABASE_URL": main_url,
        "BERRY_SANDBOX_ROOT": sandbox_dir,
        "BERRY_SANDBOX_HOST_ROOT": sandbox_dir,
        "BERRY_SANDBOX_EGRESS_NETWORK": f"{spec.compose_project}_berry-egress-net",
    }
    if not has_master_key:
        overrides["BERRY_MASTER_KEY"] = secrets.token_hex(32)
    if port_offset > 0:
        for port_key, port_val in ports.items():
            overrides[port_key] = str(port_val)
        api_port = ports["BERRY_API_PORT"]
        fe_port = ports["BERRY_FRONTEND_PORT"]
        git_host_port = ports["BERRY_FAKE_GIT_HOST_PORT"]
        overrides["BERRY_API_URL"] = f"http://localhost:{api_port}"
        overrides["BERRY_E2E_BASE_URL"] = f"http://localhost:{fe_port}"
        overrides["BERRY_E2E_FRONTEND_PORT"] = str(fe_port)
        overrides["BERRY_E2E_FAKE_GIT_HOST_URL"] = f"http://localhost:{git_host_port}"
        overrides["BERRY_CORS_ORIGINS"] = json.dumps([f"http://localhost:{fe_port}"])

    seen: set[str] = set()
    out_lines: list[str] = [
        f"# Автоматически сгенерировано scripts/ai/worktree.py для потока {spec.kebab_slug} "
        f"(offset={port_offset}, db_mode={db_mode})",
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


def _resolve_pg_user(target_root: Path) -> str:
    """Возвращает валидированное имя пользователя Postgres из shell/.env или 'berry'."""
    for raw in (
        os.environ.get("POSTGRES_USER", ""),
        read_safe_env_metadata(target_root / ".env").get("POSTGRES_USER", ""),
    ):
        validated = validate_safe_env_value("POSTGRES_USER", raw)
        if validated is not None:
            return validated
    return "berry"


def _compose_cmd(target_root: Path, *, project_name: str | None = None) -> list[str]:
    cmd = ["docker", "compose", "-f", str(target_root / "deploy" / "compose.yaml")]
    if project_name:
        cmd.extend(["-p", project_name])
    env_file = target_root / ".env"
    if env_file.is_file():
        cmd.extend(["--env-file", str(env_file)])
    return cmd


def _is_postgres_running(target_root: Path, *, project_name: str | None = None) -> bool:
    try:
        proc = subprocess.run(  # noqa: S603
            [
                *_compose_cmd(target_root, project_name=project_name),
                "ps",
                "--status",
                "running",
                "--services",
                "postgres",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return proc.returncode == 0 and "postgres" in proc.stdout.split()
    except (OSError, subprocess.SubprocessError):
        return False


def _read_db_urls_from_dotenv(env_path: Path) -> dict[str, str]:
    """Читает BERRY_DATABASE_URL и EVAL_DATABASE_URL только для передачи в дочерние процессы."""
    urls: dict[str, str] = {}
    if not env_path.is_file():
        return urls
    for line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        k, v = stripped.split("=", 1)
        key = k.strip()
        if key in ("BERRY_DATABASE_URL", "EVAL_DATABASE_URL"):
            urls[key] = v.strip().strip("'\"")
    return urls


def _ensure_postgres_databases(
    repo_root: Path,
    spec: WorktreeSpec,
    *,
    db_mode: str = "shared",
) -> bool:
    """Создаёт и мигрирует персональные БД потока (в корневом или изолированном Postgres)."""
    if db_mode == "isolated":
        compose = _compose_cmd(spec.worktree_dir, project_name=spec.compose_project)
        pg_user = _resolve_pg_user(spec.worktree_dir)
        try:
            up_proc = subprocess.run(  # noqa: S603
                [*compose, "up", "-d", "--wait", "postgres"],
                capture_output=True,
                text=True,
                timeout=90,
                check=False,
            )
            if up_proc.returncode != 0:
                return False
        except (OSError, subprocess.SubprocessError):
            return False
    else:
        if not _is_postgres_running(repo_root):
            return False
        compose = _compose_cmd(repo_root)
        pg_user = _resolve_pg_user(repo_root)

    for db_name in (spec.main_db, spec.eval_db):
        if not WORKTREE_DB_RE.fullmatch(db_name):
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
                pg_user,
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
                    pg_user,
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

    urls = _read_db_urls_from_dotenv(spec.worktree_dir / ".env")
    for key in ("BERRY_DATABASE_URL", "EVAL_DATABASE_URL"):
        url = urls.get(key)
        if not url:
            continue
        env = dict(os.environ, BERRY_DATABASE_URL=url)
        cargo_bin = shutil.which("cargo") or str(Path.home() / ".cargo" / "bin" / "cargo")
        subprocess.run(
            [cargo_bin, "run", "--bin", "berry", "--", "migrate"],  # noqa: S607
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
    pg_user = _resolve_pg_user(repo_root)
    for db_name in (spec.main_db, spec.eval_db):
        if not WORKTREE_DB_RE.fullmatch(db_name):
            raise ValueError(f"Отказ удаления не-worktree базы данных: {db_name}")
        subprocess.run(  # noqa: S603
            [
                *compose,
                "exec",
                "-T",
                "postgres",
                "psql",
                "-U",
                pg_user,
                "-d",
                "postgres",
                "-c",
                f"DROP DATABASE IF EXISTS {db_name} WITH (FORCE)",
            ],
            check=False,
            capture_output=True,
        )
    return True


def _teardown_worktree_compose(
    repo_root: Path,
    spec: WorktreeSpec,
    *,
    which_fn: Callable[[str], str | None] = shutil.which,
    run_fn: Callable[..., subprocess.CompletedProcess[Any]] = subprocess.run,
) -> bool:
    """Останавливает Compose-стек worktree строго по совпадению с spec.compose_project."""
    meta = read_safe_env_metadata(spec.worktree_dir / ".env")
    env_project = meta.get("COMPOSE_PROJECT_NAME")
    if env_project is not None and env_project != spec.compose_project:
        raise ValueError(
            f"Отказ остановки Compose-проекта: в .env указан {env_project!r}, "
            f"ожидался {spec.compose_project!r}"
        )
    project = spec.compose_project
    if not WORKTREE_COMPOSE_PROJECT_RE.fullmatch(project):
        raise ValueError(f"Отказ остановки не-worktree Compose-проекта: {project!r}")
    if which_fn("docker") is None:
        return False

    # Всегда используем корневой compose.yaml (не потенциально недоверенный файл из PR-ветки).
    compose_file = repo_root / "deploy" / "compose.yaml"
    if not compose_file.is_file():
        return False

    cmd = ["docker", "compose", "-f", str(compose_file), "-p", project]
    wt_env = spec.worktree_dir / ".env"
    if wt_env.is_file():
        cmd.extend(["--env-file", str(wt_env)])
    cmd.extend(["down", "-v", "--remove-orphans"])
    try:
        proc = run_fn(cmd, capture_output=True, text=True, timeout=60, check=False)
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def bootstrap_dependencies(
    worktree_dir: Path,
    *,
    strict: bool = False,
    which_fn: Callable[[str], str | None] = shutil.which,
    run_fn: Callable[..., subprocess.CompletedProcess[Any]] = subprocess.run,
) -> dict[str, str]:
    """Быстро разворачивает изолированные backend/.venv и frontend/node_modules из кэша."""
    results: dict[str, str] = {"backend": "skipped", "frontend": "skipped"}

    backend_dir = worktree_dir / "backend"
    if (backend_dir / "Cargo.toml").is_file():
        cargo_bin = which_fn("cargo") or (
            str(Path.home() / ".cargo" / "bin" / "cargo")
            if (Path.home() / ".cargo" / "bin" / "cargo").is_file()
            else None
        )
        if cargo_bin is None:
            results["backend"] = "skipped (cargo не найден)"
            if strict:
                raise RuntimeError("cargo не найден в PATH для бутстрапа Rust backend")
        else:
            ok = False
            for cargo_args in (
                [cargo_bin, "fetch", "--locked", "--offline"],
                [cargo_bin, "fetch", "--locked"],
            ):
                proc = run_fn(cargo_args, cwd=str(backend_dir), capture_output=True, text=True)
                if proc.returncode == 0:
                    ok = True
                    break
            if ok:
                results["backend"] = "ok"
            else:
                results["backend"] = "failed"
                if strict:
                    raise RuntimeError("Не удалось выполнить cargo fetch в новом worktree")

    frontend_dir = worktree_dir / "frontend"
    if (frontend_dir / "package.json").is_file():
        pnpm_bin = which_fn("pnpm")
        if pnpm_bin is None:
            results["frontend"] = "skipped (pnpm не найден)"
            if strict:
                raise RuntimeError("pnpm не найден в PATH для бутстрапа frontend/node_modules")
        else:
            ok = False
            for pnpm_args in (
                [pnpm_bin, "install", "--frozen-lockfile", "--offline"],
                [pnpm_bin, "install", "--frozen-lockfile", "--prefer-offline"],
            ):
                proc = run_fn(pnpm_args, cwd=str(frontend_dir), capture_output=True, text=True)
                if proc.returncode == 0:
                    ok = True
                    break
            if ok:
                results["frontend"] = "ok"
            else:
                results["frontend"] = "failed"
                if strict:
                    raise RuntimeError("Не удалось выполнить pnpm install в новом worktree")

    return results


def _branch_exists(repo_root: Path, branch: str) -> bool:
    cmd = [
        "git",
        "-C",
        str(repo_root),
        "show-ref",
        "--verify",
        "--quiet",
        "--",
        f"refs/heads/{branch}",
    ]
    proc = subprocess.run(cmd, check=False)  # noqa: S603
    return proc.returncode == 0


def _current_branch(repo_root: Path) -> str:
    try:
        proc = subprocess.run(  # noqa: S603
            ["git", "-C", str(repo_root), "rev-parse", "--abbrev-ref", "HEAD"],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        return proc.stdout.strip() if proc.returncode == 0 else "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def parse_port_offset_arg(raw: str) -> int | None:
    """Разбирает значение --port-offset: 'auto' -> None, неотрицательное целое -> int."""
    cleaned = raw.strip().lower()
    if cleaned == "auto":
        return None
    try:
        value = int(cleaned)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"Некорректный --port-offset: {raw!r} (укажите 'auto' или целое >= 0)"
        ) from exc
    if value < 0:
        raise argparse.ArgumentTypeError(f"--port-offset не может быть отрицательным: {value}")
    return value


def cmd_new(repo_root: Path, args: argparse.Namespace) -> int:
    """Создаёт изолированный git worktree, .env, карточку потока, зависимости и БД."""
    primary_root = resolve_primary_repo_root(repo_root)
    base_ref = validate_git_ref_name(args.base, label="базовой ветки")
    spec = build_worktree_spec(primary_root, args.slug, branch=args.branch)
    if spec.worktree_dir.exists():
        print(f"Ошибка: каталог worktree уже существует: {spec.worktree_dir}", file=sys.stderr)
        return 1

    resolved_offset = (
        find_free_port_offset(primary_root) if args.port_offset is None else int(args.port_offset)
    )

    spec.worktree_dir.parent.mkdir(parents=True, exist_ok=True)
    if _branch_exists(primary_root, spec.branch):
        git_cmd = [
            "git",
            "-C",
            str(primary_root),
            "worktree",
            "add",
            "--",
            str(spec.worktree_dir),
            spec.branch,
        ]
    else:
        git_cmd = [
            "git",
            "-C",
            str(primary_root),
            "worktree",
            "add",
            "-b",
            spec.branch,
            "--",
            str(spec.worktree_dir),
            base_ref,
        ]
    subprocess.run(git_cmd, check=True)  # noqa: S603

    base_env_path = (
        primary_root / ".env"
        if (primary_root / ".env").is_file()
        else (primary_root / "deploy" / ".env.example")
    )
    base_env_text = base_env_path.read_text(encoding="utf-8") if base_env_path.is_file() else ""
    rendered_env = render_isolated_dotenv(
        base_env_text,
        spec,
        port_offset=resolved_offset,
        db_mode=args.db_mode,
    )
    wt_env_path = spec.worktree_dir / ".env"
    _write_secret_file_atomic(wt_env_path, rendered_env)

    # Карточка потока создаётся строго внутри нового worktree, не загрязняя корень репозитория.
    tpl_path = spec.worktree_dir / "memory-bank" / "streams" / "_TEMPLATE.md"
    if not tpl_path.is_file():
        tpl_path = primary_root / "memory-bank" / "streams" / "_TEMPLATE.md"
    tpl_text = tpl_path.read_text(encoding="utf-8") if tpl_path.is_file() else ""
    card_text = render_stream_card(tpl_text, spec)
    if not spec.stream_file.exists():
        spec.stream_file.parent.mkdir(parents=True, exist_ok=True)
        spec.stream_file.write_text(card_text, encoding="utf-8")

    bootstrap_status = {"backend": "skipped", "frontend": "skipped"}
    if not args.no_bootstrap:
        bootstrap_status = bootstrap_dependencies(
            spec.worktree_dir,
            strict=bool(args.strict_bootstrap),
        )

    db_ready = False
    if not args.no_db:
        db_ready = _ensure_postgres_databases(primary_root, spec, db_mode=args.db_mode)

    ports = compute_ports(resolved_offset)
    print(f"Worktree готов: {spec.worktree_dir}")
    print(f"  Ветка:       {spec.branch}")
    print(f"  Compose:     {spec.compose_project}")
    print(
        f"  Порты:       offset={resolved_offset} "
        f"(api={ports['BERRY_API_PORT']}, ui={ports['BERRY_FRONTEND_PORT']}, "
        f"pg={ports['BERRY_POSTGRES_PORT']})"
    )
    print(f"  Поток:       {spec.stream_file}")
    print(
        f"  Зависимости: backend={bootstrap_status['backend']}, "
        f"frontend={bootstrap_status['frontend']}"
    )
    print(
        f"  БД ({args.db_mode}): {spec.main_db}, {spec.eval_db} "
        f"({'мигрированы' if db_ready else 'отложены'})"
    )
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
    """Показывает список активных git worktree, их Compose-проектов, портов и БД."""
    primary_root = resolve_primary_repo_root(repo_root)
    proc = subprocess.run(  # noqa: S603
        ["git", "-C", str(primary_root), "worktree", "list", "--porcelain"],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
    )
    lock_info = read_primary_lock(primary_root)
    items: list[dict[str, Any]] = []
    for entry in parse_porcelain_worktrees(proc.stdout):
        wt_path = Path(entry.get("worktree", "")).resolve()
        branch = entry.get("branch", "detached").removeprefix("refs/heads/")
        is_primary = wt_path == primary_root
        meta = read_safe_env_metadata(wt_path / ".env")
        db_name = meta.get("_database_name") or meta.get("POSTGRES_DB") or "-"
        compose_project = meta.get("COMPOSE_PROJECT_NAME") or ("berry" if is_primary else "-")
        api_port = meta.get("BERRY_API_PORT") or ("8000" if is_primary else "-")
        fe_port = meta.get("BERRY_FRONTEND_PORT") or ("5173" if is_primary else "-")
        pg_port = meta.get("BERRY_POSTGRES_PORT") or ("5433" if is_primary else "-")
        items.append(
            {
                "path": str(wt_path),
                "branch": branch,
                "database": db_name,
                "compose_project": compose_project,
                "api_port": api_port,
                "frontend_port": fe_port,
                "postgres_port": pg_port,
                "is_primary": is_primary,
                "primary_lock": lock_info if is_primary else None,
            }
        )

    if args.json:
        print(json.dumps(items, ensure_ascii=False, indent=2))
        return 0

    print(f"{'Ветка':<30} {'Compose':<24} {'API/UI/PG':<17} {'База Postgres':<24} Путь")
    print("-" * 124)
    for it in items:
        ports_col = f"{it['api_port']}/{it['frontend_port']}/{it['postgres_port']}"
        print(
            f"{it['branch']:<30} {it['compose_project']:<24} "
            f"{ports_col:<17} {it['database']:<24} {it['path']}"
        )
    if lock_info is not None:
        owner = lock_info.get("owner", "unknown")
        reason = lock_info.get("reason", "")
        suffix = f" ({reason})" if reason else ""
        print(f"\n[LOCK] Корневое дерево заблокировано: owner={owner}{suffix}")
    return 0


def cmd_rm(repo_root: Path, args: argparse.Namespace) -> int:
    """Останавливает Compose-стек worktree, удаляет git worktree и временные БД."""
    primary_root = resolve_primary_repo_root(repo_root)
    spec = build_worktree_spec(primary_root, args.slug)

    compose_cleaned = False
    if not args.no_compose:
        compose_cleaned = _teardown_worktree_compose(primary_root, spec)

    if spec.worktree_dir.exists():
        git_cmd = ["git", "-C", str(primary_root), "worktree", "remove"]
        if args.force:
            git_cmd.append("--force")
        git_cmd.append(str(spec.worktree_dir))
        subprocess.run(git_cmd, check=True)  # noqa: S603

    subprocess.run(  # noqa: S603
        ["git", "-C", str(primary_root), "worktree", "prune"],  # noqa: S607
        check=False,
    )

    dropped = False
    if not args.no_db:
        dropped = _drop_postgres_databases(primary_root, spec)

    print(
        f"Worktree '{spec.kebab_slug}' удалён "
        f"(compose: {'очищен' if compose_cleaned else 'пропущен'}, "
        f"временные БД: {'удалены' if dropped else 'пропущены'})."
    )
    return 0


def _resolve_lock_owner(explicit_owner: str | None) -> str:
    return (
        explicit_owner
        or os.environ.get("BERRY_PRIMARY_LOCK_OWNER")
        or os.environ.get("USER")
        or "local-session"
    ).strip()


def cmd_lock(repo_root: Path, args: argparse.Namespace) -> int:
    """Устанавливает локальную блокировку корневого дерева в .git/berry-primary-tree.lock."""
    primary_root = resolve_primary_repo_root(repo_root)
    lock_file = primary_lock_path(primary_root)
    owner = _resolve_lock_owner(args.owner)
    existing = read_primary_lock(primary_root)
    if existing is not None and not args.force and existing.get("owner") != owner:
        print(
            f"Ошибка: корневое дерево уже заблокировано владельцем {existing.get('owner')!r} "
            f"({existing.get('reason') or 'без причины'}). "
            "Используйте --force для переопределения.",
            file=sys.stderr,
        )
        return 1

    payload = {
        "owner": owner,
        "reason": (args.reason or "").strip(),
        "branch": _current_branch(primary_root),
        "pid": os.getpid(),
        "created_at": datetime.now(UTC).isoformat(),
    }
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    lock_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Корневое дерево заблокировано: owner={owner}, file={lock_file}")
    return 0


def cmd_unlock(repo_root: Path, args: argparse.Namespace) -> int:
    """Снимает локальную блокировку корневого дерева (требует совпадения владельца или --force)."""
    primary_root = resolve_primary_repo_root(repo_root)
    lock_file = primary_lock_path(primary_root)
    existing = read_primary_lock(primary_root)
    if existing is None:
        print("Блокировка корневого дерева не установлена.")
        return 0
    effective_owner = _resolve_lock_owner(args.owner)
    if not args.force and existing.get("owner") != effective_owner:
        print(
            f"Ошибка: блокировка принадлежит {existing.get('owner')!r}, а не {effective_owner!r}. "
            "Передайте совпадающий --owner или --force.",
            file=sys.stderr,
        )
        return 1
    lock_file.unlink(missing_ok=True)
    print("Блокировка корневого дерева снята.")
    return 0


def cmd_env_get(repo_root: Path, args: argparse.Namespace) -> int:
    """Печатает валидированное значение разрешённого несекретного ключа из env или .env."""
    key = args.key.strip()
    if key not in SAFE_QUERY_KEYS:
        print(
            f"Ошибка: ключ {key!r} не входит в белый список несекретных параметров.",
            file=sys.stderr,
        )
        return 2

    raw_shell = os.environ.get(key)
    if raw_shell:
        validated_shell = validate_safe_env_value(key, raw_shell)
        if validated_shell is None:
            print(
                f"Ошибка: небезопасное значение переменной окружения {key}.",
                file=sys.stderr,
            )
            return 2
        print(validated_shell)
        return 0

    if key == "EVAL_DB":
        shell_eval_url = os.environ.get("EVAL_DATABASE_URL")
        if shell_eval_url:
            db_name = _extract_safe_db_name(shell_eval_url)
            if db_name is None:
                print("Ошибка: некорректное имя БД в EVAL_DATABASE_URL.", file=sys.stderr)
                return 2
            print(db_name)
            return 0

    meta = read_safe_env_metadata(repo_root / ".env")
    val = meta.get(key)
    if val:
        print(val)
        return 0

    if args.default is not None:
        if args.default == "":
            print("")
            return 0
        validated_default = validate_safe_env_value(key, args.default)
        if validated_default is None:
            print(f"Ошибка: некорректное значение --default для {key}.", file=sys.stderr)
            return 2
        print(validated_default)
        return 0
    return 0


def _resolve_eval_database_url(repo_root: Path) -> str:
    """Возвращает EVAL_DATABASE_URL (shell > .env > дефолт с портом/БД текущего дерева)."""
    eval_url = os.environ.get("EVAL_DATABASE_URL")
    if eval_url:
        return eval_url
    urls = _read_db_urls_from_dotenv(repo_root / ".env")
    if urls.get("EVAL_DATABASE_URL"):
        return urls["EVAL_DATABASE_URL"]
    meta = read_safe_env_metadata(repo_root / ".env")
    pg_port = (
        validate_safe_env_value("BERRY_POSTGRES_PORT", os.environ.get("BERRY_POSTGRES_PORT", ""))
        or meta.get("BERRY_POSTGRES_PORT")
        or "5433"
    )
    eval_db = (
        validate_safe_env_value("EVAL_DB", os.environ.get("EVAL_DB", ""))
        or meta.get("EVAL_DB")
        or "berry_eval"
    )
    return f"postgresql+asyncpg://berry:berry@localhost:{pg_port}/{eval_db}"


def cmd_ensure_eval_db(
    repo_root: Path,
    _args: argparse.Namespace,
    *,
    run_fn: Callable[..., subprocess.CompletedProcess[Any]] = subprocess.run,
) -> int:
    """Гарантирует существование и миграции eval-БД (`berry_eval*`) в активном Postgres."""
    eval_url = _resolve_eval_database_url(repo_root)
    eval_db = _extract_safe_db_name(eval_url)
    if eval_db is None or not EVAL_DB_RE.fullmatch(eval_db):
        print(
            "Ошибка: недопустимое имя eval-БД (разрешены только berry_eval и berry_eval_wt_*).",
            file=sys.stderr,
        )
        return 2

    meta = read_safe_env_metadata(repo_root / ".env")
    pg_user = _resolve_pg_user(repo_root)
    wt_project = validate_safe_env_value(
        "COMPOSE_PROJECT_NAME", os.environ.get("COMPOSE_PROJECT_NAME", "")
    ) or meta.get("COMPOSE_PROJECT_NAME")
    wt_pg_port = meta.get("BERRY_POSTGRES_PORT")
    try:
        parsed_port = urlsplit(eval_url).port
    except ValueError:
        print("Ошибка: некорректный порт в EVAL_DATABASE_URL.", file=sys.stderr)
        return 2
    url_port = str(parsed_port or 5433)

    # В режиме shared EVAL_DATABASE_URL указывает на корневой Postgres (обычно 5433),
    # а в режиме isolated — на собственный Compose-проект worktree.
    primary_root = resolve_primary_repo_root(repo_root)
    use_worktree_compose = bool(wt_project) and (
        repo_root.resolve() == primary_root or (wt_pg_port is not None and url_port == wt_pg_port)
    )
    compose = (
        _compose_cmd(repo_root, project_name=wt_project)
        if use_worktree_compose
        else _compose_cmd(primary_root)
    )

    ps_proc = run_fn(
        [*compose, "ps", "--status", "running", "--services", "postgres"],
        capture_output=True,
        text=True,
        check=False,
    )
    if ps_proc.returncode != 0 or "postgres" not in ps_proc.stdout.split():
        print("eval: сервис postgres не запущен, поднимаю его")
        run_fn([*compose, "up", "-d", "--wait", "postgres"], check=True)

    query = f"SELECT 1 FROM pg_database WHERE datname = '{eval_db}'"  # noqa: S608
    exists_proc = run_fn(
        [
            *compose,
            "exec",
            "-T",
            "postgres",
            "psql",
            "-U",
            pg_user,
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
        run_fn(
            [
                *compose,
                "exec",
                "-T",
                "postgres",
                "psql",
                "-U",
                pg_user,
                "-d",
                "postgres",
                "-c",
                f"CREATE DATABASE {eval_db}",
            ],
            check=True,
        )

    env = dict(os.environ, BERRY_DATABASE_URL=eval_url)
    cargo_bin = shutil.which("cargo") or str(Path.home() / ".cargo" / "bin" / "cargo")
    proc = run_fn(
        [cargo_bin, "run", "--bin", "berry", "--", "migrate"],
        cwd=str(repo_root / "backend"),
        env=env,
        check=False,
    )
    return int(proc.returncode)


def cmd_run_eval(
    repo_root: Path,
    args: argparse.Namespace,
    *,
    run_fn: Callable[..., subprocess.CompletedProcess[Any]] = subprocess.run,
) -> int:
    """Запускает строго `evals.runner` с BERRY_DATABASE_URL=EVAL_DATABASE_URL без печати URL."""
    eval_url = _resolve_eval_database_url(repo_root)
    eval_db = _extract_safe_db_name(eval_url)
    if eval_db is None or not EVAL_DB_RE.fullmatch(eval_db):
        print(
            "Ошибка: недопустимое имя eval-БД (разрешены только berry_eval и berry_eval_wt_*).",
            file=sys.stderr,
        )
        return 2

    cargo_bin = shutil.which("cargo") or str(Path.home() / ".cargo" / "bin" / "cargo")
    cmd = [cargo_bin, "run", "--bin", "berry", "--", "eval", "--provider", args.provider]
    if args.case:
        if not SAFE_CASE_RE.fullmatch(args.case):
            print("Ошибка: некорректное имя сценария --case.", file=sys.stderr)
            return 2
        cmd.extend(["--case", args.case])

    env = dict(os.environ, BERRY_DATABASE_URL=eval_url)
    proc = run_fn(cmd, cwd=str(repo_root / "backend"), env=env, check=False)
    return int(proc.returncode)


def main(argv: list[str] | None = None) -> int:
    """Точка входа CLI менеджера параллельных git worktree."""
    parser = argparse.ArgumentParser(
        description="Управление изолированными git worktree для berry."
    )
    parser.add_argument("--repo-root", type=Path, default=None, help="Корень репозитория.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_new = sub.add_parser("new", help="Создать изолированный worktree + .env + зависимости + БД.")
    p_new.add_argument("slug", help="Короткий идентификатор задачи (например, auth-hardening).")
    p_new.add_argument("--base", default="trunk", help="Базовая ветка (по умолчанию trunk).")
    p_new.add_argument("--branch", default=None, help="Явное имя ветки (по умолчанию feat/<slug>).")
    p_new.add_argument(
        "--no-db", action="store_true", help="Не создавать и не мигрировать БД в Postgres."
    )
    p_new.add_argument(
        "--db-mode",
        choices=("shared", "isolated"),
        default="shared",
        help="Режим БД: shared (БД в корневом Postgres) или isolated (свой Postgres Compose).",
    )
    p_new.add_argument(
        "--port-offset",
        type=parse_port_offset_arg,
        default=None,
        help="Сдвиг портов: 'auto' (по умолчанию) или целое число >= 0 (0 отключает сдвиг).",
    )
    p_new.add_argument(
        "--no-bootstrap",
        action="store_true",
        help="Не разворачивать backend/.venv и frontend/node_modules после создания worktree.",
    )
    p_new.add_argument(
        "--strict-bootstrap",
        action="store_true",
        help="Падать с ошибкой, если бутстрап backend/.venv или frontend/node_modules не удался.",
    )

    p_list = sub.add_parser("list", help="Показать список активных worktree, их портов и БД.")
    p_list.add_argument("--json", action="store_true", help="Вывести в формате JSON.")

    p_rm = sub.add_parser("rm", help="Удалить worktree, его Compose-стек и временные БД Postgres.")
    p_rm.add_argument("slug", help="Короткий идентификатор задачи.")
    p_rm.add_argument("--force", action="store_true", help="Принудительно удалить worktree.")
    p_rm.add_argument("--no-db", action="store_true", help="Не обращаться к Postgres при удалении.")
    p_rm.add_argument(
        "--no-compose",
        action="store_true",
        help="Не вызывать docker compose down -v при удалении.",
    )
    p_rm.add_argument(
        "--keep-stream",
        action="store_true",
        help="Флаг совместимости (корневой memory-bank/streams/ больше не затрагивается).",
    )

    p_lock = sub.add_parser("lock", help="Заблокировать корневое рабочее дерево от чужих правок.")
    p_lock.add_argument("--owner", default=None, help="Идентификатор владельца блокировки.")
    p_lock.add_argument("--reason", default="", help="Краткая причина блокировки.")
    p_lock.add_argument("--force", action="store_true", help="Перезаписать текущую блокировку.")

    p_unlock = sub.add_parser("unlock", help="Снять блокировку корневого рабочего дерева.")
    p_unlock.add_argument("--owner", default=None, help="Ожидаемый владелец блокировки.")
    p_unlock.add_argument("--force", action="store_true", help="Принудительно снять блокировку.")

    p_env = sub.add_parser("env-get", help="Прочитать несекретный параметр изоляции из .env.")
    p_env.add_argument("key", help="Имя ключа из белого списка несекретных параметров.")
    p_env.add_argument("--default", default=None, help="Значение по умолчанию.")

    sub.add_parser(
        "ensure-eval-db",
        help="Создать и мигрировать eval-БД в активном Postgres (root или worktree).",
    )

    p_run_eval = sub.add_parser(
        "run-eval",
        help="Запустить evals.runner против EVAL_DATABASE_URL без печати URL.",
    )
    p_run_eval.add_argument(
        "--provider",
        choices=("fake", "real"),
        default="fake",
        help="Провайдер eval-набора (fake или real).",
    )
    p_run_eval.add_argument("--case", default=None, help="Имя отдельного сценария eval.")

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
    if args.command == "lock":
        return cmd_lock(repo_root, args)
    if args.command == "unlock":
        return cmd_unlock(repo_root, args)
    if args.command == "env-get":
        return cmd_env_get(repo_root, args)
    if args.command == "ensure-eval-db":
        return cmd_ensure_eval_db(repo_root, args)
    if args.command == "run-eval":
        return cmd_run_eval(repo_root, args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
