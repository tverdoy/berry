import { useEffect, useRef, useState } from 'react';

import type { AgentStreamEventType } from '../../api/types';
import { createStreamClient } from '../../assistant/stream-client';
import type { StreamClient, StreamStatus } from '../../assistant/stream-client';

/**
 * События потока, после которых карточка задачи перечитывается.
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

/** Ограничение буфера живого консольного вывода активного узла. */
const MAX_LIVE_CHARS = 16_000;

export interface TaskStreamOptions {
  workspaceId: string;
  projectId: string;
  /** Сессия активного шага: в ней приходят вопросы, подтверждения и живой вывод. */
  sessionId: string | null;
  /** Перечитывание карточки задачи. */
  onRefresh: () => void;
}

export interface TaskStream {
  status: StreamStatus;
  error: string | null;
  /** Поток рассуждений (`thinking` / `reasoning_delta`) активного узла. */
  liveThinking: string;
  /** Поток вывода тулзов (`tool_output_chunk` / `shell_exec`) активного узла. */
  liveShellOutput: string;
}

/**
 * Подписка на поток сессии активного шага: живой `thinking`, `tool_output_chunk`
 * и обновление карточки при событиях ожиданий и завершения хода (D14, 9.6).
 */
export function useTaskStream({
  workspaceId,
  projectId,
  sessionId,
  onRefresh,
}: TaskStreamOptions): TaskStream {
  const [status, setStatus] = useState<StreamStatus>('idle');
  const [error, setError] = useState<string | null>(null);
  const [liveThinking, setLiveThinking] = useState('');
  const [liveShellOutput, setLiveShellOutput] = useState('');

  const refreshRef = useRef(onRefresh);
  useEffect(() => {
    refreshRef.current = onRefresh;
  }, [onRefresh]);

  const clientRef = useRef<StreamClient | null>(null);

  useEffect(() => {
    setLiveThinking('');
    setLiveShellOutput('');
    if (!workspaceId || !projectId || !sessionId) {
      setStatus('idle');
      setError(null);
      return undefined;
    }

    const client = createStreamClient({
      path: `/workspaces/${workspaceId}/projects/${projectId}/agent-sessions/${sessionId}/stream`,
      onFrame: (frame) => {
        if (frame.type === 'thinking') {
          const text = typeof frame.data['text'] === 'string' ? frame.data['text'] : '';
          if (text) {
            setLiveThinking((prev) => tailTrim(prev + text));
          }
        } else if (frame.type === 'tool_output_chunk') {
          const chunk =
            typeof frame.data['chunk'] === 'string'
              ? frame.data['chunk']
              : typeof frame.data['text'] === 'string'
                ? frame.data['text']
                : '';
          if (chunk) {
            setLiveShellOutput((prev) => tailTrim(prev + chunk));
          }
        } else if (frame.type === 'turn_started') {
          setLiveThinking('');
          setLiveShellOutput('');
        }
        if (REFRESH_EVENTS.includes(frame.type)) {
          refreshRef.current();
        }
      },
      onStatus: setStatus,
      onCursorExpired: () => {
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

  return { status, error, liveThinking, liveShellOutput };
}

function tailTrim(value: string): string {
  if (value.length <= MAX_LIVE_CHARS) {
    return value;
  }
  return value.slice(value.length - MAX_LIVE_CHARS);
}
