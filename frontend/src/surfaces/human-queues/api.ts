import { apiRequest } from '../../api/client';
import type {
  ApprovalKind,
  ApprovalQueueItem,
  ApprovalStatus,
  HumanActionResult,
  QueueCounts,
  QueueQuestion,
  QuestionStatus,
  WorkspaceQueues,
} from '../../api/types';

/**
 * Клиент очередей человека (D7, D8).
 *
 * Один маршрут отдаёт и списки, и счётчики, поэтому счётчик в шапке не требует
 * отдельного запроса. Ответ на вопрос и решение по подтверждению возвращают
 * обновлённые статусы шага, задачи и прогона.
 */

/** Размер страницы очереди по умолчанию. */
const DEFAULT_LIMIT = 50;

export interface QueuesQuery {
  /** Сузить очередь до проекта. */
  project_id?: string;
  /** Вид подтверждения: tool_call, task_acceptance, plan_change. */
  kind?: ApprovalKind;
  limit?: number;
}

/** Очереди workspace: ожидающие вопросы и подтверждения со счётчиками. */
export function fetchWorkspaceQueues(
  workspaceId: string,
  query: QueuesQuery = {},
): Promise<WorkspaceQueues> {
  return apiRequest<unknown>(`/workspaces/${workspaceId}/queues`, {
    query: {
      project_id: query.project_id,
      kind: query.kind,
      limit: query.limit ?? DEFAULT_LIMIT,
    },
  }).then((raw) => normalizeQueues(raw));
}

/**
 * Вопросы проекта, ожидающие ответа: данные новой записи очереди.
 *
 * Событие потока несёт только идентификатор вопроса, поэтому текст и контекст
 * читаются адресно: список проекта уже отфильтрован по статусу.
 */
export function fetchPendingQuestions(projectId: string): Promise<QueueQuestion[]> {
  return apiRequest<unknown>(`/projects/${projectId}/questions`, {
    query: { status: 'pending', limit: DEFAULT_LIMIT },
  }).then((raw) => normalizeQuestions(raw, projectId));
}

/** Подтверждения workspace, ожидающие решения: данные новой записи очереди. */
export function fetchPendingApprovals(): Promise<ApprovalQueueItem[]> {
  return apiRequest<unknown>('/approvals', {
    query: { status: 'pending', limit: DEFAULT_LIMIT },
  }).then((raw) => normalizeApprovals(raw));
}

/**
 * Приводит ответ списка вопросов к форме очереди.
 *
 * Проект в ответе списка не указан: он известен из адреса запроса.
 */
export function normalizeQuestions(raw: unknown, projectId: string): QueueQuestion[] {
  const record = asRecord(raw);
  return asArray<Record<string, unknown>>(record?.['questions'])
    .map((item) => ({
      id: asString(item['id']) ?? '',
      task_id: asString(item['task_id']) ?? '',
      project_id: projectId,
      step_id: asString(item['step_id']),
      status: (asString(item['status']) ?? 'pending') as QuestionStatus,
      question: asString(item['question']) ?? '',
      context: asString(item['context']),
      asked_at: asString(item['asked_at']) ?? '',
      expires_at: asString(item['expires_at']) ?? '',
    }))
    .filter((item) => item.id !== '');
}

/** Приводит ответ списка подтверждений к форме очереди. */
export function normalizeApprovals(raw: unknown): ApprovalQueueItem[] {
  const record = asRecord(raw);
  return asArray<Record<string, unknown>>(record?.['approvals'])
    .map((item) => ({
      id: asString(item['id']) ?? '',
      kind: (asString(item['kind']) ?? 'tool_call') as ApprovalKind,
      status: (asString(item['status']) ?? 'pending') as ApprovalStatus,
      tool_name: asString(item['tool_name']),
      summary: asString(item['summary']),
      task_id: asString(item['task_id']),
      step_id: asString(item['step_id']),
      requested_at: asString(item['requested_at']) ?? '',
      expires_at: asString(item['expires_at']) ?? '',
      decided_at: asString(item['decided_at']),
      decided_by: asString(item['decided_by']),
      comment: asString(item['comment']),
      project_id: asString(item['project_id']) ?? '',
      session_id: asString(item['session_id']) ?? '',
      turn_id: asString(item['turn_id']) ?? '',
      tool_call_id: asString(item['tool_call_id']),
      arguments: (item['arguments'] ?? null) as Record<string, unknown> | string | null,
      // Версия плана и прогон есть только у подтверждения вида plan_change (D7).
      plan_version_id: asString(item['plan_version_id']),
      run_id: asString(item['run_id']),
    }))
    .filter((item) => item.id !== '');
}

/** Ответ человека на вопрос: ответ уходит в API, движок продолжает ход (D8). */
export function answerQueueQuestion(
  questionId: string,
  answer: string,
): Promise<HumanActionResult> {
  return apiRequest<unknown>(`/questions/${questionId}/answer`, {
    method: 'POST',
    body: { answer },
  }).then((raw) => normalizeActionResult(raw, questionId));
}

/** Решение по подтверждению из очереди: движок продолжает ход (D8). */
export function decideQueueApproval(
  approvalId: string,
  decision: 'approve' | 'deny',
  comment?: string,
): Promise<HumanActionResult> {
  return apiRequest<unknown>(`/approvals/${approvalId}/decide`, {
    method: 'POST',
    body: { decision, comment: comment ?? null },
  }).then((raw) => normalizeActionResult(raw, approvalId));
}

/**
 * Приводит ответ маршрута к форме очередей.
 *
 * Счётчики берутся из ответа сервера, а при их отсутствии пересчитываются по спискам:
 * счётчик должен совпадать с числом элементов списка.
 */
export function normalizeQueues(raw: unknown): WorkspaceQueues {
  const record = asRecord(raw);
  const questions = asArray<QueueQuestion>(record?.['questions']);
  const approvals = asArray<ApprovalQueueItem>(record?.['approvals']);
  const counts = asRecord(record?.['counts']);

  const approvalsByKind: Record<string, number> = {};
  for (const approval of approvals) {
    const kind = approval.kind;
    approvalsByKind[kind] = (approvalsByKind[kind] ?? 0) + 1;
  }

  const byKind = asRecord(counts?.['approvals_by_kind'] ?? counts?.['by_kind']);
  const mergedByKind: Record<string, number> = { ...approvalsByKind };
  if (byKind) {
    for (const [kind, value] of Object.entries(byKind)) {
      if (typeof value === 'number') {
        mergedByKind[kind] = value;
      }
    }
  }

  const questionCount = asNumber(counts?.['questions'] ?? counts?.['total_questions']);
  const approvalCount = asNumber(counts?.['approvals'] ?? counts?.['total_approvals']);

  return {
    questions,
    approvals,
    counts: {
      questions: questionCount ?? questions.length,
      approvals: approvalCount ?? approvals.length,
      approvals_by_kind: mergedByKind,
    } satisfies QueueCounts,
  };
}

/**
 * Приводит ответ действия человека к обновлённым статусам.
 *
 * Сервер отдаёт состояние шага, задачи и прогона; форма ответа менялась между
 * фазами, поэтому статусы читаются и из плоского, и из вложенного вида.
 */
export function normalizeActionResult(raw: unknown, fallbackId: string): HumanActionResult {
  const record = asRecord(raw);
  const question = asRecord(record?.['question']);
  const approval = asRecord(record?.['approval']);
  const step = asRecord(record?.['step']);
  const task = asRecord(record?.['task']);
  const run = asRecord(record?.['run']);

  const id =
    asString(record?.['id']) ??
    asString(question?.['id']) ??
    asString(approval?.['id']) ??
    fallbackId;

  return {
    id,
    step_status: asString(record?.['step_status']) ?? asString(step?.['status']) ?? null,
    task_status: asString(record?.['task_status']) ?? asString(task?.['status']) ?? null,
    run_status: asString(record?.['run_status']) ?? asString(run?.['status']) ?? null,
  };
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return typeof value === 'object' && value !== null ? (value as Record<string, unknown>) : null;
}

function asArray<T>(value: unknown): T[] {
  return Array.isArray(value) ? (value as T[]) : [];
}

function asNumber(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

function asString(value: unknown): string | null {
  return typeof value === 'string' && value ? value : null;
}
