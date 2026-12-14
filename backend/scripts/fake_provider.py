"""Фиктивный OpenAI-совместимый провайдер: e2e, eval-набор и ручная проверка без ключей.

Запуск (из backend/):

    uv run python scripts/fake_provider.py --port 8001

Сервер отвечает на `GET /v1/models` (проверка подключения) и `POST /v1/chat/completions`
(поток и обычный вызов). Текст детерминирован: одинаковый запрос даёт одинаковый ответ,
поэтому сценарии проверяются точным сравнением.

Отказы, задержки и вызов тулза управляются именем модели или меткой в последнем
сообщении пользователя; метка приоритетнее имени модели.

| Имя модели или метка | Поведение |
|---|---|
| `fake-gpt` | потоковый ответ из нескольких фрагментов |
| `fake-served-gpt` | ответ от другой модели: в ответе провайдера `served-gpt-1` |
| `fake-slow` | пауза 30 секунд перед ответом: ход остаётся активным |
| `fake-fail-auth`, `[fail:auth]` | 401: неверный ключ |
| `fake-fail-rate-limited`, `[fail:rate_limited]` | 429 |
| `fake-fail-unavailable`, `[fail:unavailable]` | 503 |
| `fake-fail-bad-request`, `[fail:bad_request]` | 400 |
| `fake-fail-context`, `[fail:context]` | 400 с `context_length_exceeded` |
| `fake-fail-protocol`, `[fail:protocol]` | кадр потока без JSON |
| `fake-fail-after-first-chunk`, `[fail:after_first_chunk]` | отказ после первого фрагмента |
| `fake-tool-call`, `[tool-call]` | вызов тулза вместо текста |
| `[delay:<секунды>]` | пауза перед ответом |
| `[chunks:<n>]` | число фрагментов потока |
| `[cached:<n>]` | кэшированные токены в usage |
| `[office:<имя>]` | готовый сценарий офисного тулза |
| `[office:coo_imp_create]` | предложение улучшения по находкам анализа COO |
| `[office:<имя> {json}]` | тот же сценарий с переопределением аргументов |
| `fake-office-<сценарий>` | сценарий офисных тулзов по имени модели: для шага задачи |

Модели сценариев прогона движка (план роли `team_lead` и handoff с исходом):

| Имя модели | Сценарий |
|---|---|
| `fake-office-workflow-plan` | один вызов тулза `workflow_plan` с планом прогона |
| `fake-office-handoff-developer-success` | handoff получателю `developer`, исход `success` |
| `fake-office-handoff-tester-success` | handoff получателю `tester`, исход `success` |
| `fake-office-handoff-developer-rework` | handoff получателю `developer`, исход `rework` |
| `fake-office-handoff-team-lead-success` | handoff получателю `team_lead`, исход `success` |

Сценарий вызовов тулзов задаётся блоками `<tool>имя {json}</tool>` в последнем
сообщении пользователя: провайдер отдаёт вызовы по порядку блоков, а следующий вызов
выбирается по числу уже полученных результатов тулзов (сообщения роли `tool` в запросе).
Когда блоки кончились, провайдер отвечает текстом. Сценарий приоритетнее модели
`fake-tool-call` и метки `[tool-call]`.

Готовые сценарии офисных тулзов задаются метками `[office:<имя>]` в последнем сообщении
пользователя: `task_create`, `handoff`, `handoff_analyst`, `handoff_developer`,
`handoff_tester`, `handoff_analyst_developer`, `handoff_developer_tester`,
`developer_work`, `ask_human`, `request_acceptance`, `artifact_create`, `open_surface`,
`open_surface_workflow`, `open_surface_artifact`, `open_surface_questions`,
`open_surface_approvals`, `coo_imp_create`.
Аргументы сценария соответствуют схемам каталога тулзов; JSON-объект в метке переопределяет их
поля. Сценарий `handoff` рассчитан на отправителя `ceo` и на вызов внутри шага задачи: для
handoff из основной сессии проекта в метке нужно передать `task_id`. Сценарии
`handoff_analyst`, `handoff_developer` и `handoff_tester` рассчитаны на отправителя
`team_lead`: payload соответствует контракту получателя.

Сценарии `open_surface_*` открывают поверхности проекта: `open_surface` — доску,
`open_surface_workflow` — граф воркфлоу задачи, `open_surface_artifact` — артефакт задачи,
`open_surface_questions` и `open_surface_approvals` — очереди человека. Фиктивный провайдер
не знает базу, поэтому идентификаторы задачи и артефакта передаются переопределением в метке:
`[office:open_surface_workflow {"params": {"task_id": "<идентификатор>"}}]`. Поле `params`
переопределяется целиком, а очереди человека параметров не требуют.

Сценарии прогона добавлены отдельно: `workflow_plan` и handoff с исходом
(`success`, `rework`, `failure`). Их имена — `handoff_<отправитель>_<получатель>_<исход>`,
например `handoff_analyst_developer_success`: payload соответствует контракту получателя
пары «отправитель → получатель», а исход работы объявляет модель. В отличие от сценариев
`handoff_developer` и `handoff_tester` (отправитель `team_lead`) они рассчитаны на роли
исполнителей: `analyst`, `developer` и `tester`.

Сообщение шага задачи собирает офис, поэтому меток в нём нет. Ход без меток берёт сценарий по
имени модели: `fake-office-handoff-analyst`, `fake-office-handoff-developer`,
`fake-office-handoff-tester`, `fake-office-analyst-developer` (аналитик передаёт задачу
разработчику), `fake-office-developer-pr` (работа разработчика с pull request и передача
тестировщику), `fake-office-ask-human`, `fake-office-request-acceptance`,
`fake-office-ask-then-accept` (вопрос человеку, затем приёмка задачи в одном ходе),
`fake-office-coo-imp` (предложение улучшения по находкам анализа) и модели сценариев
прогона: `fake-office-workflow-plan`, `fake-office-handoff-developer-success`,
`fake-office-handoff-tester-success`, `fake-office-handoff-developer-rework`,
`fake-office-handoff-team-lead-success`. Следующий
вызов выбирается по числу уже полученных результатов тулзов, а когда сценарий кончился — модель
отвечает текстом.

Ход COO получает контекст анализа: агрегаты метрик окна и сводки находок. Провайдер
разбирает контекст и формулирует предложение улучшения по числам находок, а вызов `imp_create`
собирается по схеме каталога. Идентификаторы находок провайдер не знает: слой COO их в контекст
не кладёт, поэтому они передаются переопределением в метке
`[office:coo_imp_create {"finding_ids": ["<идентификатор>"]}]`. Если контекст перечисляет
идентификатор находки (`finding_id=`), провайдер берёт его сам.

Ход ноды прогона собирает офис, поэтому меток в нём нет: сценарий ноды задаёт модель роли.
Модели сценариев прогона — `fake-office-workflow-plan`, `fake-office-handoff-developer-success`,
`fake-office-handoff-tester-success`, `fake-office-handoff-developer-rework` и
`fake-office-handoff-team-lead-success`.

Ключ авторизации задаётся `--api-key` (по умолчанию `fake-key`): без него сервер отвечает 401.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import re
import time
import uuid
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from typing import Any

import uvicorn
from fastapi import FastAPI, Header, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from jsonschema import Draft202012Validator
from jsonschema import ValidationError as JsonSchemaValidationError

DEFAULT_API_KEY = "fake-key"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8001
DEFAULT_CHUNK_DELAY = 0.05
DEFAULT_CHUNK_SIZE = 24
DEFAULT_MODEL = "fake-gpt"
ANSWER_PREFIX = "Ответ фиктивного провайдера: "

MODEL_IDS = (
    "fake-gpt",
    "fake-served-gpt",
    "fake-fail-auth",
    "fake-fail-rate-limited",
    "fake-fail-unavailable",
    "fake-fail-bad-request",
    "fake-fail-context",
    "fake-fail-protocol",
    "fake-fail-after-first-chunk",
    "fake-tool-call",
    # Модели сценариев прогона: план роли team_lead и handoff с исходом.
    "fake-office-workflow-plan",
    "fake-office-handoff-developer-success",
    "fake-office-handoff-tester-success",
    "fake-office-handoff-developer-rework",
    "fake-office-handoff-team-lead-success",
)

# Код отказа -> HTTP-статус и код ошибки в теле ответа.
FAILURES: dict[str, tuple[int, str]] = {
    "auth": (401, "invalid_api_key"),
    "rate_limited": (429, "rate_limit_exceeded"),
    "unavailable": (503, "server_error"),
    "bad_request": (400, "invalid_request_error"),
    "context": (400, "context_length_exceeded"),
}

FAILURE_MESSAGES: dict[str, str] = {
    "auth": "Неверный ключ авторизации",
    "rate_limited": "Превышен лимит запросов",
    "unavailable": "Сервис модели недоступен",
    "bad_request": "Некорректный запрос",
    "context": "context_length_exceeded: maximum context length is 128000 tokens",
}

_MARKER = re.compile(r"\[(fail|delay|chunks|cached|tool-call)(?::([^\]]+))?\]")

# Модель, которую провайдер сообщает в ответе: шлюз может обслужить не запрошенную модель.
SERVED_MODEL_ALIASES: dict[str, str] = {"fake-served-gpt": "served-gpt-1"}

TOOL_CALL: dict[str, Any] = {
    "id": "call_fake_1",
    "type": "function",
    "function": {
        "name": "search",
        "arguments": json.dumps({"q": "berry"}, ensure_ascii=False),
    },
}

# Блок сценария вызова тулза: <tool>имя {json}</tool>.
_TOOL_BLOCK = re.compile(r"<tool>(?P<body>.*?)</tool>", re.DOTALL)
_TOOL_BODY = re.compile(r"^(?P<name>[^\s{}]+)\s*(?P<arguments>\{.*\})$", re.DOTALL)

# Префикс идентификатора вызова сценария: по нему считаются полученные результаты.
_SCENARIO_CALL_PREFIX = "call_fake_tool_"

# Блок сценария вместе с соседним пробелом: текст вокруг блока не слипается.
_TOOL_BLOCK_WITH_SPACE = re.compile(r"[ \t]*<tool>.*?</tool>[ \t]*", re.DOTALL)

# Метка готового офисного сценария: [office:имя] или [office:имя {json}].
_OFFICE_MARKER = re.compile(r"\[office:(?P<name>[a-z_]+)[ \t]*")
# Метка офисного сценария вместе с соседним пробелом: текст вокруг неё не слипается.
_OFFICE_MARKER_WITH_SPACE = re.compile(
    r"[ \t]*\[office:[a-z_]+[ \t]*(?:\{.*?\})?[ \t]*\][ \t]*", re.DOTALL
)

# Сценарий COO: предложение улучшения по находкам анализа.
COO_IMP_TOOL = "imp_create"
COO_SCENARIO = "coo_imp_create"
COO_MODEL_SCENARIO = "fake-office-coo-imp"

# Контекст хода COO: агрегаты метрик окна, сводки находок и положение проекции.
_COO_HEADER = "Анализ COO по проекту"
_COO_HEADERS = (_COO_HEADER, "Анализ Engineering Ops (COO) по проекту")
_COO_AGGREGATES_HEADER = "Агрегаты метрик окна"
_COO_FINDINGS_HEADER = "Находки ("
_COO_PROJECT = re.compile(
    r"Анализ (?:Engineering Ops \(COO\)|COO) по проекту (?P<project_id>[^\s.]+)"
)
_COO_PROJECTION = re.compile(
    r"consistency=(?P<consistency>[a-z_]+),\s*base_seq=(?P<base_seq>-?\d+),\s*"
    r"lag_events=(?P<lag_events>\d+)"
)


@dataclass(frozen=True, slots=True)
class ToolSpec:
    """Вызов тулза из сценария: имя и аргументы."""

    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True, slots=True)
class CooAggregate:
    """Агрегат метрики окна в контексте хода COO: разрез и числа."""

    metric_key: str
    dimension: str
    count: int
    sum_value: float
    mean: float | None
    p50: float | None
    p90: float | None


@dataclass(frozen=True, slots=True)
class CooFinding:
    """Находка анализа в контексте хода COO: вид, объект и числа правила."""

    kind: str
    severity: str
    subject_type: str
    subject_id: str
    metric_key: str | None
    observed_value: float | None
    baseline_value: float | None
    threshold: float | None
    tentative: bool
    finding_id: str | None


@dataclass(frozen=True, slots=True)
class CooContext:
    """Контекст хода COO: агрегаты окна, находки и положение проекции."""

    project_id: str | None
    consistency: str | None
    base_seq: int | None
    lag_events: int | None
    aggregates: tuple[CooAggregate, ...]
    findings: tuple[CooFinding, ...]


# Исходы работы роли в прогоне: их объявляет handoff (D5).
HANDOFF_OUTCOMES = ("success", "rework", "failure")

# Handoff в прогоне: пары «отправитель → получатель». Payload соответствует контракту
# получателя пары, а сводка описывает передачу (D5).
_HANDOFF_PAIRS: dict[str, tuple[str, str, dict[str, Any]]] = {
    "analyst_developer": (
        "developer",
        "Передача спецификации разработчику.",
        {
            "goal": "Реализовать задачу по спецификации аналитика.",
            "spec": "Спецификация: внести изменение в рабочую копию песочницы.",
            "constraints": [],
            "references": [],
        },
    ),
    "developer_tester": (
        "tester",
        "Передача результата тестировщику.",
        {
            "summary": "Изменения внесены в рабочую копию.",
            "changes": ["Изменён файл рабочей копии песочницы."],
            "how_to_check": "Запустить проверки задачи и сравнить с критериями приёмки.",
            "references": [],
        },
    ),
    "tester_developer": (
        "developer",
        "Возврат задачи разработчику с найденными дефектами.",
        {
            "summary": "Проверка выявила дефекты, задача возвращена разработчику.",
            "defects": ["Дефект из сценария фиктивного провайдера."],
            "reproduction_steps": "Повторить проверку из шага задачи.",
        },
    ),
    "tester_team_lead": (
        "team_lead",
        "Передача итога проверки руководителю команды.",
        {
            "summary": "Проверка пройдена, результат готов к приёмке.",
            "verdict": "passed",
            "defects": [],
        },
    ),
}


def _handoff_scenarios() -> dict[str, tuple[ToolSpec, ...]]:
    """Сценарии handoff с исходом: у каждой пары отправителя и получателя три исхода."""

    scenarios: dict[str, tuple[ToolSpec, ...]] = {}
    for pair, (to_role, summary, payload) in _HANDOFF_PAIRS.items():
        for outcome in HANDOFF_OUTCOMES:
            scenarios[f"handoff_{pair}_{outcome}"] = (
                ToolSpec(
                    name="handoff",
                    arguments={
                        "to_role": to_role,
                        "outcome": outcome,
                        "summary": summary,
                        "payload": dict(payload),
                    },
                ),
            )
    return scenarios


# Готовые сценарии офисных тулзов: имя сценария -> вызовы по порядку (D7).
# Аргументы соответствуют схемам каталога тулзов. Сценарий `handoff` рассчитан на
# отправителя `ceo` и на вызов внутри шага задачи: для handoff из основной сессии
# проекта в метке нужно передать `task_id`, для другого отправителя — `to_role` и
# `payload` его контракта.
OFFICE_SCENARIOS: dict[str, tuple[ToolSpec, ...]] = {
    "task_create": (
        ToolSpec(
            name="task_create",
            arguments={
                "title": "Проверить сценарий офиса",
                "description": "Задача создана фиктивным провайдером.",
            },
        ),
    ),
    "handoff": (
        ToolSpec(
            name="handoff",
            arguments={
                "to_role": "team_lead",
                "summary": "Передача задачи руководителю команды.",
                "payload": {
                    "goal": "Проверить сценарий офиса",
                    "context": "Задача создана фиктивным провайдером.",
                    "constraints": [],
                    "acceptance_criteria": ["Сценарий отработал без ошибок."],
                },
            },
        ),
    ),
    "handoff_analyst": (
        ToolSpec(
            name="handoff",
            arguments={
                "to_role": "analyst",
                "summary": "Передача задачи аналитику.",
                "payload": {
                    "goal": "Проверить сценарий офиса",
                    "questions": ["Какой срок сдачи задачи?"],
                    "constraints": [],
                    "references": [],
                },
            },
        ),
    ),
    "handoff_developer": (
        ToolSpec(
            name="handoff",
            arguments={
                "to_role": "developer",
                "summary": "Передача задачи разработчику.",
                "payload": {
                    "goal": "Проверить сценарий офиса",
                    "scope": "Внести изменение в рабочую копию.",
                    "constraints": [],
                    "acceptance_criteria": ["Сценарий отработал без ошибок."],
                },
            },
        ),
    ),
    "handoff_tester": (
        ToolSpec(
            name="handoff",
            arguments={
                "to_role": "tester",
                "summary": "Передача задачи тестировщику.",
                "payload": {
                    "goal": "Проверить сценарий офиса",
                    "scope": "Проверить результат задачи.",
                    "check_points": ["Сценарий отработал без ошибок."],
                    "acceptance_criteria": ["Сценарий отработал без ошибок."],
                },
            },
        ),
    ),
    "handoff_analyst_developer": (
        ToolSpec(
            name="handoff",
            arguments={
                "to_role": "developer",
                "summary": "Передача задачи разработчику.",
                "payload": {
                    "goal": "Внести изменение в рабочую копию.",
                    "spec": "Спецификация из анализа задачи.",
                    "constraints": [],
                    "references": [],
                },
            },
        ),
    ),
    "handoff_developer_tester": (
        ToolSpec(
            name="handoff",
            arguments={
                "to_role": "tester",
                "summary": "Передача результата тестировщику.",
                "payload": {
                    "summary": "Изменение внесено и зафиксировано коммитом.",
                    "changes": ["Добавлен файл сценария офиса."],
                    "how_to_check": "Проверить файл и pull request.",
                    "references": [],
                },
            },
        ),
    ),
    "developer_work": (
        ToolSpec(
            name="fs_write",
            arguments={
                "path": "office-scenario.md",
                "content": "Сценарий офиса: разработчик внёс изменение.",
            },
        ),
        ToolSpec(name="git_commit", arguments={"message": "e2e: изменение разработчика"}),
        ToolSpec(
            name="git_open_pr",
            arguments={
                "title": "e2e: сценарий офиса",
                "body": "Изменение разработчика в сценарии офиса.",
            },
        ),
    ),
    "ask_human": (
        ToolSpec(
            name="ask_human",
            arguments={
                "question": "Какой срок сдачи задачи?",
                "context": "Сценарий фиктивного провайдера.",
            },
        ),
    ),
    "request_acceptance": (
        ToolSpec(
            name="request_acceptance",
            arguments={"summary": "Работа по задаче выполнена, прошу принять."},
        ),
    ),
    "artifact_create": (
        ToolSpec(
            name="artifact_create",
            arguments={
                "kind": "report",
                "title": "Отчёт по задаче",
                "content": "Сценарий фиктивного провайдера: отчёт создан.",
            },
        ),
    ),
    "open_surface": (ToolSpec(name="open_surface", arguments={"surface": "board"}),),
    # Поверхности задачи: идентификаторы задачи и артефакта провайдер не знает,
    # поэтому они приходят переопределением в метке `[office:...]`.
    "open_surface_workflow": (
        ToolSpec(name="open_surface", arguments={"surface": "workflow", "params": {"task_id": ""}}),
    ),
    "open_surface_artifact": (
        ToolSpec(
            name="open_surface",
            arguments={"surface": "artifact", "params": {"task_id": "", "artifact_id": ""}},
        ),
    ),
    # Очереди человека: поверхности уровня workspace, параметров не требуют.
    "open_surface_questions": (ToolSpec(name="open_surface", arguments={"surface": "questions"}),),
    "open_surface_approvals": (ToolSpec(name="open_surface", arguments={"surface": "approvals"}),),
    # Сценарий COO: предложение улучшения по находкам анализа. Формулировка и
    # идентификаторы находок приходят из контекста хода, поэтому базовые значения
    # здесь — заглушки: их заменяет контекст, а идентификаторы — переопределение в метке.
    "coo_imp_create": (
        ToolSpec(
            name="imp_create",
            arguments={
                "title": "Улучшение процесса по находкам анализа",
                "summary": "Анализ COO: предложение улучшения по находкам проекта.",
                "problem": "Находки анализа указывают на отклонение процесса от базового окна.",
                "finding_ids": [],
            },
        ),
    ),
    # План прогона: роль team_lead сохраняет версию плана, а первая версия запускает прогон.
    "workflow_plan": (
        ToolSpec(
            name="workflow_plan",
            arguments={
                "plan": {
                    "start": "dev",
                    "nodes": [
                        {"key": "dev", "type": "agent", "title": "Реализация", "role": "developer"},
                        {"key": "review", "type": "agent", "title": "Проверка", "role": "tester"},
                        {"key": "fix", "type": "agent", "title": "Доработка", "role": "developer"},
                        {"key": "approve", "type": "human_approval", "title": "Приёмка"},
                    ],
                    "edges": [
                        {"from_key": "dev", "to_key": "review", "condition": "success"},
                        {"from_key": "review", "to_key": "fix", "condition": "rework"},
                        {"from_key": "review", "to_key": "approve", "condition": "success"},
                        {"from_key": "fix", "to_key": "approve", "condition": "success"},
                    ],
                    "limits": {
                        "cost_usd": 1,
                        "tokens": 200000,
                        "max_iterations": 10,
                        "max_rework": 3,
                    },
                },
                "summary": "План для e2e: разработка, проверка, доработка, приёмка.",
            },
        ),
    ),
    "handoff_success": (
        ToolSpec(
            name="handoff",
            arguments={
                "outcome": "success",
                "summary": "Работа узла выполнена успешно.",
            },
        ),
    ),
    # Handoff в прогоне: у пары «отправитель → получатель» свой исход работы.
    **_handoff_scenarios(),
}


# Сценарии офисных тулзов по имени модели: шаг задачи получает сообщение от офиса,
# меток в нём нет, поэтому сценарий задаёт модель, назначенная на роль (D8).
# Значение — имена готовых сценариев по порядку вызовов.
MODEL_OFFICE_SCENARIOS: dict[str, tuple[str, ...]] = {
    "fake-office-handoff-analyst": ("handoff_analyst",),
    "fake-office-handoff-developer": ("handoff_developer",),
    "fake-office-handoff-tester": ("handoff_tester",),
    "fake-office-ask-human": ("ask_human",),
    "fake-office-request-acceptance": ("request_acceptance",),
    # Вопрос человеку, затем приёмка задачи в одном ходе шага.
    "fake-office-ask-then-accept": ("ask_human", "request_acceptance"),
    # Передача аналитика разработчику: контракт пары ролей свой.
    "fake-office-analyst-developer": ("handoff_analyst_developer",),
    # Работа разработчика: запись файла, коммит, pull request и передача тестировщику.
    "fake-office-developer-pr": ("developer_work", "handoff_developer_tester"),
    # Граф-осознанные сценарии v2 (DAG-плейбуки без жёсткой привязки к to_role).
    "fake-office-handoff-success": ("handoff_success",),
    "fake-office-developer-pr-success": ("developer_work", "handoff_success"),
    "fake-office-ask-then-handoff-success": ("ask_human", "handoff_success"),
    # Ход COO: контекст анализа собирает офис, меток в нём нет.
    COO_MODEL_SCENARIO: (COO_SCENARIO,),
    # Сценарии прогона: план роли team_lead и handoff с исходом.
    "fake-office-workflow-plan": ("workflow_plan",),
    # Отправитель handoff задаёт роль, которой назначена модель, поэтому payload
    # берётся по контракту пары «отправитель → получатель» сценария.
    "fake-office-handoff-developer-success": ("handoff_analyst_developer_success",),
    "fake-office-handoff-tester-success": ("handoff_developer_tester_success",),
    "fake-office-handoff-developer-rework": ("handoff_tester_developer_rework",),
    "fake-office-handoff-team-lead-success": ("handoff_tester_team_lead_success",),
}


@dataclass(slots=True)
class Behavior:
    """Поведение ответа: отказ, задержка, разбиение на фрагменты и вызов тулза."""

    failure: str | None = None
    protocol_break: bool = False
    after_first_chunk: bool = False
    tool_call: bool = False
    delay: float = 0.0
    chunks: int | None = None
    cached_tokens: int = 0


MODEL_BEHAVIORS: dict[str, Behavior] = {
    # Медленный ответ: ход остаётся активным, пока сценарий проверяет состояние шага.
    "fake-slow": Behavior(delay=30.0),
    "fake-fail-auth": Behavior(failure="auth"),
    "fake-fail-rate-limited": Behavior(failure="rate_limited"),
    "fake-fail-unavailable": Behavior(failure="unavailable"),
    "fake-fail-bad-request": Behavior(failure="bad_request"),
    "fake-fail-context": Behavior(failure="context"),
    "fake-fail-protocol": Behavior(protocol_break=True),
    "fake-fail-after-first-chunk": Behavior(after_first_chunk=True),
    "fake-tool-call": Behavior(tool_call=True),
}


def _number(value: str | None, default: float) -> float:
    try:
        return float(value) if value is not None else default
    except ValueError:
        return default


def _apply_failure(behavior: Behavior, value: str | None) -> None:
    if value == "protocol":
        behavior.protocol_break = True
    elif value == "after_first_chunk":
        behavior.after_first_chunk = True
    elif value in FAILURES:
        behavior.failure = value


def resolve_behavior(model: str, text: str) -> Behavior:
    """Поведение ответа: имя модели задаёт основу, метки в сообщении её уточняют."""

    base = MODEL_BEHAVIORS.get(model.strip().lower(), Behavior())
    behavior = Behavior(
        failure=base.failure,
        protocol_break=base.protocol_break,
        after_first_chunk=base.after_first_chunk,
        tool_call=base.tool_call,
        delay=base.delay,
        chunks=base.chunks,
        cached_tokens=base.cached_tokens,
    )
    for kind, value in _MARKER.findall(text):
        if kind == "fail":
            _apply_failure(behavior, value)
        elif kind == "delay":
            behavior.delay = _number(value, behavior.delay)
        elif kind == "chunks":
            behavior.chunks = max(1, int(_number(value, 1)))
        elif kind == "cached":
            behavior.cached_tokens = max(0, int(_number(value, 0)))
        elif kind == "tool-call":
            behavior.tool_call = True
    return behavior


def served_model(model: str) -> str:
    """Идентификатор модели в ответе: для части моделей он отличается от запрошенного."""

    return SERVED_MODEL_ALIASES.get(model.strip().lower(), model)


def clean_text(text: str) -> str:
    """Текст сообщения без управляющих меток, блоков сценария и меток офисных сценариев."""

    return _MARKER.sub("", _strip_office_markers(_strip_tool_blocks(text))).strip()


def _strip_tool_blocks(text: str) -> str:
    """Убирает блоки `<tool>...</tool>` вместе с прилегающим пробелом."""

    return _TOOL_BLOCK_WITH_SPACE.sub("", text)


def _strip_office_markers(text: str) -> str:
    """Убирает метки `[office:...]` вместе с прилегающим пробелом."""

    return _OFFICE_MARKER_WITH_SPACE.sub("", text)


def parse_tool_scenario(text: str) -> tuple[ToolSpec, ...]:
    """Разбирает блоки `<tool>имя {json}</tool>` в порядке следования.

    Блок с неверным JSON или с аргументами не-объектом пропускается: сценарий
    должен оставаться детерминированным, а не падать на мусорном тексте.
    """

    calls: list[ToolSpec] = []
    for match in _TOOL_BLOCK.finditer(text):
        body = _TOOL_BODY.match(match.group("body").strip())
        if body is None:
            continue
        try:
            arguments = json.loads(body.group("arguments"))
        except ValueError:
            continue
        if not isinstance(arguments, dict):
            continue
        calls.append(ToolSpec(name=body.group("name"), arguments=arguments))
    return tuple(calls)


def _optional_number(value: str | None) -> float | None:
    """Число из поля контекста: прочерк и мусор дают None."""

    if value is None:
        return None
    try:
        return float(value)
    except ValueError:
        return None


def _key_values(parts: Sequence[str]) -> dict[str, str]:
    """Поля строки контекста `key=value`: поле без знака равно не читается."""

    values: dict[str, str] = {}
    for part in parts:
        key, separator, value = part.strip().partition("=")
        if separator:
            values[key] = value
    return values


def _parse_aggregate(line: str) -> CooAggregate | None:
    """Строка агрегата контекста: метрика, разрез и числа окна."""

    parts = [item.strip() for item in line.lstrip("- ").split("|")]
    if len(parts) < 2 or not parts[0]:
        return None
    values = _key_values(parts[2:])
    count = _optional_number(values.get("count"))
    return CooAggregate(
        metric_key=parts[0],
        dimension="" if parts[1] == "-" else parts[1],
        count=int(count or 0),
        sum_value=_optional_number(values.get("sum")) or 0.0,
        mean=_optional_number(values.get("mean")),
        p50=_optional_number(values.get("p50")),
        p90=_optional_number(values.get("p90")),
    )


def _parse_finding(line: str) -> CooFinding | None:
    """Строка находки контекста: вид, объект и числа правила."""

    values = _key_values(line.lstrip("- ").split("|"))
    kind = values.get("kind")
    if not kind:
        return None
    metric_key = values.get("metric_key")
    return CooFinding(
        kind=kind,
        severity=values.get("severity", ""),
        subject_type=values.get("subject_type", ""),
        subject_id=values.get("subject_id", ""),
        metric_key=None if metric_key in (None, "-") else metric_key,
        observed_value=_optional_number(values.get("observed")),
        baseline_value=_optional_number(values.get("baseline")),
        threshold=_optional_number(values.get("threshold")),
        tentative=values.get("tentative", "").lower() == "true",
        finding_id=values.get("finding_id"),
    )


def parse_coo_context(text: str) -> CooContext | None:
    """Контекст хода COO: агрегаты окна и сводки находок.

    None — текст не контекст COO: тогда сценарий провайдера остаётся прежним.
    """

    if not any(header in text for header in _COO_HEADERS):
        return None
    aggregates: list[CooAggregate] = []
    findings: list[CooFinding] = []
    section = ""
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith(_COO_AGGREGATES_HEADER):
            section = "aggregates"
            continue
        if stripped.startswith(_COO_FINDINGS_HEADER):
            section = "findings"
            continue
        if not stripped.startswith("- "):
            continue
        if section == "aggregates":
            aggregate = _parse_aggregate(stripped)
            if aggregate is not None:
                aggregates.append(aggregate)
        elif section == "findings":
            finding = _parse_finding(stripped)
            if finding is not None:
                findings.append(finding)
    project = _COO_PROJECT.search(text)
    projection = _COO_PROJECTION.search(text)
    return CooContext(
        project_id=project.group("project_id") if project is not None else None,
        consistency=projection.group("consistency") if projection is not None else None,
        base_seq=int(projection.group("base_seq")) if projection is not None else None,
        lag_events=int(projection.group("lag_events")) if projection is not None else None,
        aggregates=tuple(aggregates),
        findings=tuple(findings),
    )


def find_coo_context(messages: list[Any]) -> CooContext | None:
    """Контекст хода COO в сообщениях запроса: последний разобранный контекст."""

    for index in range(len(messages) - 1, -1, -1):
        item = messages[index]
        if not isinstance(item, dict) or item.get("role") != "user":
            continue
        context = parse_coo_context(_content(item))
        if context is not None:
            return context
    return None


def _marker_overrides(text: str, index: int) -> tuple[dict[str, Any] | None, int | None]:
    """JSON-переопределение аргументов сразу после имени офисного сценария.

    `None` — переопределения нет или JSON не разобрался: тогда берутся аргументы сценария.
    Второе значение — индекс конца JSON, по нему проверяется, что метка закрыта.
    """

    if not text.startswith("{", index):
        return None, None
    try:
        value, end = json.JSONDecoder().raw_decode(text, index)
    except ValueError:
        return None, None
    if not isinstance(value, dict):
        return None, None
    return value, end


def parse_office_scenario(text: str) -> tuple[ToolSpec, ...]:
    """Готовые сценарии офисных тулзов по меткам `[office:<имя>]` в порядке следования.

    Метка может нести JSON-объект: его поля переопределяют аргументы сценария. Неизвестное
    имя сценария пропускается, как и метка с неверным JSON: сценарий остаётся
    детерминированным, а не падает на мусорном тексте.
    """

    calls: list[ToolSpec] = []
    for match in _OFFICE_MARKER.finditer(text):
        preset = OFFICE_SCENARIOS.get(match.group("name").strip().lower())
        if preset is None:
            continue
        overrides, end = _marker_overrides(text, match.end())
        if end is not None and text[end : end + 1] != "]":
            # После JSON в метке мусор: переопределение не применяется.
            overrides = None
        for spec in preset:
            arguments = dict(spec.arguments)
            if overrides:
                arguments.update(overrides)
            calls.append(ToolSpec(name=spec.name, arguments=arguments))
    return tuple(calls)


def resolve_scenario(text: str) -> tuple[ToolSpec, ...]:
    """Сценарий вызовов сообщения: явные блоки `<tool>`, затем офисные сценарии."""

    return parse_tool_scenario(text) + parse_office_scenario(text)


def _number_text(value: float | None) -> str:
    """Число контекста короткой строкой: отсутствующее значение помечено прочерком."""

    if value is None:
        return "-"
    return f"{value:.6g}"


def _coo_wording(context: CooContext | None) -> dict[str, str]:
    """Формулировка предложения по находкам контекста: числа и пороги из контекста.

    Числа в формулировке — из контекста хода: доказательства предложения собирает система,
    поэтому подменить их аргументами тулза нельзя.
    """

    if context is None or not context.findings:
        return {
            "title": "Улучшение процесса по находкам анализа",
            "summary": "Анализ COO: предложение улучшения по находкам проекта.",
            "problem": "Находки анализа указывают на отклонение процесса от базового окна.",
        }
    finding = context.findings[0]
    metric = finding.metric_key or "-"
    observed = _number_text(finding.observed_value)
    baseline = _number_text(finding.baseline_value)
    threshold = _number_text(finding.threshold)
    return {
        "title": f"Улучшение: {finding.kind}",
        "summary": (
            f"Находка {finding.kind} ({finding.severity}): метрика {metric}, "
            f"наблюдаемое {observed}, базовое {baseline}, порог {threshold}."
        ),
        "problem": (
            f"Метрика {metric} отклонилась от базового окна: {observed} при базовом "
            f"{baseline} и пороге {threshold}. Предложение улучшает процесс, который "
            f"даёт находку {finding.kind}."
        ),
    }


def coo_spec_with_context(spec: ToolSpec, context: CooContext | None) -> ToolSpec:
    """Сценарий COO дополняется контекстом хода: формулировка и находки анализа.

    Поля, переопределённые меткой, не меняются: метка — явное указание сценария.
    Идентификаторы находок берутся из метки, а если их нет — из контекста.
    """

    if spec.name != COO_IMP_TOOL:
        return spec
    preset = OFFICE_SCENARIOS[COO_SCENARIO][0].arguments
    arguments = dict(spec.arguments)
    if context is not None:
        for key, value in _coo_wording(context).items():
            if arguments.get(key) == preset.get(key):
                arguments[key] = value
    identifiers = [str(item) for item in arguments.get("finding_ids") or []]
    if not identifiers and context is not None:
        identifiers = [item.finding_id for item in context.findings if item.finding_id]
    arguments["finding_ids"] = identifiers
    return ToolSpec(name=spec.name, arguments=arguments)


def resolve_model_scenario(model: str) -> tuple[ToolSpec, ...]:
    """Сценарий вызовов по имени модели: для хода без меток в сообщении пользователя.

    Сообщение шага задачи собирает офис, поэтому метки `[office:...]` в него не попадают:
    сценарий шага задаётся моделью, назначенной на роль (D8). Неизвестное имя модели
    сценария не даёт — модель отвечает текстом.
    """

    names = MODEL_OFFICE_SCENARIOS.get(model.strip().lower())
    if not names:
        return ()
    return tuple(spec for name in names for spec in OFFICE_SCENARIOS.get(name, ()))


def select_tool_call(scenario: tuple[ToolSpec, ...], received: int) -> ToolSpec | None:
    """Следующий вызов сценария по числу уже полученных результатов тулзов.

    `None` — блоки кончились, модель отвечает текстом.
    """

    if 0 <= received < len(scenario):
        return scenario[received]
    return None


def count_tool_results(messages: list[Any], *, after: int) -> int:
    """Число уже полученных результатов тулзов.

    Результат приходит сообщением роли `tool` — так их отдаёт адаптер
    `openai_compatible`. Учитываются только результаты после последнего сообщения
    пользователя (`after` — его индекс): результаты прошлых ходов к текущему
    сценарию не относятся.
    """

    return sum(
        1 for item in messages[after + 1 :] if isinstance(item, dict) and item.get("role") == "tool"
    )


def build_tool_call(spec: ToolSpec, position: int) -> dict[str, Any]:
    """Вызов тулза в формате OpenAI: идентификатор, имя и JSON-аргументы.

    Идентификатор счётный: он совпадает с номером блока сценария и не повторяется
    между вызовами одной переписки.
    """

    return {
        "id": f"{_SCENARIO_CALL_PREFIX}{position + 1}",
        "type": "function",
        "function": {
            "name": spec.name,
            "arguments": json.dumps(spec.arguments, ensure_ascii=False),
        },
    }


def build_text(text: str) -> str:
    """Детерминированный ответ: префикс и текст последнего сообщения пользователя."""

    return f"{ANSWER_PREFIX}{clean_text(text)}"


def split_text(text: str, *, chunks: int | None, chunk_size: int) -> list[str]:
    """Разбивает текст на фрагменты потока."""

    if not text:
        return [""]
    size = max(1, math.ceil(len(text) / chunks)) if chunks else max(1, chunk_size)
    return [text[index : index + size] for index in range(0, len(text), size)]


def _content(item: Any) -> str:
    if isinstance(item, dict):
        return str(item.get("content") or "")
    return ""


def _last_user_text(messages: list[Any]) -> str:
    for item in reversed(messages):
        if isinstance(item, dict) and item.get("role") == "user":
            return str(item.get("content") or "")
    return ""


def _scenario_source(messages: list[Any]) -> tuple[int, str]:
    """Сообщение пользователя со сценарием вызовов тулзов и его индекс.

    Берётся последнее сообщение роли `user` с блоками `<tool>...</tool>` или метками
    задаётся исходным сообщением, а результаты тулзов приходят отдельными
    сообщениями роли `tool` (D2). Если блоков нет — пустой сценарий.
    """

    for index in range(len(messages) - 1, -1, -1):
        item = messages[index]
        if not isinstance(item, dict) or item.get("role") != "user":
            continue
        text = str(item.get("content") or "")
        if _TOOL_BLOCK.search(text) or _OFFICE_MARKER.search(text):
            return index, text
    return -1, ""


def build_usage(messages: list[Any], text: str, cached_tokens: int) -> dict[str, Any]:
    """Usage ответа: токены считаются из длины текста, поэтому детерминированы."""

    prompt_tokens = max(1, sum(len(_content(item)) for item in messages) // 4)
    completion_tokens = max(1, len(text) // 4)
    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
        "prompt_tokens_details": {"cached_tokens": cached_tokens},
    }


def _frame(payload: dict[str, Any]) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _chunk(
    completion_id: str,
    created: int,
    model: str,
    *,
    delta: dict[str, Any] | None = None,
    finish_reason: str | None = None,
) -> dict[str, Any]:
    return {
        "id": completion_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [{"index": 0, "delta": delta or {}, "finish_reason": finish_reason}],
    }


def _usage_chunk(
    completion_id: str, created: int, model: str, usage: dict[str, Any]
) -> dict[str, Any]:
    return {
        "id": completion_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [],
        "usage": usage,
    }


def _completion(
    model: str, text: str, usage: dict[str, Any], *, tool_call: dict[str, Any] | None
) -> dict[str, Any]:
    """Ответ обычного вызова без потока."""

    message: dict[str, Any] = {"role": "assistant", "content": text or None}
    finish_reason = "stop"
    if tool_call is not None:
        message = {
            "role": "assistant",
            "content": None,
            "tool_calls": [{**tool_call, "index": 0}],
        }
        finish_reason = "tool_calls"
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
        "usage": usage,
    }


def _error(status: int, code: str, message: str) -> JSONResponse:
    """Ошибка в формате OpenAI: адаптер берёт из неё только статус и код."""

    return JSONResponse(
        status_code=status,
        content={
            "error": {
                "message": message,
                "type": "invalid_request_error",
                "code": code,
            }
        },
    )


def validate_tool_call_against_request_tools(
    tool_name: str,
    arguments: dict[str, Any],
    request_tools: Sequence[dict[str, Any]] | None,
) -> list[str]:
    """Строго валидирует аргументы вызова тулза по JSON Schema из поля `tools` запроса (10.5)."""

    if not request_tools:
        return [f"тулз {tool_name!r} не объявлен в tools запроса"]
    schema: dict[str, Any] | None = None
    for entry in request_tools:
        fn = entry.get("function") if isinstance(entry, dict) else None
        if isinstance(fn, dict) and fn.get("name") == tool_name:
            raw_params = fn.get("parameters")
            schema = raw_params if isinstance(raw_params, dict) else {}
            break
    if schema is None:
        return [f"тулз {tool_name!r} отсутствует в объявленных tools"]
    validator = Draft202012Validator(schema)
    errors: list[str] = []
    for err in sorted(validator.iter_errors(arguments), key=lambda e: list(e.path)):
        path = ".".join(str(p) for p in err.path) or "<root>"
        errors.append(f"{tool_name}.{path}: {err.message}")
    return errors


def detect_fault_injection(text: str) -> str | None:
    """Распознаёт детерминированные маркеры fault-инъекции в сообщении пользователя."""

    for marker in ("500", "malformed_json", "truncation"):
        if f"[fault:{marker}]" in text:
            return marker
    return None


def _validate_or_raise(
    call: dict[str, Any] | None,
    request_tools: Sequence[dict[str, Any]] | None,
    *,
    strict_schema: bool,
) -> list[str]:
    if not strict_schema or call is None or not request_tools:
        return []
    fn = call.get("function")
    if not isinstance(fn, dict):
        return []
    name = str(fn.get("name") or "")
    raw_args = fn.get("arguments")
    try:
        parsed = json.loads(raw_args) if isinstance(raw_args, str) else {}
    except json.JSONDecodeError as exc:
        return [f"{name}: невалидный JSON аргументов ({exc})"]
    if not isinstance(parsed, dict):
        return [f"{name}: аргументы должны быть JSON-объектом"]
    try:
        return validate_tool_call_against_request_tools(name, parsed, request_tools)
    except JsonSchemaValidationError as exc:
        return [str(exc)]


def create_app(
    *,
    api_key: str = DEFAULT_API_KEY,
    chunk_delay: float = DEFAULT_CHUNK_DELAY,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    strict_schema: bool = False,
) -> FastAPI:
    """Приложение фиктивного провайдера: ключ, задержка и размер фрагмента задаются параметрами."""

    app = FastAPI(
        title="berry fake provider",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        # Встроенная телеметрия FastAPI несовместима с opentelemetry-api 1.46 (вызов
        # _logs.get_logger с позиционными аргументами): фиктивному провайдеру она не нужна.
        telemetry={"tracing": False, "metrics": False, "logs": False},
    )

    def authorized(authorization: str | None) -> bool:
        return authorization == f"Bearer {api_key}"

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/v1/models")
    async def models(authorization: str | None = Header(default=None)) -> Response:
        if not authorized(authorization):
            return _error(401, "invalid_api_key", FAILURE_MESSAGES["auth"])
        return JSONResponse(
            {
                "object": "list",
                "data": [
                    {"id": model, "object": "model", "owned_by": "berry-fake"}
                    for model in MODEL_IDS
                ],
            }
        )

    @app.post("/v1/chat/completions")
    async def chat_completions(
        request: Request, authorization: str | None = Header(default=None)
    ) -> Response:
        if not authorized(authorization):
            return _error(401, "invalid_api_key", FAILURE_MESSAGES["auth"])
        try:
            body = await request.json()
        except ValueError:
            return _error(400, "invalid_request_error", "Тело запроса не содержит JSON")
        if not isinstance(body, dict):
            return _error(400, "invalid_request_error", "Тело запроса должно быть объектом")

        model = str(body.get("model") or DEFAULT_MODEL)
        reported = served_model(model)
        messages = body.get("messages")
        items = messages if isinstance(messages, list) else []
        stream = bool(body.get("stream"))
        last_user = _last_user_text(items)
        behavior = resolve_behavior(model, last_user)

        if behavior.delay > 0:
            await asyncio.sleep(behavior.delay)
        if behavior.failure is not None:
            status, code = FAILURES[behavior.failure]
            return _error(status, code, FAILURE_MESSAGES[behavior.failure])

        fault = detect_fault_injection(last_user)
        if fault == "500":
            return JSONResponse(
                status_code=500,
                content={"error": {"message": "injected 500 fault", "type": "server_error"}},
            )
        if fault == "malformed_json":
            malformed_call: dict[str, Any] = {
                "id": f"call_bad_{uuid.uuid4().hex[:8]}",
                "type": "function",
                "function": {"name": "read_file", "arguments": '{"path": "broken'},
            }
            usage_bad = build_usage(items, "", behavior.cached_tokens)
            if not stream:
                return JSONResponse(_completion(reported, "", usage_bad, tool_call=malformed_call))
            return StreamingResponse(
                _stream(reported, "", usage_bad, behavior, malformed_call),
                media_type="text/event-stream",
            )

        # Сценарий вызовов тулзов: блоки и метки офисных сценариев в сообщении пользователя.
        scenario_index, scenario_text = _scenario_source(items)
        scenario = resolve_scenario(scenario_text)
        if not scenario:
            # Меток в сообщении нет: сценарий может задавать модель хода (шаг задачи).
            scenario = resolve_model_scenario(model)
        call: dict[str, Any] | None = None
        if scenario:
            received = count_tool_results(items, after=scenario_index)
            spec = select_tool_call(scenario, received)
            if spec is not None:
                # Ход COO: контекст анализа дополняет сценарий находками и числами.
                spec = coo_spec_with_context(spec, find_coo_context(items))
                call = build_tool_call(spec, received)
        elif behavior.tool_call:
            call = dict(TOOL_CALL)

        raw_tools = body.get("tools")
        schema_errors = _validate_or_raise(
            call,
            raw_tools if isinstance(raw_tools, list) else None,
            strict_schema=strict_schema,
        )
        if schema_errors:
            return JSONResponse(
                status_code=422,
                content={"error": {"message": "; ".join(schema_errors), "type": "schema_error"}},
            )

        text = "" if call is not None else build_text(last_user)
        usage = build_usage(items, text, behavior.cached_tokens)
        if not stream:
            return JSONResponse(_completion(reported, text, usage, tool_call=call))
        return StreamingResponse(
            _stream(reported, text, usage, behavior, call, truncate=(fault == "truncation")),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    async def _stream(
        model: str,
        text: str,
        usage: dict[str, Any],
        behavior: Behavior,
        call: dict[str, Any] | None = None,
        *,
        truncate: bool = False,
    ) -> AsyncIterator[str]:
        """Кадры потока: фрагменты текста, итог, usage и завершающий `[DONE]`."""

        completion_id = f"chatcmpl-{uuid.uuid4().hex}"
        created = int(time.time())
        if behavior.protocol_break:
            yield "data: {это не JSON}\n\n"
            return
        if call is not None:
            yield _frame(
                _chunk(
                    completion_id,
                    created,
                    model,
                    delta={"tool_calls": [{**call, "index": 0}]},
                )
            )
            if truncate:
                return
            yield _frame(_chunk(completion_id, created, model, finish_reason="tool_calls"))
            yield _frame(_usage_chunk(completion_id, created, model, usage))
            yield "data: [DONE]\n\n"
            return
        for index, chunk in enumerate(
            split_text(text, chunks=behavior.chunks, chunk_size=chunk_size)
        ):
            if index and chunk_delay > 0:
                await asyncio.sleep(chunk_delay)
            yield _frame(_chunk(completion_id, created, model, delta={"content": chunk}))
            if truncate:
                return
            if index == 0 and behavior.after_first_chunk:
                yield _frame(
                    {
                        "error": {
                            "message": "отказ после первого фрагмента",
                            "type": "server_error",
                        }
                    }
                )
                return
        yield _frame(_chunk(completion_id, created, model, finish_reason="stop"))
        yield _frame(_usage_chunk(completion_id, created, model, usage))
        yield "data: [DONE]\n\n"

    return app


def main() -> None:
    """Запуск сервера из командной строки."""

    parser = argparse.ArgumentParser(description="Фиктивный OpenAI-совместимый провайдер")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--api-key", default=DEFAULT_API_KEY)
    parser.add_argument("--chunk-delay", type=float, default=DEFAULT_CHUNK_DELAY)
    parser.add_argument("--chunk-size", type=int, default=DEFAULT_CHUNK_SIZE)
    args = parser.parse_args()
    uvicorn.run(
        create_app(
            api_key=args.api_key,
            chunk_delay=args.chunk_delay,
            chunk_size=args.chunk_size,
        ),
        host=args.host,
        port=args.port,
        log_level="warning",
    )


if __name__ == "__main__":
    main()
