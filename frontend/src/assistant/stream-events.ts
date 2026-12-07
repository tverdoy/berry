import type {
  ApprovalKind,
  ApprovalStatus,
  QuestionStatus,
  SurfaceKind,
  ToolCallStatus,
  ToolKind,
} from '../api/types';

/**
 * Разбор payload событий потока сессии (D11).
 *
 * События несут только идентификаторы, имя тулза, статус, длительность и длину
 * результата: аргументы и результат приходят из API вызовов тулзов.
 * Имена полей в D11 не зафиксированы, поэтому разбор принимает распространённые
 * синонимы (`tool_call_id`/`id`, `duration_ms`/`duration_seconds`).
 */

/** Состояние вызова тулза из события потока. */
export interface ToolCallEvent {
  id: string;
  turn_id: string | null;
  name: string;
  kind: ToolKind | null;
  status: ToolCallStatus | null;
  duration_ms: number | null;
  result_length: number | null;
  error_code: string | null;
}

/** Состояние запроса подтверждения из события потока. */
export interface ApprovalEvent {
  id: string;
  kind: ApprovalKind | null;
  tool_call_id: string | null;
  turn_id: string | null;
  tool_name: string | null;
  summary: string | null;
  task_id: string | null;
  step_id: string | null;
  status: ApprovalStatus | null;
  expires_at: string | null;
  decided_at: string | null;
  decided_by: string | null;
  comment: string | null;
  /** Версия плана: только у подтверждения вида `plan_change` (D7). */
  plan_version_id: string | null;
  /** Прогон, во время которого создана версия плана (D7). */
  run_id: string | null;
}

/** Состояние вопроса человеку из события потока (D5). */
export interface QuestionEvent {
  id: string;
  task_id: string | null;
  step_id: string | null;
  question: string | null;
  context: string | null;
  status: QuestionStatus | null;
  answer: string | null;
  answered_by: string | null;
  expires_at: string | null;
  answered_at: string | null;
}

/** Открытие поверхности из события потока: deep-link правой панели (D14). */
export interface SurfaceOpenEvent {
  surface: SurfaceKind | null;
  path: string;
  task_id: string | null;
}

/** Состояние саб-агента из события потока. */
export interface SubagentEvent {
  id: string;
  tool_call_id: string | null;
  turn_id: string | null;
  name: string | null;
  status: SubagentStatus | null;
  iterations: number | null;
  result_length: number | null;
  duration_ms: number | null;
}

/** Статус саб-агента в переписке. */
export type SubagentStatus = 'started' | 'completed' | 'failed' | 'cancelled';

const TOOL_CALL_STATUSES: readonly ToolCallStatus[] = [
  'pending_approval',
  'running',
  'succeeded',
  'failed',
  'denied',
  'cancelled',
];

const APPROVAL_STATUSES: readonly ApprovalStatus[] = [
  'pending',
  'approved',
  'denied',
  'expired',
  'cancelled',
];

const TOOL_KINDS: readonly ToolKind[] = ['builtin', 'mcp', 'subagent'];

const APPROVAL_KINDS: readonly ApprovalKind[] = ['tool_call', 'task_acceptance', 'plan_change'];

const QUESTION_STATUSES: readonly QuestionStatus[] = [
  'pending',
  'answered',
  'expired',
  'cancelled',
];

const SURFACE_KINDS: readonly SurfaceKind[] = ['board', 'task', 'tools'];

const SUBAGENT_STATUSES: readonly SubagentStatus[] = [
  'started',
  'completed',
  'failed',
  'cancelled',
];

/** Событие вызова тулза: null, если в payload нет идентификатора вызова. */
export function parseToolCallEvent(data: Record<string, unknown>): ToolCallEvent | null {
  const id = readString(data, ['tool_call_id', 'id']);
  if (!id) {
    return null;
  }
  return {
    id,
    turn_id: readString(data, ['turn_id']),
    name: readString(data, ['name', 'tool_name']) ?? '',
    kind: readEnum(data, ['kind'], TOOL_KINDS),
    status: readEnum(data, ['status'], TOOL_CALL_STATUSES),
    duration_ms: readDuration(data),
    result_length: readNumber(data, ['result_length', 'result_len', 'length']),
    error_code: readString(data, ['error_code']),
  };
}

/** Событие запроса подтверждения: null, если в payload нет идентификатора запроса. */
export function parseApprovalEvent(data: Record<string, unknown>): ApprovalEvent | null {
  const id = readString(data, ['approval_id', 'id']);
  if (!id) {
    return null;
  }
  return {
    id,
    kind: readEnum(data, ['kind'], APPROVAL_KINDS),
    tool_call_id: readString(data, ['tool_call_id']),
    turn_id: readString(data, ['turn_id']),
    tool_name: readString(data, ['tool_name', 'name']),
    summary: readString(data, ['summary']),
    task_id: readString(data, ['task_id']),
    step_id: readString(data, ['step_id']),
    status: readEnum(data, ['status'], APPROVAL_STATUSES),
    expires_at: readString(data, ['expires_at']),
    decided_at: readString(data, ['decided_at']),
    decided_by: readString(data, ['decided_by']),
    comment: readString(data, ['comment']),
    plan_version_id: readString(data, ['plan_version_id']),
    run_id: readString(data, ['run_id']),
  };
}

/** Событие вопроса человеку: null, если в payload нет идентификатора вопроса. */
export function parseQuestionEvent(data: Record<string, unknown>): QuestionEvent | null {
  const id = readString(data, ['question_id', 'id']);
  if (!id) {
    return null;
  }
  return {
    id,
    task_id: readString(data, ['task_id']),
    step_id: readString(data, ['step_id']),
    question: readString(data, ['question']),
    context: readString(data, ['context']),
    status: readEnum(data, ['status'], QUESTION_STATUSES),
    answer: readString(data, ['answer']),
    answered_by: readString(data, ['answered_by']),
    expires_at: readString(data, ['expires_at']),
    answered_at: readString(data, ['answered_at']),
  };
}

/** Событие открытия поверхности: null, если в payload нет адреса. */
export function parseSurfaceOpenEvent(data: Record<string, unknown>): SurfaceOpenEvent | null {
  const path = readString(data, ['path']);
  if (!path) {
    return null;
  }
  const params =
    typeof data['params'] === 'object' && data['params'] !== null
      ? (data['params'] as Record<string, unknown>)
      : null;
  return {
    surface: readEnum(data, ['surface'], SURFACE_KINDS),
    path,
    task_id: params ? readString(params, ['task_id']) : readString(data, ['task_id']),
  };
}

/** Событие саб-агента: null, если в payload нет идентификатора сессии саб-агента. */
export function parseSubagentEvent(data: Record<string, unknown>): SubagentEvent | null {
  const id = readString(data, ['subagent_session_id', 'session_id', 'id']);
  if (!id) {
    return null;
  }
  return {
    id,
    tool_call_id: readString(data, ['tool_call_id']),
    turn_id: readString(data, ['turn_id']),
    name: readString(data, ['name', 'tool_name']),
    status: readEnum(data, ['status'], SUBAGENT_STATUSES),
    iterations: readNumber(data, ['iterations', 'iterations_count', 'iteration']),
    result_length: readNumber(data, ['result_length', 'result_len', 'length']),
    duration_ms: readDuration(data),
  };
}

function readString(data: Record<string, unknown>, keys: string[]): string | null {
  for (const key of keys) {
    const value = data[key];
    if (typeof value === 'string' && value.length > 0) {
      return value;
    }
  }
  return null;
}

function readNumber(data: Record<string, unknown>, keys: string[]): number | null {
  for (const key of keys) {
    const value = data[key];
    if (typeof value === 'number' && Number.isFinite(value)) {
      return value;
    }
  }
  return null;
}

function readEnum<T extends string>(
  data: Record<string, unknown>,
  keys: string[],
  allowed: readonly T[],
): T | null {
  const value = readString(data, keys);
  if (value === null) {
    return null;
  }
  return allowed.find((item) => item === value) ?? null;
}

/**
 * Длительность вызова в миллисекундах.
 *
 * D11 называет поле «длительностью» без единицы измерения, поэтому принимаются
 * `duration_ms` (миллисекунды), `duration_seconds` (секунды) и `duration`
 * (миллисекунды по умолчанию).
 */
function readDuration(data: Record<string, unknown>): number | null {
  const milliseconds = readNumber(data, ['duration_ms']);
  if (milliseconds !== null) {
    return milliseconds;
  }
  const seconds = readNumber(data, ['duration_seconds']);
  if (seconds !== null) {
    return Math.round(seconds * 1000);
  }
  return readNumber(data, ['duration']);
}
