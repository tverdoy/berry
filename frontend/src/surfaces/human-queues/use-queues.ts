import { useCallback, useEffect, useRef, useState } from 'react';

import { ApiError, errorMessage } from '../../api/client';
import type { SurfaceStreamEvent, WorkspaceQueues } from '../../api/types';
import { fetchPendingApprovals, fetchPendingQuestions, fetchWorkspaceQueues } from './api';
import type { QueuesQuery } from './api';
import {
  applyQueueEvent,
  emptyQueues,
  mergeApproval,
  mergeQuestion,
  removeApproval as removeApprovalFromQueues,
  removeQuestion as removeQuestionFromQueues,
} from './queue-events';
import type { QueueFetchRequest } from './queue-events';

/**
 * Очереди workspace: загрузка, обновление по событиям потока и действие человека.
 *
 * Состав и счётчики меняются по событиям журнала: закрытая запись убирается
 * сразу, новая — после адресного чтения, потому что в потоке нет текстов
 * записей. Чтения собираются в одну пачку: поток присылает события пачками, и
 * каждое из них не должно порождать свой запрос.
 */

export interface QueuesState {
  queues: WorkspaceQueues | null;
  loading: boolean;
  error: string | null;
  /** Нет права читать очередь: показывается состояние «нет прав». */
  forbidden: boolean;
  reload: () => Promise<void>;
  /** Применяет событие потока: очередь и счётчики меняются без перезагрузки. */
  applyEvent: (event: SurfaceStreamEvent) => void;
  /** Убирает вопрос из очереди и уменьшает счётчик. */
  removeQuestion: (questionId: string) => void;
  /** Убирает подтверждение из очереди и уменьшает счётчик. */
  removeApproval: (approvalId: string) => void;
}

/** Прочитанные, но ещё не применённые данные очередей. */
interface PendingReads {
  /** Проекты, из которых читаются ожидающие вопросы. */
  projects: Set<string>;
  /** Нужно прочитать ожидающие подтверждения. */
  approvals: boolean;
  /** Нужно перечитать очередь целиком. */
  full: boolean;
}

function emptyPendingReads(): PendingReads {
  return { projects: new Set(), approvals: false, full: false };
}

export function useQueues(workspaceId: string, query: QueuesQuery, enabled: boolean): QueuesState {
  const [queues, setQueues] = useState<WorkspaceQueues | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [forbidden, setForbidden] = useState(false);

  const requestRef = useRef(0);
  const queryRef = useRef(query);
  queryRef.current = query;
  const queuesRef = useRef<WorkspaceQueues | null>(null);
  const pendingRef = useRef<PendingReads>(emptyPendingReads());
  const timerRef = useRef<number | null>(null);

  const applyQueues = useCallback((next: WorkspaceQueues | null) => {
    queuesRef.current = next;
    setQueues(next);
  }, []);

  const reload = useCallback(async () => {
    if (!workspaceId || !enabled) {
      setLoading(false);
      return;
    }
    const requestId = ++requestRef.current;
    setLoading(true);
    try {
      const value = await fetchWorkspaceQueues(workspaceId, queryRef.current);
      if (requestId !== requestRef.current) {
        return;
      }
      applyQueues(value);
      setError(null);
      setForbidden(false);
    } catch (cause) {
      if (requestId !== requestRef.current) {
        return;
      }
      applyQueues(null);
      if (cause instanceof ApiError && cause.status === 403) {
        setForbidden(true);
        setError(null);
        return;
      }
      setForbidden(false);
      setError(errorMessage(cause));
    } finally {
      if (requestId === requestRef.current) {
        setLoading(false);
      }
    }
  }, [workspaceId, enabled, applyQueues]);

  /**
   * Дочитывает данные записей, о которых пришло событие.
   *
   * В потоке нет текстов записей, поэтому текст вопроса и описание
   * подтверждения читаются адресным запросом и добавляются в список локально.
   */
  const readItems = useCallback(
    async (pending: PendingReads): Promise<void> => {
      try {
        if (pending.full) {
          await reload();
          return;
        }
        let current = queuesRef.current ?? emptyQueues();
        if (pending.approvals) {
          for (const approval of await fetchPendingApprovals()) {
            current = mergeApproval(current, approval);
          }
        }
        for (const projectId of pending.projects) {
          for (const question of await fetchPendingQuestions(projectId)) {
            current = mergeQuestion(current, question);
          }
        }
        applyQueues(current);
      } catch {
        // Адресное чтение не удалось: состав очереди уточнится следующим событием.
      }
    },
    [reload, applyQueues],
  );

  /** Ставит чтения в очередь и запускает их одной пачкой. */
  const scheduleRead = useCallback(
    (request: QueueFetchRequest): void => {
      const pending = pendingRef.current;
      if (request.kind === 'full') {
        pending.full = true;
      } else if (request.kind === 'approvals') {
        pending.approvals = true;
      } else {
        pending.projects.add(request.projectId);
      }
      if (timerRef.current !== null) {
        return;
      }
      timerRef.current = setTimeout(() => {
        timerRef.current = null;
        const batch = pendingRef.current;
        pendingRef.current = emptyPendingReads();
        void readItems(batch);
      }, 0);
    },
    [readItems],
  );

  const applyEvent = useCallback(
    (event: SurfaceStreamEvent): void => {
      if (queryRef.current.project_id) {
        // Очередь сужена до проекта: её состав знает только сервер.
        void reload();
        return;
      }
      const result = applyQueueEvent(queuesRef.current ?? emptyQueues(), event);
      if (result.queues !== queuesRef.current) {
        applyQueues(result.queues);
      }
      if (result.request) {
        scheduleRead(result.request);
      }
    },
    [reload, applyQueues, scheduleRead],
  );

  const projectId = query.project_id ?? '';
  const kind = query.kind ?? '';

  useEffect(() => {
    void reload();
  }, [reload, projectId, kind]);

  useEffect(
    () => () => {
      if (timerRef.current !== null) {
        clearTimeout(timerRef.current);
        timerRef.current = null;
      }
    },
    [],
  );

  const removeQuestion = useCallback(
    (questionId: string) => {
      const current = queuesRef.current;
      if (current) {
        applyQueues(removeQuestionFromQueues(current, questionId));
      }
    },
    [applyQueues],
  );

  const removeApproval = useCallback(
    (approvalId: string) => {
      const current = queuesRef.current;
      if (current) {
        applyQueues(removeApprovalFromQueues(current, approvalId));
      }
    },
    [applyQueues],
  );

  return { queues, loading, error, forbidden, reload, applyEvent, removeQuestion, removeApproval };
}
