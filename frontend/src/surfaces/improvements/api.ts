import { apiRequest } from '../../api/client';
import type {
  ImprovementCard,
  ImprovementDecision,
  ImprovementStatus,
  ImprovementSummary,
} from '../../api/types';
import { normalizeImprovementCard, normalizeImprovementList } from './improvements-model';

/**
 * Клиент предложений улучшения: список, карточка, решение и превращение в задачу (D15).
 *
 * Список отдаётся по проекту, карточка — по идентификатору предложения. Решение и
 * превращение в задачу меняют состояние: ответ содержит обновлённую карточку, поэтому
 * интерфейс показывает то, что сохранил сервер.
 *
 * Право проверяет backend (`imp.read`, `imp.triage`, `task.create`), поэтому клиент
 * не спрашивает роль участника: решение о доступе принимает сервер.
 */

/** Размер списка предложений по умолчанию. */
export const DEFAULT_IMPROVEMENTS_LIMIT = 50;

export interface ImprovementListQuery {
  /** Статус предложения: пусто — все статусы. */
  status?: ImprovementStatus | '';
  limit?: number;
  offset?: number;
}

/** Предложения проекта от новых к старым. */
export function listImprovements(
  projectId: string,
  query: ImprovementListQuery = {},
): Promise<ImprovementSummary[]> {
  return apiRequest<unknown>('/improvements', {
    query: {
      project_id: projectId,
      status: query.status || undefined,
      limit: query.limit ?? DEFAULT_IMPROVEMENTS_LIMIT,
      offset: query.offset ?? 0,
    },
  }).then((raw) => normalizeImprovementList(raw));
}

/** Карточка предложения: доказательства, находки и связанные задачи. */
export function getImprovement(impId: string): Promise<ImprovementCard> {
  return apiRequest<unknown>(`/improvements/${impId}`).then((raw) => normalizeImprovementCard(raw));
}

/** Решение человека по предложению: принять или отклонить с комментарием (D8). */
export function decideImprovement(
  impId: string,
  decision: ImprovementDecision,
  comment: string | null,
): Promise<ImprovementCard> {
  return apiRequest<unknown>(`/improvements/${impId}/decision`, {
    method: 'POST',
    body: { decision, comment },
  }).then((raw) => normalizeImprovementCard(raw));
}

/** Превращение принятого предложения в задачу доски (D9). */
export function convertImprovement(impId: string): Promise<ImprovementCard> {
  return apiRequest<unknown>(`/improvements/${impId}/convert`, { method: 'POST' }).then((raw) =>
    normalizeImprovementCard(raw),
  );
}
