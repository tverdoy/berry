#!/usr/bin/env python3
"""Быстрый статический архитектурный линтер кодовой базы berry (Rust Cargo Workspace + Frontend TS).

Правила:
- ARCH-BE-001: Границы зависимостей Cargo-крейтов в `backend/crates/*/Cargo.toml`:
  * `berry-core` не зависит от других крейтов `berry-*`;
  * `berry-events` зависит только от `berry-core`;
  * `berry-sandbox-agent` не зависит от других крейтов `berry-*`;
  * доменные и инфраструктурные крейты (`berry-core`, `berry-observability`, `berry-events`,
    `berry-identity`, `berry-worker`, `berry-agent`, `berry-tools`, `berry-office`,
    `berry-workflow`, `berry-coo`) не зависят от `berry-api`;
  * `berry-office`, `berry-workflow`, `berry-coo` не зависят от `berry-identity`.
- ARCH-BE-002: Запрет прямых проверок ролей доступа (`.role ==`, `.role !=`)
  в `backend/crates/berry-api/src/routes/*.rs` в обход `berry_identity::policy`.
- ARCH-BE-003: Запрет отладочного `println!(` / `dbg!(` в библиотечных крейтах `backend/crates/*/src/*.rs`
  (кроме `berry-bin`, `berry-sandbox-agent` и блоков `#[cfg(test)]`).
- ARCH-FE-001: Изоляция клиентских поверхностей — `frontend/src/surfaces/<surfaceA>/*`
  не может напрямую импортировать `frontend/src/surfaces/<surfaceB>/*`.
- ARCH-FE-002: Запрет хранения секретов, токенов и сессий в `localStorage` / `sessionStorage`.
"""

from __future__ import annotations

import argparse
import re
from dataclasses import dataclass
from pathlib import Path

NON_API_CRATES = frozenset(
    {
        "berry-core",
        "berry-observability",
        "berry-events",
        "berry-identity",
        "berry-worker",
        "berry-agent",
        "berry-tools",
        "berry-office",
        "berry-workflow",
        "berry-coo",
        "berry-sandbox-agent",
        "berry-fake-servers",
    }
)
NON_IDENTITY_DOMAIN_CRATES = frozenset({"berry-office", "berry-workflow", "berry-coo"})
CLI_CRATES = frozenset({"berry-bin", "berry-sandbox-agent"})

# Документированные переходные исключения фронтенда.
KNOWN_EXCEPTIONS: dict[tuple[str, str], str] = {
    (
        "ARCH-FE-001",
        "frontend/src/surfaces/project-settings/ModelsSection.tsx",
    ): "Переходный импорт ChainEditor до консолидации настроек.",
    (
        "ARCH-FE-001",
        "frontend/src/surfaces/project-settings/ProjectSettingsSurface.tsx",
    ): "Переходный импорт карточек project-tools до слияния /tools в /settings.",
    (
        "ARCH-FE-001",
        "frontend/src/surfaces/project-settings/RolesSection.tsx",
    ): "Переходный импорт ChainEditor из model-providers до выноса в features/.",
    (
        "ARCH-FE-001",
        "frontend/src/surfaces/project-settings/use-model-options.ts",
    ): "Переходный импорт API моделей до перевода на React Query.",
    (
        "ARCH-FE-001",
        "frontend/src/surfaces/workflow-graph/WorkflowGraphSurface.tsx",
    ): "Переходный импорт хука артефактов до перевода поверхностей на React Query.",
    (
        "ARCH-FE-001",
        "frontend/src/surfaces/workflow-graph/use-workflow-graph.ts",
    ): "Переходный импорт хука прогона до перевода поверхностей на React Query.",
}

CARGO_DEP_RE = re.compile(r"^\s*(berry-[a-z0-9_-]+)\b")
RUST_ROLE_CMP_RE = re.compile(r"\b([a-zA-Z_][a-zA-Z0-9_]*)\.role\s*(?:==|!=)")
CHAT_MESSAGE_IDENTIFIERS = frozenset({"message", "msg", "item", "turn_message", "m", "block"})
RUST_DEBUG_MACRO_RE = re.compile(r"\b(println!|eprintln!|dbg!)\s*\(")

TS_IMPORT_RE = re.compile(
    r"""(?:import|export)\s+(?:[^'"]*?\s+from\s+)?['"]([^'"]+)['"]|import\(\s*['"]([^'"]+)['"]\s*\)"""
)
WEB_STORAGE_CALL_RE = re.compile(
    r"""\b(localStorage|sessionStorage)\s*(?:\.\s*(setItem|getItem|removeItem)\s*\(\s*(['"`])([^'"`]*)\3|\[\s*(['"`])([^'"`]*)\5\s*\])"""
)
WEB_STORAGE_RAW_RE = re.compile(r"\b(localStorage|sessionStorage)\b")
TS_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)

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


def _parse_cargo_runtime_deps(cargo_toml: Path) -> list[tuple[str, int]]:
    """Возвращает `(dep_name, line_no)` из секции `[dependencies]` (без `[dev-dependencies]`)."""
    deps: list[tuple[str, int]] = []
    section = ""
    for lineno, raw in enumerate(cargo_toml.read_text(encoding="utf-8", errors="replace").splitlines(), start=1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            continue
        if section == "dependencies":
            m = CARGO_DEP_RE.match(line)
            if m:
                deps.append((m.group(1), lineno))
    return deps


def _strip_rust_tests_section(lines: list[str]) -> list[tuple[int, str]]:
    """Возвращает строки до первого `#[cfg(test)]` модуля в файле."""
    out: list[tuple[int, str]] = []
    for lineno, line in enumerate(lines, start=1):
        if "#[cfg(test)]" in line:
            break
        out.append((lineno, line))
    return out


def check_backend_architecture(repo_root: Path) -> list[ArchViolation]:
    """Проверяет правила ARCH-BE-001, ARCH-BE-002 и ARCH-BE-003 на Rust workspace backend/crates/."""
    violations: list[ArchViolation] = []
    crates_dir = repo_root / "backend" / "crates"
    if not crates_dir.is_dir():
        return violations

    for crate_dir in sorted(crates_dir.iterdir()):
        if not crate_dir.is_dir():
            continue
        crate_name = crate_dir.name
        cargo_toml = crate_dir / "Cargo.toml"
        if cargo_toml.is_file():
            rel_toml = cargo_toml.relative_to(repo_root).as_posix()
            for dep, lineno in _parse_cargo_runtime_deps(cargo_toml):
                if crate_name == "berry-core":
                    violations.append(
                        ArchViolation(
                            rule="ARCH-BE-001",
                            rel_path=rel_toml,
                            line=lineno,
                            message=f"листовой крейт berry-core зависит от {dep}",
                            fix_hint="berry-core не должен иметь внутренних зависимостей berry-*.",
                        )
                    )
                elif crate_name == "berry-sandbox-agent":
                    violations.append(
                        ArchViolation(
                            rule="ARCH-BE-001",
                            rel_path=rel_toml,
                            line=lineno,
                            message=f"автономный крейт berry-sandbox-agent зависит от {dep}",
                            fix_hint="berry-sandbox-agent должен собираться без внутренних крейтов berry-*.",
                        )
                    )
                elif crate_name == "berry-events" and dep != "berry-core":
                    violations.append(
                        ArchViolation(
                            rule="ARCH-BE-001",
                            rel_path=rel_toml,
                            line=lineno,
                            message=f"крейт berry-events зависит от {dep}",
                            fix_hint="Журнал berry-events может зависеть только от berry-core.",
                        )
                    )
                elif crate_name in NON_API_CRATES and dep == "berry-api":
                    violations.append(
                        ArchViolation(
                            rule="ARCH-BE-001",
                            rel_path=rel_toml,
                            line=lineno,
                            message=f"крейт {crate_name} зависит от HTTP-слоя berry-api",
                            fix_hint="Перенесите общий контракт в нижележащий крейт.",
                        )
                    )
                elif crate_name in NON_IDENTITY_DOMAIN_CRATES and dep == "berry-identity":
                    violations.append(
                        ArchViolation(
                            rule="ARCH-BE-001",
                            rel_path=rel_toml,
                            line=lineno,
                            message=f"доменный крейт {crate_name} напрямую зависит от berry-identity",
                            fix_hint="Используйте инъекцию трейтов (RecipientResolver / SurfaceAuthorizer) из berry-api/berry-bin.",
                        )
                    )

        src_dir = crate_dir / "src"
        if not src_dir.is_dir():
            continue
        for rs_file in sorted(src_dir.rglob("*.rs")):
            rel_path = rs_file.relative_to(repo_root).as_posix()
            lines = rs_file.read_text(encoding="utf-8", errors="replace").splitlines()
            is_route_file = crate_name == "berry-api" and "/src/routes/" in rel_path

            for lineno, raw_line in _strip_rust_tests_section(lines):
                code_line = raw_line.split("//", 1)[0]
                if not code_line.strip():
                    continue

                if is_route_file:
                    for m in RUST_ROLE_CMP_RE.finditer(code_line):
                        owner = m.group(1)
                        if owner not in CHAT_MESSAGE_IDENTIFIERS:
                            violations.append(
                                ArchViolation(
                                    rule="ARCH-BE-002",
                                    rel_path=rel_path,
                                    line=lineno,
                                    message=f"прямая проверка '{owner}.role' в маршруте в обход policy-слоя",
                                    fix_hint="Вынесите проверку доступа в berry_identity::policy.",
                                )
                            )

                if crate_name not in CLI_CRATES:
                    m = RUST_DEBUG_MACRO_RE.search(code_line)
                    if m:
                        violations.append(
                            ArchViolation(
                                rule="ARCH-BE-003",
                                rel_path=rel_path,
                                line=lineno,
                                message=f"вызов отладочного макроса {m.group(1)} в библиотечном крейте",
                                fix_hint="Используйте структурный tracing::info!/warn!/error!.",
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
    if len(parts) >= 2 and (surfaces_root / parts[0]).is_dir():
        return parts[0]
    return None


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
                            message="обращение к Web Storage без явного ключа UI-настройки",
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
    """Выполняет все архитектурные проверки backend (Rust Cargo) и frontend (TS)."""
    return [
        *check_backend_architecture(repo_root),
        *check_frontend_architecture(repo_root),
    ]


def main(argv: list[str] | None = None) -> int:
    """Точка входа CLI статического архитектурного линтера."""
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

    print(f"[OK] architecture (Rust Cargo crates + TS surfaces; tracked FE exceptions: {len(KNOWN_EXCEPTIONS)})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
