#!/usr/bin/env python3
"""Быстрый статический архитектурный линтер кодовой базы berry (Backend AST + Frontend TS).

Правила:
- ARCH-BE-001: Границы импортов между серверными слоями `backend/app/*`:
  * `app.core` не импортирует другие пакеты `app.*`;
  * `app.events` импортирует только `app.core` и `app.events`;
  * не-API пакеты (`core`, `events`, `identity`, `observability`, `worker`, `agent`,
    `tools`, `office`, `workflow`, `coo`) не импортируют `app.api`.
- ARCH-BE-002: Запрет прямых проверок ролей доступа (`.role ==`, `.role !=`, `.role in`)
  в `backend/app/api/routes/*.py` в обход `app.identity.policy`.
- ARCH-BE-003: Запрет `datetime.utcnow` и отладочного `print(` в `backend/app/` (кроме `app/cli/`).
- ARCH-FE-001: Изоляция клиентских поверхностей — `frontend/src/surfaces/<surfaceA>/*`
  не может напрямую импортировать `frontend/src/surfaces/<surfaceB>/*`.
- ARCH-FE-002: Запрет хранения секретов, токенов и сессий в `localStorage` / `sessionStorage`.
"""

from __future__ import annotations

import argparse
import ast
import os
import re
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

NON_API_BACKEND_PACKAGES = frozenset(
    {
        "core",
        "events",
        "identity",
        "observability",
        "worker",
        "agent",
        "tools",
        "office",
        "workflow",
        "coo",
    }
)

# Имена локальных переменных сообщений диалога LLM, где `.role` — это роль реплики чата
# (`user`/`assistant`/`tool`), а не роль RBAC участника workspace.
CHAT_MESSAGE_IDENTIFIERS = frozenset({"message", "msg", "item", "turn_message"})

# Документированные переходные исключения v1 -> v2, закрываемые задачами berry-v2-architecture.
# Ключ: (код_правила, путь_относительно_корня). Любое новое нарушение вне этого списка блокирует CI.
KNOWN_EXCEPTIONS: dict[tuple[str, str], str] = {
    (
        "ARCH-BE-001",
        "backend/app/core/db.py",
    ): "Ленивая остановка SSE-fanout при закрытии БД (задача рефакторинга lifecycle v2).",
    (
        "ARCH-BE-002",
        "backend/app/api/routes/members.py",
    ): "Переходная проверка Role.OWNER в участниках до полной миграции policy v2.",
    (
        "ARCH-BE-002",
        "backend/app/api/routes/events.py",
    ): "Переходный фильтр журнала до завершения фильтрации restricted-проектов в policy v2.",
    (
        "ARCH-FE-001",
        "frontend/src/surfaces/project-settings/ModelsSection.tsx",
    ): "Переходный импорт ChainEditor до консолидации настроек в задаче 9.4/9.7 v2.",
    (
        "ARCH-FE-001",
        "frontend/src/surfaces/project-settings/ProjectSettingsSurface.tsx",
    ): "Переходный импорт карточек project-tools до слияния /tools в /settings (задача 9.4 v2).",
    (
        "ARCH-FE-001",
        "frontend/src/surfaces/project-settings/RolesSection.tsx",
    ): "Переходный импорт ChainEditor из model-providers до выноса в features/ (задача 9.7 v2).",
    (
        "ARCH-FE-001",
        "frontend/src/surfaces/project-settings/use-model-options.ts",
    ): "Переходный импорт API моделей до перевода на React Query (задача 9.2 v2).",
    (
        "ARCH-FE-001",
        "frontend/src/surfaces/workflow-graph/WorkflowGraphSurface.tsx",
    ): "Переходный импорт хука артефактов до перевода поверхностей на React Query (задача 9.6 v2).",
    (
        "ARCH-FE-001",
        "frontend/src/surfaces/workflow-graph/use-workflow-graph.ts",
    ): "Переходный импорт хука прогона до перевода поверхностей на React Query (задача 9.6 v2).",
}

TS_IMPORT_RE = re.compile(
    r"""(?:import|export)\s+(?:[^'"]*?\s+from\s+)?['"]([^'"]+)['"]|import\(\s*['"]([^'"]+)['"]\s*\)"""
)
WEB_STORAGE_CALL_RE = re.compile(
    r"""\b(localStorage|sessionStorage)\s*(?:\.\s*(setItem|getItem|removeItem)\s*\(\s*(['"`])([^'"`]*)\3|\[\s*(['"`])([^'"`]*)\5\s*\])"""
)
WEB_STORAGE_RAW_RE = re.compile(r"\b(localStorage|sessionStorage)\b")

ALLOWED_UI_STORAGE_PREFIXES = (
    "berry:ui:",
    "berry-ui-",
    "berry.theme",
    "berry.sidebar",
    "berry.split",
    "berry.office",
    "berry.layout",
    "theme",
    "color-scheme",
    "split-pane",
    "sidebar",
)
ALLOWED_UI_STORAGE_MODULES = frozenset(
    {
        "frontend/src/app/theme/ThemeProvider.tsx",
        "frontend/src/app/layout/AppLayout.tsx",
        "frontend/src/app/layout/OfficeLayout.tsx",
        "frontend/src/design/components/SplitPane.tsx",
    }
)
FORBIDDEN_STORAGE_SUBSTRINGS = (
    "token",
    "secret",
    "api_key",
    "apikey",
    "private_key",
    "master_key",
    "password",
    "session",
    "auth",
    "csrf",
    "pat",
)


@dataclass(frozen=True)
class ArchViolation:
    """Одно нарушение архитектурного правила."""

    rule: str
    rel_path: str
    line: int
    message: str
    fix_hint: str

    def format(self) -> str:
        return f"[{self.rule}] {self.rel_path}:{self.line} — {self.message} -> {self.fix_hint}"


def _resolve_app_target_pkg(
    current_pkg: str, current_parts: tuple[str, ...], node: ast.AST
) -> list[tuple[str, int]]:
    """Возвращает список (целевой_топ_пакет_app, номер_строки) для import/import-from."""
    targets: list[tuple[str, int]] = []
    if isinstance(node, ast.Import):
        for alias in node.names:
            parts = alias.name.split(".")
            if len(parts) >= 2 and parts[0] == "app":
                targets.append((parts[1], node.lineno))
    elif isinstance(node, ast.ImportFrom):
        if node.level == 0 and node.module:
            parts = node.module.split(".")
            if len(parts) >= 2 and parts[0] == "app":
                targets.append((parts[1], node.lineno))
            elif parts == ["app"]:
                for alias in node.names:
                    targets.append((alias.name, node.lineno))
        elif node.level and node.level > 0:
            # current_parts: ("app", "core", "db") -> пакет модуля ("app", "core")
            pkg_parts = current_parts[:-1]
            ascend = node.level - 1
            base = pkg_parts[: max(0, len(pkg_parts) - ascend)]
            mod_parts = list(base) + (node.module.split(".") if node.module else [])
            if len(mod_parts) >= 2 and mod_parts[0] == "app":
                targets.append((mod_parts[1], node.lineno))
            elif mod_parts == ["app"]:
                for alias in node.names:
                    targets.append((alias.name, node.lineno))
    return targets


def _extract_role_owner_name(expr: ast.AST) -> str | None:
    """Возвращает имя корня `<obj>` для выражений `<obj>.role` и `<obj>.role.value`."""
    target = expr
    if isinstance(target, ast.Attribute) and target.attr == "value":
        target = target.value
    if isinstance(target, ast.Attribute) and target.attr == "role":
        cur = target.value
        while isinstance(cur, ast.Attribute):
            cur = cur.value
        if isinstance(cur, ast.Name):
            return cur.id
        return "<expr>"
    return None


def check_backend_architecture(repo_root: Path) -> list[ArchViolation]:
    """Проверяет правила ARCH-BE-001, ARCH-BE-002 и ARCH-BE-003 на backend/app/."""
    violations: list[ArchViolation] = []
    app_dir = repo_root / "backend" / "app"
    if not app_dir.is_dir():
        return violations

    for py_file in sorted(app_dir.rglob("*.py")):
        rel_path = py_file.relative_to(repo_root).as_posix()
        rel_to_backend = py_file.relative_to(repo_root / "backend")
        parts = tuple(rel_to_backend.with_suffix("").parts)  # ("app", "<pkg>", ...)
        if len(parts) < 2:
            continue
        top_pkg = parts[1]
        is_route_file = len(parts) >= 3 and parts[1] == "api" and parts[2] == "routes"
        is_cli_file = top_pkg == "cli"

        source = py_file.read_text(encoding="utf-8", errors="replace")
        try:
            tree = ast.parse(source, filename=rel_path)
        except SyntaxError as exc:
            violations.append(
                ArchViolation(
                    rule="ARCH-BE-SYNTAX",
                    rel_path=rel_path,
                    line=exc.lineno or 1,
                    message=f"синтаксическая ошибка Python: {exc.msg}",
                    fix_hint="Исправьте синтаксис модуля.",
                )
            )
            continue

        for node in ast.walk(tree):
            # ARCH-BE-001: границы импортов слоёв.
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for target_pkg, lineno in _resolve_app_target_pkg(top_pkg, parts, node):
                    if target_pkg == top_pkg:
                        continue
                    if top_pkg == "core":
                        if ("ARCH-BE-001", rel_path) in KNOWN_EXCEPTIONS:
                            continue
                        violations.append(
                            ArchViolation(
                                rule="ARCH-BE-001",
                                rel_path=rel_path,
                                line=lineno,
                                message=(
                                    f"пакет app.core импортирует верхний слой app.{target_pkg}"
                                ),
                                fix_hint=(
                                    "Ядро app.core не должно зависеть от других пакетов app.*; "
                                    "инвертируйте зависимость."
                                ),
                            )
                        )
                    elif top_pkg == "events" and target_pkg != "core":
                        if ("ARCH-BE-001", rel_path) in KNOWN_EXCEPTIONS:
                            continue
                        violations.append(
                            ArchViolation(
                                rule="ARCH-BE-001",
                                rel_path=rel_path,
                                line=lineno,
                                message=f"пакет app.events импортирует app.{target_pkg}",
                                fix_hint=("Журнал app.events может зависеть только от app.core."),
                            )
                        )
                    elif top_pkg in NON_API_BACKEND_PACKAGES and target_pkg == "api":
                        if ("ARCH-BE-001", rel_path) in KNOWN_EXCEPTIONS:
                            continue
                        violations.append(
                            ArchViolation(
                                rule="ARCH-BE-001",
                                rel_path=rel_path,
                                line=lineno,
                                message=(f"пакет app.{top_pkg} импортирует HTTP-слой app.api"),
                                fix_hint="Перенесите общий контракт или сервис ниже app.api.",
                            )
                        )

            # ARCH-BE-002: запрет прямых проверок .role в api/routes/*.py.
            if is_route_file and isinstance(node, ast.Compare):
                if ("ARCH-BE-002", rel_path) not in KNOWN_EXCEPTIONS:
                    operands = [node.left, *node.comparators]
                    for operand in operands:
                        owner = _extract_role_owner_name(operand)
                        if owner is not None and owner not in CHAT_MESSAGE_IDENTIFIERS:
                            violations.append(
                                ArchViolation(
                                    rule="ARCH-BE-002",
                                    rel_path=rel_path,
                                    line=node.lineno,
                                    message=(
                                        f"прямая проверка '{owner}.role' в маршруте "
                                        "в обход policy-слоя"
                                    ),
                                    fix_hint=("Вынесите правило доступа в app/identity/policy.py."),
                                )
                            )
                            break

            # ARCH-BE-003: запрет datetime.utcnow и голого print() вне app/cli/.
            if isinstance(node, ast.Attribute) and node.attr == "utcnow":
                violations.append(
                    ArchViolation(
                        rule="ARCH-BE-003",
                        rel_path=rel_path,
                        line=node.lineno,
                        message="использование устаревшего naive datetime.utcnow",
                        fix_hint="Используйте datetime.now(datetime.UTC).",
                    )
                )
            if (
                not is_cli_file
                and isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "print"
            ):
                violations.append(
                    ArchViolation(
                        rule="ARCH-BE-003",
                        rel_path=rel_path,
                        line=node.lineno,
                        message="вызов print() в серверном runtime-коде",
                        fix_hint="Используйте структурный логгер app.core.logging.get_logger().",
                    )
                )

    return violations


def _resolve_surface_import(
    importer_file: Path,
    surfaces_root: Path,
    specifier: str,
) -> str | None:
    """Возвращает `<targetSurface>`, если импорт ведёт в `surfaces/<targetSurface>/...`."""
    clean = specifier.strip()
    if not clean:
        return None

    resolved: Path | None = None
    if clean.startswith("."):
        resolved = (importer_file.parent / clean).resolve()
    else:
        for prefix in ("@/surfaces/", "src/surfaces/", "surfaces/"):
            if clean.startswith(prefix):
                tail = clean[len(prefix) :]
                first_seg = tail.split("/", 1)[0]
                if "/" in tail and (surfaces_root / first_seg).is_dir():
                    return first_seg
                return None

    if resolved is None:
        return None
    try:
        rel_to_surfaces = resolved.relative_to(surfaces_root.resolve())
    except ValueError:
        return None

    parts = rel_to_surfaces.parts
    # Файл в корне surfaces/ (например, ../surface-state) имеет len(parts) == 1 и разрешён.
    if len(parts) >= 2 and (surfaces_root / parts[0]).is_dir():
        return parts[0]
    return None


TS_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)


def _strip_ts_comments_preserve_lines(text: str) -> list[str]:
    """Удаляет /* ... */ и // комментарии, сохраняя точные номера строк."""
    without_blocks = TS_BLOCK_COMMENT_RE.sub(
        lambda m: "\n" * m.group(0).count("\n"),
        text,
    )
    out: list[str] = []
    for raw in without_blocks.splitlines():
        idx = raw.find("//")
        out.append(raw[:idx] if idx != -1 else raw)
    return out


def check_frontend_architecture(repo_root: Path) -> list[ArchViolation]:
    """Проверяет правила ARCH-FE-001 и ARCH-FE-002 на frontend/src/."""
    violations: list[ArchViolation] = []
    src_dir = repo_root / "frontend" / "src"
    if not src_dir.is_dir():
        return violations

    surfaces_root = src_dir / "surfaces"

    for ts_file in sorted(src_dir.rglob("*")):
        if not ts_file.is_file() or ts_file.suffix not in (".ts", ".tsx"):
            continue
        if ts_file.name.endswith((".test.ts", ".test.tsx", ".spec.ts", ".spec.tsx")):
            continue

        rel_path = ts_file.relative_to(repo_root).as_posix()
        text = ts_file.read_text(encoding="utf-8", errors="replace")

        current_surface: str | None = None
        if surfaces_root.is_dir():
            try:
                rel_surf = ts_file.relative_to(surfaces_root)
                if len(rel_surf.parts) >= 2:
                    current_surface = rel_surf.parts[0]
            except ValueError:
                current_surface = None

        for lineno, line in enumerate(_strip_ts_comments_preserve_lines(text), start=1):
            if not line.strip():
                continue

            # ARCH-FE-001: запрет кросс-импортов между поверхностями.
            if current_surface is not None:
                for imp_match in TS_IMPORT_RE.finditer(line):
                    spec = imp_match.group(1) or imp_match.group(2) or ""
                    target_surface = _resolve_surface_import(ts_file, surfaces_root, spec)
                    if target_surface is not None and target_surface != current_surface:
                        if ("ARCH-FE-001", rel_path) in KNOWN_EXCEPTIONS:
                            continue
                        violations.append(
                            ArchViolation(
                                rule="ARCH-FE-001",
                                rel_path=rel_path,
                                line=lineno,
                                message=(
                                    f"поверхность '{current_surface}' напрямую импортирует "
                                    f"соседнюю поверхность '{target_surface}' ('{spec}')"
                                ),
                                fix_hint=(
                                    "Поверхности изолированы: вынесите общие примитивы в "
                                    "frontend/src/design/ или frontend/src/features/."
                                ),
                            )
                        )

            # ARCH-FE-002: запрет секретов и токенов в localStorage / sessionStorage.
            if WEB_STORAGE_RAW_RE.search(line):
                if ("ARCH-FE-002", rel_path) in KNOWN_EXCEPTIONS:
                    continue
                call_matches = list(WEB_STORAGE_CALL_RE.finditer(line))
                if not call_matches:
                    lowered_line = line.lower()
                    has_secret_ident = any(w in lowered_line for w in FORBIDDEN_STORAGE_SUBSTRINGS)
                    if rel_path in ALLOWED_UI_STORAGE_MODULES and not has_secret_ident:
                        continue
                    violations.append(
                        ArchViolation(
                            rule="ARCH-FE-002",
                            rel_path=rel_path,
                            line=lineno,
                            message=("обращение к Web Storage без явного ключа UI-настройки"),
                            fix_hint=(
                                "Сессия живёт в httpOnly cookie; для UI-настроек темы/панелей "
                                "используйте строковый ключ с префиксом 'berry:ui:'."
                            ),
                        )
                    )
                    continue
                for cm in call_matches:
                    storage_name = cm.group(1)
                    key_name = (cm.group(4) or cm.group(6) or "").lower()
                    has_secret_word = any(w in key_name for w in FORBIDDEN_STORAGE_SUBSTRINGS)
                    has_allowed_prefix = key_name.startswith(ALLOWED_UI_STORAGE_PREFIXES)
                    if has_secret_word or not has_allowed_prefix:
                        violations.append(
                            ArchViolation(
                                rule="ARCH-FE-002",
                                rel_path=rel_path,
                                line=lineno,
                                message=f"запрещённый ключ '{key_name}' в {storage_name}",
                                fix_hint=(
                                    "Не храните токены и секреты в браузерном хранилище; "
                                    "для UI-настроек используйте префикс 'berry:ui:'."
                                ),
                            )
                        )

    return violations


def run_arch_checks(repo_root: Path) -> list[ArchViolation]:
    """Выполняет все архитектурные проверки backend и frontend."""
    return [
        *check_backend_architecture(repo_root),
        *check_frontend_architecture(repo_root),
    ]


def main(argv: list[str] | None = None) -> int:
    """Точка входа CLI статического архитектурного линтера."""
    # Серверный код использует синтаксис Python 3.12 (match/case); если CLI вызван
    # системным Python < 3.12, прозрачно перезапускаемся через проектный интерпретатор uv.
    if (
        argv is None
        and sys.version_info < (3, 12)
        and not os.environ.get("BERRY_CHECK_ARCH_REEXEC")
    ):
        uv_bin = shutil.which("uv")
        backend_dir = Path(__file__).resolve().parents[2] / "backend"
        if uv_bin and (backend_dir / "pyproject.toml").is_file():
            env = dict(os.environ, BERRY_CHECK_ARCH_REEXEC="1")
            os.execve(  # noqa: S606
                uv_bin,
                [
                    uv_bin,
                    "run",
                    "--project",
                    str(backend_dir),
                    "python",
                    str(Path(__file__).resolve()),
                    *sys.argv[1:],
                ],
                env,
            )

    parser = argparse.ArgumentParser(description="Архитектурный линтер слоёв berry.")
    parser.add_argument("--repo-root", type=Path, default=None, help="Путь к корню репозитория.")
    args = parser.parse_args(argv)
    repo_root = (
        args.repo_root.resolve()
        if args.repo_root is not None
        else Path(__file__).resolve().parents[2]
    )

    violations = run_arch_checks(repo_root)
    if violations:
        print(f"[FAIL ({len(violations)})] architecture")
        for v in violations:
            print(f"  - {v.format()}")
        return 1

    print(f"[OK] architecture (known v1->v2 exceptions tracked: {len(KNOWN_EXCEPTIONS)})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
