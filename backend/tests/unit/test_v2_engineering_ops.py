"""Модульные тесты Engineering Ops & Closed-Loop Learning v2 (Группа 8, D12)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from app.coo.contracts import (
    ERROR_IMP_ALREADY_CONVERTED,
    ERROR_IMP_ALREADY_DECIDED,
    ERROR_IMP_COOLDOWN_ACTIVE,
    ERROR_IMP_NOT_ACCEPTED,
    ERROR_PROJECTION_LAGGED,
    FINDING_KIND_COST_OVERRUN,
    FINDING_KIND_CYCLE_TIME_OUTLIER,
    FINDING_KIND_FAILURE_CLUSTER,
    FINDING_KIND_HUMAN_WAIT_OVERRUN,
    FINDING_KIND_REWORK_SPIKE,
    IMPACT_IMPROVED,
    IMPACT_INSUFFICIENT_DATA,
    IMPACT_NO_CHANGE,
    IMPACT_REGRESSED,
    METRIC_CYCLE_TIME,
    METRIC_FAILURE_REASON,
    METRIC_HUMAN_WAIT,
    METRIC_REWORK_RATE,
    OBS_KIND_NODE,
    OBS_KIND_RUN,
    OBS_KIND_RUN_CANCELLED,
    OBS_KIND_USAGE,
)
from app.coo.detection import (
    AnomalyBaseline,
    DetectionThresholds,
    evaluate_cost,
    evaluate_cycle_time,
    evaluate_failures,
    evaluate_human_wait,
    evaluate_rework,
)
from app.coo.health import (
    NON_PROGRESS_EVENT_TYPES,
    is_imp_triage_stalled,
    is_run_stalled,
    is_task_stalled,
)
from app.coo.improvements import CooConflictError
from app.coo.metrics import MetricSeries, exact_percentile
from app.coo.models import Improvement
from app.coo.projection import (
    EVENT_AGENT_USAGE_RECORDED,
    EVENT_WORKFLOW_NODE_FINISHED,
    EVENT_WORKFLOW_RUN_CANCELLED,
    EVENT_WORKFLOW_RUN_FINISHED,
    build_node_observation_values,
    build_run_observation_values,
    build_usage_observation_values,
)
from app.coo.tools.diagnostics import DIAGNOSTIC_TOOL_NAMES
from app.coo.tools.provider import CooToolProvider
from app.coo.triage import build_converted_task_description, classify_impact
from app.events.models import Event
from app.office.events import TASK_COMMENT_ADDED
from app.office.roles import ROLE_COO, ROLE_OPS, ROLES, TOOL_GROUP_OPS, TOOL_GROUPS

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
WS_ID = uuid.uuid4()
PROJ_ID = uuid.uuid4()
TASK_ID = uuid.uuid4()


def _event(event_type: str, payload: dict[str, object], *, seq: int = 1) -> Event:
    return Event(
        id=uuid.uuid4(),
        seq=seq,
        txid=100,
        occurred_at=NOW,
        workspace_id=WS_ID,
        project_id=PROJ_ID,
        task_id=TASK_ID,
        actor_type="system",
        type=event_type,
        correlation_id="corr-1",
        idempotency_key=f"k-{seq}",
        retention_class="metrics",
        payload=payload,
    )


def test_exact_percentile_day1_accuracy() -> None:
    assert exact_percentile([], 0.5) is None
    assert exact_percentile([42.0], 0.9) == pytest.approx(42.0)
    assert exact_percentile([10.0, 20.0, 30.0, 40.0, 50.0], 0.5) == pytest.approx(30.0)
    assert exact_percentile([10.0, 20.0, 30.0, 40.0, 50.0], 0.9) == pytest.approx(46.0)


def test_observation_builders_separate_cancellations_from_errors() -> None:
    cancelled_node = build_node_observation_values(
        event=_event(
            EVENT_WORKFLOW_NODE_FINISHED,
            {
                "node_key": "dev",
                "node_type": "agent",
                "profile_key": "developer",
                "status": "cancelled",
                "error_code": "cancelled",
                "duration_ms": 1500,
            },
            seq=1,
        ),
        project_id=PROJ_ID,
        task_id=TASK_ID,
        role_key="developer",
    )
    assert cancelled_node["kind"] == OBS_KIND_NODE
    assert cancelled_node["outcome"] == "cancelled"
    assert cancelled_node["error_code"] is None

    cancelled_run = build_run_observation_values(
        event=_event(
            EVENT_WORKFLOW_RUN_CANCELLED,
            {"run_id": str(uuid.uuid4()), "status": "cancelled"},
            seq=2,
        ),
        project_id=PROJ_ID,
        task_id=TASK_ID,
    )
    assert cancelled_run["kind"] == OBS_KIND_RUN_CANCELLED
    assert cancelled_run["error_code"] is None

    finished_run = build_run_observation_values(
        event=_event(
            EVENT_WORKFLOW_RUN_FINISHED,
            {
                "run_id": str(uuid.uuid4()),
                "status": "succeeded",
                "spent_cost_usd": 1.25,
                "spent_tokens": 5000,
            },
            seq=3,
        ),
        project_id=PROJ_ID,
        task_id=TASK_ID,
    )
    assert finished_run["kind"] == OBS_KIND_RUN
    assert finished_run["cost_usd"] == pytest.approx(1.25)
    assert finished_run["tokens"] == 5000

    usage = build_usage_observation_values(
        event=_event(
            EVENT_AGENT_USAGE_RECORDED,
            {
                "model_identifier": "gpt-5",
                "input_tokens": 1000,
                "output_tokens": 500,
                "reasoning_tokens": 200,
                "cost": "0.15",
                "purpose": "turn",
            },
            seq=4,
        ),
        project_id=PROJ_ID,
        task_id=TASK_ID,
        role_key="developer",
    )
    assert usage["kind"] == OBS_KIND_USAGE
    assert usage["model_id"] == "gpt-5"
    assert usage["tokens"] == 1700
    assert usage["cost_usd"] == pytest.approx(0.15)


def test_board_health_rules_exclude_waiting_human_and_comments() -> None:
    assert TASK_COMMENT_ADDED in NON_PROGRESS_EVENT_TYPES
    # Ночное ожидание ответа человека (8 часов) НИКОГДА не считается застреванием прогона.
    assert not is_run_stalled(
        status="waiting_human",
        last_progress_at=NOW - timedelta(hours=8),
        now=NOW,
        threshold_seconds=7200,
    )
    assert is_run_stalled(
        status="running",
        last_progress_at=NOW - timedelta(hours=3),
        now=NOW,
        threshold_seconds=7200,
    )
    assert is_task_stalled(
        status="in_progress",
        last_progress_at=NOW - timedelta(hours=25),
        now=NOW,
        threshold_seconds=86400,
    )
    assert is_imp_triage_stalled(
        status="proposed",
        created_at=NOW - timedelta(days=4),
        now=NOW,
        triage_timeout_seconds=259200,
    )
    assert not is_imp_triage_stalled(
        status="accepted",
        created_at=NOW - timedelta(days=10),
        now=NOW,
        triage_timeout_seconds=259200,
    )


def test_stationary_traffic_produces_no_cycle_time_false_positive() -> None:
    baseline = AnomalyBaseline(
        cycle_time_p90={"agent": 100.0},
        cycle_time_samples={"agent": 20},
        rework_share=None,
        rework_samples=0,
        human_wait_median=None,
        human_wait_samples=0,
        task_cost_median=None,
        task_cost_samples=0,
        failure_counts={},
        failure_total=0,
    )
    # 120s — шум +20% ниже множителя 1.5x (порог 150s): ложной находки быть не должно.
    noisy = [
        MetricSeries(
            metric_key=METRIC_CYCLE_TIME,
            dimension="agent",
            count=15,
            sum_value=1500.0,
            mean=100.0,
            p50=95.0,
            p90=120.0,
        )
    ]
    assert (
        evaluate_cycle_time(
            window_series=noisy, baseline=baseline, min_samples=10, cycle_time_factor=1.5
        )
        == []
    )

    # 180s > 150s с достаточной выборкой в ОБОИХ окнах: срабатывает с dimension='agent'.
    spike = [
        MetricSeries(
            metric_key=METRIC_CYCLE_TIME,
            dimension="agent",
            count=15,
            sum_value=2400.0,
            mean=160.0,
            p50=150.0,
            p90=180.0,
        )
    ]
    found = evaluate_cycle_time(
        window_series=spike, baseline=baseline, min_samples=10, cycle_time_factor=1.5
    )
    assert len(found) == 1
    assert found[0].kind == FINDING_KIND_CYCLE_TIME_OUTLIER
    assert found[0].dimension == "agent"
    assert found[0].threshold == pytest.approx(150.0)


def test_day1_absolute_thresholds_and_dollar_floor() -> None:
    empty = AnomalyBaseline(
        cycle_time_p90={},
        cycle_time_samples={},
        rework_share=None,
        rework_samples=0,
        human_wait_median=None,
        human_wait_samples=0,
        task_cost_median=None,
        task_cost_samples=0,
        failure_counts={},
        failure_total=0,
    )
    # Day 1 rework spike (без 28д базы).
    rework = evaluate_rework(
        window_series=[
            MetricSeries(
                metric_key=METRIC_REWORK_RATE,
                dimension="",
                count=4,
                sum_value=3.0,
                mean=0.75,
                p50=None,
                p90=None,
            )
        ],
        baseline=empty,
        min_samples=10,
        rework_delta=0.15,
        project_id=PROJ_ID,
        abs_min_samples=4,
        abs_rework_share=0.5,
    )
    assert len(rework) == 1
    assert rework[0].kind == FINDING_KIND_REWORK_SPIKE

    # Day 1 failure clusters: разные `error_code` получают разные `dimension`.
    failures = evaluate_failures(
        window_series=[
            MetricSeries(
                metric_key=METRIC_FAILURE_REASON,
                dimension="provider_timeout",
                count=3,
                sum_value=3.0,
                mean=1.0,
                p50=None,
                p90=None,
            ),
            MetricSeries(
                metric_key=METRIC_FAILURE_REASON,
                dimension="sandbox_unavailable",
                count=3,
                sum_value=3.0,
                mean=1.0,
                p50=None,
                p90=None,
            ),
        ],
        baseline=empty,
        min_samples=10,
        failure_share_threshold=0.4,
        project_id=PROJ_ID,
        abs_failure_min_count=3,
    )
    assert len(failures) == 2
    assert {f.dimension for f in failures} == {"provider_timeout", "sandbox_unavailable"}
    assert all(f.kind == FINDING_KIND_FAILURE_CLUSTER for f in failures)

    # Долларовый пол: микрозадача $0.20 не триггерит cost_overrun даже при базе $0.05.
    tiny_baseline = AnomalyBaseline(
        cycle_time_p90={},
        cycle_time_samples={},
        rework_share=None,
        rework_samples=0,
        human_wait_median=None,
        human_wait_samples=0,
        task_cost_median=0.05,
        task_cost_samples=12,
        failure_counts={},
        failure_total=0,
    )
    assert (
        evaluate_cost(
            window_task_costs={str(TASK_ID): 0.20},
            baseline=tiny_baseline,
            min_samples=10,
            cost_factor=3.0,
            min_cost_floor_usd=0.50,
        )
        == []
    )
    # Day 1 абсолютный всплеск стоимости $8.0 > $5.0.
    day1_cost = evaluate_cost(
        window_task_costs={str(TASK_ID): 8.0},
        baseline=empty,
        min_samples=10,
        cost_factor=3.0,
        min_cost_floor_usd=0.50,
        abs_task_cost_usd=5.0,
    )
    assert len(day1_cost) == 1
    assert day1_cost[0].kind == FINDING_KIND_COST_OVERRUN

    # Day 1 human wait > 4 часа.
    day1_wait = evaluate_human_wait(
        window_series=[
            MetricSeries(
                metric_key=METRIC_HUMAN_WAIT,
                dimension="question",
                count=4,
                sum_value=80000.0,
                mean=20000.0,
                p50=20000.0,
                p90=25000.0,
            )
        ],
        baseline=empty,
        min_samples=10,
        human_wait_factor=2.0,
        project_id=PROJ_ID,
        abs_min_samples=4,
        abs_human_wait_seconds=14400,
    )
    assert len(day1_wait) == 1
    assert day1_wait[0].kind == FINDING_KIND_HUMAN_WAIT_OVERRUN


def test_coo_tool_provider_and_roles_expose_all_diagnostic_tools() -> None:
    provider = CooToolProvider()
    spec_names = {spec.name for spec in provider.specs()}
    expected = {
        "imp_create",
        "coo_query_metrics",
        "coo_list_incident_samples",
        "coo_list_improvements",
        "coo_read_profile_config",
        "coo_read_workflow_plan",
    }
    assert expected <= spec_names
    assert DIAGNOSTIC_TOOL_NAMES <= TOOL_GROUPS[TOOL_GROUP_OPS]
    assert DIAGNOSTIC_TOOL_NAMES <= ROLES[ROLE_COO].tool_names
    assert DIAGNOSTIC_TOOL_NAMES <= ROLES[ROLE_OPS].tool_names
    for spec in provider.specs():
        if spec.name in DIAGNOSTIC_TOOL_NAMES:
            assert spec.read_only is True


def test_coo_conflict_error_exposes_exact_domain_code() -> None:
    for code in (
        ERROR_IMP_ALREADY_CONVERTED,
        ERROR_IMP_ALREADY_DECIDED,
        ERROR_IMP_NOT_ACCEPTED,
        ERROR_IMP_COOLDOWN_ACTIVE,
        ERROR_PROJECTION_LAGGED,
    ):
        err = CooConflictError("конфликт", coo_code=code)
        assert err.status_code == 409
        assert err.code == code
        assert err.coo_code == code


def test_converted_task_description_preserves_problem_and_proposed_change() -> None:
    imp = Improvement(
        id=uuid.uuid4(),
        workspace_id=WS_ID,
        project_id=PROJ_ID,
        title="Уменьшить таймауты провайдера",
        summary="Добавить fallback на резервную модель",
        problem="30% ходов падают с provider_timeout в ночное окно",
        category="model",
        proposed_change="Настроить цепочку [primary, fallback] в проекте",
        status="accepted",
        severity="warning",
        finding_ids=[],
        evidence={},
    )
    description = build_converted_task_description(imp)
    assert imp.summary in description
    assert imp.problem in description
    assert imp.proposed_change is not None
    assert imp.proposed_change in description
    assert "`model`" in description


def test_classify_impact_closed_loop() -> None:
    assert classify_impact(before_value=100.0, after_value=70.0, after_samples=5) == IMPACT_IMPROVED
    assert (
        classify_impact(before_value=100.0, after_value=130.0, after_samples=5) == IMPACT_REGRESSED
    )
    assert (
        classify_impact(before_value=100.0, after_value=96.0, after_samples=5) == IMPACT_NO_CHANGE
    )
    assert (
        classify_impact(before_value=100.0, after_value=50.0, after_samples=1)
        == IMPACT_INSUFFICIENT_DATA
    )


def test_thresholds_v2_defaults() -> None:
    thresholds = DetectionThresholds.from_settings()
    assert thresholds.window_days == 7
    assert thresholds.baseline_days == 28
    assert thresholds.cycle_time_factor == pytest.approx(1.5)
    assert thresholds.min_cost_floor_usd == pytest.approx(0.5)
