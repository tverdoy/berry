import type { ApprovalKind } from '../../api/types';
import type { SurfaceStreamStatus } from '../stream-client';

/**
 * Названия видов подтверждения в очереди человека.
 *
 * Вид приходит из сервера строкой, поэтому словарь допускает новые виды: неизвестный
 * вид показывается как есть, а не теряется.
 */
export const APPROVAL_KIND_LABELS: Record<string, string> = {
  tool_call: 'Вызов тулза',
  task_acceptance: 'Приёмка задачи',
  plan_change: 'Изменение плана',
};

/** Название вида подтверждения: известное или как есть. */
export function approvalKindLabel(kind: string): string {
  return APPROVAL_KIND_LABELS[kind] ?? kind;
}

/** Варианты фильтра по виду подтверждения. */
export const APPROVAL_KIND_FILTERS: readonly { value: ApprovalKind | 'all'; label: string }[] = [
  { value: 'all', label: 'Все виды' },
  { value: 'tool_call', label: 'Вызов тулза' },
  { value: 'task_acceptance', label: 'Приёмка задачи' },
  { value: 'plan_change', label: 'Изменение плана' },
];

/** Названия статусов подтверждения в очереди. */
export const APPROVAL_STATUS_LABELS: Record<string, string> = {
  pending: 'ожидает решения',
  approved: 'подтверждено',
  denied: 'отклонено',
  expired: 'просрочено',
  cancelled: 'отменено',
};

/** Тон метки статуса: узор дизайн-системы, а не только цвет. */
export const APPROVAL_STATUS_TONES: Record<
  string,
  'neutral' | 'accent' | 'success' | 'running' | 'warning' | 'danger'
> = {
  pending: 'running',
  approved: 'success',
  denied: 'danger',
  expired: 'warning',
  cancelled: 'neutral',
};

/** Человекочитаемый статус потока событий очереди. */
export const STREAM_STATUS_LABELS: Record<SurfaceStreamStatus, string> = {
  idle: 'поток не запущен',
  connecting: 'подключение',
  live: 'поток активен',
  recovering: 'переподключение',
  stopped: 'поток остановлен',
};
