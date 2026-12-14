"""Единый durable DAG-движок задач: `execution.tick`, `execution.run_node`, `execution.cancel_run`.

Обрабатывает все 8 типов узлов:
- `agent` — модельный узел профиля агента (`AgentSession(kind='role')` + `AgentTurn`);
- `gate` — детерминированные проверки артефактов;
- `command_gate` — прогон команд в песочнице без LLM (с проверкой политики `shell_exec`);
- `question` и `human_approval` — безмодельные узлы ожидания (`session_id=None, turn_id=None`);
- `parallel_fanout`, `join` (`all_succeeded`/`fail_fast`) и `merge` (`git merge-tree --write-tree`).
"""

from __future__ import annotations

import asyncio
import json
import shlex
import shutil
import uuid
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.models import TURN_CANCELLED, TURN_FAILED, TURN_WAITING_HUMAN, AgentTurn
from app.agent.runtime import execute_turn
from app.agent.sessions import create_role_session
from app.agent.turns import FINAL_STATUSES as TURN_FINAL_STATUSES
from app.agent.turns import create_step_turn
from app.bootstrap import turn_wiring
from app.core.config import get_settings
from app.core.db import get_session_factory
from app.core.errors import AppError
from app.core.logging import get_logger
from app.core.redaction import redact_text
from app.observability.tracing import start_workflow_node_span
from app.office.approvals import (
    cancel_node_approvals,
    cancel_pending_approvals,
    create_approval,
)
from app.office.artifacts import create_artifact, list_task_artifacts
from app.office.contracts import (
    APPROVAL_APPROVED,
    APPROVAL_DENIED,
    APPROVAL_EXPIRED,
    APPROVAL_KIND_TASK_ACCEPTANCE,
    ARTIFACT_REPORT,
    NOTIFICATION_ACCEPTANCE_REQUESTED,
    QUESTION_ANSWERED,
    QUESTION_EXPIRED,
    TASK_FINAL_STATUSES,
    TASK_IN_PROGRESS,
)
from app.office.models import Approval, Artifact, Question, Task
from app.office.notifications import create_notifications, get_recipient_resolver
from app.office.profiles import resolve_profile
from app.office.questions import cancel_node_questions, cancel_pending_questions, create_question
from app.office.tasks import change_task_status
from app.tools.contracts import SandboxSpec
from app.tools.executor import collect_project_secrets
from app.tools.models import ProjectRepository, ProjectToolPolicy
from app.tools.sandbox.agent_client import truncate_head_tail
from app.tools.sandbox.daemon import sandbox_daemon
from app.tools.sandbox.driver import DockerSandboxDriver
from app.tools.sandbox.git import task_branch
from app.worker.models import STATUS_QUEUED, STATUS_RUNNING, Job
from app.worker.queue import AGENT_QUEUE, WORKFLOW_QUEUE, enqueue, register_handler
from app.workflow.attempts import (
    AttemptConflictError,
    active_executions,
    cancel_attempt,
    claim_attempt,
    create_attempt,
    finish_attempt,
    heartbeat_attempt,
    mark_waiting_human,
    should_retry,
)
from app.workflow.budgets import (
    BudgetExhaustedError,
    CircuitBreakerOpenError,
    IterationLimitReachedError,
)
from app.workflow.catalog import (
    GATE_CHECK_ARTIFACT_COUNT_MIN,
    GATE_CHECK_ARTIFACT_EXISTS,
    AgentNode,
    CommandGateNode,
    GateCheck,
    GateNode,
    HumanApprovalNode,
    JoinNode,
    MergeNode,
    ParallelFanoutNode,
    PlanDefinition,
    PlanNode,
    QuestionNode,
)
from app.workflow.contracts import (
    ATTEMPT_ACTIVE_STATUSES,
    ATTEMPT_CANCELLED,
    ATTEMPT_FAILED,
    ATTEMPT_FINAL_STATUSES,
    ATTEMPT_QUEUED,
    ATTEMPT_RUNNING,
    ATTEMPT_SUCCEEDED,
    ATTEMPT_WAITING_HUMAN,
    ERROR_APPROVAL_TIMEOUT,
    ERROR_BUDGET_EXHAUSTED,
    ERROR_CANCELLED,
    ERROR_CIRCUIT_BREAKER_OPEN,
    ERROR_COMMAND_GATE_FORBIDDEN,
    ERROR_ITERATION_LIMIT_REACHED,
    ERROR_NO_HANDOFF,
    ERROR_NODE_EXECUTION_ERROR,
    ERROR_QUESTION_TIMEOUT,
    ERROR_WORKER_INTERRUPTED,
    JOIN_MODE_FAIL_FAST,
    NODE_TYPE_COMMAND_GATE,
    NODE_TYPE_MERGE,
    OUTCOME_CONFLICT,
    OUTCOME_FAILURE,
    OUTCOME_HUMAN_REJECT,
    OUTCOME_REWORK,
    OUTCOME_SUCCESS,
    RUN_ACTIVE_STATUSES,
    RUN_FINAL_STATUSES,
)
from app.workflow.models import ExecutionRun, NodeExecution, WorkflowVersion
from app.workflow.runs import (
    advance_run,
    cancel_run,
    complete_run,
    fail_run,
    recompute_run_and_task_status,
)

log = get_logger(__name__)

# Канонические имена задач единого движка v2.
EXECUTION_TICK_JOB = "execution.tick"
EXECUTION_RUN_NODE_JOB = "execution.run_node"
EXECUTION_CANCEL_JOB = "execution.cancel_run"

# Обратно совместимые псевдонимы для задач, поставленных до обновления.
WORKFLOW_NODE_JOB = EXECUTION_RUN_NODE_JOB
WORKFLOW_ADVANCE_JOB = EXECUTION_TICK_JOB
WORKFLOW_CANCEL_JOB = EXECUTION_CANCEL_JOB
LEGACY_WORKFLOW_NODE_JOB = "workflow.node"
LEGACY_WORKFLOW_ADVANCE_JOB = "workflow.advance"
LEGACY_WORKFLOW_CANCEL_JOB = "workflow.cancel_run"

MAX_ADVANCE_ROUNDS = 48
COMMAND_GATE_OUTPUT_MAX_BYTES = 16_384


class WorkflowNodeError(AppError):
    """Узел плана не может быть исполнен."""

    status_code = 409
    code = "workflow_node_error"
    message = "Узел плана не исполнен"


@dataclass(frozen=True, slots=True)
class HumanDecision:
    """Решение человека по безмодельному узлу ожидания."""

    outcome: str
    status: str
    error_code: str | None = None
    output_payload: dict[str, Any] | None = None


async def execution_run_node_handler(session: AsyncSession, job: Job) -> None:
    """Исполняет узел DAG (`agent`, `command_gate`, `merge`) под lease с защитой от исключений."""

    execution_id = _uuid_field(job.payload, "execution_id") or _uuid_field(
        job.payload, "attempt_id"
    )
    if execution_id is None:
        return
    execution = await session.get(NodeExecution, execution_id)
    if execution is None:
        log.warning("workflow.execution_missing", execution_id=str(execution_id))
        return
    if execution.status != ATTEMPT_QUEUED:
        return
    run = await session.get(ExecutionRun, execution.run_id)
    if run is None or run.status not in RUN_ACTIVE_STATUSES:
        return

    owner = f"execution-node:{job.id}"
    try:
        execution = await claim_attempt(session, attempt=execution, owner=owner)
        await session.commit()
    except AttemptConflictError:
        return

    heartbeat = asyncio.create_task(_heartbeat_loop(execution_id=execution.id, owner=owner))
    unexpected_error_code: str | None = None
    try:
        with start_workflow_node_span(
            node_type=execution.node_type,
            node_key=execution.node_key,
            attempt=execution.attempt,
        ):
            if execution.node_type == NODE_TYPE_COMMAND_GATE:
                await _execute_command_gate(execution_id=execution.id)
            elif execution.node_type == NODE_TYPE_MERGE:
                await _execute_merge_node(execution_id=execution.id)
            else:
                await _execute_agent_node(execution=execution, job=job)
    except asyncio.CancelledError:
        # Внешняя отмена воркера (drain): пробрасываем наружу, не закрывая узел ложным отказом.
        raise
    except Exception as exc:
        log.exception(
            "workflow.node_handler_unhandled_error",
            execution_id=str(execution.id),
            node_key=execution.node_key,
            node_type=execution.node_type,
            error=type(exc).__name__,
        )
        unexpected_error_code = (
            exc.code if isinstance(exc, AppError) and exc.code else ERROR_NODE_EXECUTION_ERROR
        )
    finally:
        heartbeat.cancel()
        with suppress(asyncio.CancelledError):
            await heartbeat

    # Финализируем узел в свежей транзакции: даже при непредвиденной ошибке узел НЕ зависает
    # в `running`, а переходит в `failed` и немедленно ставит `execution.tick` в очередь.
    factory = get_session_factory()
    async with factory() as finalize_session:
        current = await finalize_session.get(NodeExecution, execution.id)
        current_run = await finalize_session.get(ExecutionRun, run.id)
        if current is None or current_run is None:
            return
        if unexpected_error_code is not None and current.status not in ATTEMPT_FINAL_STATUSES:
            await finish_attempt(
                finalize_session,
                attempt=current,
                status=ATTEMPT_FAILED,
                outcome=OUTCOME_FAILURE,
                error_code=unexpected_error_code,
            )
        elif current.node_type not in (NODE_TYPE_COMMAND_GATE, NODE_TYPE_MERGE):
            await finish_attempt_by_turn(finalize_session, run=current_run, attempt=current)
        await recompute_run_and_task_status(finalize_session, run=current_run)
        if current_run.status in RUN_ACTIVE_STATUSES:
            await enqueue_tick(finalize_session, run=current_run, task_id=current_run.task_id)
        await finalize_session.commit()
    await session.refresh(execution)
    await session.refresh(run)


async def _execute_agent_node(*, execution: NodeExecution, job: Job) -> None:
    """Исполняет модельный узел через `execute_turn`."""

    turn_id = execution.turn_id
    if turn_id is None:
        raise WorkflowNodeError("У модельного узла отсутствует turn_id")
    async with turn_wiring(turn_id=turn_id) as wiring:
        if wiring is None:
            await execute_turn(
                turn_id=turn_id,
                job_id=job.id,
                attempt=job.attempts,
                worker_id=job.lease_owner,
            )
        else:
            await execute_turn(
                turn_id=turn_id,
                job_id=job.id,
                attempt=job.attempts,
                worker_id=job.lease_owner,
                registry=wiring.registry,
                executor_factory=wiring.executor_factory,
                system_prompt=wiring.system_prompt,
            )


async def _execute_command_gate(*, execution_id: uuid.UUID) -> None:
    """Выполняет команды `command_gate` в песочнице без LLM и сохраняет артефакт при сбое."""

    factory = get_session_factory()
    async with factory() as read_session:
        execution = await read_session.get(NodeExecution, execution_id)
        if execution is None:
            return
        run = await read_session.get(ExecutionRun, execution.run_id)
        if run is None:
            return
        version = await read_session.get(
            WorkflowVersion, execution.plan_version_id or run.version_id
        )
        if version is None:
            return
        definition = PlanDefinition.model_validate(version.definition)
        node = definition.node(execution.node_key)
        if not isinstance(node, CommandGateNode):
            raise WorkflowNodeError("Узел не является command_gate")

        shell_mode = (
            await read_session.execute(
                select(ProjectToolPolicy.mode).where(
                    ProjectToolPolicy.project_id == run.project_id,
                    ProjectToolPolicy.tool_name == "shell_exec",
                )
            )
        ).scalar_one_or_none()
        if shell_mode == "disabled":
            await finish_attempt(
                read_session,
                attempt=execution,
                status=ATTEMPT_FAILED,
                outcome=OUTCOME_FAILURE,
                error_code=ERROR_COMMAND_GATE_FORBIDDEN,
            )
            await read_session.commit()
            return

        task = await read_session.get(Task, run.task_id)
        branch = (
            execution.git_branch or (task.git_branch if task else None) or task_branch(run.task_id)
        )
        secrets = await collect_project_secrets(
            read_session, workspace_id=run.workspace_id, project_id=run.project_id
        )
        commands = list(node.commands)
        timeout_seconds = int(node.timeout_seconds)
        cwd = node.cwd
        fail_outcome = node.fail_outcome
        workspace_id = run.workspace_id
        project_id = run.project_id
        task_id = run.task_id

    # Фаза 2 (вне транзакции БД): прогон команд в песочнице на ветке задачи.
    exit_code, combined_output = await _run_commands_in_sandbox(
        project_id=project_id,
        execution_id=execution_id,
        branch=branch,
        commands=commands,
        timeout_seconds=timeout_seconds,
        cwd=cwd,
    )
    redacted_output = redact_text(combined_output, secrets=secrets)
    truncated_output, _was_truncated, _omitted = truncate_head_tail(
        redacted_output.encode("utf-8"), COMMAND_GATE_OUTPUT_MAX_BYTES
    )

    # Фаза 3: фиксация итога узла и создание артефакта при ненулевом коде возврата.
    async with factory() as write_session:
        execution = await write_session.get(NodeExecution, execution_id)
        task = await write_session.get(Task, task_id)
        if execution is None:
            return
        if exit_code == 0:
            await finish_attempt(
                write_session,
                attempt=execution,
                status=ATTEMPT_SUCCEEDED,
                outcome=OUTCOME_SUCCESS,
                output_payload={
                    "commands": commands,
                    "exit_code": 0,
                    "output": truncated_output,
                },
            )
        else:
            artifact_id: str | None = None
            if task is not None:
                artifact = await create_artifact(
                    write_session,
                    workspace_id=workspace_id,
                    task=task,
                    node_execution_id=execution.id,
                    kind=ARTIFACT_REPORT,
                    title=f"Command gate `{execution.node_key}` failed (exit {exit_code})",
                    content=truncated_output or f"Команда завершилась с кодом {exit_code}",
                    metadata={
                        "node_key": execution.node_key,
                        "exit_code": exit_code,
                        "commands": commands,
                    },
                )
                artifact_id = str(artifact.id)
            await finish_attempt(
                write_session,
                attempt=execution,
                status=ATTEMPT_FAILED,
                outcome=fail_outcome,
                error_code=f"command_gate_exit_{exit_code}",
                output_payload={
                    "commands": commands,
                    "exit_code": exit_code,
                    "artifact_id": artifact_id,
                    "output": truncated_output,
                },
            )
        await write_session.commit()


async def _run_commands_in_sandbox(
    *,
    project_id: uuid.UUID,
    execution_id: uuid.UUID,
    branch: str,
    commands: list[str],
    timeout_seconds: int,
    cwd: str | None,
) -> tuple[int, str]:
    """Запускает команды `command_gate` в изолированной песочнице на ветке задачи."""

    settings = get_settings()
    root, workspace_dir, mirror_dir, mirror_exists = await asyncio.to_thread(
        _prepare_command_gate_dirs_sync, settings.sandbox_root, project_id, execution_id
    )
    _ = root
    driver = DockerSandboxDriver(
        output_max_bytes=settings.sandbox_output_max_bytes,
        sandbox_root=settings.sandbox_root,
        host_root=settings.sandbox_host_root,
        daemon=sandbox_daemon(settings),
    )
    if mirror_exists:
        await _checkout_mirror_branch(mirror_dir, workspace_dir, branch)

    user_spec = (
        f"{settings.sandbox_uid}:{settings.sandbox_gid}"
        if settings.sandbox_uid is not None and settings.sandbox_gid is not None
        else "1000:1000"
    )
    spec = SandboxSpec(
        image=settings.sandbox_image,
        workspace_path=str(workspace_dir),
        memory=settings.sandbox_memory,
        cpus=settings.sandbox_cpus,
        pids_limit=settings.sandbox_pids_limit,
        user=user_spec,
        timeout_seconds=float(timeout_seconds),
        network="none",
        run_id=execution_id,
        nofile_limit=settings.sandbox_nofile_limit,
        tmpfs_size_mb=settings.sandbox_tmpfs_size_mb,
        disk_quota_mb=settings.sandbox_disk_quota_mb,
        mount_mode="bind",
    )
    container_name: str | None = None
    outputs: list[str] = []
    try:
        container_name = await driver.start(spec)
        for cmd in commands:
            wrapped = f"cd {shlex.quote(cwd)} && {cmd}" if cwd else cmd
            res = await driver.exec(
                container_name,
                wrapped,
                timeout_seconds=float(timeout_seconds),
            )
            chunk = (res.stdout or "") + (("\n" + res.stderr) if res.stderr else "")
            outputs.append(f"$ {cmd}\n{chunk.strip()}")
            if res.exit_code != 0:
                return int(res.exit_code), "\n\n".join(outputs)
        return 0, "\n\n".join(outputs)
    finally:
        if container_name is not None:
            with suppress(Exception):
                await driver.stop(container_name)
        with suppress(Exception):
            await asyncio.to_thread(_cleanup_dir_sync, workspace_dir)


def _prepare_command_gate_dirs_sync(
    sandbox_root: str, project_id: uuid.UUID, execution_id: uuid.UUID
) -> tuple[Path, Path, Path, bool]:
    root = Path(sandbox_root).resolve()
    workspace_dir = root / "command_gates" / str(execution_id)
    workspace_dir.mkdir(parents=True, exist_ok=True)
    mirror_dir = root / "mirrors" / f"{project_id}.git"
    return root, workspace_dir, mirror_dir, mirror_dir.is_dir()


def _resolve_mirror_path_sync(sandbox_root: str, project_id: uuid.UUID) -> tuple[Path, bool]:
    mirror_dir = Path(sandbox_root).resolve() / "mirrors" / f"{project_id}.git"
    return mirror_dir, mirror_dir.is_dir()


async def _run_git_exec(
    mirror_dir: Path, *args: str, timeout_seconds: float = 30.0
) -> tuple[int, str, str]:
    git_bin = shutil.which("git") or "/usr/bin/git"
    proc = await asyncio.create_subprocess_exec(
        git_bin,
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "user.name=berry",
        "-c",
        "user.email=berry@local",
        "--git-dir",
        str(mirror_dir),
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    async with asyncio.timeout(timeout_seconds):
        stdout_b, stderr_b = await proc.communicate()
    return (
        int(proc.returncode or 0),
        stdout_b.decode("utf-8", errors="replace"),
        stderr_b.decode("utf-8", errors="replace"),
    )


async def _checkout_mirror_branch(mirror_dir: Path, workspace_dir: Path, branch: str) -> None:
    """Распаковывает ветку из bare-зеркала в рабочую директорию `command_gate`."""

    for ref in (branch, "HEAD"):
        code, _out, _err = await _run_git_exec(
            mirror_dir, "--work-tree", str(workspace_dir), "checkout", "-f", ref
        )
        if code == 0:
            return


def _cleanup_dir_sync(path: Path) -> None:
    shutil.rmtree(path, ignore_errors=True)


async def _execute_merge_node(*, execution_id: uuid.UUID) -> None:
    """Выполняет слияние веток через `git merge-tree --write-tree` (исходы `success`/`conflict`)."""

    factory = get_session_factory()
    async with factory() as read_session:
        execution = await read_session.get(NodeExecution, execution_id)
        if execution is None:
            return
        run = await read_session.get(ExecutionRun, execution.run_id)
        if run is None:
            return
        task = await read_session.get(Task, run.task_id)
        repo = (
            await read_session.execute(
                select(ProjectRepository).where(ProjectRepository.project_id == run.project_id)
            )
        ).scalar_one_or_none()
        payload = dict(execution.input_payload or {})
        raw_branches = payload.get("branch_refs") or []
        branch_refs: list[dict[str, Any]] = [
            item for item in raw_branches if isinstance(item, dict) and item.get("ref")
        ]
        target_branch = (task.git_branch if task and task.git_branch else None) or task_branch(
            run.task_id
        )
        project_id = run.project_id
        task_id = run.task_id

    settings = get_settings()
    mirror_dir, mirror_exists = await asyncio.to_thread(
        _resolve_mirror_path_sync, settings.sandbox_root, project_id
    )
    has_mirror = repo is not None and mirror_exists

    merged_sha: str | None = None
    conflicting_files: list[str] = []

    if has_mirror and len(branch_refs) >= 2:
        merged_sha, conflicting_files = await _git_merge_tree_branches(
            mirror_dir,
            target_branch,
            [str(item["ref"]) for item in branch_refs],
        )

    async with factory() as write_session:
        execution = await write_session.get(NodeExecution, execution_id)
        if execution is None:
            return
        if conflicting_files:
            await finish_attempt(
                write_session,
                attempt=execution,
                status=ATTEMPT_FAILED,
                outcome=OUTCOME_CONFLICT,
                error_code="merge_conflict",
                output_payload={
                    "conflicting_files": conflicting_files,
                    "branches": branch_refs,
                },
            )
        else:
            if merged_sha is not None:
                task_row = await write_session.get(Task, task_id)
                if task_row is not None:
                    task_row.git_branch = target_branch
                    task_row.head_commit_sha = merged_sha
            await finish_attempt(
                write_session,
                attempt=execution,
                status=ATTEMPT_SUCCEEDED,
                outcome=OUTCOME_SUCCESS,
                head_commit_sha=merged_sha,
                output_payload={
                    "merged_commit": merged_sha,
                    "target_branch": target_branch,
                    "branches": branch_refs,
                },
            )
        await write_session.commit()


async def _git_merge_tree_branches(
    mirror_dir: Path, target_branch: str, refs: list[str]
) -> tuple[str | None, list[str]]:
    """Сливает список веток/коммитов через `git merge-tree --write-tree` без рабочей копии."""

    current_head = refs[0]
    for other in refs[1:]:
        rc, stdout, stderr = await _run_git_exec(
            mirror_dir, "merge-tree", "--write-tree", "--name-only", current_head, other
        )
        if rc != 0:
            lines = [line.strip() for line in stdout.splitlines() if line.strip()]
            # Первая строка — tree OID, далее пути конфликтующих файлов до секции `CONFLICT`.
            files: list[str] = []
            for line in lines[1:]:
                if line.startswith("CONFLICT ") or line.startswith("Auto-merging "):
                    continue
                if line not in files:
                    files.append(line)
            if not files:
                # Fallback: разбираем строки `CONFLICT (...): Merge conflict in <file>`
                for line in (stdout + "\n" + stderr).splitlines():
                    if " in " in line and "CONFLICT" in line:
                        files.append(line.rsplit(" in ", 1)[-1].strip())
            return None, files or ["<unknown_conflict>"]
        tree_oid = stdout.splitlines()[0].strip()
        commit_rc, commit_out, _commit_err = await _run_git_exec(
            mirror_dir,
            "commit-tree",
            tree_oid,
            "-p",
            current_head,
            "-p",
            other,
            "-m",
            f"Merge {other} into {target_branch}",
        )
        if commit_rc != 0:
            return None, ["<commit_tree_failed>"]
        current_head = commit_out.strip()

    await _run_git_exec(mirror_dir, "update-ref", f"refs/heads/{target_branch}", current_head)
    return current_head, []


async def execution_tick_handler(session: AsyncSession, job: Job) -> None:
    """Главный цикл DAG (`execution.tick`): идемпотентное продвижение под блокировкой."""

    run_id = _uuid_field(job.payload, "run_id")
    if run_id is None:
        return
    run = await session.get(ExecutionRun, run_id)
    if run is None:
        return
    task_id = job.payload.get("task_id")
    if task_id is not None and str(task_id) != str(run.task_id):
        return
    if run.status not in RUN_ACTIVE_STATUSES:
        return

    await _lock_run(session, run=run)
    for _ in range(MAX_ADVANCE_ROUNDS):
        current = await session.get(ExecutionRun, run_id, populate_existing=True)
        if current is None or current.status not in RUN_ACTIVE_STATUSES:
            return
        if not await _tick_once(session, run=current):
            await recompute_run_and_task_status(session, run=current)
            return


async def execution_cancel_handler(session: AsyncSession, job: Job) -> None:
    """Отменяет `ExecutionRun` и все его активные узлы по сигналу офиса."""

    run_id = _uuid_field(job.payload, "run_id")
    if run_id is None:
        return
    run = await session.get(ExecutionRun, run_id)
    if run is None or run.status in RUN_FINAL_STATUSES:
        return
    task_id = job.payload.get("task_id")
    if task_id is not None and str(task_id) != str(run.task_id):
        return
    await cancel_run(session, workspace_id=run.workspace_id, run=run)


async def enqueue_node(session: AsyncSession, *, attempt: NodeExecution) -> Job:
    """Ставит узел в исполнение (`execution.run_node` очереди `agent`)."""

    return await enqueue(
        session,
        type=EXECUTION_RUN_NODE_JOB,
        payload={"execution_id": str(attempt.id), "attempt_id": str(attempt.id)},
        queue=AGENT_QUEUE,
        max_attempts=1,
    )


async def enqueue_tick(session: AsyncSession, *, run: ExecutionRun, task_id: uuid.UUID) -> Job:
    """Ставит тик оркестратора `execution.tick` в очередь `workflow`."""

    return await enqueue(
        session,
        type=EXECUTION_TICK_JOB,
        payload={"run_id": str(run.id), "task_id": str(task_id)},
        queue=WORKFLOW_QUEUE,
        max_attempts=3,
    )


# Псевдоним для обратной совместимости импортов.
enqueue_advance = enqueue_tick
workflow_node_handler = execution_run_node_handler
workflow_advance_handler = execution_tick_handler
workflow_cancel_handler = execution_cancel_handler


async def _tick_once(session: AsyncSession, *, run: ExecutionRun) -> bool:
    """Один детерминированный тик DAG. True — состояние сдвинулось и нужен ещё раунд."""

    all_execs = list(
        (
            await session.execute(
                select(NodeExecution)
                .where(NodeExecution.run_id == run.id)
                .order_by(NodeExecution.created_at, NodeExecution.id)
            )
        )
        .scalars()
        .all()
    )

    if not all_execs:
        started = await start_run_attempt(session, run=run)
        if started is None:
            return False
        await _dispatch_execution(session, run=run, execution=started)
        return True

    progressed = False
    version = await session.get(WorkflowVersion, run.version_id)
    if version is None:
        return False
    definition = PlanDefinition.model_validate(version.definition)

    # Шаг 1: синхронизация активных узлов (`queued`, `running`, `waiting_human`).
    for item in all_execs:
        if item.status == ATTEMPT_QUEUED:
            dispatched = await _ensure_dispatched(session, run=run, execution=item)
            if dispatched:
                progressed = True
        elif item.status == ATTEMPT_WAITING_HUMAN:
            if item.turn_id is not None:
                # Модельный узел в durable waiting_human: проверяем статус хода.
                turn = await session.get(AgentTurn, item.turn_id, populate_existing=True)
                if turn is not None and turn.status in TURN_FINAL_STATUSES:
                    await finish_attempt_by_turn(session, run=run, attempt=item)
                    progressed = True
                elif turn is not None and turn.status == "running":
                    item.status = ATTEMPT_RUNNING
                    await session.flush()
                    progressed = True
            else:
                decision = await _human_decision(session, run=run, execution=item)
                if decision is not None:
                    await finish_attempt(
                        session,
                        attempt=item,
                        status=decision.status,
                        outcome=decision.outcome,
                        error_code=decision.error_code,
                        output_payload=decision.output_payload,
                    )
                    if decision.outcome == OUTCOME_HUMAN_REJECT:
                        await _return_task_to_work(session, run=run)
                    progressed = True
        elif item.status == ATTEMPT_RUNNING and item.turn_id is not None:
            turn = await session.get(AgentTurn, item.turn_id, populate_existing=True)
            if turn is not None and turn.status == TURN_WAITING_HUMAN:
                await mark_waiting_human(session, attempt=item)
                progressed = True
            elif turn is not None and turn.status in TURN_FINAL_STATUSES:
                await finish_attempt_by_turn(session, run=run, attempt=item)
                progressed = True

    if progressed:
        return True

    # Шаг 2: обработка завершённых немаршрутизированных узлов (frontier).
    consumed_parents = {item.parent_execution_id for item in all_execs if item.parent_execution_id}
    completed_join_groups = {
        (item.node_key, item.fanout_group_id)
        for item in all_execs
        if item.node_type == "join" and item.fanout_group_id is not None
    }

    frontier = [
        item
        for item in all_execs
        if item.status in (ATTEMPT_SUCCEEDED, ATTEMPT_FAILED) and item.id not in consumed_parents
    ]

    for item in frontier:
        node = await _node_of(session, run=run, execution=item)
        if node is None:
            continue

        # 2a. Если это завершённый `parallel_fanout`, порождаем ветки.
        if isinstance(node, ParallelFanoutNode) and item.outcome == OUTCOME_SUCCESS:
            created_branches = await _spawn_fanout_branches(
                session, run=run, fanout_exec=item, node=node, definition=definition
            )
            if created_branches:
                return True
            return False

        # 2b. Транзиентный ретрай внутри текущего визита (`retry_seq < max_retries`).
        if item.status == ATTEMPT_FAILED and should_retry(
            attempt=item, node=node, error_code=item.error_code
        ):
            retry = await _create_retry(session, run=run, node=node, attempt=item)
            if retry is None:
                return False
            await _dispatch_execution(session, run=run, execution=retry)
            return True

        outcome = item.outcome or OUTCOME_FAILURE
        edge = definition.edge_for(item.node_key, outcome)

        # 2c. Ветка `fanout_group_id` — проверяем переход к `join` (и `fail_fast`).
        if item.fanout_group_id is not None:
            join_node = _find_join_for_branch(
                definition=definition,
                branch_node_key=item.node_key,
                edge_target=edge.to_key if edge else None,
            )
            if join_node is not None:
                if (join_node.key, item.fanout_group_id) in completed_join_groups:
                    continue
                handled = await _evaluate_join(
                    session,
                    run=run,
                    join_node=join_node,
                    fanout_group_id=item.fanout_group_id,
                    trigger_exec=item,
                    definition=definition,
                    all_execs=all_execs,
                )
                if handled:
                    return True
                continue

        # 2d. Терминальный узел с исходом `success` без исходящего ребра `success`.
        if edge is None and outcome == OUTCOME_SUCCESS:
            still_active = await active_executions(session, run=run)
            if not still_active:
                await complete_run(session, run=run)
                return False
            continue

        # 2e. Обычный переход по ребру графа (или `fail_run` при отсутствии ребра).
        next_exec = await advance_run(session, run=run, attempt=item, outcome=outcome)
        if next_exec is None:
            return False
        await _dispatch_execution(session, run=run, execution=next_exec)
        return True

    return False


def _find_join_for_branch(
    *, definition: PlanDefinition, branch_node_key: str, edge_target: str | None
) -> JoinNode | None:
    """Находит узел `join`, принимающий данную ветку `parallel_fanout`."""

    if edge_target is not None:
        target = definition.node(edge_target)
        if isinstance(target, JoinNode):
            return target
    # Даже при `failure`/`rework` без явного ребра ветки, проверяем `success`-ребро в `join`
    # для корректной агрегации `all_succeeded`/`fail_fast`!
    for edge in definition.edges:
        if edge.from_key == branch_node_key:
            target = definition.node(edge.to_key)
            if isinstance(target, JoinNode):
                return target
    return None


async def _spawn_fanout_branches(
    session: AsyncSession,
    *,
    run: ExecutionRun,
    fanout_exec: NodeExecution,
    node: ParallelFanoutNode,
    definition: PlanDefinition,
) -> list[NodeExecution]:
    """Порождает параллельные ветки с общим `fanout_group_id` и изолированными git-ветками."""

    group_id = uuid.uuid4()
    created: list[NodeExecution] = []
    base_branch = task_branch(run.task_id)
    for branch_key in node.branches:
        branch_node = definition.node(branch_key)
        if branch_node is None:
            continue
        isolated_branch = f"{base_branch}/branch-{branch_key}-{group_id.hex[:8]}"
        try:
            branch_exec = await create_attempt(
                session,
                run=run,
                node=branch_node,
                input_payload=dict(fanout_exec.input_payload or {}),
                fanout_group_id=group_id,
                parent_execution_id=fanout_exec.id,
                from_role=fanout_exec.from_role,
                git_branch=isolated_branch,
            )
        except IterationLimitReachedError:
            await fail_run(session, run=run, error_code=ERROR_ITERATION_LIMIT_REACHED)
            return []
        except CircuitBreakerOpenError:
            await fail_run(session, run=run, error_code=ERROR_CIRCUIT_BREAKER_OPEN)
            return []
        except BudgetExhaustedError:
            await fail_run(session, run=run, error_code=ERROR_BUDGET_EXHAUSTED)
            return []
        await _dispatch_execution(session, run=run, execution=branch_exec)
        created.append(branch_exec)
    return created


async def _evaluate_join(
    session: AsyncSession,
    *,
    run: ExecutionRun,
    join_node: JoinNode,
    fanout_group_id: uuid.UUID,
    trigger_exec: NodeExecution,
    definition: PlanDefinition,
    all_execs: Sequence[NodeExecution],
) -> bool:
    """Агрегирует ветки одного `fanout_group_id` (приоритет `failure > rework > success`).

    В режиме `fail_fast` немедленно отменяет все соседние активные ветки, их ходы,
    песочницы, вопросы и подтверждения, как только любая ветка завершилась отказом.
    """

    group_execs = [item for item in all_execs if item.fanout_group_id == fanout_group_id]
    # Берём последнее исполнение каждого `node_key` в этой группе (учитывая ретраи).
    latest_by_node: dict[str, NodeExecution] = {}
    for item in group_execs:
        prev = latest_by_node.get(item.node_key)
        if prev is None or (item.visit_seq, item.retry_seq) >= (prev.visit_seq, prev.retry_seq):
            latest_by_node[item.node_key] = item

    # Определяем ожидаемые ветки для данного `join`.
    expected_keys: set[str] = set()
    if join_node.fanout_key:
        fanout = definition.node(join_node.fanout_key)
        if isinstance(fanout, ParallelFanoutNode):
            expected_keys.update(fanout.branches)
    if not expected_keys:
        expected_keys.update(
            edge.from_key for edge in definition.edges if edge.to_key == join_node.key
        )
    if not expected_keys:
        expected_keys.update(latest_by_node.keys())

    # Проверяем, есть ли среди веток окончательный отказ (ретраи исчерпаны).
    branch_states = [latest_by_node.get(key) for key in sorted(expected_keys)]
    has_final_failure = any(
        item is not None and (item.status == ATTEMPT_FAILED or item.outcome == OUTCOME_FAILURE)
        for item in branch_states
    )

    # Режим `fail_fast`: немедленно отменяем соседние активные ветки этой группы!
    if join_node.mode == JOIN_MODE_FAIL_FAST and has_final_failure:
        for sibling in group_execs:
            if sibling.status in ATTEMPT_ACTIVE_STATUSES:
                await cancel_attempt(session, attempt=sibling, error_code="fail_fast_cancelled")
                if sibling.turn_id is not None:
                    await cancel_pending_questions(session, turn_id=sibling.turn_id)
                    await cancel_pending_approvals(
                        session, workspace_id=run.workspace_id, turn_id=sibling.turn_id
                    )
                await cancel_node_questions(session, node_execution_id=sibling.id)
                await cancel_node_approvals(
                    session, workspace_id=run.workspace_id, node_execution_id=sibling.id
                )
        return await _finish_join_node(
            session,
            run=run,
            join_node=join_node,
            fanout_group_id=fanout_group_id,
            trigger_exec=trigger_exec,
            branch_execs=[item for item in branch_states if item is not None],
            aggregate_outcome=OUTCOME_FAILURE,
            aggregate_status=ATTEMPT_FAILED,
        )

    # Ждём завершения всех веток текущей `fanout_group_id`.
    if any(item is None or item.status not in ATTEMPT_FINAL_STATUSES for item in branch_states):
        return False

    completed_branches = [item for item in branch_states if item is not None]
    # Приоритет агрегации: failure > rework > success.
    outcomes = {item.outcome or OUTCOME_FAILURE for item in completed_branches}
    if (
        any(item.status == ATTEMPT_FAILED for item in completed_branches)
        or OUTCOME_FAILURE in outcomes
    ):
        agg_outcome = OUTCOME_FAILURE
        agg_status = ATTEMPT_FAILED
    elif OUTCOME_REWORK in outcomes or OUTCOME_HUMAN_REJECT in outcomes:
        agg_outcome = OUTCOME_REWORK
        agg_status = ATTEMPT_SUCCEEDED
    else:
        agg_outcome = OUTCOME_SUCCESS
        agg_status = ATTEMPT_SUCCEEDED

    return await _finish_join_node(
        session,
        run=run,
        join_node=join_node,
        fanout_group_id=fanout_group_id,
        trigger_exec=trigger_exec,
        branch_execs=completed_branches,
        aggregate_outcome=agg_outcome,
        aggregate_status=agg_status,
    )


async def _finish_join_node(
    session: AsyncSession,
    *,
    run: ExecutionRun,
    join_node: JoinNode,
    fanout_group_id: uuid.UUID,
    trigger_exec: NodeExecution,
    branch_execs: Sequence[NodeExecution],
    aggregate_outcome: str,
    aggregate_status: str,
) -> bool:
    """Создаёт и сразу завершает узел `join` с объединённым payload и ссылками на ветки."""

    branches_payload: dict[str, Any] = {}
    branch_refs: list[dict[str, Any]] = []
    for item in branch_execs:
        branches_payload[item.node_key] = {
            "status": item.status,
            "outcome": item.outcome,
            "output": item.output_payload,
            "git_branch": item.git_branch,
            "head_commit_sha": item.head_commit_sha,
        }
        ref = item.head_commit_sha or item.git_branch
        if ref:
            branch_refs.append({"node_key": item.node_key, "ref": ref})

    try:
        join_exec = await create_attempt(
            session,
            run=run,
            node=join_node,
            input_payload={"branches": branches_payload, "branch_refs": branch_refs},
            fanout_group_id=fanout_group_id,
            parent_execution_id=trigger_exec.id,
            check_breaker=False,
        )
    except IterationLimitReachedError:
        await fail_run(session, run=run, error_code=ERROR_ITERATION_LIMIT_REACHED)
        return True
    except BudgetExhaustedError:
        await fail_run(session, run=run, error_code=ERROR_BUDGET_EXHAUSTED)
        return True

    await finish_attempt(
        session,
        attempt=join_exec,
        status=aggregate_status,
        outcome=aggregate_outcome,
        output_payload={"branches": branches_payload, "branch_refs": branch_refs},
    )
    return True


async def _ensure_dispatched(
    session: AsyncSession, *, run: ExecutionRun, execution: NodeExecution
) -> bool:
    """Подготавливает узел в `queued`, если он ещё не был отправлен в работу."""

    node = await _node_of(session, run=run, execution=execution)
    if node is None:
        return False
    if isinstance(node, AgentNode) and execution.turn_id is not None:
        # Модельный узел уже подготовлен; проверяем наличие задачи `execution.run_node`.
        if not await _has_pending_node_job(session, execution_id=execution.id):
            await enqueue_node(session, attempt=execution)
            return True
        return False
    if isinstance(node, (CommandGateNode, MergeNode)):
        if await _has_pending_node_job(session, execution_id=execution.id):
            return False
        await enqueue_node(session, attempt=execution)
        return True
    return await _dispatch_execution(session, run=run, execution=execution)


async def _dispatch_execution(
    session: AsyncSession, *, run: ExecutionRun, execution: NodeExecution
) -> bool:
    """Запускает узел по типу (`agent`, `gate`, `command_gate`, `question`, `human_approval`...)."""

    if execution.status in ATTEMPT_FINAL_STATUSES:
        return False
    node = await _node_of(session, run=run, execution=execution)
    if node is None:
        return False

    if isinstance(node, AgentNode):
        await _prepare_agent_execution(session, run=run, execution=execution, node=node)
        await enqueue_node(session, attempt=execution)
        return False
    if isinstance(node, GateNode):
        await _run_gate(session, run=run, execution=execution, node=node)
        return True
    if isinstance(node, CommandGateNode):
        await enqueue_node(session, attempt=execution)
        return False
    if isinstance(node, MergeNode):
        await enqueue_node(session, attempt=execution)
        return False
    if isinstance(node, ParallelFanoutNode):
        await finish_attempt(
            session,
            attempt=execution,
            status=ATTEMPT_SUCCEEDED,
            outcome=OUTCOME_SUCCESS,
            output_payload=dict(execution.input_payload or {}),
        )
        return True
    if isinstance(node, QuestionNode):
        await _run_question(session, run=run, execution=execution, node=node)
        return False
    if isinstance(node, HumanApprovalNode):
        await _run_human_approval(session, run=run, execution=execution, node=node)
        return False
    raise WorkflowNodeError(f"Неизвестный тип узла: {node.type}")


async def _prepare_agent_execution(
    session: AsyncSession,
    *,
    run: ExecutionRun,
    execution: NodeExecution,
    node: AgentNode,
) -> None:
    """Создаёт `AgentSession(kind='role', node_execution_id=...)` и `AgentTurn` без `TaskStep`."""

    if execution.turn_id is not None:
        return
    task = await session.get(Task, run.task_id)
    if task is None:
        raise WorkflowNodeError("Задача прогона не найдена")
    profile = await resolve_profile(
        session,
        workspace_id=run.workspace_id,
        project_id=run.project_id,
        role_key=node.role,
    )
    title = f"{profile.name if profile is not None else node.role}: узел {execution.node_key}"
    agent_session = await create_role_session(
        session,
        workspace_id=run.workspace_id,
        project_id=run.project_id,
        role_key=node.role,
        task_id=task.id,
        node_execution_id=execution.id,
        title=title,
    )
    content = (
        f"Узел плана `{execution.node_key}` "
        f"(визит {execution.visit_seq}, ретрай {execution.retry_seq}).\n"
        f"Профиль узла: {node.role}.\n"
        "Заверши работу вызовом `handoff` с допустимым исходом из контекста графа."
    )
    turn = await create_step_turn(session, agent_session=agent_session, content=content)
    execution.session_id = agent_session.id
    execution.turn_id = turn.id
    await session.flush()


async def _run_gate(
    session: AsyncSession, *, run: ExecutionRun, execution: NodeExecution, node: GateNode
) -> None:
    artifacts = await list_task_artifacts(
        session, workspace_id=run.workspace_id, task_id=run.task_id
    )
    failed = [check for check in node.checks if not _gate_check_passed(check, artifacts)]
    if failed:
        await finish_attempt(
            session, attempt=execution, status=ATTEMPT_FAILED, outcome=OUTCOME_FAILURE
        )
        return
    await finish_attempt(
        session, attempt=execution, status=ATTEMPT_SUCCEEDED, outcome=OUTCOME_SUCCESS
    )


def _gate_check_passed(check: GateCheck, artifacts: Sequence[Artifact]) -> bool:
    selected = [
        item
        for item in artifacts
        if check.artifact_kind is None or item.kind == check.artifact_kind
    ]
    if check.kind == GATE_CHECK_ARTIFACT_EXISTS:
        return bool(selected)
    if check.kind == GATE_CHECK_ARTIFACT_COUNT_MIN:
        return len(selected) >= int(check.min_count)
    return False


async def _run_question(
    session: AsyncSession,
    *,
    run: ExecutionRun,
    execution: NodeExecution,
    node: QuestionNode,
) -> None:
    """Безмодельный узел `question`: `session_id=None`, `turn_id=None` и `node_execution_id`."""

    task = await session.get(Task, run.task_id)
    if task is None:
        raise WorkflowNodeError("Задача прогона не найдена")
    await create_question(
        session,
        workspace_id=run.workspace_id,
        task=task,
        step=None,
        node_execution_id=execution.id,
        session_id=None,
        turn_id=None,
        question=node.question,
        context=node.context,
    )
    await mark_waiting_human(session, attempt=execution)
    await recompute_run_and_task_status(session, run=run)


async def _run_human_approval(
    session: AsyncSession,
    *,
    run: ExecutionRun,
    execution: NodeExecution,
    node: HumanApprovalNode,
) -> None:
    """Безмодельный узел `human_approval`: `session_id=None`, `turn_id=None`."""

    task = await session.get(Task, run.task_id)
    if task is None:
        raise WorkflowNodeError("Задача прогона не найдена")
    summary = node.summary or await _acceptance_summary(
        session, run=run, execution=execution, task=task
    )
    approval = await create_approval(
        session,
        workspace_id=run.workspace_id,
        session_id=None,
        turn_id=None,
        kind=APPROVAL_KIND_TASK_ACCEPTANCE,
        task_id=task.id,
        execution_run_id=run.id,
        node_execution_id=execution.id,
        summary=summary,
    )
    await mark_waiting_human(session, attempt=execution)
    await recompute_run_and_task_status(session, run=run)
    await _notify_deciders(
        session, workspace_id=run.workspace_id, task=task, approval_id=approval.id
    )


async def _acceptance_summary(
    session: AsyncSession, *, run: ExecutionRun, execution: NodeExecution, task: Task
) -> str:
    parts: list[str] = []
    if execution.input_payload:
        parts.append(
            "Вход узла: " + json.dumps(execution.input_payload, ensure_ascii=False, default=str)
        )
    artifacts = await list_task_artifacts(session, workspace_id=run.workspace_id, task_id=task.id)
    if artifacts:
        parts.append(
            "Артефакты задачи: " + ", ".join(f"{item.kind}: {item.title}" for item in artifacts)
        )
    if not parts:
        return "Результат без описания: вход узла пуст, артефактов задачи нет."
    return "\n".join(parts)


async def _notify_deciders(
    session: AsyncSession, *, workspace_id: uuid.UUID, task: Task, approval_id: uuid.UUID
) -> None:
    if get_recipient_resolver() is None:
        log.warning(
            "workflow.notification_resolver_missing",
            kind=NOTIFICATION_ACCEPTANCE_REQUESTED,
            task_id=str(task.id),
            approval_id=str(approval_id),
            workspace_id=str(workspace_id),
        )
        return
    await create_notifications(
        session,
        workspace_id=workspace_id,
        project_id=task.project_id,
        kind=NOTIFICATION_ACCEPTANCE_REQUESTED,
        task_id=task.id,
        approval_id=approval_id,
    )


async def _human_decision(
    session: AsyncSession, *, run: ExecutionRun, execution: NodeExecution
) -> HumanDecision | None:
    """Решение человека по безмодельному узлу `question`/`human_approval` (с `comment`)."""

    node = await _node_of(session, run=run, execution=execution)
    if isinstance(node, QuestionNode):
        question = (
            await session.execute(
                select(Question)
                .where(Question.node_execution_id == execution.id)
                .order_by(Question.asked_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if question is None:
            return None
        if question.status == QUESTION_ANSWERED:
            return HumanDecision(
                outcome=OUTCOME_SUCCESS,
                status=ATTEMPT_SUCCEEDED,
                output_payload={"answer": question.answer or ""},
            )
        if question.status == QUESTION_EXPIRED:
            return HumanDecision(
                outcome=OUTCOME_FAILURE,
                status=ATTEMPT_FAILED,
                error_code=ERROR_QUESTION_TIMEOUT,
            )
        return None

    approval = (
        await session.execute(
            select(Approval)
            .where(
                Approval.node_execution_id == execution.id,
                Approval.kind == APPROVAL_KIND_TASK_ACCEPTANCE,
            )
            .order_by(Approval.requested_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if approval is None:
        return None
    if approval.status == APPROVAL_APPROVED:
        return HumanDecision(
            outcome=OUTCOME_SUCCESS,
            status=ATTEMPT_SUCCEEDED,
            output_payload={"decision": "approved", "comment": approval.comment or ""},
        )
    if approval.status == APPROVAL_DENIED:
        # Комментарий человека при отклонении пробрасывается в rework-узел (v2, D3).
        return HumanDecision(
            outcome=OUTCOME_HUMAN_REJECT,
            status=ATTEMPT_FAILED,
            output_payload={"decision": "denied", "comment": approval.comment or ""},
        )
    if approval.status == APPROVAL_EXPIRED:
        return HumanDecision(
            outcome=OUTCOME_FAILURE,
            status=ATTEMPT_FAILED,
            error_code=ERROR_APPROVAL_TIMEOUT,
        )
    return None


async def _return_task_to_work(session: AsyncSession, *, run: ExecutionRun) -> None:
    task = await session.get(Task, run.task_id)
    if task is None or task.status in TASK_FINAL_STATUSES:
        return
    await change_task_status(
        session,
        workspace_id=run.workspace_id,
        task=task,
        new_status=TASK_IN_PROGRESS,
    )


async def finish_attempt_by_turn(
    session: AsyncSession, *, run: ExecutionRun, attempt: NodeExecution
) -> NodeExecution:
    """Завершает модельный `NodeExecution` по итогу `AgentTurn` (включая `waiting_human`)."""

    stored = await session.get(NodeExecution, attempt.id, populate_existing=True)
    if stored is None or stored.status in ATTEMPT_FINAL_STATUSES:
        return stored or attempt
    turn = (
        await session.get(AgentTurn, stored.turn_id, populate_existing=True)
        if stored.turn_id is not None
        else None
    )
    if turn is None:
        return stored
    if turn.status == TURN_WAITING_HUMAN:
        await mark_waiting_human(session, attempt=stored)
        return stored
    if turn.status not in TURN_FINAL_STATUSES:
        return stored

    if turn.status == TURN_CANCELLED:
        return await finish_attempt(
            session, attempt=stored, status=ATTEMPT_CANCELLED, error_code=ERROR_CANCELLED
        )
    if turn.status == TURN_FAILED:
        return await finish_attempt(
            session,
            attempt=stored,
            status=ATTEMPT_FAILED,
            outcome=OUTCOME_FAILURE,
            error_code=turn.error_code or ERROR_WORKER_INTERRUPTED,
        )

    # Ход завершился успехом. Проверяем наличие handoff или терминальность узла.
    if stored.outcome is None:
        version = await session.get(WorkflowVersion, stored.plan_version_id or run.version_id)
        outgoing = (
            PlanDefinition.model_validate(version.definition).outgoing_edges(stored.node_key)
            if version is not None
            else ()
        )
        if not outgoing:
            # Терминальный узел без обязательных исходящих рёбер завершается успехом.
            return await finish_attempt(
                session,
                attempt=stored,
                status=ATTEMPT_SUCCEEDED,
                outcome=OUTCOME_SUCCESS,
                output_payload=stored.output_payload,
            )
        return await finish_attempt(
            session,
            attempt=stored,
            status=ATTEMPT_FAILED,
            outcome=OUTCOME_FAILURE,
            error_code=ERROR_NO_HANDOFF,
        )
    if stored.outcome == OUTCOME_FAILURE:
        return await finish_attempt(
            session,
            attempt=stored,
            status=ATTEMPT_FAILED,
            outcome=OUTCOME_FAILURE,
            output_payload=stored.output_payload,
        )
    return await finish_attempt(
        session,
        attempt=stored,
        status=ATTEMPT_SUCCEEDED,
        outcome=stored.outcome,
        output_payload=stored.output_payload,
    )


async def start_run_attempt(session: AsyncSession, *, run: ExecutionRun) -> NodeExecution | None:
    """Создаёт первый узел прогона (с проверкой бюджета, итераций и circuit breaker)."""

    definition = await _definition_of(session, run=run)
    node = definition.node(run.current_node_key or definition.start)
    if node is None:
        return None
    try:
        return await create_attempt(session, run=run, node=node, input_payload={})
    except BudgetExhaustedError:
        await fail_run(session, run=run, error_code=ERROR_BUDGET_EXHAUSTED)
        return None
    except IterationLimitReachedError:
        await fail_run(session, run=run, error_code=ERROR_ITERATION_LIMIT_REACHED)
        return None
    except CircuitBreakerOpenError:
        await fail_run(session, run=run, error_code=ERROR_CIRCUIT_BREAKER_OPEN)
        return None


async def _create_retry(
    session: AsyncSession,
    *,
    run: ExecutionRun,
    node: PlanNode,
    attempt: NodeExecution,
) -> NodeExecution | None:
    """Создаёт ретрай внутри того же визита (`visit_seq` сохраняется, `retry_seq += 1`)."""

    try:
        return await create_attempt(
            session,
            run=run,
            node=node,
            input_payload=attempt.input_payload,
            visit_seq=attempt.visit_seq,
            retry_seq=attempt.retry_seq + 1,
            fanout_group_id=attempt.fanout_group_id,
            parent_execution_id=attempt.id,
            from_role=attempt.from_role,
            source=attempt.source,
            git_branch=attempt.git_branch,
            check_breaker=True,
        )
    except BudgetExhaustedError:
        await fail_run(session, run=run, error_code=ERROR_BUDGET_EXHAUSTED)
        return None
    except IterationLimitReachedError:
        await fail_run(session, run=run, error_code=ERROR_ITERATION_LIMIT_REACHED)
        return None
    except CircuitBreakerOpenError:
        await fail_run(session, run=run, error_code=ERROR_CIRCUIT_BREAKER_OPEN)
        return None


async def _heartbeat_loop(*, execution_id: uuid.UUID, owner: str) -> None:
    interval = max(1, int(get_settings().workflow_lease_seconds) // 3)
    factory = get_session_factory()
    while True:
        await asyncio.sleep(interval)
        async with factory() as session:
            execution = await session.get(NodeExecution, execution_id)
            if (
                execution is None
                or execution.status != ATTEMPT_RUNNING
                or execution.lease_owner != owner
            ):
                return
            await heartbeat_attempt(session, attempt=execution)
            await session.commit()


async def _lock_run(session: AsyncSession, *, run: ExecutionRun) -> ExecutionRun:
    locked = (
        await session.execute(
            select(ExecutionRun).where(ExecutionRun.id == run.id).with_for_update()
        )
    ).scalar_one_or_none()
    return locked if locked is not None else run


async def _definition_of(
    session: AsyncSession, *, run: ExecutionRun, version_id: uuid.UUID | None = None
) -> PlanDefinition:
    version = await session.get(WorkflowVersion, version_id or run.version_id)
    if version is None:
        raise WorkflowNodeError("Версия плана прогона не найдена")
    return PlanDefinition.model_validate(version.definition)


async def _node_of(
    session: AsyncSession, *, run: ExecutionRun, execution: NodeExecution
) -> PlanNode | None:
    definition = await _definition_of(session, run=run, version_id=execution.plan_version_id)
    node = definition.node(execution.node_key)
    if node is not None:
        return node
    # Fallback на текущую версию прогона, если узел перенесён.
    return (await _definition_of(session, run=run)).node(execution.node_key)


async def _has_pending_node_job(session: AsyncSession, *, execution_id: uuid.UUID) -> bool:
    stmt = select(Job.id).where(
        Job.type.in_((EXECUTION_RUN_NODE_JOB, LEGACY_WORKFLOW_NODE_JOB)),
        Job.status.in_((STATUS_QUEUED, STATUS_RUNNING)),
        Job.payload["execution_id"].as_string() == str(execution_id),
    )
    return (await session.execute(stmt.limit(1))).scalar_one_or_none() is not None


def _uuid_field(payload: dict[str, Any], name: str) -> uuid.UUID | None:
    raw = payload.get(name)
    if not raw:
        return None
    return uuid.UUID(str(raw))


# Регистрируем канонические и обратно совместимые обработчики.
register_handler(EXECUTION_RUN_NODE_JOB, execution_run_node_handler)
register_handler(EXECUTION_TICK_JOB, execution_tick_handler)
register_handler(EXECUTION_CANCEL_JOB, execution_cancel_handler)
register_handler(LEGACY_WORKFLOW_NODE_JOB, execution_run_node_handler)
register_handler(LEGACY_WORKFLOW_ADVANCE_JOB, execution_tick_handler)
register_handler(LEGACY_WORKFLOW_CANCEL_JOB, execution_cancel_handler)
