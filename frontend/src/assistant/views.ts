import type {
  AgentToolCall,
  ApprovalStatus,
  ToolCallApproval,
  ToolCallStatus,
  ToolKind,
} from '../api/types';
import type { ApprovalEvent, SubagentEvent, SubagentStatus, ToolCallEvent } from './stream-events';

/**
 * Представления блоков переписки: вызов тулза, запрос подтверждения и саб-агент.
 *
 * Данные берутся из двух источников: API вызовов тулзов (аргументы, результат,
 * порядковый номер) и события потока (статус, длительность, длина результата).
 * Событие потока приоритетнее там, где оно свежее: статус и длительность
 * обновляются сразу, без ожидания ответа API.
 */

/** Вызов тулза в переписке. */
export interface ToolCallView {
  id: string;
  turn_id: string;
  /** Порядковый номер вызова в общей нумерации сессии: null, пока его нет в API. */
  seq: number | null;
  iteration: number | null;
  name: string;
  kind: ToolKind;
  status: ToolCallStatus;
  arguments: Record<string, unknown> | string | null;
  result: string | null;
  result_length: number;
  is_error: boolean;
  error_code: string | null;
  approval: ToolCallApproval | null;
  sandbox_run_id: string | null;
  subagent_session_id: string | null;
  mcp_server_id: string | null;
  started_at: string | null;
  finished_at: string | null;
  created_at: string | null;
  duration_ms: number | null;
}

/** Запрос подтверждения в переписке. */
export interface ApprovalView {
  id: string;
  session_id: string | null;
  turn_id: string | null;
  tool_call_id: string | null;
  tool_name: string;
  arguments: Record<string, unknown> | string | null;
  status: ApprovalStatus;
  requested_at: string | null;
  expires_at: string | null;
  decided_at: string | null;
  decided_by: string | null;
  comment: string | null;
}

/** Саб-агент в переписке. */
export interface SubagentView {
  id: string;
  tool_call_id: string | null;
  turn_id: string | null;
  name: string;
  status: SubagentStatus;
  iterations: number | null;
  result_length: number | null;
  duration_ms: number | null;
}

/**
 * Сводит вызовы из API и состояния из событий потока.
 *
 * Порядок — по общему номеру сессии: сообщения и вызовы нумеруются одной
 * последовательностью, поэтому блоки встают между сообщениями на своё место.
 */
export function mergeToolCallViews(
  calls: Map<string, AgentToolCall>,
  events: Map<string, ToolCallEvent>,
): ToolCallView[] {
  const ids = new Set<string>([...calls.keys(), ...events.keys()]);
  const views: ToolCallView[] = [];

  for (const id of ids) {
    const call = calls.get(id);
    const event = events.get(id);
    if (!call && !event) {
      continue;
    }
    views.push(toToolCallView(call, event));
  }

  return views.sort((left, right) => {
    const leftSeq = left.seq ?? Number.MAX_SAFE_INTEGER;
    const rightSeq = right.seq ?? Number.MAX_SAFE_INTEGER;
    if (leftSeq !== rightSeq) {
      return leftSeq - rightSeq;
    }
    return left.name.localeCompare(right.name);
  });
}

/** Сводит запросы подтверждения из API, событий потока и вызовов тулзов. */
export function mergeApprovalViews(
  approvals: Map<string, ApprovalView>,
  events: Map<string, ApprovalEvent>,
  calls: Map<string, AgentToolCall>,
): ApprovalView[] {
  const views = new Map<string, ApprovalView>();

  for (const approval of approvals.values()) {
    views.set(approval.id, approval);
  }

  // Решение приходит событием потока: оно главнее состояния из списка запросов.
  for (const [id, event] of events) {
    // Подтверждение версии плана и приёмка задачи — отдельные карточки, не tool_call (D6, D7).
    if (event.kind === 'plan_change' || event.kind === 'task_acceptance') {
      continue;
    }
    const current = views.get(id);
    views.set(id, {
      id,
      session_id: current?.session_id ?? null,
      turn_id: event.turn_id ?? current?.turn_id ?? null,
      tool_call_id: event.tool_call_id ?? current?.tool_call_id ?? null,
      tool_name: event.tool_name ?? current?.tool_name ?? '',
      arguments: current?.arguments ?? null,
      status: event.status ?? current?.status ?? 'pending',
      requested_at: current?.requested_at ?? null,
      expires_at: event.expires_at ?? current?.expires_at ?? null,
      decided_at: event.decided_at ?? current?.decided_at ?? null,
      decided_by: event.decided_by ?? current?.decided_by ?? null,
      comment: event.comment ?? current?.comment ?? null,
    });
  }

  // Решение, сохранённое в вызове тулза: после перезагрузки страницы карточка
  // сохраняет статус, а не исчезает вместе с ожидающим запросом.
  for (const call of calls.values()) {
    const approval = call.approval;
    if (!approval) {
      continue;
    }
    const current = views.get(approval.id);
    views.set(approval.id, {
      id: approval.id,
      session_id: current?.session_id ?? null,
      turn_id: current?.turn_id ?? call.turn_id,
      tool_call_id: current?.tool_call_id ?? call.id,
      tool_name: current?.tool_name || call.name,
      arguments: current?.arguments ?? call.arguments,
      status: current?.status ?? approval.status,
      requested_at: current?.requested_at ?? null,
      expires_at: current?.expires_at ?? null,
      decided_at: current?.decided_at ?? approval.decided_at,
      decided_by: current?.decided_by ?? approval.decided_by,
      comment: current?.comment ?? approval.comment,
    });
  }

  return [...views.values()].sort((left, right) => {
    const leftTime = left.requested_at ?? '';
    const rightTime = right.requested_at ?? '';
    if (leftTime !== rightTime) {
      return leftTime.localeCompare(rightTime);
    }
    return left.id.localeCompare(right.id);
  });
}

/** Сводит саб-агентов из событий потока. */
export function mergeSubagentViews(events: Map<string, SubagentEvent>): SubagentView[] {
  const views: SubagentView[] = [];

  for (const event of events.values()) {
    views.push({
      id: event.id,
      tool_call_id: event.tool_call_id,
      turn_id: event.turn_id,
      name: event.name ?? 'Саб-агент',
      status: event.status ?? 'started',
      iterations: event.iterations,
      result_length: event.result_length,
      duration_ms: event.duration_ms,
    });
  }

  return views.sort((left, right) => left.id.localeCompare(right.id));
}

/** Плоский вид вызова: событие потока дополняет запись из API. */
function toToolCallView(
  call: AgentToolCall | undefined,
  event: ToolCallEvent | undefined,
): ToolCallView {
  const status = event?.status ?? call?.status ?? 'running';
  const isError = event?.error_code ? true : (call?.is_error ?? false);

  return {
    id: (call?.id ?? event?.id ?? '') as string,
    turn_id: call?.turn_id ?? event?.turn_id ?? '',
    seq: call?.seq ?? null,
    iteration: call?.iteration ?? null,
    name: event?.name || call?.name || 'инструмент',
    kind: event?.kind ?? call?.kind ?? 'builtin',
    status,
    arguments: call?.arguments ?? null,
    result: call?.result ?? null,
    result_length: event?.result_length ?? call?.result_length ?? 0,
    is_error: isError,
    error_code: event?.error_code ?? call?.error_code ?? null,
    approval: call?.approval ?? null,
    sandbox_run_id: call?.sandbox_run_id ?? null,
    subagent_session_id: call?.subagent_session_id ?? null,
    mcp_server_id: call?.mcp_server_id ?? null,
    started_at: call?.started_at ?? null,
    finished_at: call?.finished_at ?? null,
    created_at: call?.created_at ?? null,
    duration_ms: event?.duration_ms ?? durationBetween(call?.started_at, call?.finished_at),
  };
}

/** Длительность по отметкам времени: null, если одна из отметок отсутствует. */
function durationBetween(startedAt?: string | null, finishedAt?: string | null): number | null {
  if (!startedAt || !finishedAt) {
    return null;
  }
  const started = Date.parse(startedAt);
  const finished = Date.parse(finishedAt);
  if (Number.isNaN(started) || Number.isNaN(finished) || finished < started) {
    return null;
  }
  return finished - started;
}
