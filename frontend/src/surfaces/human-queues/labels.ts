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
