import { useCallback, useEffect, useRef, useState } from 'react';

import { ApiError, errorMessage } from '../../api/client';
import { getTaskWorkflowPlan, getTaskWorkflowRun } from '../../api/office';
import type { WorkflowPlanResponse, WorkflowRunResponse } from '../../api/types';

export interface WorkflowResource<T> {
  data: T | null;
  loading: boolean;
  error: string | null;
  /** Плана или прогона нет (404): это обычное состояние поверхности, а не ошибка. */
  notFound: boolean;
  reload: () => Promise<void>;
}

/**
 * План задачи: активная версия, ноды, рёбра, лимиты и история версий (D15).
 *
 * Отдельный хук, а не `useResource`: у задачи может не быть плана, и это
 * состояние «плана нет», а не ошибка загрузки.
 */
export function useTaskWorkflowPlan(taskId: string): WorkflowResource<WorkflowPlanResponse> {
  return useWorkflowResource(async () => {
    if (!taskId) {
      throw missingTaskError();
    }
    return getTaskWorkflowPlan(taskId);
  }, [taskId]);
}

/**
 * Прогон задачи: статус, текущая нода, счётчики, расход и попытки (D15).
 *
 * Отсутствие прогона — обычное состояние: задача может работать без плана (D15).
 */
export function useTaskWorkflowRun(taskId: string): WorkflowResource<WorkflowRunResponse> {
  return useWorkflowResource(async () => {
    if (!taskId) {
      throw missingTaskError();
    }
    return getTaskWorkflowRun(taskId);
  }, [taskId]);
}

/** Задача не указана: запрос не выполняется, состояние — «нет плана». */
function missingTaskError(): ApiError {
  return new ApiError({ status: 404, code: 'not_found', message: 'Задача не указана' });
}

/** Загрузка ресурса workflow: 404 отличается от остальных ошибок. */
function useWorkflowResource<T>(
  loader: () => Promise<T>,
  deps: readonly unknown[],
): WorkflowResource<T> {
  const [data, setData] = useState<T | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [notFound, setNotFound] = useState(false);

  const loaderRef = useRef(loader);
  useEffect(() => {
    loaderRef.current = loader;
  }, [loader]);

  // Номер актуального запроса: ответ устаревшего запроса не применяется.
  const requestRef = useRef(0);

  const load = useCallback(async (): Promise<void> => {
    const requestId = ++requestRef.current;
    try {
      const value = await loaderRef.current();
      if (requestId !== requestRef.current) return;
      setData(value);
      setError(null);
      setNotFound(false);
    } catch (cause) {
      if (requestId !== requestRef.current) return;
      setData(null);
      setNotFound(cause instanceof ApiError && cause.status === 404);
      setError(cause instanceof ApiError && cause.status === 404 ? null : errorMessage(cause));
    } finally {
      if (requestId === requestRef.current) setLoading(false);
    }
  }, []);

  const depsKey = JSON.stringify(deps);
  useEffect(() => {
    setData(null);
    setLoading(true);
    setError(null);
    setNotFound(false);
    void load();
  }, [load, depsKey]);

  const reload = useCallback(async (): Promise<void> => {
    await load();
  }, [load]);

  return { data, loading, error, notFound, reload };
}
