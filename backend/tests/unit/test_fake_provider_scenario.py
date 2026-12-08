"""Фиктивный провайдер: разбор сценария вызовов тулзов и порядок вызовов.

Сценарий задаётся блоками `<tool>имя {json}</tool>` в последнем сообщении
пользователя: провайдер отдаёт вызовы по порядку блоков, следующий вызов выбирается
по числу уже полученных результатов тулзов, а когда блоки кончились — отвечает
текстом. Проверяется и сам разбор, и порядок вызовов на настоящем HTTP-сервере.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
from app.office.roles import ROLES, handoff_contract
from app.office.surfaces import surface_definition
from app.tools.catalog import BUILTIN_SPECS
from app.tools.executor import validate_arguments
from app.workflow.validation import validate_plan
from scripts.fake_provider import (
    ANSWER_PREFIX,
    DEFAULT_API_KEY,
    MODEL_IDS,
    OFFICE_SCENARIOS,
    ToolSpec,
    build_tool_call,
    clean_text,
    count_tool_results,
    create_app,
    parse_coo_context,
    parse_office_scenario,
    parse_tool_scenario,
    resolve_behavior,
    resolve_model_scenario,
    resolve_scenario,
    select_tool_call,
)

SCENARIO = (
    'Сделай работу: <tool>fs_write {"path": "a.txt"}</tool> '
    '<tool>shell_exec {"command": "ls"}</tool>'
)


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app()),
        base_url="http://fake",
        headers={"Authorization": f"Bearer {DEFAULT_API_KEY}"},
    )


async def _complete(
    client: httpx.AsyncClient, messages: list[dict[str, Any]], *, stream: bool = False
) -> httpx.Response:
    return await client.post(
        "/v1/chat/completions",
        json={"model": "fake-gpt", "messages": messages, "stream": stream},
    )


def test_scenario_blocks_are_parsed_in_order() -> None:
    calls = parse_tool_scenario(SCENARIO)

    assert calls == (
        ToolSpec(name="fs_write", arguments={"path": "a.txt"}),
        ToolSpec(name="shell_exec", arguments={"command": "ls"}),
    )


def test_message_without_blocks_has_no_scenario() -> None:
    assert parse_tool_scenario("Обычный запрос без тулзов") == ()


def test_malformed_block_is_skipped() -> None:
    calls = parse_tool_scenario('<tool>broken {не json}</tool><tool>ok {"a": 1}</tool>')

    assert calls == (ToolSpec(name="ok", arguments={"a": 1}),)


def test_next_call_is_selected_by_number_of_received_results() -> None:
    scenario = parse_tool_scenario(SCENARIO)

    assert select_tool_call(scenario, 0) == scenario[0]
    assert select_tool_call(scenario, 1) == scenario[1]
    # Блоки кончились — модель отвечает текстом.
    assert select_tool_call(scenario, 2) is None


def test_tool_call_identifier_follows_position() -> None:
    call = build_tool_call(ToolSpec(name="fs_write", arguments={"path": "a.txt"}), 0)

    assert call["id"] == "call_fake_tool_1"
    assert call["function"]["name"] == "fs_write"
    assert json.loads(call["function"]["arguments"]) == {"path": "a.txt"}


def test_tool_results_are_counted_after_last_user_message() -> None:
    messages = [
        {"role": "user", "content": "старый запрос"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "call_fake_tool_1"}]},
        {"role": "tool", "tool_call_id": "call_fake_tool_1", "content": "ok"},
        {"role": "user", "content": SCENARIO},
    ]

    assert count_tool_results(messages, after=3) == 0


async def test_provider_returns_first_tool_call_of_scenario() -> None:
    messages: list[dict[str, Any]] = [{"role": "user", "content": SCENARIO}]

    async with _client() as client:
        response = await _complete(client, messages)

    body = response.json()
    message = body["choices"][0]["message"]
    assert body["choices"][0]["finish_reason"] == "tool_calls"
    assert message["content"] is None
    calls = message["tool_calls"]
    assert len(calls) == 1
    assert calls[0]["function"]["name"] == "fs_write"
    assert json.loads(calls[0]["function"]["arguments"]) == {"path": "a.txt"}


async def test_provider_returns_next_tool_call_after_result() -> None:
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": SCENARIO},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_fake_tool_1",
                    "type": "function",
                    "function": {"name": "fs_write", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_fake_tool_1", "content": "written"},
    ]

    async with _client() as client:
        response = await _complete(client, messages)

    calls = response.json()["choices"][0]["message"]["tool_calls"]
    assert len(calls) == 1
    assert calls[0]["function"]["name"] == "shell_exec"
    assert json.loads(calls[0]["function"]["arguments"]) == {"command": "ls"}


async def test_provider_answers_with_text_when_scenario_is_exhausted() -> None:
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": SCENARIO},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_fake_tool_1",
                    "type": "function",
                    "function": {"name": "fs_write", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_fake_tool_1", "content": "written"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_fake_tool_2",
                    "type": "function",
                    "function": {"name": "shell_exec", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_fake_tool_2", "content": "a.txt"},
    ]

    async with _client() as client:
        response = await _complete(client, messages)

    choice = response.json()["choices"][0]
    assert choice["finish_reason"] == "stop"
    assert "tool_calls" not in choice["message"]
    assert choice["message"]["content"] == f"{ANSWER_PREFIX}Сделай работу:"


async def test_scenario_is_found_in_user_message_before_tool_results() -> None:
    """Сценарий берётся из сообщения пользователя, даже если после него идут результаты."""

    messages: list[dict[str, Any]] = [
        {"role": "user", "content": SCENARIO},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_fake_tool_1",
                    "type": "function",
                    "function": {"name": "fs_write", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_fake_tool_1", "content": "written"},
    ]

    async with _client() as client:
        response = await _complete(client, messages)

    calls = response.json()["choices"][0]["message"]["tool_calls"]
    assert calls[0]["function"]["name"] == "shell_exec"


async def test_message_without_blocks_keeps_previous_behavior() -> None:
    messages: list[dict[str, Any]] = [{"role": "user", "content": "Привет"}]

    async with _client() as client:
        response = await _complete(client, messages)

    choice = response.json()["choices"][0]
    assert choice["finish_reason"] == "stop"
    assert choice["message"]["content"] == f"{ANSWER_PREFIX}Привет"


async def test_stream_returns_tool_call_of_scenario() -> None:
    messages: list[dict[str, Any]] = [{"role": "user", "content": SCENARIO}]

    async with _client() as client:
        response = await _complete(client, messages, stream=True)

    frames = [
        json.loads(line.removeprefix("data: "))
        for line in response.text.splitlines()
        if line.startswith("data: ") and "tool_calls" in line
    ]
    deltas = [
        call
        for frame in frames
        for choice in frame.get("choices", [])
        for call in choice.get("delta", {}).get("tool_calls", [])
    ]
    assert len(deltas) == 1
    assert deltas[0]["function"]["name"] == "fs_write"


OFFICE_TEXT = "Сделай работу: [office:task_create] [office:open_surface]"


def test_office_markers_are_parsed_in_order() -> None:
    calls = parse_office_scenario(OFFICE_TEXT)

    assert [call.name for call in calls] == ["task_create", "open_surface"]
    assert calls[0].arguments == OFFICE_SCENARIOS["task_create"][0].arguments


def test_unknown_office_marker_is_skipped() -> None:
    calls = parse_office_scenario("[office:unknown] [office:ask_human]")

    assert [call.name for call in calls] == ["ask_human"]


def test_office_marker_arguments_can_be_overridden() -> None:
    text = '[office:open_surface {"surface": "task", "params": {"task_id": "abc"}}]'

    calls = parse_office_scenario(text)

    assert calls[0].arguments == {"surface": "task", "params": {"task_id": "abc"}}


def test_malformed_office_override_keeps_preset_arguments() -> None:
    calls = parse_office_scenario("[office:task_create {не json}]")

    assert calls[0].arguments == OFFICE_SCENARIOS["task_create"][0].arguments


def test_office_marker_is_stripped_from_text() -> None:
    assert clean_text("Сделай работу: [office:task_create]") == "Сделай работу:"


def test_resolve_scenario_appends_office_markers_to_blocks() -> None:
    text = '<tool>fs_write {"path": "a.txt"}</tool> [office:task_create]'

    calls = resolve_scenario(text)

    assert [call.name for call in calls] == ["fs_write", "task_create"]


def test_every_office_preset_matches_catalog_schema() -> None:
    specs = {spec.name: spec for spec in BUILTIN_SPECS}

    for calls in OFFICE_SCENARIOS.values():
        for call in calls:
            assert call.name in specs
            assert validate_arguments(call.arguments, specs[call.name].parameters) is None


# Сценарии открытия поверхностей: вид и параметры совпадают с реестром (D11).
SURFACE_SCENARIOS = (
    ("open_surface", "board"),
    ("open_surface_workflow", "workflow"),
    ("open_surface_artifact", "artifact"),
    ("open_surface_questions", "questions"),
    ("open_surface_approvals", "approvals"),
)


def test_surface_scenarios_open_surfaces_of_registry() -> None:
    """Каждый сценарий открытия открывает известную поверхность реестра."""

    for name, surface in SURFACE_SCENARIOS:
        calls = OFFICE_SCENARIOS[name]
        assert len(calls) == 1
        assert calls[0].name == "open_surface"
        assert calls[0].arguments["surface"] == surface
        assert surface_definition(surface) is not None


def test_surface_scenarios_declare_params_of_registry() -> None:
    """Параметры сценария совпадают с параметрами поверхности в реестре."""

    for name, surface in SURFACE_SCENARIOS:
        definition = surface_definition(surface)
        assert definition is not None
        arguments = OFFICE_SCENARIOS[name][0].arguments
        assert tuple(arguments.get("params", {})) == definition.params


def test_surface_scenario_takes_task_and_artifact_ids() -> None:
    """Идентификаторы задачи и артефакта приходят переопределением в метке."""

    workflow = parse_office_scenario(
        '[office:open_surface_workflow {"params": {"task_id": "abc"}}]'
    )
    artifact = parse_office_scenario(
        '[office:open_surface_artifact {"params": {"task_id": "abc", "artifact_id": "def"}}]'
    )

    assert workflow[0].arguments == {"surface": "workflow", "params": {"task_id": "abc"}}
    assert artifact[0].arguments == {
        "surface": "artifact",
        "params": {"task_id": "abc", "artifact_id": "def"},
    }


def test_surface_scenario_can_pass_unknown_surface() -> None:
    """Неизвестная поверхность передаётся тулзу как есть: отказ даёт сам тулз."""

    calls = parse_office_scenario('[office:open_surface {"surface": "unknown"}]')

    assert calls[0].arguments == {"surface": "unknown"}


def test_surface_marker_with_params_is_stripped_from_text() -> None:
    """Метка с параметрами вырезается из текста ответа."""

    text = 'Открой граф: [office:open_surface_workflow {"params": {"task_id": "abc"}}]'

    assert clean_text(text) == "Открой граф:"


async def test_provider_returns_surface_tool_call() -> None:
    """Провайдер отдаёт вызов `open_surface` с поверхностью очереди вопросов."""

    messages: list[dict[str, Any]] = [
        {"role": "user", "content": "Открой очередь [office:open_surface_questions]"}
    ]

    async with _client() as client:
        response = await _complete(client, messages)

    call = response.json()["choices"][0]["message"]["tool_calls"][0]
    assert call["function"]["name"] == "open_surface"
    assert json.loads(call["function"]["arguments"]) == {"surface": "questions"}


def test_handoff_preset_payload_matches_contract() -> None:
    contract = handoff_contract("ceo", "team_lead")
    assert contract is not None
    payload = OFFICE_SCENARIOS["handoff"][0].arguments["payload"]

    validated = contract.payload_model.model_validate(payload)

    assert validated.model_dump() == payload


async def test_provider_returns_office_tool_call() -> None:
    messages: list[dict[str, Any]] = [{"role": "user", "content": "Создай: [office:task_create]"}]

    async with _client() as client:
        response = await _complete(client, messages)

    message = response.json()["choices"][0]["message"]
    assert message["tool_calls"][0]["function"]["name"] == "task_create"


async def test_provider_returns_next_office_call_after_result() -> None:
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": "Сделай: [office:task_create] [office:open_surface]"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "call_fake_tool_1"}]},
        {"role": "tool", "tool_call_id": "call_fake_tool_1", "content": "ok"},
    ]

    async with _client() as client:
        response = await _complete(client, messages)

    calls = response.json()["choices"][0]["message"]["tool_calls"]
    assert calls[0]["function"]["name"] == "open_surface"


# Сценарии шага задачи: сообщение собирает офис, поэтому сценарий задаёт модель роли.
ROLE_HANDOFF_PRESETS = (
    ("handoff_analyst", "team_lead", "analyst"),
    ("handoff_developer", "team_lead", "developer"),
    ("handoff_tester", "team_lead", "tester"),
)


def test_role_handoff_presets_match_contracts() -> None:
    for name, from_role, to_role in ROLE_HANDOFF_PRESETS:
        contract = handoff_contract(from_role, to_role)
        assert contract is not None, f"Контракт {from_role} → {to_role} не найден"
        arguments = OFFICE_SCENARIOS[name][0].arguments
        assert arguments["to_role"] == to_role

        validated = contract.payload_model.model_validate(arguments["payload"])

        assert validated.model_dump() == arguments["payload"]


def test_model_scenario_returns_office_calls_in_order() -> None:
    calls = resolve_model_scenario("fake-office-ask-then-accept")

    assert [call.name for call in calls] == ["ask_human", "request_acceptance"]


def test_model_scenario_of_handoff_uses_role_preset() -> None:
    calls = resolve_model_scenario("fake-office-handoff-tester")

    assert [call.name for call in calls] == ["handoff"]
    assert calls[0].arguments["to_role"] == "tester"


def test_unknown_model_has_no_scenario() -> None:
    assert resolve_model_scenario("fake-gpt") == ()


def test_slow_model_delays_answer() -> None:
    """Модель `fake-slow` держит ход активным: сценарий проверяет состояние шага."""

    behavior = resolve_behavior("fake-slow", "Шаг 1 задачи.")

    assert behavior.delay == 30.0
    assert behavior.failure is None


async def _complete_model(
    client: httpx.AsyncClient, model: str, messages: list[dict[str, Any]]
) -> httpx.Response:
    return await client.post(
        "/v1/chat/completions",
        json={"model": model, "messages": messages, "stream": False},
    )


STEP_MESSAGE = "Шаг 1 задачи.\nРоль шага: Тестировщик."


async def test_provider_uses_model_scenario_without_markers() -> None:
    """Сообщение шага собирает офис: сценарий берётся из имени модели."""

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "Роль: Тестировщик."},
        {"role": "user", "content": STEP_MESSAGE},
    ]

    async with _client() as client:
        response = await _complete_model(client, "fake-office-ask-then-accept", messages)

    calls = response.json()["choices"][0]["message"]["tool_calls"]
    assert calls[0]["function"]["name"] == "ask_human"


async def test_provider_follows_model_scenario_by_received_results() -> None:
    """После ответа человека модель запрашивает приёмку, а затем отвечает текстом."""

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "Роль: Тестировщик."},
        {"role": "user", "content": STEP_MESSAGE},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "call_fake_tool_1"}]},
        {"role": "tool", "tool_call_id": "call_fake_tool_1", "content": "Срок сдачи — пятница."},
    ]

    async with _client() as client:
        response = await _complete_model(client, "fake-office-ask-then-accept", messages)
        exhausted = await _complete_model(
            client,
            "fake-office-ask-then-accept",
            [
                *messages,
                {"role": "assistant", "content": "", "tool_calls": [{"id": "call_fake_tool_2"}]},
                {"role": "tool", "tool_call_id": "call_fake_tool_2", "content": "Принято."},
            ],
        )

    calls = response.json()["choices"][0]["message"]["tool_calls"]
    assert calls[0]["function"]["name"] == "request_acceptance"
    choice = exhausted.json()["choices"][0]
    assert choice["finish_reason"] == "stop"
    assert "tool_calls" not in choice["message"]


async def test_marker_scenario_wins_over_model_scenario() -> None:
    """Метка в сообщении пользователя приоритетнее сценария по имени модели."""

    messages: list[dict[str, Any]] = [
        {"role": "user", "content": "Создай задачу: [office:task_create]"},
    ]

    async with _client() as client:
        response = await _complete_model(client, "fake-office-ask-human", messages)

    calls = response.json()["choices"][0]["message"]["tool_calls"]
    assert calls[0]["function"]["name"] == "task_create"


# Контекст хода COO: агрегаты окна, сводка находок и положение проекции.
COO_FINDING_LINE = (
    "- kind=rework_spike | severity=warning | subject_type=project "
    "| subject_id=22222222-2222-2222-2222-222222222222 | metric_key=rework_rate "
    "| observed=0.5 | baseline=0.1 | threshold=0.25 | tentative=False"
)
COO_CONTEXT = (
    "Анализ COO по проекту 11111111-1111-1111-1111-111111111111.\n"
    "Окно: 2026-11-23T00:00:00+00:00 — 2026-12-07T00:00:00+00:00.\n"
    "Проекция метрик: consistency=current, base_seq=42, lag_events=0.\n"
    "\n"
    "Агрегаты метрик окна (metric_key, dimension, count, sum, mean, p50, p90):\n"
    "- rework_rate |  | count=20 | sum=10 | mean=0.5 | p50=- | p90=-\n"
    "\n"
    "Находки (1):\n"
    f"{COO_FINDING_LINE}\n"
    "\n"
    "Оформи предложение улучшения через тулз imp_create: перечисли находки этого анализа.\n"
)

# Идентификатор находки в контексте: его провайдер берёт сам, без метки.
COO_CONTEXT_WITH_ID = COO_CONTEXT.replace(
    COO_FINDING_LINE,
    COO_FINDING_LINE.replace(
        "- kind=rework_spike",
        "- kind=rework_spike | finding_id=44444444-4444-4444-4444-444444444444",
    ),
)


def test_coo_context_is_parsed() -> None:
    """Контекст хода COO: агрегаты окна и сводки находок читаются провайдером."""

    context = parse_coo_context(COO_CONTEXT)

    assert context is not None
    assert context.project_id == "11111111-1111-1111-1111-111111111111"
    assert context.consistency == "current"
    assert context.base_seq == 42
    assert context.lag_events == 0

    aggregate = context.aggregates[0]
    assert (aggregate.metric_key, aggregate.dimension, aggregate.count) == ("rework_rate", "", 20)
    assert (aggregate.sum_value, aggregate.mean) == (10.0, 0.5)
    assert aggregate.p50 is None

    finding = context.findings[0]
    assert finding.kind == "rework_spike"
    assert finding.severity == "warning"
    assert finding.subject_type == "project"
    assert finding.subject_id == "22222222-2222-2222-2222-222222222222"
    assert finding.metric_key == "rework_rate"
    assert (finding.observed_value, finding.baseline_value, finding.threshold) == (0.5, 0.1, 0.25)
    assert finding.tentative is False
    assert finding.finding_id is None


def test_text_without_coo_context_has_no_context() -> None:
    assert parse_coo_context("Обычный запрос без анализа") is None


def test_coo_scenario_is_an_imp_create_call() -> None:
    """Сценарий COO вызывает `imp_create` по схеме каталога."""

    calls = OFFICE_SCENARIOS["coo_imp_create"]

    assert len(calls) == 1
    assert calls[0].name == "imp_create"
    assert calls[0].arguments["finding_ids"] == []


def test_model_scenario_of_coo_calls_imp_create() -> None:
    """Ход COO без меток берёт сценарий по имени модели роли."""

    calls = resolve_model_scenario("fake-office-coo-imp")

    assert [call.name for call in calls] == ["imp_create"]


async def test_coo_scenario_calls_imp_create_with_finding_ids() -> None:
    """Сценарий COO: вызов `imp_create` несёт идентификаторы находок из метки."""

    messages: list[dict[str, Any]] = [
        {
            "role": "user",
            "content": (
                f"{COO_CONTEXT}\n[office:coo_imp_create "
                '{"finding_ids": ["33333333-3333-3333-3333-333333333333"]}]'
            ),
        }
    ]

    async with _client() as client:
        response = await _complete(client, messages)

    call = response.json()["choices"][0]["message"]["tool_calls"][0]
    arguments = json.loads(call["function"]["arguments"])
    assert call["function"]["name"] == "imp_create"
    assert arguments["finding_ids"] == ["33333333-3333-3333-3333-333333333333"]


async def test_coo_scenario_takes_finding_ids_from_context() -> None:
    """Контекст с идентификатором находки: провайдер зовёт `imp_create` без метки."""

    messages: list[dict[str, Any]] = [{"role": "user", "content": COO_CONTEXT_WITH_ID}]

    async with _client() as client:
        response = await _complete_model(client, "fake-office-coo-imp", messages)

    call = response.json()["choices"][0]["message"]["tool_calls"][0]
    arguments = json.loads(call["function"]["arguments"])
    assert call["function"]["name"] == "imp_create"
    assert arguments["finding_ids"] == ["44444444-4444-4444-4444-444444444444"]


async def test_coo_scenario_formulates_by_context_numbers() -> None:
    """Формулировка предложения берёт числа находки из контекста хода."""

    messages: list[dict[str, Any]] = [{"role": "user", "content": COO_CONTEXT_WITH_ID}]

    async with _client() as client:
        response = await _complete_model(client, "fake-office-coo-imp", messages)

    arguments = json.loads(
        response.json()["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"]
    )
    assert arguments["title"] == "Улучшение: rework_spike"
    assert "rework_rate" in arguments["summary"]
    assert "0.5" in arguments["summary"]
    assert "0.25" in arguments["problem"]


# Сценарии прогона: handoff с исходом и план роли team_lead.
RUN_HANDOFF_PRESETS = (
    ("handoff_analyst_developer_success", "analyst", "developer", "success"),
    ("handoff_developer_tester_success", "developer", "tester", "success"),
    ("handoff_tester_developer_rework", "tester", "developer", "rework"),
    ("handoff_tester_team_lead_success", "tester", "team_lead", "success"),
)

RUN_HANDOFF_PAIRS = (
    ("analyst", "developer"),
    ("developer", "tester"),
    ("tester", "developer"),
    ("tester", "team_lead"),
)

RUN_MODELS = (
    "fake-office-workflow-plan",
    "fake-office-handoff-developer-success",
    "fake-office-handoff-tester-success",
    "fake-office-handoff-developer-rework",
    "fake-office-handoff-team-lead-success",
)


def test_run_handoff_presets_match_contracts() -> None:
    """Handoff с исходом: payload соответствует контракту пары «отправитель → получатель»."""

    for name, from_role, to_role, outcome in RUN_HANDOFF_PRESETS:
        contract = handoff_contract(from_role, to_role)
        assert contract is not None, f"Контракт {from_role} → {to_role} не найден"
        arguments = OFFICE_SCENARIOS[name][0].arguments

        assert arguments["to_role"] == to_role, name
        assert arguments["outcome"] == outcome, name

        validated = contract.payload_model.model_validate(arguments["payload"])

        assert validated.model_dump() == arguments["payload"], name


def test_run_handoff_presets_cover_every_outcome() -> None:
    """У каждой пары отправителя и получателя есть сценарий каждого исхода."""

    for from_role, to_role in RUN_HANDOFF_PAIRS:
        prefix = f"handoff_{from_role}_{to_role}_"
        outcomes = {
            OFFICE_SCENARIOS[name][0].arguments["outcome"]
            for name in OFFICE_SCENARIOS
            if name.startswith(prefix)
        }

        assert outcomes == {"success", "rework", "failure"}, f"Пара {from_role} → {to_role}"


def test_workflow_plan_preset_passes_plan_validation() -> None:
    """План сценария проходит проверку движка: роли, рёбра, приёмка и лимиты."""

    arguments = OFFICE_SCENARIOS["workflow_plan"][0].arguments
    validation = validate_plan(arguments["plan"], known_roles=frozenset(ROLES))

    assert validation.is_valid, f"Проблемы плана: {[item.code for item in validation.problems]}"


def test_run_models_are_listed_and_have_scenarios() -> None:
    """Новые модели прогона видны в списке моделей и задают свои сценарии."""

    for model in RUN_MODELS:
        assert model in MODEL_IDS, model
        assert resolve_model_scenario(model) != (), model


async def test_provider_returns_plan_tool_call() -> None:
    """Модель планирования отдаёт вызов workflow_plan с готовым планом."""

    messages: list[dict[str, Any]] = [{"role": "user", "content": "Составь план задачи"}]

    async with _client() as client:
        response = await _complete_model(client, "fake-office-workflow-plan", messages)

    call = response.json()["choices"][0]["message"]["tool_calls"][0]
    arguments = json.loads(call["function"]["arguments"])

    assert call["function"]["name"] == "workflow_plan"
    assert arguments["plan"]["start"] == "dev"
    assert arguments["plan"]["nodes"][0]["role"] == "developer"


async def test_provider_returns_handoff_with_outcome() -> None:
    """Модель сценария прогона отдаёт handoff с исходом и payload получателя."""

    messages: list[dict[str, Any]] = [{"role": "user", "content": STEP_MESSAGE}]

    async with _client() as client:
        response = await _complete_model(client, "fake-office-handoff-developer-rework", messages)

    call = response.json()["choices"][0]["message"]["tool_calls"][0]
    arguments = json.loads(call["function"]["arguments"])

    assert call["function"]["name"] == "handoff"
    assert arguments["outcome"] == "rework"
    assert arguments["to_role"] == "developer"
    assert arguments["payload"]["defects"]
