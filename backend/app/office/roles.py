"""Каталог встроенных ролей офиса Phase 4: роли, наборы тулзов и контракты handoff (D2).

Каталог задан кодом и в рантайме не меняется: таблицы ролей нет, редактирование ролей и
кастомные роли — Phase 6. В данных хранится только назначение модели на роль (D8).

Модуль не импортирует `app.agent`, `app.tools` и `app.identity`: имена тулзов записаны
строками, поэтому слой офиса не зависит от слоя тулзов (D1).

Контракт handoff — пара «отправитель, получатель»: у каждой разрешённой цели своя
pydantic-модель payload, из которой берётся JSON Schema. Передача в роль вне списка
отклоняется, а payload проверяется по схеме получателя.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.office.contracts import RoleContext

# Ключи встроенных профилей агентов v2 (и обратная совместимость ключей Phase 4).
ROLE_COORDINATOR = "coordinator"
ROLE_PLANNER = "planner"
ROLE_ENGINEER = "engineer"
ROLE_REVIEWER = "reviewer"
ROLE_QA_E2E = "qa_e2e"
ROLE_OPS = "ops"

ROLE_CEO = "ceo"
ROLE_TEAM_LEAD = "team_lead"
ROLE_ANALYST = "analyst"
ROLE_DEVELOPER = "developer"
ROLE_TESTER = "tester"
ROLE_COO = "coo"

CANONICAL_ROLE_KEYS: tuple[str, ...] = (
    ROLE_COORDINATOR,
    ROLE_PLANNER,
    ROLE_ENGINEER,
    ROLE_REVIEWER,
    ROLE_QA_E2E,
    ROLE_OPS,
)
LEGACY_ROLE_KEYS: tuple[str, ...] = (
    ROLE_CEO,
    ROLE_TEAM_LEAD,
    ROLE_ANALYST,
    ROLE_DEVELOPER,
    ROLE_TESTER,
    ROLE_COO,
)
ROLE_KEYS: tuple[str, ...] = (*CANONICAL_ROLE_KEYS, *LEGACY_ROLE_KEYS)

# Соответствие исторических ключей ролей каноническим профилям v2 (D1).
ROLE_ALIASES: Mapping[str, str] = MappingProxyType(
    {
        ROLE_CEO: ROLE_COORDINATOR,
        ROLE_TEAM_LEAD: ROLE_PLANNER,
        ROLE_ANALYST: ROLE_PLANNER,
        ROLE_DEVELOPER: ROLE_ENGINEER,
        ROLE_TESTER: ROLE_QA_E2E,
        ROLE_COO: ROLE_OPS,
    }
)
ROLE_REVERSE_ALIASES: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        ROLE_COORDINATOR: (ROLE_CEO,),
        ROLE_PLANNER: (ROLE_TEAM_LEAD, ROLE_ANALYST),
        ROLE_ENGINEER: (ROLE_DEVELOPER,),
        ROLE_REVIEWER: (),
        ROLE_QA_E2E: (ROLE_TESTER,),
        ROLE_OPS: (ROLE_COO,),
    }
)

# Тулзы офиса: они описаны в каталоге тулзов, спеки живут в слое тулзов (D7).
OFFICE_TOOL_TASK_CREATE = "task_create"
OFFICE_TOOL_TASK_COMMENT = "task_comment"
OFFICE_TOOL_HANDOFF = "handoff"
OFFICE_TOOL_ASK_HUMAN = "ask_human"
OFFICE_TOOL_REQUEST_ACCEPTANCE = "request_acceptance"
OFFICE_TOOL_ARTIFACT_CREATE = "artifact_create"
OFFICE_TOOL_ARTIFACT_LIST = "artifact_list"
OFFICE_TOOL_OPEN_SURFACE = "open_surface"
OFFICE_TOOL_NAMES: frozenset[str] = frozenset(
    {
        OFFICE_TOOL_TASK_CREATE,
        OFFICE_TOOL_TASK_COMMENT,
        OFFICE_TOOL_HANDOFF,
        OFFICE_TOOL_ASK_HUMAN,
        OFFICE_TOOL_REQUEST_ACCEPTANCE,
        OFFICE_TOOL_ARTIFACT_CREATE,
        OFFICE_TOOL_ARTIFACT_LIST,
        OFFICE_TOOL_OPEN_SURFACE,
    }
)

# Имена встроенных тулзов слоя tools: в офисе это только названия (D1, D7).
TOOL_READ_FILE = "read_file"
TOOL_EDIT_FILE = "edit_file"
TOOL_APPLY_PATCH = "apply_patch"
TOOL_WRITE_FILE = "write_file"
TOOL_DELETE_FILE = "delete_file"
TOOL_MOVE_FILE = "move_file"
TOOL_GLOB_FILES = "glob_files"
TOOL_GREP_SEARCH = "grep_search"
TOOL_FS_READ = "fs_read"
TOOL_FS_LIST = "fs_list"
TOOL_FS_SEARCH = "fs_search"
TOOL_FS_WRITE = "fs_write"
TOOL_SHELL_EXEC = "shell_exec"
TOOL_GIT_STATUS = "git_status"
TOOL_GIT_DIFF = "git_diff"
TOOL_GIT_LOG = "git_log"
TOOL_GIT_COMMIT = "git_commit"
TOOL_GIT_PUSH = "git_push"
TOOL_GIT_OPEN_PR = "git_open_pr"
TOOL_SUBAGENT_SPAWN = "subagent_spawn"
# Тулз планирования движка: имя записано строкой, слой тулзов подключает реализацию (D1).
TOOL_WORKFLOW_PLAN = "workflow_plan"
# Тулзы слоя Engineering Ops (COO): имена записаны строками без импорта `app.coo` (D1, D12).
TOOL_IMP_CREATE = "imp_create"
TOOL_COO_QUERY_METRICS = "coo_query_metrics"
TOOL_COO_LIST_INCIDENT_SAMPLES = "coo_list_incident_samples"
TOOL_COO_LIST_IMPROVEMENTS = "coo_list_improvements"
TOOL_COO_READ_PROFILE_CONFIG = "coo_read_profile_config"
TOOL_COO_READ_WORKFLOW_PLAN = "coo_read_workflow_plan"
COO_DIAGNOSTIC_TOOLS: frozenset[str] = frozenset(
    {
        TOOL_COO_QUERY_METRICS,
        TOOL_COO_LIST_INCIDENT_SAMPLES,
        TOOL_COO_LIST_IMPROVEMENTS,
        TOOL_COO_READ_PROFILE_CONFIG,
        TOOL_COO_READ_WORKFLOW_PLAN,
    }
)

# Группы возможностей тулзов для профилей агентов (v2, D1).
TOOL_GROUP_OFFICE_CORE = "office_core"
TOOL_GROUP_OFFICE_ACCEPTANCE = "office_acceptance"
TOOL_GROUP_WORKFLOW_PLAN = "workflow_plan"
TOOL_GROUP_REPO_READ = "repo_read"
TOOL_GROUP_REPO_WRITE = "repo_write"
TOOL_GROUP_SHELL = "shell"
TOOL_GROUP_GIT_WRITE = "git_write"
TOOL_GROUP_SUBAGENTS = "subagents"
TOOL_GROUP_OPS = "ops"

REPO_READ_TOOLS: frozenset[str] = frozenset(
    {
        TOOL_READ_FILE,
        TOOL_GLOB_FILES,
        TOOL_GREP_SEARCH,
        TOOL_FS_READ,
        TOOL_FS_LIST,
        TOOL_FS_SEARCH,
        TOOL_GIT_STATUS,
        TOOL_GIT_DIFF,
        TOOL_GIT_LOG,
    }
)
REPO_WRITE_TOOLS: frozenset[str] = frozenset(
    {
        TOOL_EDIT_FILE,
        TOOL_APPLY_PATCH,
        TOOL_WRITE_FILE,
        TOOL_DELETE_FILE,
        TOOL_MOVE_FILE,
        TOOL_FS_WRITE,
    }
)
GIT_WRITE_TOOLS: frozenset[str] = frozenset(
    {
        TOOL_GIT_COMMIT,
        TOOL_GIT_PUSH,
        TOOL_GIT_OPEN_PR,
    }
)
OFFICE_CORE_TOOLS: frozenset[str] = frozenset(
    {
        OFFICE_TOOL_TASK_COMMENT,
        OFFICE_TOOL_HANDOFF,
        OFFICE_TOOL_ASK_HUMAN,
        OFFICE_TOOL_ARTIFACT_CREATE,
        OFFICE_TOOL_ARTIFACT_LIST,
        OFFICE_TOOL_OPEN_SURFACE,
    }
)
COORDINATOR_TOOLS: frozenset[str] = frozenset(
    {
        OFFICE_TOOL_TASK_CREATE,
        OFFICE_TOOL_TASK_COMMENT,
        OFFICE_TOOL_HANDOFF,
        OFFICE_TOOL_ARTIFACT_LIST,
        OFFICE_TOOL_OPEN_SURFACE,
        *REPO_READ_TOOLS,
    }
)
PAIR_MODE_TOOLS: frozenset[str] = frozenset(
    {
        *COORDINATOR_TOOLS,
        OFFICE_TOOL_ARTIFACT_CREATE,
        *REPO_WRITE_TOOLS,
        TOOL_SHELL_EXEC,
        *GIT_WRITE_TOOLS,
        TOOL_SUBAGENT_SPAWN,
    }
)

TOOL_GROUPS: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        TOOL_GROUP_OFFICE_CORE: OFFICE_CORE_TOOLS,
        TOOL_GROUP_OFFICE_ACCEPTANCE: frozenset({OFFICE_TOOL_REQUEST_ACCEPTANCE}),
        TOOL_GROUP_WORKFLOW_PLAN: frozenset({TOOL_WORKFLOW_PLAN}),
        TOOL_GROUP_REPO_READ: REPO_READ_TOOLS,
        TOOL_GROUP_REPO_WRITE: REPO_WRITE_TOOLS,
        TOOL_GROUP_SHELL: frozenset({TOOL_SHELL_EXEC}),
        TOOL_GROUP_GIT_WRITE: GIT_WRITE_TOOLS,
        TOOL_GROUP_SUBAGENTS: frozenset({TOOL_SUBAGENT_SPAWN}),
        TOOL_GROUP_OPS: frozenset(
            {
                TOOL_IMP_CREATE,
                *COO_DIAGNOSTIC_TOOLS,
                OFFICE_TOOL_TASK_COMMENT,
                OFFICE_TOOL_ARTIFACT_CREATE,
                OFFICE_TOOL_ARTIFACT_LIST,
                OFFICE_TOOL_OPEN_SURFACE,
            }
        ),
    }
)


def canonical_role_key(role_key: str) -> str:
    """Возвращает канонический ключ профиля v2 для исторического псевдонима."""

    return ROLE_ALIASES.get(role_key, role_key)


def role_alias_candidates(role_key: str) -> tuple[str, ...]:
    """Ключи-кандидаты для поиска модели или профиля с учётом обратной совместимости."""

    canonical = canonical_role_key(role_key)
    candidates: list[str] = [role_key]
    if canonical not in candidates:
        candidates.append(canonical)
    for alias in ROLE_REVERSE_ALIASES.get(canonical, ()):
        if alias not in candidates:
            candidates.append(alias)
    return tuple(candidates)


def resolve_tool_names(
    tool_groups: tuple[str, ...] | list[str],
    tool_names: tuple[str, ...] | list[str] = (),
) -> frozenset[str]:
    """Собирает итоговый набор имён тулзов из групп возможностей и явного списка."""

    names: set[str] = set(tool_names)
    for group in tool_groups:
        names.update(TOOL_GROUPS.get(group, ()))
    return frozenset(names)


class HandoffPayload(BaseModel):
    """База payload handoff: лишние поля запрещены, лишний аргумент — ошибка контракта."""

    model_config = ConfigDict(extra="forbid")


class CeoToTeamLeadPayload(HandoffPayload):
    """Вход CEO: цель, контекст, ограничения и критерии приёмки."""

    goal: str = Field(min_length=1, description="Цель задачи одной фразой.")
    context: str = Field(default="", description="Контекст: что уже известно и что просили.")
    constraints: list[str] = Field(default_factory=list, description="Ограничения и рамки работы.")
    acceptance_criteria: list[str] = Field(
        default_factory=list, description="Критерии приёмки задачи."
    )


class TeamLeadToAnalystPayload(HandoffPayload):
    """Вход руководителя команды для аналитика: цель, вопросы и ограничения."""

    goal: str = Field(min_length=1, description="Цель части задачи.")
    questions: list[str] = Field(default_factory=list, description="Вопросы, которые надо снять.")
    constraints: list[str] = Field(default_factory=list, description="Ограничения и рамки работы.")
    references: list[str] = Field(
        default_factory=list, description="Ссылки на материалы и артефакты."
    )


class TeamLeadToDeveloperPayload(HandoffPayload):
    """Вход руководителя команды для разработчика: цель, объём и критерии приёмки."""

    goal: str = Field(min_length=1, description="Цель части задачи.")
    scope: str = Field(default="", description="Что именно нужно сделать.")
    constraints: list[str] = Field(default_factory=list, description="Ограничения и рамки работы.")
    acceptance_criteria: list[str] = Field(
        default_factory=list, description="Критерии приёмки результата."
    )


class TeamLeadToTesterPayload(HandoffPayload):
    """Вход руководителя команды для тестировщика: цель, объём и что проверять."""

    goal: str = Field(min_length=1, description="Цель проверки.")
    scope: str = Field(default="", description="Что проверяется.")
    check_points: list[str] = Field(
        default_factory=list, description="Что проверить в первую очередь."
    )
    acceptance_criteria: list[str] = Field(
        default_factory=list, description="Критерии приёмки задачи."
    )


class AnalystToDeveloperPayload(HandoffPayload):
    """Вход аналитика для разработчика: цель, спецификация и ограничения."""

    goal: str = Field(min_length=1, description="Цель реализации.")
    spec: str = Field(default="", description="Готовая спецификация или её выжимка.")
    constraints: list[str] = Field(default_factory=list, description="Ограничения и рамки работы.")
    references: list[str] = Field(
        default_factory=list, description="Ссылки на материалы и артефакты."
    )


class AnalystToTeamLeadPayload(HandoffPayload):
    """Вход аналитика для руководителя команды: выводы, вопросы и рекомендация."""

    findings: str = Field(min_length=1, description="Выводы по задаче.")
    open_questions: list[str] = Field(
        default_factory=list, description="Вопросы, которые остались открытыми."
    )
    recommendation: str = Field(default="", description="Рекомендация руководителю команды.")


class DeveloperToTesterPayload(HandoffPayload):
    """Вход разработчика для тестировщика: что изменилось и как это проверить."""

    summary: str = Field(min_length=1, description="Что сделано.")
    changes: list[str] = Field(default_factory=list, description="Список изменений.")
    how_to_check: str = Field(default="", description="Как проверить результат.")
    references: list[str] = Field(
        default_factory=list, description="Ссылки на материалы и артефакты."
    )


class DeveloperToAnalystPayload(HandoffPayload):
    """Вход разработчика для аналитика: вопрос по требованиям и его контекст."""

    question: str = Field(min_length=1, description="Вопрос по требованиям.")
    context: str = Field(default="", description="Контекст вопроса: что уже сделано.")


class TesterToDeveloperPayload(HandoffPayload):
    """Вход тестировщика для разработчика: итог проверки и дефекты."""

    summary: str = Field(min_length=1, description="Итог проверки.")
    defects: list[str] = Field(default_factory=list, description="Найденные дефекты.")
    reproduction_steps: str = Field(default="", description="Шаги воспроизведения дефектов.")


class TesterToTeamLeadPayload(HandoffPayload):
    """Вход тестировщика для руководителя команды: вердикт и итог проверки."""

    summary: str = Field(min_length=1, description="Итог проверки.")
    verdict: str = Field(min_length=1, description="Вердикт проверки: passed или failed.")
    defects: list[str] = Field(default_factory=list, description="Найденные дефекты.")


@dataclass(frozen=True, slots=True)
class HandoffContract:
    """Контракт передачи задачи: отправитель, получатель и схема payload.

    JSON Schema payload берётся из pydantic-модели: контракт один на пару ролей, поэтому
    у аналитика контракты от руководителя команды и от разработчика различаются.
    """

    from_role: str
    to_role: str
    payload_model: type[BaseModel]

    def json_schema(self) -> dict[str, Any]:
        """JSON Schema payload контракта."""

        return self.payload_model.model_json_schema()

    def validate(self, payload: Mapping[str, Any]) -> BaseModel:
        """Проверяет payload по схеме контракта; расхождение — ошибка pydantic."""

        return self.payload_model.model_validate(dict(payload))


@dataclass(frozen=True, slots=True)
class RoleDefinition:
    """Встроенная роль офиса: назначение, инструкция, тулзы и контракты handoff.

    Набор тулзов ограничивает реестр хода, признак доступа к MCP решает, попадают ли
    тулзы MCP-серверов в реестр роли (D2).
    """

    role_key: str
    name: str
    purpose: str
    instructions: str
    tool_names: frozenset[str]
    allow_mcp: bool
    can_request_acceptance: bool
    handoff_contracts: Mapping[str, HandoffContract]

    @property
    def handoff_targets(self) -> frozenset[str]:
        """Роли-получатели, которым роль может передать задачу."""

        return frozenset(self.handoff_contracts)

    def to_context(self) -> RoleContext:
        """Контекст роли для сборки хода: тулзы, доступ к MCP и цели handoff (D1)."""

        return RoleContext(
            role_key=self.role_key,
            name=self.name,
            instructions=self.instructions,
            tool_names=self.tool_names,
            allow_mcp=self.allow_mcp,
            handoff_targets=self.handoff_targets,
            can_request_acceptance=self.can_request_acceptance,
        )


def _contract(from_role: str, to_role: str, payload_model: type[BaseModel]) -> HandoffContract:
    """Контракт передачи между ролями."""

    return HandoffContract(from_role=from_role, to_role=to_role, payload_model=payload_model)


ROLES: Mapping[str, RoleDefinition] = MappingProxyType(
    {
        ROLE_CEO: RoleDefinition(
            role_key=ROLE_CEO,
            name="CEO",
            purpose=(
                "Ассистент команды: принимает запрос участника, заводит задачу и передаёт "
                "её руководителю команды."
            ),
            instructions=(
                "Ты — CEO команды. Ты принимаешь запрос участника и превращаешь его в задачу "
                "команды. Если цель неясна, уточни её в ответе участнику, а не догадывайся.\n"
                "Задачу ты не выполняешь сам: опиши цель, контекст, ограничения и критерии "
                "приёмки и передай задачу руководителю команды.\n"
                "Отвечай участнику по существу и на языке собеседника; говори прямо, чего "
                "не хватает для начала работы."
            ),
            tool_names=COORDINATOR_TOOLS,
            allow_mcp=False,
            can_request_acceptance=False,
            handoff_contracts=MappingProxyType(
                {
                    ROLE_TEAM_LEAD: _contract(ROLE_CEO, ROLE_TEAM_LEAD, CeoToTeamLeadPayload),
                }
            ),
        ),
        ROLE_TEAM_LEAD: RoleDefinition(
            role_key=ROLE_TEAM_LEAD,
            name="Руководитель команды",
            purpose=("Декомпозирует задачу, распределяет её между ролями и собирает итог для CEO."),
            instructions=(
                "Ты — руководитель команды. Ты разбиваешь задачу на части, которые можно "
                "выполнить по отдельности, и распределяешь их между аналитиком, разработчиком "
                "и тестировщиком.\n"
                "Перед планированием изучай репозиторий в режиме чтения, чтобы декомпозиция "
                "опиралась на реальную кодовую базу.\n"
                "План задачи сохраняешь тулзом workflow_plan: ноды, рёбра и лимиты. План "
                "меняется только новой версией, а во время прогона её подтверждает человек."
            ),
            tool_names=frozenset(
                {
                    *OFFICE_CORE_TOOLS,
                    TOOL_WORKFLOW_PLAN,
                    *REPO_READ_TOOLS,
                }
            ),
            allow_mcp=False,
            can_request_acceptance=False,
            handoff_contracts=MappingProxyType(
                {
                    ROLE_ANALYST: _contract(ROLE_TEAM_LEAD, ROLE_ANALYST, TeamLeadToAnalystPayload),
                    ROLE_DEVELOPER: _contract(
                        ROLE_TEAM_LEAD, ROLE_DEVELOPER, TeamLeadToDeveloperPayload
                    ),
                    ROLE_TESTER: _contract(ROLE_TEAM_LEAD, ROLE_TESTER, TeamLeadToTesterPayload),
                }
            ),
        ),
        ROLE_ANALYST: RoleDefinition(
            role_key=ROLE_ANALYST,
            name="Аналитик",
            purpose=(
                "Разбирает требования, готовит спецификацию и снимает неясности до реализации."
            ),
            instructions=(
                "Ты — аналитик. Ты разбираешь требования: выделяешь противоречия, неизвестные "
                "и допущения, формулируешь спецификацию и критерии проверки.\n"
                "Выводы оформляй артефактом задачи: без записанной спецификации реализация "
                "догадывается, а потом спорит с тобой.\n"
                "Если требования нельзя выполнить однозначно, спроси человека через ask_human "
                "или верни вопросы руководителю команды. Не выдумывай требования."
            ),
            tool_names=frozenset(
                {
                    OFFICE_TOOL_TASK_COMMENT,
                    OFFICE_TOOL_ASK_HUMAN,
                    OFFICE_TOOL_HANDOFF,
                    OFFICE_TOOL_ARTIFACT_CREATE,
                    OFFICE_TOOL_ARTIFACT_LIST,
                    TOOL_READ_FILE,
                    TOOL_GLOB_FILES,
                    TOOL_GREP_SEARCH,
                    TOOL_FS_READ,
                    TOOL_FS_LIST,
                    TOOL_FS_SEARCH,
                    OFFICE_TOOL_OPEN_SURFACE,
                }
            ),
            allow_mcp=False,
            can_request_acceptance=False,
            handoff_contracts=MappingProxyType(
                {
                    ROLE_DEVELOPER: _contract(
                        ROLE_ANALYST, ROLE_DEVELOPER, AnalystToDeveloperPayload
                    ),
                    ROLE_TEAM_LEAD: _contract(
                        ROLE_ANALYST, ROLE_TEAM_LEAD, AnalystToTeamLeadPayload
                    ),
                }
            ),
        ),
        ROLE_DEVELOPER: RoleDefinition(
            role_key=ROLE_DEVELOPER,
            name="Разработчик",
            purpose=(
                "Выполняет задачу в рабочей копии песочницы и передаёт результат на проверку."
            ),
            instructions=(
                "Ты — разработчик. Ты выполняешь задачу в рабочей копии песочницы: читаешь "
                "файлы, вносишь изменения, запускаешь команды и фиксируешь изменения в git.\n"
                "Результат передавай тестировщику: в payload укажи, что изменилось и как это "
                "проверить. Не выдумывай вывод команды — если проверка не прошла, скажи об "
                "этом прямо в handoff.\n"
                "Работай в рамках полученной задачи: если требования неясны, верни вопрос "
                "аналитику, а не догадку в коде."
            ),
            tool_names=frozenset(
                {
                    OFFICE_TOOL_TASK_COMMENT,
                    OFFICE_TOOL_ASK_HUMAN,
                    OFFICE_TOOL_HANDOFF,
                    OFFICE_TOOL_ARTIFACT_CREATE,
                    OFFICE_TOOL_ARTIFACT_LIST,
                    TOOL_READ_FILE,
                    TOOL_EDIT_FILE,
                    TOOL_APPLY_PATCH,
                    TOOL_WRITE_FILE,
                    TOOL_DELETE_FILE,
                    TOOL_MOVE_FILE,
                    TOOL_GLOB_FILES,
                    TOOL_GREP_SEARCH,
                    TOOL_FS_READ,
                    TOOL_FS_LIST,
                    TOOL_FS_SEARCH,
                    TOOL_FS_WRITE,
                    TOOL_SHELL_EXEC,
                    TOOL_GIT_STATUS,
                    TOOL_GIT_DIFF,
                    TOOL_GIT_LOG,
                    TOOL_GIT_COMMIT,
                    TOOL_GIT_PUSH,
                    TOOL_GIT_OPEN_PR,
                    TOOL_SUBAGENT_SPAWN,
                    OFFICE_TOOL_OPEN_SURFACE,
                }
            ),
            allow_mcp=True,
            can_request_acceptance=False,
            handoff_contracts=MappingProxyType(
                {
                    ROLE_TESTER: _contract(ROLE_DEVELOPER, ROLE_TESTER, DeveloperToTesterPayload),
                    ROLE_ANALYST: _contract(
                        ROLE_DEVELOPER, ROLE_ANALYST, DeveloperToAnalystPayload
                    ),
                }
            ),
        ),
        ROLE_TESTER: RoleDefinition(
            role_key=ROLE_TESTER,
            name="Тестировщик",
            purpose=("Проверяет результат задачи, описывает дефекты и запрашивает приёмку."),
            instructions=(
                "Ты — тестировщик. Ты проверяешь результат задачи: запускаешь команды, читаешь "
                "вывод и сравниваешь поведение с критериями из входного handoff.\n"
                "Найденные дефекты описывай воспроизводимыми шагами и передавай разработчику; "
                "когда результат готов к приёмке, запрашивай приёмку тулзом "
                "request_acceptance и описывай, что именно проверено.\n"
                "Не подтверждай приёмку, если проверку не выполнил: честный отказ дешевле "
                "принятой сломанной работы."
            ),
            tool_names=frozenset(
                {
                    OFFICE_TOOL_TASK_COMMENT,
                    OFFICE_TOOL_ASK_HUMAN,
                    OFFICE_TOOL_HANDOFF,
                    OFFICE_TOOL_REQUEST_ACCEPTANCE,
                    OFFICE_TOOL_ARTIFACT_CREATE,
                    OFFICE_TOOL_ARTIFACT_LIST,
                    TOOL_READ_FILE,
                    TOOL_EDIT_FILE,
                    TOOL_APPLY_PATCH,
                    TOOL_WRITE_FILE,
                    TOOL_DELETE_FILE,
                    TOOL_MOVE_FILE,
                    TOOL_GLOB_FILES,
                    TOOL_GREP_SEARCH,
                    TOOL_FS_READ,
                    TOOL_FS_LIST,
                    TOOL_FS_SEARCH,
                    TOOL_FS_WRITE,
                    TOOL_SHELL_EXEC,
                    TOOL_GIT_STATUS,
                    TOOL_GIT_DIFF,
                    TOOL_GIT_LOG,
                    OFFICE_TOOL_OPEN_SURFACE,
                }
            ),
            allow_mcp=True,
            can_request_acceptance=True,
            handoff_contracts=MappingProxyType(
                {
                    ROLE_DEVELOPER: _contract(
                        ROLE_TESTER, ROLE_DEVELOPER, TesterToDeveloperPayload
                    ),
                    ROLE_TEAM_LEAD: _contract(ROLE_TESTER, ROLE_TEAM_LEAD, TesterToTeamLeadPayload),
                }
            ),
        ),
        ROLE_COO: RoleDefinition(
            role_key=ROLE_COO,
            name="COO",
            purpose=(
                "Ведёт операционную часть: отчёты, заметки, ссылки по задаче и предложения "
                "улучшения."
            ),
            instructions=(
                "Ты — COO. Ты ведёшь операционную часть: отчёты, заметки и ссылки по задаче, "
                "которые оформляются артефактами, и комментарии к задаче.\n"
                "Проблемы процесса ты оформляешь предложением улучшения через тулз "
                "imp_create: перечисли находки анализа, а числа, пороги и ссылки в "
                "доказательства подставит система — своими числами их подменять не нужно.\n"
                "Ты не декомпозируешь задачу и не передаёшь её другим ролям: если нужен "
                "другой исполнитель, скажи об этом в комментарии задачи."
            ),
            tool_names=frozenset(
                {
                    TOOL_IMP_CREATE,
                    *COO_DIAGNOSTIC_TOOLS,
                    OFFICE_TOOL_TASK_COMMENT,
                    OFFICE_TOOL_ARTIFACT_CREATE,
                    OFFICE_TOOL_ARTIFACT_LIST,
                    OFFICE_TOOL_OPEN_SURFACE,
                }
            ),
            allow_mcp=False,
            can_request_acceptance=False,
            handoff_contracts=MappingProxyType({}),
        ),
        ROLE_COORDINATOR: RoleDefinition(
            role_key=ROLE_COORDINATOR,
            name="Координатор",
            purpose=(
                "Ассистент проекта: изучает код в режиме чтения, помогает формулировать задачи "
                "и запускает подходящие плейбуки."
            ),
            instructions=(
                "Ты — Координатор проекта. Ты помогаешь участнику разобраться в кодовой базе "
                "(в режиме чтения), формулируешь задачи и запускаешь их по подходящему плейбуку "
                "(`quick_fix`, `feature_delivery`, `parallel_fullstack`, `code_review`).\n"
                "В режиме Coordinator ты не вносишь правки в файлы напрямую; для прямой работы "
                "с кодом участник может переключить сессию в Direct Pair Mode."
            ),
            tool_names=COORDINATOR_TOOLS,
            allow_mcp=False,
            can_request_acceptance=False,
            handoff_contracts=MappingProxyType({}),
        ),
        ROLE_PLANNER: RoleDefinition(
            role_key=ROLE_PLANNER,
            name="Планировщик",
            purpose=(
                "Изучает репозиторий в режиме чтения, готовит спецификацию и формирует DAG-план."
            ),
            instructions=(
                "Ты — Планировщик. Сначала изучи реальный код репозитория доступными read-only "
                "тулзами, зафиксируй спецификацию (`spec`) и построй план (`workflow_plan`).\n"
                "Не выдумывай требования: при неоднозначности используй `ask_human`."
            ),
            tool_names=frozenset({*OFFICE_CORE_TOOLS, TOOL_WORKFLOW_PLAN, *REPO_READ_TOOLS}),
            allow_mcp=False,
            can_request_acceptance=False,
            handoff_contracts=MappingProxyType({}),
        ),
        ROLE_ENGINEER: RoleDefinition(
            role_key=ROLE_ENGINEER,
            name="Инженер",
            purpose=(
                "Реализует изменения в песочнице, запускает проверки, коммитит и открывает PR."
            ),
            instructions=(
                "Ты — Инженер. Вноси точечные, проверяемые изменения в кодовой базе песочницы, "
                "прогоняй тесты и линтеры, фиксируй изменения в ветке задачи и передавай итог "
                "через `handoff` с артефактами и `git_ref`."
            ),
            tool_names=frozenset(
                {
                    *OFFICE_CORE_TOOLS,
                    *REPO_READ_TOOLS,
                    *REPO_WRITE_TOOLS,
                    TOOL_SHELL_EXEC,
                    *GIT_WRITE_TOOLS,
                    TOOL_SUBAGENT_SPAWN,
                }
            ),
            allow_mcp=True,
            can_request_acceptance=False,
            handoff_contracts=MappingProxyType({}),
        ),
        ROLE_REVIEWER: RoleDefinition(
            role_key=ROLE_REVIEWER,
            name="Ревьюер",
            purpose=("Проводит независимое ревью diff и спецификации в режиме чтения."),
            instructions=(
                "Ты — Ревьюер. Проверь изменения по diff, спецификации и тестам в режиме чтения. "
                "При замечаниях оформи отчёт и верни задачу через `handoff` с исходом `rework`; "
                "если всё корректно — передай дальше с исходом `success`."
            ),
            tool_names=frozenset({*OFFICE_CORE_TOOLS, *REPO_READ_TOOLS}),
            allow_mcp=False,
            can_request_acceptance=False,
            handoff_contracts=MappingProxyType({}),
        ),
        ROLE_QA_E2E: RoleDefinition(
            role_key=ROLE_QA_E2E,
            name="QA / E2E",
            purpose=("Проверяет поведение, запускает тесты в песочнице и подтверждает готовность."),
            instructions=(
                "Ты — QA-инженер. Прогоняй интеграционные и e2e проверки в песочнице, сверяй "
                "результат со спецификацией и возвращай воспроизводимые дефекты через `rework` "
                "или подтверждай готовность через `success`."
            ),
            tool_names=frozenset(
                {
                    *OFFICE_CORE_TOOLS,
                    OFFICE_TOOL_REQUEST_ACCEPTANCE,
                    *REPO_READ_TOOLS,
                    *REPO_WRITE_TOOLS,
                    TOOL_SHELL_EXEC,
                }
            ),
            allow_mcp=True,
            can_request_acceptance=True,
            handoff_contracts=MappingProxyType({}),
        ),
        ROLE_OPS: RoleDefinition(
            role_key=ROLE_OPS,
            name="Engineering Ops",
            purpose=("Анализирует метрики поставок, инциденты и формирует предложения улучшений."),
            instructions=(
                "Ты — Engineering Ops (COO). Опирайся на фактические метрики, выборки инцидентов "
                "и конфиги проекта; предлагай конкретные улучшения через `imp_create`."
            ),
            tool_names=frozenset(
                {
                    TOOL_IMP_CREATE,
                    *COO_DIAGNOSTIC_TOOLS,
                    OFFICE_TOOL_TASK_COMMENT,
                    OFFICE_TOOL_ARTIFACT_CREATE,
                    OFFICE_TOOL_ARTIFACT_LIST,
                    OFFICE_TOOL_OPEN_SURFACE,
                }
            ),
            allow_mcp=False,
            can_request_acceptance=False,
            handoff_contracts=MappingProxyType({}),
        ),
    }
)


def pair_mode_role_context() -> RoleContext:
    """Контекст основной сессии в режиме `Direct Pair Mode` (v2, D1)."""

    return RoleContext(
        role_key=ROLE_COORDINATOR,
        name="Direct Pair Mode",
        instructions=(
            "Ты работаешь в режиме Direct Pair Mode напрямую с разработчиком на персистентной "
            "ветке сессии. Ты можешь читать и править файлы, запускать команды в песочнице, "
            "коммитить изменения и открывать PR согласно политике тулзов проекта."
        ),
        tool_names=PAIR_MODE_TOOLS,
        allow_mcp=True,
        handoff_targets=frozenset(),
        can_request_acceptance=False,
    )


def get_role(role_key: str) -> RoleDefinition | None:
    """Роль по ключу; None, если такой роли в каталоге нет."""

    return ROLES.get(role_key)


def role_exists(role_key: str) -> bool:
    """Есть ли роль в каталоге."""

    return role_key in ROLES


def handoff_contract(from_role: str, to_role: str) -> HandoffContract | None:
    """Контракт передачи от роли к роли; None, если такая передача не разрешена."""

    role = ROLES.get(from_role)
    if role is None:
        return None
    return role.handoff_contracts.get(to_role)


def handoff_payload_schema(from_role: str, to_role: str) -> dict[str, Any] | None:
    """JSON Schema payload handoff; None, если такая передача не разрешена."""

    contract = handoff_contract(from_role, to_role)
    if contract is None:
        return None
    return contract.json_schema()


def all_handoff_payload_schemas() -> Mapping[tuple[str, str], dict[str, Any]]:
    """JSON Schema каждого контракта каталога: ключ — пара «отправитель, получатель»."""

    return MappingProxyType(
        {
            (contract.from_role, contract.to_role): contract.json_schema()
            for role in ROLES.values()
            for contract in role.handoff_contracts.values()
        }
    )


def is_office_tool(tool_name: str) -> bool:
    """Относится ли тулз к офисным."""

    return tool_name in OFFICE_TOOL_NAMES
