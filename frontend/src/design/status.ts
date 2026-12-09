import type { GlyphName } from './glyphs';

/**
 * Карта статусов на битмап-глифы (design.md, D5, спека `design-language`).
 *
 * Статусы задач, шагов, нод, прогонов, ходов, вызовов тулзов и подтверждений
 * сводятся к семи видам. Вид определяет глиф и тон: смысл передают форма глифа
 * и подпись, цвет — только усиление. Сигнальный акцент — только у ожидания человека.
 */

export type StatusKind =
  'idle' | 'queued' | 'running' | 'waiting' | 'blocked' | 'error' | 'done' | 'cancelled';

export type StatusTone = 'neutral' | 'running' | 'waiting' | 'danger' | 'success' | 'muted';

const KIND_BY_STATUS: Record<string, StatusKind> = {
  // Ожидание и новые.
  new: 'idle',
  draft: 'idle',
  idle: 'idle',
  pending: 'queued',
  queued: 'queued',
  scheduled: 'queued',
  proposed: 'queued',
  open: 'queued',
  // В работе.
  in_progress: 'running',
  running: 'running',
  active: 'running',
  streaming: 'running',
  executing: 'running',
  retrying: 'running',
  connecting: 'running',
  recovering: 'running',
  live: 'running',
  triaged: 'running',
  // Ждёт человека.
  blocked_on_human: 'waiting',
  awaiting_acceptance: 'waiting',
  waiting_human: 'waiting',
  waiting: 'waiting',
  awaiting_approval: 'waiting',
  needs_approval: 'waiting',
  requested: 'waiting',
  // Блокировка и ошибки.
  blocked: 'blocked',
  paused: 'blocked',
  budget_exhausted: 'blocked',
  failed: 'error',
  error: 'error',
  denied: 'error',
  rejected: 'error',
  timed_out: 'error',
  expired: 'cancelled',
  // Готово.
  done: 'done',
  succeeded: 'done',
  completed: 'done',
  approved: 'done',
  answered: 'done',
  accepted: 'done',
  converted: 'done',
  merged: 'done',
  // Отменено.
  cancelled: 'cancelled',
  canceled: 'cancelled',
  skipped: 'cancelled',
  dismissed: 'cancelled',
  revoked: 'cancelled',
  stopped: 'cancelled',
  superseded: 'cancelled',
};

const GLYPH_BY_KIND: Record<StatusKind, GlyphName> = {
  idle: 'idle',
  queued: 'queued',
  running: 'running',
  waiting: 'waiting',
  blocked: 'blocked',
  error: 'error',
  done: 'done',
  cancelled: 'cancelled',
};

const TONE_BY_KIND: Record<StatusKind, StatusTone> = {
  idle: 'neutral',
  queued: 'neutral',
  running: 'running',
  waiting: 'waiting',
  blocked: 'danger',
  error: 'danger',
  done: 'success',
  cancelled: 'muted',
};

/** Вид статуса: неизвестный статус считается ожидающим. */
export function statusKind(status: string | null | undefined): StatusKind {
  if (!status) {
    return 'idle';
  }
  return KIND_BY_STATUS[status] ?? 'queued';
}

/** Глиф статуса. */
export function statusGlyph(status: string | null | undefined): GlyphName {
  return GLYPH_BY_KIND[statusKind(status)];
}

/** Тон статуса. */
export function statusTone(status: string | null | undefined): StatusTone {
  return TONE_BY_KIND[statusKind(status)];
}
