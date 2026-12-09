"""Контракты слоя тулзов Phase 3: реестр, исполнитель, песочница, git, MCP, саб-агент.

Контракт — единственная точка, через которую `app/agent` видит возможности слоя.
Здесь нет реализаций и нет работы с базой: реализации живут в `app/tools/`
(`catalog`, `registry`, `executor`, `approvals`, `sandbox/`, `git/`, `mcp/`).

Через эти структуры не передаются секреты и содержимое файлов: в журнал событий и в
поток сессии попадают только идентификаторы, статусы, длительности и длины (D10, D11).
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.adapters import ToolDefinition
from app.core.errors import AppError

# Режимы тулза: отключён, разрешён без подтверждения, требует подтверждения (D3).
TOOL_MODE_DISABLED = "disabled"
TOOL_MODE_ALLOWED = "allowed"
TOOL_MODE_APPROVAL_REQUIRED = "approval_required"
TOOL_MODES = (TOOL_MODE_DISABLED, TOOL_MODE_ALLOWED, TOOL_MODE_APPROVAL_REQUIRED)

# Виды тулзов: встроенный, тулз MCP-сервера, саб-агент (D2).
TOOL_KIND_BUILTIN = "builtin"
TOOL_KIND_MCP = "mcp"
TOOL_KIND_SUBAGENT = "subagent"
TOOL_KINDS = (TOOL_KIND_BUILTIN, TOOL_KIND_MCP, TOOL_KIND_SUBAGENT)

# Статусы вызова тулза в таблице состояния (D2, D8).
TOOL_CALL_QUEUED = "queued"
TOOL_CALL_PENDING_APPROVAL = "pending_approval"
TOOL_CALL_RUNNING = "running"
TOOL_CALL_SUCCEEDED = "succeeded"
TOOL_CALL_FAILED = "failed"
TOOL_CALL_DENIED = "denied"
TOOL_CALL_CANCELLED = "cancelled"
TOOL_CALL_STATUSES = (
    TOOL_CALL_QUEUED,
    TOOL_CALL_PENDING_APPROVAL,
    TOOL_CALL_RUNNING,
    TOOL_CALL_SUCCEEDED,
    TOOL_CALL_FAILED,
    TOOL_CALL_DENIED,
    TOOL_CALL_CANCELLED,
)

# Статусы запроса подтверждения (D4).
APPROVAL_PENDING = "pending"
APPROVAL_APPROVED = "approved"
APPROVAL_DENIED = "denied"
APPROVAL_EXPIRED = "expired"
APPROVAL_CANCELLED = "cancelled"
APPROVAL_STATUSES = (
    APPROVAL_PENDING,
    APPROVAL_APPROVED,
    APPROVAL_DENIED,
    APPROVAL_EXPIRED,
    APPROVAL_CANCELLED,
)

# Статусы песочницы (D5).
SANDBOX_CREATING = "creating"
SANDBOX_RUNNING = "running"
SANDBOX_STOPPING = "stopping"
SANDBOX_STOPPED = "stopped"
SANDBOX_FAILED = "failed"
SANDBOX_STATUSES = (
    SANDBOX_CREATING,
    SANDBOX_RUNNING,
    SANDBOX_STOPPING,
    SANDBOX_STOPPED,
    SANDBOX_FAILED,
)

# Транспорты MCP-сервера (D8).
MCP_TRANSPORT_HTTP = "http"
MCP_TRANSPORT_STDIO = "stdio"
MCP_TRANSPORTS = (MCP_TRANSPORT_HTTP, MCP_TRANSPORT_STDIO)

# Сетевая политика stdio MCP-сервера (v2, D6).
MCP_NETWORK_NONE = "none"
MCP_NETWORK_EGRESS_PROXY = "egress_proxy"
MCP_NETWORK_MODES = (MCP_NETWORK_NONE, MCP_NETWORK_EGRESS_PROXY)

# Провайдеры git (v2, D5).
GIT_PROVIDER_GITHUB = "github"
GIT_PROVIDER_GITLAB = "gitlab"
GIT_PROVIDER_GITEA = "gitea"
GIT_PROVIDERS = (GIT_PROVIDER_GITHUB, GIT_PROVIDER_GITLAB, GIT_PROVIDER_GITEA)

# Статусы сборки среды выполнения проекта (v2, D4).
ENV_BUILD_IDLE = "idle"
ENV_BUILD_BUILDING = "building"
ENV_BUILD_READY = "ready"
ENV_BUILD_FAILED = "failed"
ENV_BUILD_STATUSES = (ENV_BUILD_IDLE, ENV_BUILD_BUILDING, ENV_BUILD_READY, ENV_BUILD_FAILED)


class ToolsError(AppError):
    """Ошибка слоя тулзов."""

    status_code = 500
    code = "tools_error"
    message = "Ошибка слоя тулзов"


class ToolCancelled(ToolsError):  # noqa: N818 - имя зафиксировано контрактом слоя
    """Вызов тулза отменён: ход отменён или песочница остановлена."""

    status_code = 409
    code = "tool_cancelled"
    message = "Вызов тулза отменён"


class TurnFatalToolError(ToolsError):
    """Ошибка тулза, которая завершает ход отказом (D4, D5).

    Обычная ошибка тулза возвращается модели результатом, и ход продолжается. Эта
    ошибка означает, что продолжать нельзя: исполнитель записывает вызов как
    неуспешный с кодом `call_error_code` и поднимает ошибку дальше, а рантайм хода
    переводит ход в `failed` с кодом причины `code`.

    Нужна для ожидания человека внутри хода: истёкший срок вопроса или приёмки не
    должен превращаться в ошибку тулза, с которой модель продолжит работу.
    """

    status_code = 409
    # Код ошибки в записи вызова тулза; по умолчанию совпадает с кодом причины хода.
    call_error_code = "tool_failed"


class ApprovalExpired(TurnFatalToolError):  # noqa: N818 - имя зафиксировано контрактом слоя
    """Срок ожидания подтверждения истёк."""

    code = "approval_expired"
    call_error_code = "approval_timeout"
    message = "Срок ожидания подтверждения истёк"


class QuestionExpired(TurnFatalToolError):  # noqa: N818 - имя зафиксировано контрактом слоя
    """Срок ожидания ответа на вопрос человеку истёк (D5)."""

    code = "question_timeout"
    message = "Срок ожидания ответа на вопрос истёк"


@dataclass(frozen=True, slots=True)
class ToolSpec:
    """Описание тулза для модели и для политики проекта (v2, D7).

    `parameters` — JSON Schema параметров: она уходит провайдеру как есть.
    `approval_mandatory` помечает системно-защищённые операции, для которых режим
    `allowed` отклоняется. `read_only` разрешает параллельное исполнение смежных
    безопасных вызовов в рамках итерации хода.
    """

    name: str
    description: str
    parameters: dict[str, Any] = field(default_factory=lambda: {"type": "object"})
    kind: str = TOOL_KIND_BUILTIN
    default_mode: str = TOOL_MODE_ALLOWED
    approval_mandatory: bool = False
    requires_sandbox: bool = False
    read_only: bool = False


@dataclass(frozen=True, slots=True)
class ToolResult:
    """Результат вызова тулза: текст для модели, признак ошибки и метаданные усечения.

    Ошибка тулза — не отказ хода: результат с `is_error` возвращается модели, и ход
    продолжается (D3, D7).
    """

    content: str
    is_error: bool = False
    error_code: str | None = None
    truncated: bool = False
    full_length: int | None = None
    preserve_tail: bool = False
    output_ref: str | None = None


@dataclass(frozen=True, slots=True)
class ToolBinding:
    """Привязка тулза к реестру хода: спецификация и способ исполнения.

    Встроенный тулз исполняется объектом `builtin`, тулз MCP-сервера — сервисом
    MCP по `mcp_server_id` и `mcp_tool_name`.
    """

    spec: ToolSpec
    builtin: BuiltinTool | None = None
    mcp_server_id: uuid.UUID | None = None
    mcp_tool_name: str | None = None

    @property
    def name(self) -> str:
        return self.spec.name

    @property
    def kind(self) -> str:
        return self.spec.kind

    def definition(self) -> ToolDefinition:
        """Описание тулза для запроса к модели."""

        return ToolDefinition(
            name=self.spec.name,
            description=self.spec.description,
            parameters=self.spec.parameters,
        )


class BuiltinTool(Protocol):
    """Встроенный тулз: имя, спецификация и исполнение вызова."""

    name: str
    spec: ToolSpec

    async def execute(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult: ...


class ToolRegistry(Protocol):
    """Реестр тулзов хода: описания для модели и поиск привязки по имени."""

    def definitions(self) -> tuple[ToolDefinition, ...]: ...

    def get(self, name: str) -> ToolBinding | None: ...


class EmptyToolRegistry:
    """Пустой реестр: описаний нет, любой вызов тулза неизвестен.

    Поведение Phase 2 сохраняется, пока реестр хода не собран из каталога и
    политики проекта (D3, D11).
    """

    def definitions(self) -> tuple[ToolDefinition, ...]:
        return ()

    def get(self, name: str) -> ToolBinding | None:
        return None


EMPTY_TOOL_REGISTRY = EmptyToolRegistry()


@dataclass(frozen=True, slots=True)
class SandboxRunInfo:
    """Состояние песочницы хода: запись, рабочая копия, ветка и контейнер."""

    id: uuid.UUID
    status: str
    workspace_path: str
    branch: str | None = None
    container_name: str | None = None
    base_commit: str | None = None
    image: str | None = None
    # uid процесса кода агента в контейнере: по нему проверяется изоляция stdio-сервера MCP (D8).
    sandbox_uid: int | None = None
    workspace_volume: str | None = None
    network_mode: str = "none"
    mount_mode: str = "volume"
    docker_mode: str = "unknown"


@dataclass(frozen=True, slots=True)
class SandboxSpec:
    """Параметры контейнера песочницы: образ, лимиты, изоляция и точки монтирования (v2, D4)."""

    image: str
    workspace_path: str
    mirror_path: str | None = None
    memory: str = "512m"
    cpus: str = "1"
    pids_limit: int = 256
    user: str = "1000:1000"
    timeout_seconds: float = 60.0
    network: str = "none"
    # Идентификатор записи песочницы: попадает в метку `berry.run_id` контейнера (D5, D17).
    run_id: uuid.UUID | None = None
    # uid владельца tmpfs `/run/berry`: каталог секретов stdio-серверов MCP (D8).
    mcp_uid: int | None = None
    # Усиленные параметры изоляции v2 (D4).
    read_only_rootfs: bool = True
    ipc_mode: str = "private"
    nofile_limit: int = 1024
    tmpfs_size_mb: int = 256
    disk_quota_mb: int = 4096
    mount_mode: str = "volume"
    workspace_volume: str | None = None
    agent_volume: str | None = None
    extra_mounts: tuple[str, ...] = ()
    extra_env: tuple[tuple[str, str], ...] = ()
    resource_kind: str = "sandbox"


@dataclass(frozen=True, slots=True)
class ExecResult:
    """Результат команды в песочнице: код выхода, вывод и признак обрезки."""

    exit_code: int
    stdout: str = ""
    stderr: str = ""
    duration_ms: int = 0
    truncated: bool = False


@dataclass(frozen=True, slots=True)
class SandboxProcess:
    """Долгоживущий процесс песочницы: контейнер, команда и время старта."""

    container_name: str
    command: str
    started_at: datetime
    pid: int | None = None


class SandboxDriver(Protocol):
    """Драйвер песочницы: запуск контейнера, команды, процессы и остановка."""

    async def start(self, spec: SandboxSpec) -> str:
        """Запускает контейнер по спецификации и возвращает его имя."""

    async def exec(
        self,
        container_name: str,
        command: str,
        *,
        timeout_seconds: float,
        user: str | None = None,
        stdin: bytes | None = None,
    ) -> ExecResult:
        """Выполняет команду в контейнере от имени `user` с подачей `stdin`."""

    async def spawn(
        self, container_name: str, command: str, *, user: str | None = None
    ) -> SandboxProcess:
        """Запускает долгоживущий процесс в контейнере от имени `user`."""

    async def stop(self, container_name: str) -> None:
        """Останавливает и удаляет контейнер."""

    async def is_running(self, container_name: str) -> bool:
        """Жив ли контейнер."""


class SandboxChannel(Protocol):
    """Построчный канал к процессу песочницы: stdin, stdout и закрытие.

    Канал нужен stdio-серверу MCP: обмен идёт напрямую через потоки процесса,
    без промежуточных файлов в контейнере (D8).
    """

    async def write_line(self, line: str) -> None:
        """Отправляет строку процессу."""

    async def read_line(self) -> str:
        """Читает строку от процесса."""

    async def aclose(self) -> None:
        """Закрывает канал и освобождает процесс."""


class SandboxManager(Protocol):
    """Менеджер песочницы хода: ленивое создание и остановка в любом исходе."""

    async def ensure(self, ctx: ToolRunContext) -> SandboxRunInfo:
        """Создаёт песочницу при первом обращении и возвращает её состояние."""

    async def exec(
        self,
        ctx: ToolRunContext,
        command: str,
        *,
        timeout_seconds: float | None = None,
        user: str | None = None,
        stdin: bytes | None = None,
    ) -> ExecResult:
        """Выполняет команду в песочнице хода, создавая её при необходимости."""

    async def spawn(
        self, ctx: ToolRunContext, command: str, *, user: str | None = None
    ) -> SandboxProcess:
        """Запускает долгоживущий процесс в песочнице хода."""

    async def open_channel(
        self, ctx: ToolRunContext, command: str, *, user: str | None = None
    ) -> SandboxChannel:
        """Открывает построчный канал к процессу в песочнице хода (D8)."""

    async def stop(self, reason: str) -> None:
        """Останавливает песочницу с указанием причины."""


class GitService(Protocol):
    """Git-операции хоста: состояние, diff, журнал, коммит, публикация и PR."""

    async def status(self, ctx: ToolRunContext) -> ToolResult: ...

    async def diff(
        self, ctx: ToolRunContext, *, path: str | None = None, cached: bool = False
    ) -> ToolResult: ...

    async def log(self, ctx: ToolRunContext, *, limit: int = 20) -> ToolResult: ...

    async def commit(
        self,
        ctx: ToolRunContext,
        *,
        message: str,
        paths: Sequence[str] | None = None,
    ) -> ToolResult: ...

    async def push(self, ctx: ToolRunContext, *, branch: str | None = None) -> ToolResult: ...

    async def open_pr(
        self,
        ctx: ToolRunContext,
        *,
        title: str,
        body: str = "",
        base: str | None = None,
    ) -> ToolResult: ...


class McpService(Protocol):
    """MCP-клиент: обнаружение тулзов сервера, вызов и закрытие транспортов."""

    async def discover(self, session: AsyncSession) -> tuple[ToolBinding, ...]:
        """Тулзы MCP-серверов проекта; недоступный сервер пропускается."""

    async def call(
        self, binding: ToolBinding, arguments: dict[str, Any], ctx: ToolRunContext
    ) -> ToolResult:
        """Вызывает тулз MCP-сервера."""

    async def aclose(self) -> None:
        """Закрывает транспорты клиента."""


class SubagentService(Protocol):
    """Порождение саб-агента: дочерняя сессия со своим ходом (D9)."""

    async def spawn(self, arguments: dict[str, Any], ctx: ToolRunContext) -> ToolResult:
        """Запускает саб-агента и возвращает его ответ."""


@dataclass(frozen=True, slots=True)
class ToolServices:
    """Сервисы, доступные тулзам хода: песочница, git, MCP и саб-агенты.

    Отсутствие сервиса означает, что соответствующая возможность в этом ходу
    недоступна: тулз возвращает модели ошибку, а не падает.
    """

    sandbox: SandboxManager | None = None
    git: GitService | None = None
    mcp: McpService | None = None
    subagent: SubagentService | None = None


# Колбэк потоковой доставки отредактированных чанков вывода команды: (stream_name, text).
ToolOutputChunkCallback = Callable[[str, str], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class ToolRunContext:
    """Контекст вызова тулза: проект, сессия, ход, вызов и сервисы.

    Идентификаторы нужны для записи состояния и событий; секретов в контексте нет.
    """

    workspace_id: uuid.UUID
    project_id: uuid.UUID
    session_id: uuid.UUID
    turn_id: uuid.UUID
    tool_call_id: uuid.UUID
    services: ToolServices = field(default_factory=ToolServices)
    # Дедлайн хода: срок ожидания approval не выходит за него (D4).
    deadline: datetime | None = None
    # Потоковый колбэк для `STREAM_TOOL_OUTPUT_CHUNK` (v2, D7).
    emit_output_chunk: ToolOutputChunkCallback | None = None


class TurnSuspendRequested(Exception):  # noqa: N818 - доменный сигнал приостановки хода
    """Сигнал двухфазной приостановки хода (`tool_call`/`question`/`task_acceptance`)."""

    def __init__(
        self,
        *,
        call_id: uuid.UUID,
        provider_call_id: str,
        tool_name: str,
        arguments: dict[str, Any],
        kind: str,
        mcp_server_id: uuid.UUID | None = None,
        wait_kind: str = "tool_call",
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(f"Требуется ожидание человека для вызова {tool_name}")
        self.call_id = call_id
        self.provider_call_id = provider_call_id
        self.tool_name = tool_name
        self.arguments = arguments
        self.kind = kind
        self.mcp_server_id = mcp_server_id
        self.wait_kind = wait_kind
        self.extra = extra or {}


@dataclass(frozen=True, slots=True)
class PreparedToolCall:
    """Предзаписанный вызов тулза батча в статусе `queued` для durable suspend/resume."""

    call_id: uuid.UUID
    provider_call_id: str
    name: str
    arguments: dict[str, Any]
    iteration: int
    position: int
    arguments_error: str | None = None


@dataclass(frozen=True, slots=True)
class ToolCallRequest:
    """Запрос на вызов тулза: имя, аргументы и положение в ходе.

    `call_id` — идентификатор вызова от провайдера, по нему результат возвращается
    в контекст модели. `iteration` — номер итерации хода, `position` — порядок
    вызова внутри итерации (D1, D2).
    """

    name: str
    arguments: dict[str, Any]
    iteration: int
    position: int
    call_id: str
    arguments_error: str | None = None


@dataclass(frozen=True, slots=True)
class ToolOutcome:
    """Итог вызова тулза: статус, результат и ссылки на связанные записи."""

    tool_call_id: uuid.UUID
    name: str
    status: str
    content: str = ""
    is_error: bool = False
    error_code: str | None = None
    duration_ms: int | None = None
    approval_id: uuid.UUID | None = None
    sandbox_run_id: uuid.UUID | None = None
    subagent_session_id: uuid.UUID | None = None
    mcp_server_id: uuid.UUID | None = None
    provider_call_id: str | None = None


class ToolExecutor(Protocol):
    """Исполнитель вызовов: политика, подтверждение, запись и события.

    Исполнитель собирается на ход: он держит контекст хода и сервисы, поэтому
    подтверждение, песочница и саб-агенты доступны всем вызовам хода (D1, D4).
    """

    async def execute(self, request: ToolCallRequest) -> ToolOutcome: ...

    async def aclose(self) -> None:
        """Освобождает ресурсы исполнителя."""


@dataclass(frozen=True, slots=True)
class TurnToolScope:
    """Область хода для сборки исполнителя: проект, сессия, ход, реестр и дедлайн.

    Дедлайн ограничивает срок ожидания approval: запрос подтверждения не живёт дольше
    хода (D4). Реестр фиксирует набор тулзов, доступных ходу и его саб-агентам (D9).
    """

    workspace_id: uuid.UUID
    project_id: uuid.UUID
    session_id: uuid.UUID
    turn_id: uuid.UUID
    registry: ToolRegistry
    deadline: datetime | None = None
    is_subagent: bool = False


# Фабрика исполнителя хода: собирается на каждый ход из сервисов и реестра.
ToolExecutorFactory = Callable[[TurnToolScope], ToolExecutor]


@runtime_checkable
class ToolRoleScope(Protocol):
    """Ограничение реестра тулзов ролью или профилем без импорта доменных слоёв (v2, D7)."""

    @property
    def role_key(self) -> str: ...

    @property
    def tool_names(self) -> frozenset[str]: ...

    @property
    def allow_mcp(self) -> bool: ...


@dataclass(frozen=True, slots=True)
class TurnBootstrapContext:
    """Контекст сборки тулзов хода для провайдеров `ToolProvider` (v2, D7)."""

    workspace_id: uuid.UUID
    project_id: uuid.UUID
    session_id: uuid.UUID
    turn_id: uuid.UUID
    role_key: str | None = None
    task_id: uuid.UUID | None = None
    step_id: uuid.UUID | None = None
    node_execution_id: uuid.UUID | None = None
    in_workflow_run: bool = False
    allowed_outcomes: tuple[str, ...] = ()
    output_schema: dict[str, Any] | None = None


class ToolRegistryBuilder:
    """Сборщик спецификаций, реализаций и исключений для одного хода (v2, D7)."""

    __slots__ = ("_excluded", "_specs", "_tools")

    def __init__(self) -> None:
        self._specs: dict[str, ToolSpec] = {}
        self._tools: dict[str, BuiltinTool] = {}
        self._excluded: set[str] = set()

    def register(self, tool: BuiltinTool) -> None:
        """Регистрирует реализацию тулза вместе с его спецификацией."""

        self._specs[tool.spec.name] = tool.spec
        self._tools[tool.name] = tool

    def register_spec(self, spec: ToolSpec) -> None:
        """Регистрирует спецификацию тулза (если реализация подключается отдельно)."""

        self._specs[spec.name] = spec

    def exclude(self, tool_name: str) -> None:
        """Исключает тулз из итогового реестра хода."""

        self._excluded.add(tool_name)

    def specs(self) -> tuple[ToolSpec, ...]:
        """Собранные спецификации в порядке регистрации."""

        return tuple(self._specs.values())

    def tools(self) -> dict[str, BuiltinTool]:
        """Собранные реализации тулзов по именам."""

        return dict(self._tools)

    def excluded(self) -> tuple[str, ...]:
        """Имена тулзов, исключённых из реестра хода."""

        return tuple(sorted(self._excluded))


@runtime_checkable
class ToolProvider(Protocol):
    """Провайдер тулзов доменного слоя для инверсии зависимостей (v2, D7)."""

    name: str

    def specs(self) -> Sequence[ToolSpec]:
        """Полный набор спецификаций тулзов, предоставляемых слоем."""

    def register_tools(self, builder: ToolRegistryBuilder, ctx: TurnBootstrapContext) -> None:
        """Подключает реализации (и при необходимости исключения) тулзов к ходу."""


@dataclass(frozen=True, slots=True)
class ApprovalDecisionInfo:
    """Результат ожидания подтверждения человека без прямой зависимости от ORM офиса."""

    id: uuid.UUID
    status: str
    comment: str | None = None
    expires_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class QuestionDecisionInfo:
    """Результат ожидания ответа на вопрос человеку без прямой зависимости от ORM офиса."""

    id: uuid.UUID
    status: str
    answer: str | None = None
    answered_by: uuid.UUID | None = None
    expires_at: datetime | None = None


@runtime_checkable
class ApprovalBackend(Protocol):
    """Контракт durable suspend/resume ожиданий (`tool_call`, `question`, `task_acceptance`)."""

    async def create_approval(
        self,
        session: AsyncSession,
        *,
        workspace_id: uuid.UUID,
        session_id: uuid.UUID,
        turn_id: uuid.UUID,
        tool_call_id: uuid.UUID,
        tool_name: str,
        arguments: dict[str, Any],
        deadline: datetime | None,
    ) -> uuid.UUID: ...

    async def create_acceptance_approval(
        self,
        session: AsyncSession,
        *,
        workspace_id: uuid.UUID,
        session_id: uuid.UUID,
        turn_id: uuid.UUID,
        summary: str,
        deadline: datetime | None,
    ) -> uuid.UUID: ...

    async def create_question(
        self,
        session: AsyncSession,
        *,
        workspace_id: uuid.UUID,
        session_id: uuid.UUID,
        turn_id: uuid.UUID,
        question: str,
        context: str | None,
        deadline: datetime | None,
    ) -> uuid.UUID: ...

    async def get_approval(
        self,
        session: AsyncSession,
        *,
        approval_id: uuid.UUID,
    ) -> ApprovalDecisionInfo | None: ...

    async def expire_approval(
        self,
        session: AsyncSession,
        *,
        workspace_id: uuid.UUID,
        approval_id: uuid.UUID,
    ) -> ApprovalDecisionInfo | None: ...

    async def get_question(
        self,
        session: AsyncSession,
        *,
        turn_id: uuid.UUID,
    ) -> QuestionDecisionInfo | None: ...

    async def expire_question(
        self,
        session: AsyncSession,
        *,
        workspace_id: uuid.UUID,
        question_id: uuid.UUID,
    ) -> QuestionDecisionInfo | None: ...

    async def finalize_acceptance_decision(
        self,
        session: AsyncSession,
        *,
        workspace_id: uuid.UUID,
        approval_id: uuid.UUID,
    ) -> dict[str, Any]: ...

    async def on_turn_waiting_human(
        self,
        session: AsyncSession,
        *,
        turn_id: uuid.UUID,
        wait_kind: str,
    ) -> None: ...

    async def on_turn_resumed(
        self,
        session: AsyncSession,
        *,
        turn_id: uuid.UUID,
    ) -> None: ...

    async def cancel_pending_approvals(
        self,
        session: AsyncSession,
        *,
        workspace_id: uuid.UUID,
        turn_id: uuid.UUID,
    ) -> int: ...


@runtime_checkable
class TaskGitHook(Protocol):
    """Хуки интеграции git/песочницы с задачами и артефактами без импорта `app.office`."""

    async def resolve_task_branch(
        self, session: AsyncSession, *, session_id: uuid.UUID
    ) -> str | None: ...

    async def update_task_head_commit(
        self,
        session: AsyncSession,
        *,
        session_id: uuid.UUID,
        branch: str,
        commit_sha: str,
    ) -> None: ...

    async def on_pull_request_recorded(self, session: AsyncSession, *, row: Any) -> None: ...


@dataclass(frozen=True, slots=True)
class ResolvedTurnContext:
    """Разрешённый доменный контекст хода: роль, промпт, граф и ограничения (v2, D7)."""

    role: ToolRoleScope | None = None
    system_prompt: str | None = None
    in_workflow_run: bool = False
    excluded_tools: tuple[str, ...] = ()
    node_execution_id: uuid.UUID | None = None
    allowed_outcomes: tuple[str, ...] = ()
    output_schema: dict[str, Any] | None = None


@runtime_checkable
class TurnContextResolver(Protocol):
    """Резолвер контекста сессии хода без импорта `office`/`workflow` из `app.tools`."""

    async def resolve(
        self, session: AsyncSession, *, agent_session: Any
    ) -> ResolvedTurnContext: ...
