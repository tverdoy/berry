import { apiRequest } from '../../api/client';
import type {
  BoardHealthResponse,
  CooFindingKind,
  CooFindingStatus,
  CooFindingsResponse,
  CooMetricsResponse,
  CooSeverity,
} from '../../api/types';
import { normalizeCooFindings, normalizeCooMetrics } from './coo-model';

/**
 * Клиент COO: метрики проекта за окно и находки правил детекции (D15).
 *
 * Метрики читаются по окну закрытых суток: текущие сутки в ответ не входят,
 * а сам ответ помечает свежесть проекции (`consistency`, `lag_events`, `base_seq`).
 * Находки читаются с фильтрами по виду, серьёзности и статусу.
 *
 * Право на чтение проверяет backend (`coo.read`), поэтому клиент не спрашивает
 * роль участника: решение о доступе принимает сервер.
 */

/** Размер выборки находок по умолчанию. */
export const DEFAULT_FINDINGS_LIMIT = 100;

/** Окно чтения метрик по умолчанию: закрытые сутки базового окна. */
export const DEFAULT_WINDOW_DAYS = 14;

/** Верхняя граница окна чтения: столько же допускает маршрут метрик. */
export const MAX_WINDOW_DAYS = 90;

export interface CooMetricsQuery {
  /** Окно в сутках: от 1 до 90 закрытых суток. */
  days?: number;
}

export interface CooFindingsQuery {
  /** Вид находки: пусто — все виды. */
  kind?: CooFindingKind | '';
  /** Серьёзность находки: пусто — все уровни. */
  severity?: CooSeverity | '';
  /** Статус находки: пусто — все статусы. */
  status?: CooFindingStatus | '';
  /** Размер выборки. */
  limit?: number;
  /** Смещение для пагинации. */
  offset?: number;
}

/** Метрики проекта за окно закрытых суток с пометкой свежести проекции (D4). */
export function fetchCooMetrics(
  projectId: string,
  query: CooMetricsQuery = {},
): Promise<CooMetricsResponse> {
  return apiRequest<unknown>(`/projects/${projectId}/coo/metrics`, {
    query: { days: query.days },
  }).then((raw) => normalizeCooMetrics(raw));
}

/** Находки проекта: фильтры по виду, серьёзности и статусу (D15). */
export function fetchCooFindings(
  projectId: string,
  query: CooFindingsQuery = {},
): Promise<CooFindingsResponse> {
  return apiRequest<unknown>(`/projects/${projectId}/coo/findings`, {
    query: {
      kind: query.kind || undefined,
      severity: query.severity || undefined,
      status: query.status || undefined,
      limit: query.limit ?? DEFAULT_FINDINGS_LIMIT,
      offset: query.offset ?? 0,
    },
  }).then((raw) => normalizeCooFindings(raw));
}

/** Детерминированный снимок здоровья доски проекта без LLM (v2). */
export function fetchCooHealth(projectId: string): Promise<BoardHealthResponse> {
  return apiRequest<BoardHealthResponse>(`/projects/${projectId}/coo/health`);
}

/** Итог ручного запуска анализа COO (D11, D15). */
export interface CooAnalysisRunResult {
  project_id: string;
  analysis_id: string;
  status: string;
  window_start: string;
  window_end: string;
  findings_count: number;
  consistency: string | null;
  base_seq: number | null;
  created: boolean;
  session_id: string | null;
  turn_id: string | null;
}

/** Ручной запуск анализа COO по проекту: право `coo.run` проверяет backend. */
export function runCooAnalysis(projectId: string): Promise<CooAnalysisRunResult> {
  return apiRequest<CooAnalysisRunResult>(`/projects/${projectId}/coo/analysis`, {
    method: 'POST',
  });
}
