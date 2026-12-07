"""Режимы запуска демона песочницы и адрес демона без учётных данных (D2, D3, D4).

Способ доступа к демону — конфигурация, а не форк драйвера: драйвер песочницы остаётся
единым, меняется только окружение процессов `docker`. Полный адрес демона наружу не
выдаётся: в логах, метриках, записях и событиях остаётся только вид адреса (`local`,
`unix`, `tcp`).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from urllib.parse import urlsplit

from app.core.config import (
    SANDBOX_DOCKER_MODE_LOCAL_ROOTFUL,
    SANDBOX_DOCKER_MODE_PROXY,
    SANDBOX_DOCKER_MODE_REMOTE,
    SANDBOX_DOCKER_MODE_ROOTLESS,
    SANDBOX_DOCKER_MODES,
    ConfigurationError,
    Settings,
)

# Виды адреса демона: вместо полного адреса в логи и метрики попадает вид (D3).
ADDRESS_KIND_LOCAL = "local"
ADDRESS_KIND_UNIX = "unix"
ADDRESS_KIND_TCP = "tcp"

# Сокет rootless-демона пользователя воркера: путь зависит от uid пользователя.
ROOTLESS_SOCKET_TEMPLATE = "unix:///run/user/{uid}/docker.sock"
# uid пользователя по умолчанию, если система не сообщает его (не POSIX).
FALLBACK_USER_UID = 1000

# Переменная окружения контейнера песочницы с режимом запуска демона.
CONTAINER_MODE_ENV = "BERRY_SANDBOX_DOCKER_MODE"


@dataclass(frozen=True, slots=True)
class DaemonStatus:
    """Результат проверки демона: доступность, признак rootless и версия."""

    reachable: bool
    rootless: bool = False
    version: str | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class SandboxDaemon:
    """Демон песочницы: режим запуска, адрес и каталог сертификатов.

    Режим определяет, как драйвер обращается к демону: `local_rootful` — корневой
    сокет хоста, `rootless` — пользовательский сокет без прав root, `remote` —
    отдельный хост по TLS, `proxy` — ограниченный прокси сокета в разработке (D2).
    """

    mode: str
    host: str | None = None
    cert_path: str | None = None

    def __post_init__(self) -> None:
        if self.mode not in SANDBOX_DOCKER_MODES:
            raise ConfigurationError(
                f"BERRY_SANDBOX_DOCKER_MODE имеет недопустимое значение {self.mode!r}: "
                f"допустимые значения: {', '.join(SANDBOX_DOCKER_MODES)}"
            )

    @property
    def address_kind(self) -> str:
        """Вид адреса демона: `local`, `unix` или `tcp` (D3)."""

        if not self.host:
            return ADDRESS_KIND_LOCAL
        scheme = urlsplit(self.host).scheme
        if scheme == "unix":
            return ADDRESS_KIND_UNIX
        if scheme in ("tcp", "http", "https"):
            return ADDRESS_KIND_TCP
        return ADDRESS_KIND_LOCAL

    @property
    def safe_address(self) -> str:
        """Адрес демона, который попадает в логи, метрики и записи: только вид (D3).

        Полный адрес может содержать учётные данные, поэтому наружу выходит только
        вид адреса.
        """

        return self.address_kind

    @property
    def tls_verify(self) -> bool:
        """Нужна ли проверка сертификата демона: удалённый хост и каталог сертификатов."""

        return self.mode == SANDBOX_DOCKER_MODE_REMOTE or self.cert_path is not None

    @property
    def is_remote(self) -> bool:
        """Демон на отдельном хосте: рабочая копия монтируется на стороне демона (D6)."""

        return self.mode == SANDBOX_DOCKER_MODE_REMOTE

    def env(self) -> dict[str, str]:
        """Окружение процессов `docker`: адрес демона и параметры TLS (D2)."""

        env: dict[str, str] = {}
        host = self.host
        if host is None and self.mode == SANDBOX_DOCKER_MODE_ROOTLESS:
            host = default_rootless_socket()
        if host:
            env["DOCKER_HOST"] = host
        if self.tls_verify:
            env["DOCKER_TLS_VERIFY"] = "1"
        if self.cert_path:
            env["DOCKER_CERT_PATH"] = self.cert_path
        return env

    def container_env(self) -> dict[str, str]:
        """Переменные контейнера песочницы: режим запуска демона (D2).

        Адрес демона в контейнер не попадает: в нём могут быть учётные данные.
        """

        return {CONTAINER_MODE_ENV: self.mode}


def strip_credentials(host: str) -> str:
    """Убирает учётные данные из адреса демона: `tcp://user:pass@host` → `tcp://host`."""

    if "@" not in host:
        return host
    scheme, separator, rest = host.partition("://")
    if not separator:
        return host
    _, _, address = rest.rpartition("@")
    return f"{scheme}://{address}"


def default_rootless_socket() -> str:
    """Пользовательский сокет rootless-демона: путь зависит от uid пользователя."""

    getuid = getattr(os, "getuid", None)
    uid = getuid() if getuid is not None else FALLBACK_USER_UID
    return ROOTLESS_SOCKET_TEMPLATE.format(uid=uid)


def parse_daemon_info(output: str) -> tuple[bool, str | None]:
    """Разбирает вывод `docker info`: признак rootless и версия демона.

    Признак rootless демон сообщает в списке параметров безопасности: без него
    демон работает от root, и профиль `rootless` не подтверждён (D5, D7).
    """

    text = output.strip()
    if not text:
        return False, None
    rootless = "rootless" in text.lower()
    version = text.split()[0] if text.split() else None
    return rootless, version


def sandbox_daemon(settings: Settings) -> SandboxDaemon:
    """Демон песочницы по настройкам: режим, адрес и каталог сертификатов."""

    return SandboxDaemon(
        mode=settings.sandbox_docker_mode,
        host=settings.sandbox_docker_host,
        cert_path=settings.sandbox_docker_cert_path,
    )


__all__ = [
    "ADDRESS_KIND_LOCAL",
    "ADDRESS_KIND_TCP",
    "ADDRESS_KIND_UNIX",
    "CONTAINER_MODE_ENV",
    "SANDBOX_DOCKER_MODE_LOCAL_ROOTFUL",
    "SANDBOX_DOCKER_MODE_PROXY",
    "SANDBOX_DOCKER_MODE_REMOTE",
    "SANDBOX_DOCKER_MODE_ROOTLESS",
    "DaemonStatus",
    "SandboxDaemon",
    "default_rootless_socket",
    "parse_daemon_info",
    "sandbox_daemon",
    "strip_credentials",
]
