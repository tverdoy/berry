import type {
  ApprovalQueueItem,
  QueueCounts,
  QueueQuestion,
  SurfaceStreamEvent,
  WorkspaceQueues,
} from '../../api/types';

/**
 * Обновление очередей человека по событиям потока поверхностей (D7).
 *
 * Payload события несёт только идентификаторы, статусы и сроки: текста вопроса
 * и описания подтверждения в потоке нет (D3). Поэтому событие закрывает запись
 * локально, а новую запись дочитывает адресным запросом.
 *
 * Счётчик равен числу записей в списке: сервер считает его по отданным спискам,
 * поэтому счётчик и список всегда согласованы. Событие, пришедшее до перечитывания
 * очереди, меняет состав через адресное чтение, а не через счётчик.
 */

/** События потока, меняющие состав очередей и счётчиков (D7). */
export const QUEUE_EVENT_TYPES: ReadonlySet<string> = new Set([
  'question.asked',
  'question.answered',
  'question.expired',
  'question.cancelled',
  'approval.requested',
  'approval.approved',
  'approval.denied',
  'approval.expired',
  'approval.cancelled',
  'notification.created',
]);

/**
 * Что дочитать после события: в потоке нет текстов записей.
 *
 * Вопросы читаются по проекту из события, подтверждения — по общей очереди
 * подтверждений. Если проект неизвестен, очередь перечитывается целиком.
 */
export type QueueFetchRequest =
  { kind: 'questions'; projectId: string } | { kind: 'approvals' } | { kind: 'full' };

/** Результат применения события к очередям. */
export interface QueuesEventResult {
  queues: WorkspaceQueues;
  request: QueueFetchRequest | null;
}

/**
 * Применяет событие потока к очередям.
 *
 * Закрытая запись убирается из списка сразу: она больше не ожидает человека.
 * Новая запись требует данных, поэтому событие возвращает адресное чтение.
 */
export function applyQueueEvent(
  queues: WorkspaceQueues,
  event: SurfaceStreamEvent,
): QueuesEventResult {
  const payload = event.payload ?? {};
  switch (event.type) {
    case 'question.asked': {
      const id = readString(payload, ['entity_id', 'question_id', 'id']);
      if (!id || queues.questions.some((item) => item.id === id)) {
        return { queues, request: null };
      }
      const projectId = readString(payload, ['project_id']);
      return {
        queues,
        request: projectId ? { kind: 'questions', projectId } : { kind: 'full' },
      };
    }
    case 'question.answered':
    case 'question.expired':
    case 'question.cancelled': {
      const id = readString(payload, ['entity_id', 'question_id', 'id']);
      if (!id) {
        return { queues, request: null };
      }
      return { queues: removeQuestion(queues, id), request: null };
    }
    case 'approval.requested': {
      const id = readString(payload, ['entity_id', 'approval_id', 'id']);
      if (!id || queues.approvals.some((item) => item.id === id)) {
        return { queues, request: null };
      }
      return { queues, request: { kind: 'approvals' } };
    }
    case 'approval.approved':
    case 'approval.denied':
    case 'approval.expired':
    case 'approval.cancelled': {
      const id = readString(payload, ['entity_id', 'approval_id', 'id']);
      if (!id) {
        return { queues, request: null };
      }
      return { queues: removeApproval(queues, id), request: null };
    }
    case 'notification.created': {
      // Уведомление персональное, а вопрос и подтверждение — общие: состав очереди
      // меняется по их событиям. Само уведомление требует перечитывания очереди.
      if (readString(payload, ['question_id'])) {
        return { queues, request: { kind: 'full' } };
      }
      if (readString(payload, ['approval_id'])) {
        return { queues, request: { kind: 'approvals' } };
      }
      return { queues, request: null };
    }
    default:
      return { queues, request: null };
  }
}

/** Добавляет данные вопроса, прочитанные адресно. */
export function mergeQuestion(queues: WorkspaceQueues, question: QueueQuestion): WorkspaceQueues {
  if (queues.questions.some((item) => item.id === question.id)) {
    return queues;
  }
  return recount({
    ...queues,
    questions: [...queues.questions, question],
  });
}

/** Добавляет данные подтверждения, прочитанные адресно. */
export function mergeApproval(
  queues: WorkspaceQueues,
  approval: ApprovalQueueItem,
): WorkspaceQueues {
  if (queues.approvals.some((item) => item.id === approval.id)) {
    return queues;
  }
  return recount({
    ...queues,
    approvals: [...queues.approvals, approval],
  });
}

/** Убирает вопрос: запись больше не ожидает человека. */
export function removeQuestion(queues: WorkspaceQueues, questionId: string): WorkspaceQueues {
  const questions = queues.questions.filter((item) => item.id !== questionId);
  if (questions.length === queues.questions.length) {
    return queues;
  }
  return recount({ ...queues, questions });
}

/** Убирает подтверждение: запись больше не ожидает решения. */
export function removeApproval(queues: WorkspaceQueues, approvalId: string): WorkspaceQueues {
  const approvals = queues.approvals.filter((item) => item.id !== approvalId);
  if (approvals.length === queues.approvals.length) {
    return queues;
  }
  return recount({ ...queues, approvals });
}

/** Пустая очередь: данных ещё нет, счётчики нулевые. */
export function emptyQueues(): WorkspaceQueues {
  return {
    questions: [],
    approvals: [],
    counts: { questions: 0, approvals: 0, approvals_by_kind: {} },
  };
}

/** Пересчитывает счётчики по спискам: счётчик равен числу записей. */
export function recount(queues: WorkspaceQueues): WorkspaceQueues {
  const approvalsByKind: Record<string, number> = {};
  for (const approval of queues.approvals) {
    approvalsByKind[approval.kind] = (approvalsByKind[approval.kind] ?? 0) + 1;
  }
  const counts: QueueCounts = {
    questions: queues.questions.length,
    approvals: queues.approvals.length,
    approvals_by_kind: approvalsByKind,
  };
  return { ...queues, counts };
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
