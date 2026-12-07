"""Инструкция docs/INSTALL.md соответствует сервисам compose и перечню настроек.

Проверяется, что шаги инструкции описывают реальные сервисы, реальные настройки и
реальные команды: инструкция, которую нельзя выполнить, бесполезна (8.4).
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml  # type: ignore[import-untyped]
from app.core.config import Settings
from app.main import app

REPOSITORY_ROOT = Path(__file__).resolve().parents[3]
INSTALL_DOC = REPOSITORY_ROOT / "docs" / "INSTALL.md"
COMPOSE_FILE = REPOSITORY_ROOT / "deploy" / "compose.yaml"
ENV_EXAMPLE = REPOSITORY_ROOT / "deploy" / ".env.example"
MAKEFILE = REPOSITORY_ROOT / "Makefile"

SETTING_PATTERN = re.compile(r"\bBERRY_[A-Z0-9_]+\b")
SCRIPT_PATTERN = re.compile(r"(?:backend/)?scripts/[a-z_]+\.py")
MAKE_TARGET_PATTERN = re.compile(r"\bmake ([a-z][a-z0-9-]*)")

# Разделы инструкции: установка описана целиком (8.1).
REQUIRED_SECTIONS = (
    "## Требования",
    "## Переменные окружения",
    "## Генерация мастер-ключа",
    "## Запуск стека",
    "## Bootstrap первого пользователя",
    "## Проверки готовности",
    "## Режим песочницы",
    "## Расписание бэкапа",
    "## Порядок обновления",
)

# Настройки, без которых установка не работает: они обязаны быть в инструкции.
REQUIRED_SETTINGS = ("BERRY_ENVIRONMENT", "BERRY_DATABASE_URL", "BERRY_MASTER_KEY")

# Сервисы стека, без которых установка не поднимается.
CORE_SERVICES = ("postgres", "migrate", "api", "worker", "sandbox-init")


def _text() -> str:
    """Текст инструкции установки."""

    return INSTALL_DOC.read_text(encoding="utf-8")


def _compose_services() -> set[str]:
    """Сервисы из deploy/compose.yaml."""

    document = yaml.safe_load(COMPOSE_FILE.read_text(encoding="utf-8"))
    return set(document["services"])


def _documented_services() -> set[str]:
    """Сервисы из таблицы «Сервисы стека» инструкции."""

    services: set[str] = set()
    for line in _text().splitlines():
        if not line.startswith("| `"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) != 2:
            continue
        name = cells[0].strip("`")
        if re.fullmatch(r"[a-z][a-z0-9-]*", name):
            services.add(name)
    return services


def _known_settings() -> set[str]:
    """Известные настройки: поля конфигурации, переменные compose и шаблон .env."""

    names = {f"BERRY_{field.upper()}" for field in Settings.model_fields}
    names.update(re.findall(r"\$\{([A-Z0-9_]+)", COMPOSE_FILE.read_text(encoding="utf-8")))
    names.update(
        re.findall(r"^([A-Z][A-Z0-9_]+)=", ENV_EXAMPLE.read_text(encoding="utf-8"), re.MULTILINE)
    )
    return names


def test_install_doc_has_all_required_sections() -> None:
    """Инструкция описывает все шаги установки (8.1)."""

    text = _text()
    for section in REQUIRED_SECTIONS:
        assert section in text, section


def test_documented_services_exist_in_compose() -> None:
    """Сервисы из инструкции есть в compose: выдуманных сервисов быть не может."""

    unknown = _documented_services() - _compose_services()

    assert not unknown, unknown


def test_every_compose_service_is_described() -> None:
    """Каждый сервис compose описан в инструкции, включая профили воркера."""

    text = _text()
    for service in _compose_services():
        assert f"`{service}`" in text, service


def test_core_services_are_documented() -> None:
    """Сервисы, без которых стек не поднимается, есть в таблице инструкции."""

    documented = _documented_services()

    for service in CORE_SERVICES:
        assert service in documented, service


def test_documented_settings_exist() -> None:
    """Настройки из инструкции существуют: опечатка в имени ломает запуск."""

    documented = set(SETTING_PATTERN.findall(_text()))
    assert documented

    unknown = documented - _known_settings()
    assert not unknown, unknown


def test_required_settings_are_documented() -> None:
    """Обязательные настройки описаны в инструкции."""

    text = _text()
    for setting in REQUIRED_SETTINGS:
        assert setting in text, setting


def test_documented_scripts_exist() -> None:
    """Скрипты из инструкции существуют."""

    for script in set(SCRIPT_PATTERN.findall(_text())):
        path = REPOSITORY_ROOT / script
        if not path.exists():
            path = REPOSITORY_ROOT / "backend" / script
        assert path.exists(), script


def test_documented_make_targets_exist() -> None:
    """Команды make из инструкции есть в Makefile."""

    makefile = MAKEFILE.read_text(encoding="utf-8")
    targets = set(re.findall(r"^([a-z][a-z0-9-]*):", makefile, re.MULTILINE))

    for target in set(MAKE_TARGET_PATTERN.findall(_text())):
        assert target in targets, target


def test_documented_endpoints_exist() -> None:
    """Адреса API из инструкции существуют в приложении."""

    paths = set(app.openapi()["paths"])

    for path in ("/api/auth/bootstrap", "/health/ready", "/health/live"):
        assert path in paths, path
