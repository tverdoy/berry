"""Сервис проектных сред выполнения (EnvironmentConfig): Phase 1 Build/Warm и Phase 2 sidecars (D4).

Ключевые инварианты безопасности:
- Phase 1 (сборка образа / прогрев кэша зависимостей) выполняется СТРОГО из `default_branch`
  и только по конфигурации, явно одобренной администратором (`approved_by IS NOT NULL`):
  изменения `Dockerfile` или lock-файлов на ветке агента никогда не запускают сетевую сборку.
- Сетевой доступ Phase 1 идёт исключительно через Berry Egress Proxy (с блокировкой приватных,
  loopback, link-local и cloud-metadata IP), никогда напрямую.
- Phase 2 (исполнение кода агента) поднимает эфемерные sidecar-сервисы (`postgres`, `redis`, ...)
  в изолированной `--internal` сети Docker без выхода в интернет.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import tempfile
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings, get_settings
from app.core.errors import ConflictError, NotFoundError, ValidationError
from app.core.logging import get_logger
from app.core.redaction import redact
from app.events.publisher import publish
from app.tools.contracts import (
    ENV_BUILD_BUILDING,
    ENV_BUILD_FAILED,
    ENV_BUILD_IDLE,
    ENV_BUILD_READY,
)
from app.tools.egress_proxy import proxy_env
from app.tools.events import ENVIRONMENT_BUILT, ENVIRONMENT_CONFIGURED
from app.tools.git.repositories import get_repository_row
from app.tools.models import ProjectEnvironment
from app.tools.sandbox.driver import (
    MANAGED_LABEL,
    NETWORK_PREFIX,
    RESOURCE_KIND_LABEL,
    RESOURCE_KIND_SIDECAR,
    RUN_ID_LABEL,
    DockerSandboxDriver,
    SandboxUnavailableError,
)
from app.tools.sandbox.git import HostGitService, repository_config

log = get_logger(__name__)

_IMAGE_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,254}$")
_SIDECAR_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
_CPU_LIMIT_RE = re.compile(r"^[0-9]+(\.[0-9]+)?$")
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

MAX_BUILD_LOG_CHARS = 32768
SIDECAR_READY_TIMEOUT_SECONDS = 30.0


@dataclass(frozen=True, slots=True)
class SidecarSpec:
    """Описание sidecar-сервиса для `--internal` сети песочницы."""

    name: str
    image: str
    env: dict[str, str]
    ready_cmd: str | None = None


@dataclass(frozen=True, slots=True)
class EnvironmentBuildResult:
    """Итог Phase 1 сборки среды выполнения проекта."""

    ok: bool
    build_status: str
    built_image_tag: str | None = None
    built_commit_sha: str | None = None
    build_log: str = ""


def _validate_image_ref(image: str, field_name: str = "base_image") -> str:
    cleaned = image.strip()
    if not cleaned or cleaned.startswith("-") or not _IMAGE_REF_RE.match(cleaned):
        raise ValidationError(f"Некорректное имя OCI-образа в поле {field_name}")
    return cleaned


def _validate_relative_path(path: str | None, field_name: str) -> str | None:
    if path is None:
        return None
    cleaned = path.strip()
    if not cleaned:
        return None
    if cleaned.startswith(("/", "-", "~")) or ".." in Path(cleaned).parts:
        raise ValidationError(
            f"Поле {field_name} должно быть относительным путём внутри репозитория"
        )
    return cleaned


def _validate_sidecars(raw_sidecars: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if len(raw_sidecars) > 8:
        raise ValidationError("Допускается не более 8 sidecar-сервисов на проект")
    seen: set[str] = set()
    validated: list[dict[str, Any]] = []
    for item in raw_sidecars:
        if not isinstance(item, dict):
            raise ValidationError("Каждый sidecar должен быть объектом")
        name = str(item.get("name") or "").strip().lower()
        if not _SIDECAR_NAME_RE.match(name):
            raise ValidationError(f"Недопустимое DNS-имя sidecar-сервиса: {name!r}")
        if name in seen:
            raise ValidationError(f"Повторяющееся имя sidecar-сервиса: {name}")
        seen.add(name)
        image = _validate_image_ref(str(item.get("image") or ""), f"sidecars[{name}].image")
        env_raw = item.get("env") or {}
        if not isinstance(env_raw, dict):
            raise ValidationError(f"Поле env у sidecar {name} должно быть словарём")
        env_clean: dict[str, str] = {}
        for k, v in env_raw.items():
            key = str(k)
            if not _ENV_KEY_RE.match(key):
                raise ValidationError(f"Недопустимое имя переменной env у sidecar {name}: {key!r}")
            env_clean[key] = str(v)
        ready_cmd_raw = item.get("ready_cmd")
        ready_cmd = str(ready_cmd_raw).strip() if ready_cmd_raw else None
        cmd_raw = item.get("command")
        command: list[str] | None = None
        if cmd_raw is not None:
            if not isinstance(cmd_raw, list) or not all(isinstance(x, str) for x in cmd_raw):
                raise ValidationError(f"Поле command у sidecar {name} должно быть списком строк")
            command = list(cmd_raw)
        validated.append(
            {
                "name": name,
                "image": image,
                "env": env_clean,
                **({"command": command} if command else {}),
                **({"ready_cmd": ready_cmd} if ready_cmd else {}),
            }
        )
    return validated


async def get_project_environment(
    session: AsyncSession, *, project_id: uuid.UUID
) -> ProjectEnvironment | None:
    """Возвращает конфигурацию среды выполнения проекта, если она настроена."""

    return (
        await session.execute(
            select(ProjectEnvironment).where(ProjectEnvironment.project_id == project_id)
        )
    ).scalar_one_or_none()


async def save_project_environment(
    session: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    approved_by: uuid.UUID | None,
    base_image: str,
    dockerfile_path: str | None = None,
    build_context: str | None = None,
    setup_commands: list[str] | None = None,
    cache_paths: list[str] | None = None,
    sidecars: list[dict[str, Any]] | None = None,
    cpu_limit: str = "1.0",
    memory_mb: int = 1024,
    disk_quota_mb: int = 4096,
    pids_limit: int = 256,
    allowed_domains: list[str] | None = None,
) -> ProjectEnvironment:
    """Создаёт или обновляет одобренную администратором среду выполнения проекта (D4)."""

    checked_image = _validate_image_ref(base_image, "base_image")
    checked_dockerfile = _validate_relative_path(dockerfile_path, "dockerfile_path")
    checked_context = _validate_relative_path(build_context, "build_context")
    checked_cpu = cpu_limit.strip()
    if not _CPU_LIMIT_RE.match(checked_cpu) or float(checked_cpu) <= 0 or float(checked_cpu) > 32:
        raise ValidationError("cpu_limit должен быть числом в диапазоне (0, 32]")
    if memory_mb < 128 or memory_mb > 65536:
        raise ValidationError("memory_mb должен быть в диапазоне 128..65536")
    if disk_quota_mb < 256 or disk_quota_mb > 102400:
        raise ValidationError("disk_quota_mb должен быть в диапазоне 256..102400")
    if pids_limit < 32 or pids_limit > 8192:
        raise ValidationError("pids_limit должен быть в диапазоне 32..8192")
    checked_sidecars = _validate_sidecars(list(sidecars or []))
    checked_commands = [str(cmd).strip() for cmd in (setup_commands or []) if str(cmd).strip()]
    checked_cache = [str(p).strip() for p in (cache_paths or []) if str(p).strip()]
    checked_domains = [str(d).strip().lower() for d in (allowed_domains or []) if str(d).strip()]

    now = datetime.now(UTC)
    row = await get_project_environment(session, project_id=project_id)
    if row is None:
        row = ProjectEnvironment(
            project_id=project_id,
            base_image=checked_image,
            dockerfile_path=checked_dockerfile,
            build_context=checked_context,
            setup_commands=checked_commands,
            cache_paths=checked_cache,
            sidecars=checked_sidecars,
            cpu_limit=checked_cpu,
            memory_mb=memory_mb,
            disk_quota_mb=disk_quota_mb,
            pids_limit=pids_limit,
            allowed_domains=checked_domains,
            build_status=ENV_BUILD_IDLE,
            approved_by=approved_by,
            approved_at=now if approved_by is not None else None,
        )
        session.add(row)
        await session.flush()
    else:
        row.base_image = checked_image
        row.dockerfile_path = checked_dockerfile
        row.build_context = checked_context
        row.setup_commands = checked_commands
        row.cache_paths = checked_cache
        row.sidecars = checked_sidecars
        row.cpu_limit = checked_cpu
        row.memory_mb = memory_mb
        row.disk_quota_mb = disk_quota_mb
        row.pids_limit = pids_limit
        row.allowed_domains = checked_domains
        if approved_by is not None:
            row.approved_by = approved_by
            row.approved_at = now
        await session.flush()

    await session.refresh(row)
    await publish(
        session,
        event_type=ENVIRONMENT_CONFIGURED,
        payload={
            "entity_id": str(row.id),
            "project_id": str(project_id),
            "base_image": row.base_image,
            "sidecars_count": len(row.sidecars),
        },
        idempotency_key=f"environment:{row.id}:configured:{uuid.uuid4()}",
        workspace_id=workspace_id,
    )
    return row


def _resolve_build_paths(
    build_root: Path, dockerfile_path: str, build_context: str
) -> tuple[Path, Path]:
    """Синхронно проверяет и разрешает пути Dockerfile и контекста внутри каталога сборки."""

    root = build_root.resolve()
    df_full = (root / dockerfile_path).resolve()
    if root not in df_full.parents or not df_full.is_file():
        raise ValidationError(f"Dockerfile не найден в default_branch: {dockerfile_path}")
    ctx_full = (root / build_context).resolve()
    if ctx_full != root and root not in ctx_full.parents:
        raise ValidationError("Контекст сборки выходит за пределы репозитория")
    return df_full, ctx_full


def _write_generated_dockerfile(build_root: Path, lines: list[str]) -> Path:
    gen_df = build_root / ".berry.Dockerfile"
    gen_df.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return gen_df


async def build_environment_detached(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    driver: DockerSandboxDriver,
    git_service: HostGitService | None = None,
    settings: Settings | None = None,
) -> EnvironmentBuildResult:
    """Phase 1 Build/Warm: собирает образ строго из `default_branch` через Berry Egress Proxy (D4).

    Выполняет весь Docker/Git I/O полностью вне транзакции БД. Никогда не собирает код
    с веток агента (`berry/*`) и отказывает, если конфигурация не одобрена администратором.
    """

    cfg = settings or get_settings()

    # Фаза 1 (короткая tx): читаем конфигурацию, проверяем одобрение и ставим статус building.
    async with session_factory() as session:
        env_row = await get_project_environment(session, project_id=project_id)
        if env_row is None:
            raise NotFoundError("Среда выполнения проекта не настроена")
        if env_row.approved_by is None:
            raise ConflictError("Сборка среды запрещена: конфигурация не одобрена администратором")
        repo_row = await get_repository_row(session, project_id=project_id)
        repo_cfg = repository_config(repo_row) if repo_row is not None else None
        env_id = env_row.id
        base_image = env_row.base_image
        dockerfile_path = env_row.dockerfile_path
        build_context = env_row.build_context or "."
        setup_commands = list(env_row.setup_commands)
        env_row.build_status = ENV_BUILD_BUILDING
        await session.commit()

    # Фаза 2 (вне транзакции БД): чекаут строго `default_branch` и сборка через Berry Egress Proxy.
    image_tag = f"berry-env-{project_id.hex[:12]}:latest"
    commit_sha: str | None = None
    logs_parts: list[str] = []
    ok = False
    proxy_vars = proxy_env(cfg.sandbox_egress_proxy_url) if cfg.sandbox_egress_proxy_url else {}

    with tempfile.TemporaryDirectory(prefix="berry-env-build-") as tmp_dir:
        build_root = Path(tmp_dir)
        try:
            if repo_cfg is not None and git_service is not None:
                # СТРОГО default_branch: никогда не берём Dockerfile или lock-файлы с ветки агента!
                mirror = await git_service.ensure_mirror(repo_cfg)
                commit_sha = await git_service.rev_parse(mirror, repo_cfg.default_branch)
                archive_res = await git_service.run_git(
                    ["-C", str(mirror), "archive", "--format=tar", repo_cfg.default_branch],
                    cwd=mirror,
                )
                if archive_res.returncode != 0:
                    raise SandboxUnavailableError(
                        "Не удалось извлечь исходный код ветки по умолчанию для сборки среды"
                    )
                import io
                import tarfile

                with tarfile.open(fileobj=io.BytesIO(archive_res.stdout), mode="r:") as tf:
                    tf.extractall(path=build_root, filter="data")

            if dockerfile_path:
                df_full, ctx_full = _resolve_build_paths(
                    build_root, dockerfile_path, build_context
                )
                build_args = [
                    "build",
                    "-t",
                    image_tag,
                    "-f",
                    str(df_full),
                    "--label",
                    f"{MANAGED_LABEL}=true",
                    "--label",
                    "berry.resource_kind=env_image",
                ]
                if cfg.sandbox_egress_proxy_url:
                    build_args += ["--network", cfg.sandbox_egress_network]
                    for k, v in proxy_vars.items():
                        build_args += ["--build-arg", f"{k}={v}"]
                else:
                    build_args += ["--network", "none"]
                build_args.append(str(ctx_full))
                res = await driver.run_docker(build_args, timeout_seconds=600.0)
                logs_parts.append(res.stdout.decode("utf-8", errors="replace"))
                logs_parts.append(res.stderr.decode("utf-8", errors="replace"))
                if res.returncode != 0:
                    raise SandboxUnavailableError("Сборка Dockerfile завершилась с ошибкой")
                ok = True
            elif setup_commands:
                # Генерируем Dockerfile поверх base_image с командами прогрева кэша.
                lines = [f"FROM {base_image}", "WORKDIR /workspace"]
                for k, v in proxy_vars.items():
                    lines.append(f"ENV {k}={v}")
                if repo_cfg is not None:
                    lines.append("COPY . /workspace")
                for cmd in setup_commands:
                    lines.append(f"RUN {cmd}")
                # Очищаем переменные прокси в финальном образе, чтобы Phase 2 не видел их.
                if proxy_vars:
                    unset_keys = " ".join(f"{k}=" for k in proxy_vars)
                    lines.append(f"ENV {unset_keys}")
                gen_df = _write_generated_dockerfile(build_root, lines)
                build_args = [
                    "build",
                    "-t",
                    image_tag,
                    "-f",
                    str(gen_df),
                    "--label",
                    f"{MANAGED_LABEL}=true",
                    "--label",
                    "berry.resource_kind=env_image",
                    "--network",
                    cfg.sandbox_egress_network if cfg.sandbox_egress_proxy_url else "none",
                    str(build_root),
                ]
                res = await driver.run_docker(build_args, timeout_seconds=600.0)
                logs_parts.append(res.stdout.decode("utf-8", errors="replace"))
                logs_parts.append(res.stderr.decode("utf-8", errors="replace"))
                if res.returncode != 0:
                    raise SandboxUnavailableError("Прогрев кэша среды завершился с ошибкой")
                ok = True
            else:
                # Только base_image без сборки: проверяем наличие образа.
                image_tag = base_image
                res = await driver.run_docker(["image", "inspect", base_image])
                if res.returncode != 0:
                    logs_parts.append(res.stderr.decode("utf-8", errors="replace"))
                    raise SandboxUnavailableError(f"Базовый образ недоступен: {base_image}")
                ok = True
        except Exception as exc:
            logs_parts.append(f"Ошибка сборки: {exc}")
            ok = False

    final_status = ENV_BUILD_READY if ok else ENV_BUILD_FAILED
    redacted_log = redact("\n".join(p for p in logs_parts if p))[-MAX_BUILD_LOG_CHARS:]

    # Фаза 3 (короткая tx): сохраняем результат сборки и публикуем событие.
    async with session_factory() as session:
        row = await session.get(ProjectEnvironment, env_id)
        if row is not None:
            row.build_status = final_status
            if ok:
                row.built_image_tag = image_tag
                row.built_commit_sha = commit_sha
            row.build_log = redacted_log
            await session.flush()
            await publish(
                session,
                event_type=ENVIRONMENT_BUILT,
                payload={
                    "entity_id": str(row.id),
                    "project_id": str(project_id),
                    "build_status": final_status,
                    "built_image_tag": row.built_image_tag,
                    "built_commit_sha": row.built_commit_sha,
                },
                idempotency_key=f"environment:{row.id}:built:{uuid.uuid4()}",
                workspace_id=workspace_id,
            )
            await session.commit()

    return EnvironmentBuildResult(
        ok=ok,
        build_status=final_status,
        built_image_tag=image_tag if ok else None,
        built_commit_sha=commit_sha,
        build_log=redacted_log,
    )


async def start_environment_sidecars(
    driver: DockerSandboxDriver,
    *,
    sidecars: list[dict[str, Any]],
    run_id: uuid.UUID,
    ready_timeout_seconds: float = SIDECAR_READY_TIMEOUT_SECONDS,
) -> tuple[str, tuple[str, ...]]:
    """Phase 2: создаёт `--internal` сеть и запускает эфемерные sidecar-контейнеры (D4).

    Сеть `--internal` не имеет маршрута во внешний интернет: контейнер песочницы может
    обращаться к sidecar-сервисам (`postgres`, `redis`) по их DNS-именам, но не наружу.
    """

    if not sidecars:
        return "none", ()

    run_hex = run_id.hex
    network_name = f"{NETWORK_PREFIX}-{run_hex}"
    await driver.create_internal_network(network_name, run_id=run_hex)
    started: list[str] = []
    try:
        for item in sidecars:
            name = str(item["name"])
            image = str(item["image"])
            raw_env = item.get("env")
            env_map: dict[str, Any] = raw_env if isinstance(raw_env, dict) else {}
            ready_cmd = item.get("ready_cmd")
            container_name = f"berry-sidecar-{run_hex[:12]}-{name}"
            args = [
                "run",
                "-d",
                "--name",
                container_name,
                "--network",
                network_name,
                "--network-alias",
                name,
                "--security-opt",
                "no-new-privileges",
                "--ipc",
                "private",
                "--memory",
                "512m",
                "--cpus",
                "1",
                "--pids-limit",
                "256",
                "--label",
                f"{MANAGED_LABEL}=true",
                "--label",
                f"{RESOURCE_KIND_LABEL}={RESOURCE_KIND_SIDECAR}",
                "--label",
                f"{RUN_ID_LABEL}={run_hex}",
            ]
            for k, v in env_map.items():
                args += ["-e", f"{k}={v}"]
            args.append(image)
            cmd_raw = item.get("command")
            if isinstance(cmd_raw, list):
                args.extend(str(part) for part in cmd_raw)
            res = await driver.run_docker(args)
            if res.returncode != 0:
                raise SandboxUnavailableError(f"Не удалось запустить sidecar {name}")
            started.append(container_name)
            if ready_cmd:
                await _wait_sidecar_ready(
                    driver,
                    container_name=container_name,
                    ready_cmd=str(ready_cmd),
                    timeout_seconds=ready_timeout_seconds,
                )
    except Exception:
        for cname in started:
            with contextlib.suppress(Exception):
                await driver.stop(cname)
        with contextlib.suppress(Exception):
            await driver.remove_network(network_name)
        raise
    return network_name, tuple(started)


async def _wait_sidecar_ready(
    driver: DockerSandboxDriver,
    *,
    container_name: str,
    ready_cmd: str,
    timeout_seconds: float,
) -> None:
    """Ожидает готовности sidecar-сервиса выполнением `ready_cmd` с таймаутом."""

    deadline = asyncio.get_running_loop().time() + timeout_seconds
    while True:
        res = await driver.run_docker(
            ["exec", container_name, "sh", "-c", ready_cmd], timeout_seconds=5.0
        )
        if res.returncode == 0:
            return
        if asyncio.get_running_loop().time() >= deadline:
            raise SandboxUnavailableError(
                f"Sidecar-контейнер {container_name} не стал готов за {timeout_seconds:.0f} с"
            )
        await asyncio.sleep(0.5)
