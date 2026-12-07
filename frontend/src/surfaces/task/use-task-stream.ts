import { useEffect, useRef, useState } from 'react';

import type { AgentStreamEventType } from '../../api/types';
import { createStreamClient } from '../../assistant/stream-client';
import type { StreamClient, StreamStatus } from '../../assistant/stream-client';

/**
 * События потока, после которых карточка задачи перечитывается.
 *
 * Вопросы и подтверждения меняют состояние задачи, а завершение хода — статус
 * шага: во всех случаях карточка обновляется без перезагрузки страницы (D14).
 */
const REFRESH_EVENTS: readonly AgentStreamEventType[] = [
  'question_asked',
  'question_answered',
  'approval_requested',
  'approval_resolved',
  'turn_completed',
  'turn_failed',
  'turn_cancelled',
];

export interface TaskStreamOptions {
  workspaceId: string;
  projectId: string;
  /** Сессия активного шага: в ней приходят вопросы и подтверждения. */
  sessionId: string | null;
  /** Перечитывание карточки задачи. */
  onRefresh: () => void;
}

export interface TaskStream {
  status: StreamStatus;
  error: string | null;
}

/**
 * Подписка на поток сессии активного шага (D14).
 *
 * Используется общий клиент потока переписки: второй клиент не нужен.
 */
export function useTaskStream({
  workspaceId,
  projectId,
  sessionId,
  onRefresh,
}: TaskStreamOptions): TaskStream {
  const [status, setStatus] = useState<StreamStatus>('idle');
  const [error, setError] = useState<string | null>(null);

  const refreshRef = useRef(onRefresh);
  useEffect(() => {
    refreshRef.current = onRefresh;
  }, [onRefresh]);

  const clientRef = useRef<StreamClient | null>(null);

  useEffect(() => {
    if (!workspaceId || !projectId || !sessionId) {
      setStatus('idle');
      setError(null);
      return;
    }

    const client = createStreamClient({
      path: `/workspaces/${workspaceId}/projects/${projectId}/agent-sessions/${sessionId}/stream`,
      onFrame: (frame) => {
        if (REFRESH_EVENTS.includes(frame.type)) {
          refreshRef.current();
        }
      },
      onStatus: setStatus,
      onCursorExpired: () => {
        // Истёкший курсор: карточка перечитывается, поток начинается заново.
        refreshRef.current();
        clientRef.current?.start(0);
      },
      onError: (message) => setError(message),
    });
    clientRef.current = client;
    client.start(0);

    return () => {
      client.stop();
      clientRef.current = null;
    };
  }, [workspaceId, projectId, sessionId]);

  return { status, error };
}
