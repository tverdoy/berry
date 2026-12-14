/**
 * Представления офисных карточек переписки: вопрос человеку, приёмка задачи и ссылка
 * на поверхность (D5, D6, D14).
 *
 * Данные приходят двумя путями: списками API (ожидающие вопросы и подтверждения проекта)
 * и событиями потока сессии. Событие потока главнее там, где оно свежее: статус, ответ
 * и решение обновляются сразу, без ожидания ответа API.
 */

import type {
  ApprovalQueueItem,
  ApprovalStatus,
  ProjectQuestion,
  QuestionStatus,
  SurfaceKind,
} from '../api/types';
import type { ApprovalEvent, QuestionEvent, SurfaceOpenEvent } from './stream-events';

/** Вопрос человеку в переписке. */
export interface QuestionView {
  id: string;
  task_id: string | null;
  step_id: string | null;
  question: string;
  context: string | null;
  status: QuestionStatus;
  answer: string | null;
  answered_by: string | null;
  asked_at: string | null;
  expires_at: string | null;
  answered_at: string | null;
}

/** Приёмка задачи в переписке: описание результата, срок и решение. */
export interface AcceptanceView {
  id: string;
  task_id: string | null;
  step_id: string | null;
  summary: string | null;
  status: ApprovalStatus;
  requested_at: string | null;
  expires_at: string | null;
  decided_at: string | null;
  decided_by: string | null;
  comment: string | null;
}

/**
 * Подтверждение версии плана в переписке: описание изменений, срок и решение (D7).
 *
 * Карточка появляется из очереди подтверждений по фильтру вида `plan_change`
 * и обновляется по событию потока `approval_resolved`.
 */
export interface PlanVersionView {
  id: string;
  task_id: string | null;
  run_id: string | null;
  plan_version_id: string | null;
  summary: string | null;
  status: ApprovalStatus;
  requested_at: string | null;
  expires_at: string | null;
  decided_at: string | null;
  decided_by: string | null;
  comment: string | null;
}

/** Ссылка на поверхность проекта из события потока `surface_open`. */
export interface SurfaceLinkView {
  /** Ключ карточки: порядковый номер кадра потока. */
  key: string;
  surface: SurfaceKind | null;
  path: string;
  task_id: string | null;
  /** Ход ассистента, в рамках которого открыта поверхность. */
  turn_id?: string | null;
}

/** Сводит ожидающие вопросы из API и состояния из событий потока. */
export function mergeQuestionViews(
  records: Map<string, ProjectQuestion>,
  events: Map<string, QuestionEvent>,
): QuestionView[] {
  const views = new Map<string, QuestionView>();

  for (const record of records.values()) {
    views.set(record.id, {
      id: record.id,
      task_id: record.task_id,
      step_id: record.step_id,
      question: record.question,
      context: record.context,
      status: record.status,
      answer: record.answer,
      answered_by: record.answered_by,
      asked_at: record.asked_at,
      expires_at: record.expires_at,
      answered_at: record.answered_at,
    });
  }

  for (const [id, event] of events) {
    const current = views.get(id);
    views.set(id, {
      id,
      task_id: event.task_id ?? current?.task_id ?? null,
      step_id: event.step_id ?? current?.step_id ?? null,
      question: event.question ?? current?.question ?? '',
      context: event.context ?? current?.context ?? null,
      status: event.status ?? current?.status ?? 'pending',
      answer: event.answer ?? current?.answer ?? null,
      answered_by: event.answered_by ?? current?.answered_by ?? null,
      asked_at: current?.asked_at ?? null,
      expires_at: event.expires_at ?? current?.expires_at ?? null,
      answered_at: event.answered_at ?? current?.answered_at ?? null,
    });
  }

  return [...views.values()].sort((left, right) => {
    const leftTime = left.asked_at ?? '';
    const rightTime = right.asked_at ?? '';
    if (leftTime !== rightTime) {
      return leftTime.localeCompare(rightTime);
    }
    return left.id.localeCompare(right.id);
  });
}

/** Сводит ожидающие приёмки из API и решения из событий потока. */
export function mergeAcceptanceViews(
  records: Map<string, ApprovalQueueItem>,
  events: Map<string, ApprovalEvent>,
): AcceptanceView[] {
  const views = new Map<string, AcceptanceView>();

  for (const record of records.values()) {
    if (record.kind !== 'task_acceptance') {
      continue;
    }
    views.set(record.id, {
      id: record.id,
      task_id: record.task_id,
      step_id: record.step_id,
      summary: record.summary,
      status: record.status,
      requested_at: record.requested_at,
      expires_at: record.expires_at,
      decided_at: record.decided_at,
      decided_by: record.decided_by,
      comment: record.comment,
    });
  }

  for (const [id, event] of events) {
    // Подтверждение версии плана — не приёмка задачи: у него своя карточка (D7).
    if (event.kind !== 'task_acceptance') {
      continue;
    }
    const current = views.get(id);
    views.set(id, {
      id,
      task_id: event.task_id ?? current?.task_id ?? null,
      step_id: event.step_id ?? current?.step_id ?? null,
      summary: event.summary ?? current?.summary ?? null,
      status: event.status ?? current?.status ?? 'pending',
      requested_at: current?.requested_at ?? null,
      expires_at: event.expires_at ?? current?.expires_at ?? null,
      decided_at: event.decided_at ?? current?.decided_at ?? null,
      decided_by: event.decided_by ?? current?.decided_by ?? null,
      comment: event.comment ?? current?.comment ?? null,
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

/**
 * Сводит ожидающие подтверждения версий плана из очереди и решения из потока.
 *
 * Очередь отдаёт только записи вида `plan_change` (фильтр очереди), события
 * потока добавляют решение: итоговый статус приходит без ожидания ответа API.
 */
export function mergePlanVersionViews(
  records: Map<string, ApprovalQueueItem>,
  events: Map<string, ApprovalEvent>,
): PlanVersionView[] {
  const views = new Map<string, PlanVersionView>();

  for (const record of records.values()) {
    if (record.kind !== 'plan_change') {
      continue;
    }
    views.set(record.id, {
      id: record.id,
      task_id: record.task_id ?? null,
      run_id: record.run_id ?? null,
      plan_version_id: record.plan_version_id ?? null,
      summary: record.summary ?? null,
      status: record.status,
      requested_at: record.requested_at ?? null,
      expires_at: record.expires_at ?? null,
      decided_at: record.decided_at ?? null,
      decided_by: record.decided_by ?? null,
      comment: record.comment ?? null,
    });
  }

  for (const [id, event] of events) {
    if (event.kind !== 'plan_change') {
      continue;
    }
    const current = views.get(id);
    views.set(id, {
      id,
      task_id: event.task_id ?? current?.task_id ?? null,
      run_id: event.run_id ?? current?.run_id ?? null,
      plan_version_id: event.plan_version_id ?? current?.plan_version_id ?? null,
      summary: event.summary ?? current?.summary ?? null,
      status: event.status ?? current?.status ?? 'pending',
      requested_at: current?.requested_at ?? null,
      expires_at: event.expires_at ?? current?.expires_at ?? null,
      decided_at: event.decided_at ?? current?.decided_at ?? null,
      decided_by: event.decided_by ?? current?.decided_by ?? null,
      comment: event.comment ?? current?.comment ?? null,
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

/** Карточка ссылки на поверхность из события потока, привязанная к ходу. */
export function toSurfaceLinkView(
  key: string,
  event: SurfaceOpenEvent,
  turnId?: string | null,
): SurfaceLinkView {
  return {
    key,
    surface: event.surface,
    path: event.path,
    task_id: event.task_id,
    turn_id: turnId ?? null,
  };
}
