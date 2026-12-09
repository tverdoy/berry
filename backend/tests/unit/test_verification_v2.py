"""Unit-тесты трёхуровневой верификации v2 (10.4–10.5): fake_provider, load_test, contracts."""

from __future__ import annotations

import os

from app.core.config import get_settings
from fastapi.testclient import TestClient
from scripts.fake_provider import (
    DEFAULT_API_KEY,
    create_app,
    detect_fault_injection,
    validate_tool_call_against_request_tools,
)
from scripts.load_test import (
    MODE_PRESETS,
    MODE_SMOKE,
    MODE_SOAK,
    HttpSseReport,
    _build_parser,
    evaluate_http_sse,
    resolve_durations,
)


def test_fake_provider_strict_schema_validation() -> None:
    tools = [
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "parameters": {
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                    "required": ["path"],
                    "additionalProperties": False,
                },
            },
        }
    ]
    assert validate_tool_call_against_request_tools("read_file", {"path": "README.md"}, tools) == []
    errs = validate_tool_call_against_request_tools("read_file", {"wrong": 1}, tools)
    assert errs
    assert "path" in errs[0]

    missing = validate_tool_call_against_request_tools("unknown_tool", {}, tools)
    assert missing


def test_fake_provider_fault_injection_modes() -> None:
    assert detect_fault_injection("hello [fault:500]") == "500"
    assert detect_fault_injection("hello [fault:malformed_json]") == "malformed_json"
    assert detect_fault_injection("hello [fault:truncation]") == "truncation"
    assert detect_fault_injection("normal message") is None

    client = TestClient(create_app(strict_schema=True))
    headers = {"Authorization": f"Bearer {DEFAULT_API_KEY}"}

    r500 = client.post(
        "/v1/chat/completions",
        headers=headers,
        json={
            "model": "fake-gpt",
            "stream": False,
            "messages": [{"role": "user", "content": "probe [fault:500]"}],
        },
    )
    assert r500.status_code == 500

    rmal = client.post(
        "/v1/chat/completions",
        headers=headers,
        json={
            "model": "fake-gpt",
            "stream": False,
            "messages": [{"role": "user", "content": "probe [fault:malformed_json]"}],
        },
    )
    assert rmal.status_code == 200
    call = rmal.json()["choices"][0]["message"]["tool_calls"][0]
    assert call["function"]["arguments"] == '{"path": "broken'


def test_load_test_smoke_and_soak_modes_and_thresholds() -> None:
    parser = _build_parser()
    smoke = resolve_durations(parser.parse_args(["--mode", MODE_SMOKE]))
    soak = resolve_durations(parser.parse_args(["--mode", MODE_SOAK]))
    assert smoke == MODE_PRESETS[MODE_SMOKE] == (10.0, 60.0)
    assert soak == MODE_PRESETS[MODE_SOAK] == (120.0, 600.0)

    ok_report = HttpSseReport(
        requests=100,
        warmup_requests=20,
        errors=0,
        error_rate=0.0,
        p95_seconds=0.015,
        sse_events_received=10,
    )
    assert evaluate_http_sse(ok_report) == []

    bad_report = HttpSseReport(
        requests=100,
        warmup_requests=20,
        errors=5,
        error_rate=0.05,
        p95_seconds=0.12,
        sse_events_received=0,
    )
    failures = evaluate_http_sse(bad_report)
    assert len(failures) == 2


def test_contract_cases_and_real_llm_cases_partition_evals() -> None:
    keys = (
        "BERRY_ENVIRONMENT",
        "BERRY_LOG_LEVEL",
        "BERRY_OTEL_ENABLED",
        "BERRY_AGENT_ALLOW_PRIVATE_PROVIDER_URLS",
    )
    saved = {k: os.environ.get(k) for k in keys}
    try:
        from evals.cases import CASES, CONTRACT_CASES, REAL_LLM_CASES

        assert len(CONTRACT_CASES) >= 19
        assert len(REAL_LLM_CASES) >= 1
        assert len(CONTRACT_CASES) + len(REAL_LLM_CASES) == len(CASES)
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        get_settings.cache_clear()
