import { useCallback, useEffect, useRef, useState } from 'react';

import { ApiError, errorMessage } from '../../api/client';
import { getTaskCard } from '../../api/office';
import type { TaskCard } from '../../api/types';

export interface TaskCardResource {
  card: TaskCard | null;
  /** Идёт первая загрузка карточки. */
  loading: boolean;
  error: string | null;
  /** Задача не найдена или принадлежит чужому workspace (404 от API). */
  notFound: boolean;
  reload: () => Promise<void>;
}

/**
 * Карточка задачи: данные, загрузка, ошибка и состояние «задача не найдена».
 *
 * Отдельный хук, а не `useResource`: поверхности нужны два разных отказа —
 * «задача не найдена» (404) и остальные ошибки, — а при неудачном живом
 * обновлении последняя карточка остаётся на экране вместе с сообщением.
 */
export function useTaskCard(taskId: string): TaskCardResource {
  const [card, setCard] = useState<TaskCard | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [notFound, setNotFound] = useState(false);

  // Номер актуального запроса: ответ устаревшего запроса не применяется.
  const requestRef = useRef(0);

  const load = useCallback(async (): Promise<void> => {
    const requestId = ++requestRef.current;
    try {
      const value = await getTaskCard(taskId);
      if (requestId !== requestRef.current) return;
      setCard(value);
      setError(null);
      setNotFound(false);
    } catch (cause) {
      if (requestId !== requestRef.current) return;
      setError(errorMessage(cause));
      setNotFound(cause instanceof ApiError && cause.status === 404);
    } finally {
      if (requestId === requestRef.current) setLoading(false);
    }
  }, [taskId]);

  // Смена задачи: карточка прежней задачи не показывается.
  useEffect(() => {
    setCard(null);
    setLoading(true);
    setError(null);
    setNotFound(false);
    void load();
  }, [load]);

  const reload = useCallback(async (): Promise<void> => {
    await load();
  }, [load]);

  return { card, loading, error, notFound, reload };
}
