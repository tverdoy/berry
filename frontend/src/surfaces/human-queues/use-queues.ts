import { useCallback, useEffect, useRef, useState } from 'react';

import { errorMessage } from '../../api/client';
import type { WorkspaceQueues } from '../../api/types';
import { fetchWorkspaceQueues } from './api';
import type { QueuesQuery } from './api';

/**
 * Очереди workspace: загрузка, локальное обновление после действия человека.
 *
 * Счётчики считаются из списков ответа, а после действия человека запись убирается
 * локально: очередь меняется без перезагрузки страницы, а сверка с сервером
 * происходит следующим перечитыванием.
 */

export interface QueuesState {
  queues: WorkspaceQueues | null;
  loading: boolean;
  error: string | null;
  reload: () => Promise<void>;
  /** Убирает вопрос из очереди и уменьшает счётчик. */
  removeQuestion: (questionId: string) => void;
  /** Убирает подтверждение из очереди и уменьшает счётчик. */
  removeApproval: (approvalId: string) => void;
}

export function useQueues(workspaceId: string, query: QueuesQuery, enabled: boolean): QueuesState {
  const [queues, setQueues] = useState<WorkspaceQueues | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const requestRef = useRef(0);
  const queryRef = useRef(query);
  queryRef.current = query;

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
      setQueues(value);
      setError(null);
    } catch (cause) {
      if (requestId !== requestRef.current) {
        return;
      }
      setQueues(null);
      setError(errorMessage(cause));
    } finally {
      if (requestId === requestRef.current) {
        setLoading(false);
      }
    }
  }, [workspaceId, enabled]);

  const projectId = query.project_id ?? '';
  const kind = query.kind ?? '';

  useEffect(() => {
    void reload();
  }, [reload, projectId, kind]);

  const removeQuestion = useCallback((questionId: string) => {
    setQueues((current) => {
      if (!current) {
        return current;
      }
      const questions = current.questions.filter((item) => item.id !== questionId);
      if (questions.length === current.questions.length) {
        return current;
      }
      return {
        ...current,
        questions,
        counts: {
          ...current.counts,
          questions: Math.max(0, current.counts.questions - 1),
        },
      };
    });
  }, []);

  const removeApproval = useCallback((approvalId: string) => {
    setQueues((current) => {
      if (!current) {
        return current;
      }
      const approvals = current.approvals.filter((item) => item.id !== approvalId);
      if (approvals.length === current.approvals.length) {
        return current;
      }
      const removed = current.approvals.find((item) => item.id === approvalId);
      const byKind = { ...current.counts.approvals_by_kind };
      if (removed) {
        byKind[removed.kind] = Math.max(0, (byKind[removed.kind] ?? 1) - 1);
      }
      return {
        ...current,
        approvals,
        counts: {
          ...current.counts,
          approvals: Math.max(0, current.counts.approvals - 1),
          approvals_by_kind: byKind,
        },
      };
    });
  }, []);

  return { queues, loading, error, reload, removeQuestion, removeApproval };
}
