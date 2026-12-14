/**
 * Обновление графа по событиям потока поверхностей (D5).
 *
 * Поток несёт только идентификаторы, статусы, коды и счётчики: текстов в
 * нём нет, поэтому событие меняет только статус ноды, текущую ноду, счётчики
 * и расход прогона (D3).
 *
 * Событие `workflow.attempt_started` означает, что попытка ноды началась, и
 * нода показывается как `running`. Статус `queued` в payload описывает
 * состояние попытки в момент её создания, когда исполнитель её ещё не взял.
 *
 * Модуль чистый: та же проверка Node (`frontend/e2e/surface-logic-check.mjs`)
 * проверяет применение событий без браузера.
 */

import type {
  SurfaceStreamEvent,
  WorkflowAttempt,
  WorkflowAttemptOutcome,
  WorkflowAttemptStatus,
  WorkflowNodeType,
  WorkflowRun,
  WorkflowRunResponse,
  WorkflowRunStatus,
} from '../../api/types';
import {
  WORKFLOW_ATTEMPT_OUTCOMES,
  WORKFLOW_ATTEMPT_STATUSES,
  WORKFLOW_NODE_TYPES,
  WORKFLOW_RUN_STATUSES,
} from '../../api/types';

/** События потока, меняющие граф (D5, v2). */
export const WORKFLOW_GRAPH_EVENT_TYPES: ReadonlySet<string> = new Set([
  'workflow.run_started',
  'workflow.run_restarted',
  'workflow.attempt_started',
  'workflow.attempt_finished',
  'workflow.node_started',
  'workflow.node_finished',
  'workflow.run_finished',
  'workflow.run_cancelled',
  'workflow.plan_version_activated',
  'workflow.budget_changed',
  'workflow.budget_exhausted',
  'workflow.limits_reached',
]);

/**
 * Требует ли событие полного перечитывания плана/прогона:
 * смена активной версии плана, перезапуск прогона или старт нового `run_id`.
 */
export function needsGraphReload(
  event: SurfaceStreamEvent,
  taskId: string,
  currentRunId: string | null,
): boolean {
  if (!WORKFLOW_GRAPH_EVENT_TYPES.has(event.type)) {
    return false;
  }
  const payload = event.payload ?? {};
  const eventTaskId = readString(payload, ['task_id']);
  if (eventTaskId !== null && eventTaskId !== taskId) {
    return false;
  }
  if (event.type === 'workflow.plan_version_activated' || event.type === 'workflow.run_restarted') {
    return true;
  }
  if (event.type === 'workflow.run_started') {
    const eventRunId = readString(payload, ['run_id']);
    if (!currentRunId || (eventRunId !== null && eventRunId !== currentRunId)) {
      return true;
    }
  }
  return false;
}

/**
 * Применяет событие потока к прогону.
 *
 * null — событие прогон не меняет: чужое событие, неизвестный тип или
 * событие без нужных полей.
 */
export function applyWorkflowEvent(
  run: WorkflowRunResponse | null,
  event: SurfaceStreamEvent,
  taskId: string,
): WorkflowRunResponse | null {
  if (!run || !WORKFLOW_GRAPH_EVENT_TYPES.has(event.type)) {
    return null;
  }
  const payload = event.payload ?? {};
  const eventTaskId = readString(payload, ['task_id']);
  if (eventTaskId !== null && eventTaskId !== taskId) {
    return null;
  }
  // Событие прошлого прогона не применяется: у задачи прогон перезапускается,
  // а журнал хранит события всех его попыток.
  const eventRunId = readString(payload, ['run_id']);
  if (eventRunId !== null && eventRunId !== run.run.id) {
    return null;
  }
  switch (event.type) {
    case 'workflow.attempt_started':
    case 'workflow.node_started':
      return applyAttemptStarted(run, payload, event);
    case 'workflow.attempt_finished':
    case 'workflow.node_finished':
      return applyAttemptFinished(run, payload, event);
    case 'workflow.run_started':
      return applyRunStarted(run, payload);
    case 'workflow.run_finished':
    case 'workflow.run_cancelled':
      return applyRunFinished(run, payload);
    case 'workflow.budget_changed':
      return applyBudgetChanged(run, payload);
    case 'workflow.budget_exhausted':
    case 'workflow.limits_reached':
      return applyRunStopped(run, payload);
    default:
      return null;
  }
}

/** Попытка началась: нода работает, текущая нода — она. */
function applyAttemptStarted(
  run: WorkflowRunResponse,
  payload: Record<string, unknown>,
  event: SurfaceStreamEvent,
): WorkflowRunResponse | null {
  const nodeKey = readString(payload, ['node_key']);
  if (!nodeKey) {
    return null;
  }
  const attemptNumber = readNumber(payload, ['attempt_number']) ?? 1;
  const existing = findAttempt(run.attempts, nodeKey, attemptNumber);
  // Известный статус попытки событием не откатывается: попытка в очереди
  // уступает начатой, а начатая — ждущей человека.
  const attempt: WorkflowAttempt =
    existing && existing.status !== 'queued'
      ? existing
      : {
          id: readString(payload, ['entity_id']) ?? nodeKey + ':' + attemptNumber,
          node_key: nodeKey,
          node_type: readNodeType(payload),
          role_key: readString(payload, ['role_key']),
          attempt_number: attemptNumber,
          status: 'running',
          outcome: null,
          error_code: null,
          step_id: null,
          session_id: null,
          turn_id: null,
          started_at: event.occurred_at,
          finished_at: null,
        };
  return {
    run: { ...run.run, current_node_key: nodeKey },
    attempts: upsertAttempt(run.attempts, attempt),
  };
}

/** Попытка завершилась: статус ноды — по итогу попытки, с кодом отказа. */
function applyAttemptFinished(
  run: WorkflowRunResponse,
  payload: Record<string, unknown>,
  event: SurfaceStreamEvent,
): WorkflowRunResponse | null {
  const nodeKey = readString(payload, ['node_key']);
  if (!nodeKey) {
    return null;
  }
  const attemptNumber = readNumber(payload, ['attempt_number']);
  const existing = findAttempt(run.attempts, nodeKey, attemptNumber);
  const status = readAttemptStatus(payload) ?? existing?.status ?? 'failed';
  const attempt: WorkflowAttempt = {
    id: existing?.id ?? readString(payload, ['entity_id']) ?? nodeKey + ':' + (attemptNumber ?? 1),
    node_key: nodeKey,
    node_type: existing?.node_type ?? readNodeType(payload),
    role_key: existing?.role_key ?? readString(payload, ['role_key']),
    attempt_number: attemptNumber ?? existing?.attempt_number ?? 1,
    status,
    outcome: readOutcome(payload) ?? existing?.outcome ?? null,
    error_code: readString(payload, ['error_code']) ?? existing?.error_code ?? null,
    step_id: existing?.step_id ?? null,
    session_id: existing?.session_id ?? null,
    turn_id: existing?.turn_id ?? null,
    started_at: existing?.started_at ?? event.occurred_at,
    finished_at: event.occurred_at,
  };
  return {
    // Текущая нода меняется началом попытки, а не её завершением.
    run: run.run,
    attempts: upsertAttempt(run.attempts, attempt),
  };
}

/** Прогон начался: текущая нода — стартовая, лимиты — из события. */
function applyRunStarted(
  run: WorkflowRunResponse,
  payload: Record<string, unknown>,
): WorkflowRunResponse | null {
  const startNodeKey = readString(payload, ['start_node_key']);
  if (!startNodeKey) {
    return null;
  }
  const limits = readLimits(payload, ['limits']);
  return {
    run: {
      ...run.run,
      status: readRunStatus(payload) ?? run.run.status,
      current_node_key: startNodeKey,
      limits: limits ?? run.run.limits,
    },
    attempts: run.attempts,
  };
}

/** Прогон завершился: итоговый статус, счётчики и расход. */
function applyRunFinished(
  run: WorkflowRunResponse,
  payload: Record<string, unknown>,
): WorkflowRunResponse | null {
  const status = readRunStatus(payload);
  if (!status) {
    return null;
  }
  return {
    run: {
      ...run.run,
      status,
      error_code: readString(payload, ['error_code']) ?? run.run.error_code,
      iterations: readNumber(payload, ['iterations']) ?? run.run.iterations,
      rework_count: readNumber(payload, ['rework_count']) ?? run.run.rework_count,
      spent_cost_usd: readCost(payload) ?? run.run.spent_cost_usd,
      spent_tokens: readNumber(payload, ['spent_tokens']) ?? run.run.spent_tokens,
    },
    attempts: run.attempts,
  };
}

/** Бюджет изменился: лимиты прогона и накопленный расход. */
function applyBudgetChanged(
  run: WorkflowRunResponse,
  payload: Record<string, unknown>,
): WorkflowRunResponse | null {
  const limits = readLimits(payload, ['limits']);
  const cost = readCost(payload);
  const tokens = readNumber(payload, ['spent_tokens']);
  if (!limits && cost === null && tokens === null) {
    return null;
  }
  return {
    run: {
      ...run.run,
      limits: limits ?? run.run.limits,
      spent_cost_usd: cost ?? run.run.spent_cost_usd,
      spent_tokens: tokens ?? run.run.spent_tokens,
    },
    attempts: run.attempts,
  };
}

/** Прогон остановлен лимитом: статус и код причины. */
function applyRunStopped(
  run: WorkflowRunResponse,
  payload: Record<string, unknown>,
): WorkflowRunResponse | null {
  const reason = readString(payload, ['reason']);
  if (!reason) {
    return null;
  }
  return {
    run: {
      ...run.run,
      status: 'failed',
      error_code: reason,
      iterations: readNumber(payload, ['iterations']) ?? run.run.iterations,
      rework_count: readNumber(payload, ['rework_count']) ?? run.run.rework_count,
      spent_cost_usd: readCost(payload) ?? run.run.spent_cost_usd,
      spent_tokens: readNumber(payload, ['spent_tokens']) ?? run.run.spent_tokens,
    },
    attempts: run.attempts,
  };
}

/** Добавляет попытку или заменяет её: ключ — нода и номер попытки. */
function upsertAttempt(
  attempts: readonly WorkflowAttempt[],
  attempt: WorkflowAttempt,
): WorkflowAttempt[] {
  const index = attempts.findIndex(
    (item) => item.node_key === attempt.node_key && item.attempt_number === attempt.attempt_number,
  );
  if (index === -1) {
    return [...attempts, attempt];
  }
  const next = [...attempts];
  next[index] = attempt;
  return next;
}

/** Попытка ноды по номеру: без номера берётся последняя попытка ноды. */
function findAttempt(
  attempts: readonly WorkflowAttempt[],
  nodeKey: string,
  attemptNumber: number | null,
): WorkflowAttempt | null {
  const ofNode = attempts.filter((item) => item.node_key === nodeKey);
  if (ofNode.length === 0) {
    return null;
  }
  if (attemptNumber === null) {
    return ofNode[ofNode.length - 1] ?? null;
  }
  return ofNode.find((item) => item.attempt_number === attemptNumber) ?? null;
}

/** Строковое поле payload: первое непустое значение из перечисленных ключей. */
function readString(payload: Record<string, unknown>, keys: string[]): string | null {
  for (const key of keys) {
    const value = payload[key];
    if (typeof value === 'string' && value.length > 0) {
      return value;
    }
  }
  return null;
}

/** Числовое поле payload: первое число из перечисленных ключей. */
function readNumber(payload: Record<string, unknown>, keys: string[]): number | null {
  for (const key of keys) {
    const value = payload[key];
    if (typeof value === 'number' && Number.isFinite(value)) {
      return value;
    }
  }
  return null;
}

/** Расход прогона: в событии число, в ответе API — строка. */
function readCost(payload: Record<string, unknown>): number | string | null {
  const value = readNumber(payload, ['spent_cost_usd']);
  return value === null ? null : value;
}

/** Тип ноды из события: только известные типы контракта. */
function readNodeType(payload: Record<string, unknown>): WorkflowNodeType {
  const value = readString(payload, ['node_type']);
  if (value !== null && (WORKFLOW_NODE_TYPES as readonly string[]).includes(value)) {
    return value as WorkflowNodeType;
  }
  return 'agent';
}

/** Статус попытки из события: только известные статусы контракта. */
function readAttemptStatus(payload: Record<string, unknown>): WorkflowAttemptStatus | null {
  const value = readString(payload, ['status']);
  if (value === null) {
    return null;
  }
  return (WORKFLOW_ATTEMPT_STATUSES as readonly string[]).includes(value)
    ? (value as WorkflowAttemptStatus)
    : null;
}

/** Исход попытки из события: только известные исходы контракта. */
function readOutcome(payload: Record<string, unknown>): WorkflowAttemptOutcome | null {
  const value = readString(payload, ['outcome']);
  if (value === null) {
    return null;
  }
  return (WORKFLOW_ATTEMPT_OUTCOMES as readonly string[]).includes(value)
    ? (value as WorkflowAttemptOutcome)
    : null;
}

/** Статус прогона из события: только известные статусы контракта. */
function readRunStatus(payload: Record<string, unknown>): WorkflowRunStatus | null {
  const value = readString(payload, ['status']);
  if (value === null) {
    return null;
  }
  return (WORKFLOW_RUN_STATUSES as readonly string[]).includes(value)
    ? (value as WorkflowRunStatus)
    : null;
}

/** Лимиты прогона из события: четыре ключа контракта. */
function readLimits(
  payload: Record<string, unknown>,
  keys: string[],
): WorkflowRun['limits'] | null {
  for (const key of keys) {
    const value = payload[key];
    if (typeof value !== 'object' || value === null) {
      continue;
    }
    const limits = value as Record<string, unknown>;
    return {
      cost_usd: readNumber(limits, ['cost_usd']),
      tokens: readNumber(limits, ['tokens']),
      max_iterations: readNumber(limits, ['max_iterations']),
      max_rework: readNumber(limits, ['max_rework']),
    };
  }
  return null;
}
