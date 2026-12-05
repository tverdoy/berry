import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

import { errorMessage } from '../api/client';
import type { AgentMessage, AgentSessionTotals, AgentTurn, AgentUsage } from '../api/types';
import {
  cancelTurn,
  fetchMessages,
  fetchSession,
  fetchTotals,
  fetchUsage,
  sendMessage,
} from './api';
import { createStreamClient } from './stream-client';
import type { AgentStreamFrame, StreamClient, StreamStatus } from './stream-client';

/** Размер страницы истории: столько сообщений клиент держит за один запрос. */
const MESSAGE_PAGE_SIZE = 20;

/** Итог хода, который клиент показывает у сообщения ассистента. */
export interface TurnOutcome {
  kind: 'failed' | 'cancelled';
  code: string | null;
}

export interface AgentChat {
  messages: AgentMessage[];
  activeTurn: AgentTurn | null;
  streaming: { turnId: string; text: string } | null;
  usageByTurn: Map<string, AgentUsage>;
  outcomes: Map<string, TurnOutcome>;
  totals: AgentSessionTotals | null;
  connection: StreamStatus;
  error: string | null;
  /** Сессия выбрана и её история загружена: можно принимать сообщения. */
  loaded: boolean;
  hasMoreHistory: boolean;
  loadingHistory: boolean;
  loadOlder: () => Promise<void>;
  send: (content: string) => Promise<void>;
  cancel: () => Promise<void>;
}

interface ChatParams {
  workspaceId: string;
  projectId: string;
  sessionId: string | null;
}

/**
 * Состояние переписки сессии: сообщения, поток, токены и стоимость.
 *
 * Источник истины — сервер: накопленный текст потока показывается как живой
 * ответ, а по завершении хода заменяется итоговым сообщением с идентификатором
 * сервера. Обрыв потока не теряет фрагменты: клиент переподключается с
 * последнего полученного seq.
 */
export function useAgentChat({ workspaceId, projectId, sessionId }: ChatParams): AgentChat {
  const [messages, setMessages] = useState<AgentMessage[]>([]);
  const [activeTurn, setActiveTurn] = useState<AgentTurn | null>(null);
  const [streaming, setStreaming] = useState<{ turnId: string; text: string } | null>(null);
  const [usage, setUsage] = useState<AgentUsage[]>([]);
  const [outcomes, setOutcomes] = useState<Map<string, TurnOutcome>>(new Map());
  const [totals, setTotals] = useState<AgentSessionTotals | null>(null);
  const [connection, setConnection] = useState<StreamStatus>('idle');
  const [loaded, setLoaded] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [hasMoreHistory, setHasMoreHistory] = useState(false);
  const [nextBeforeSeq, setNextBeforeSeq] = useState<number | null>(null);
  const [loadingHistory, setLoadingHistory] = useState(false);

  // Ходы, у которых уже есть итоговое сообщение: их события потока не повторяют вывод.
  const completedTurnsRef = useRef<Set<string>>(new Set());
  const streamRef = useRef<StreamClient | null>(null);
  const handlersRef = useRef<{
    frame: (frame: AgentStreamFrame) => void;
    cursorExpired: () => void;
  }>({ frame: () => undefined, cursorExpired: () => undefined });

  const markCompletedTurns = useCallback((items: AgentMessage[]): void => {
    for (const message of items) {
      if (message.turn_id && (message.role === 'assistant' || message.role === 'summary')) {
        completedTurnsRef.current.add(message.turn_id);
      }
    }
  }, []);

  const loadSession = useCallback(async (): Promise<void> => {
    if (!sessionId) {
      return;
    }
    try {
      const [detail, page, usageRows, sessionTotals] = await Promise.all([
        fetchSession(workspaceId, projectId, sessionId),
        fetchMessages(workspaceId, projectId, sessionId, { limit: MESSAGE_PAGE_SIZE }),
        fetchUsage(workspaceId, projectId, sessionId),
        fetchTotals(workspaceId, projectId, sessionId),
      ]);
      setMessages((current) => mergeMessages(current, page.messages));
      setActiveTurn(detail.active_turn);
      setUsage(usageRows);
      setTotals(sessionTotals);
      setHasMoreHistory(page.has_more);
      setNextBeforeSeq(page.next_before_seq);
      markCompletedTurns(page.messages);
      setLoaded(true);
      setError(null);
    } catch (cause) {
      setError(errorMessage(cause));
    }
  }, [workspaceId, projectId, sessionId, markCompletedTurns]);

  const refreshActiveTurn = useCallback(async (): Promise<void> => {
    if (!sessionId) {
      return;
    }
    try {
      const detail = await fetchSession(workspaceId, projectId, sessionId);
      setActiveTurn(detail.active_turn);
    } catch {
      // Состояние хода не критично: поток продолжит работу и придёт итог хода.
    }
  }, [workspaceId, projectId, sessionId]);

  const handleFrame = useCallback(
    (frame: AgentStreamFrame): void => {
      const turnId = frame.turnId;
      if (!turnId) {
        return;
      }

      if (frame.type === 'turn_started') {
        // Старый ход из перечитанной истории вывода не повторяет.
        if (completedTurnsRef.current.has(turnId)) {
          return;
        }
        setStreaming({ turnId, text: '' });
        void refreshActiveTurn();
        return;
      }

      if (frame.type === 'delta') {
        const text = typeof frame.data['text'] === 'string' ? frame.data['text'] : '';
        setStreaming((current) =>
          current && current.turnId === turnId
            ? { ...current, text: current.text + text }
            : current,
        );
        return;
      }

      // Итог хода: накопленный текст заменяется итоговым сообщением с сервера.
      completedTurnsRef.current.add(turnId);
      setStreaming((current) => (current?.turnId === turnId ? null : current));
      setActiveTurn((current) => (current?.id === turnId ? null : current));
      if (frame.type === 'turn_failed') {
        const code = typeof frame.data['error_code'] === 'string' ? frame.data['error_code'] : null;
        setOutcomes((current) => new Map(current).set(turnId, { kind: 'failed', code }));
      } else if (frame.type === 'turn_cancelled') {
        setOutcomes((current) => new Map(current).set(turnId, { kind: 'cancelled', code: null }));
      }
      void loadSession();
    },
    [loadSession, refreshActiveTurn],
  );

  const handleCursorExpired = useCallback(async (): Promise<void> => {
    // Курсор истёк: перечитываем историю и восстанавливаем поток с начала.
    await loadSession();
    streamRef.current?.start(0);
  }, [loadSession]);

  useEffect(() => {
    handlersRef.current = { frame: handleFrame, cursorExpired: handleCursorExpired };
  }, [handleFrame, handleCursorExpired]);

  // Смена сессии: состояние переписки начинается заново.
  useEffect(() => {
    setMessages([]);
    setStreaming(null);
    setActiveTurn(null);
    setUsage([]);
    setOutcomes(new Map());
    setTotals(null);
    setHasMoreHistory(false);
    setNextBeforeSeq(null);
    setError(null);
    completedTurnsRef.current = new Set();
    setLoaded(false);
    if (!sessionId) {
      return;
    }
    void loadSession();
  }, [sessionId, loadSession]);

  // Поток сессии: курсор, переподключение и восстановление по истёкшему курсору.
  useEffect(() => {
    if (!sessionId) {
      setConnection('idle');
      return;
    }
    const client = createStreamClient({
      path: `/workspaces/${workspaceId}/projects/${projectId}/agent-sessions/${sessionId}/stream`,
      onFrame: (frame) => handlersRef.current.frame(frame),
      onStatus: setConnection,
      onCursorExpired: () => handlersRef.current.cursorExpired(),
      onError: (message) => setError(message),
    });
    streamRef.current = client;
    client.start(0);
    return () => {
      client.stop();
      streamRef.current = null;
    };
  }, [workspaceId, projectId, sessionId]);

  const loadOlder = useCallback(async (): Promise<void> => {
    if (!sessionId || !hasMoreHistory || loadingHistory) {
      return;
    }
    setLoadingHistory(true);
    try {
      const page = await fetchMessages(workspaceId, projectId, sessionId, {
        limit: MESSAGE_PAGE_SIZE,
        beforeSeq: nextBeforeSeq,
      });
      setMessages((current) => mergeMessages(current, page.messages));
      setHasMoreHistory(page.has_more);
      setNextBeforeSeq(page.next_before_seq);
      markCompletedTurns(page.messages);
    } catch (cause) {
      setError(errorMessage(cause));
    } finally {
      setLoadingHistory(false);
    }
  }, [
    workspaceId,
    projectId,
    sessionId,
    hasMoreHistory,
    loadingHistory,
    nextBeforeSeq,
    markCompletedTurns,
  ]);

  const send = useCallback(
    async (content: string): Promise<void> => {
      if (!sessionId) {
        const cause = new Error('Сессия не выбрана: сообщение не принято');
        setError(cause.message);
        throw cause;
      }
      try {
        const response = await sendMessage(
          workspaceId,
          projectId,
          sessionId,
          content,
          newClientMessageId(),
        );
        // Сообщение появляется только после подтверждения сервером.
        setMessages((current) => mergeMessages(current, [response.message]));
        setActiveTurn(response.turn);
        setError(null);
      } catch (cause) {
        setError(errorMessage(cause));
        throw cause;
      }
    },
    [workspaceId, projectId, sessionId],
  );

  const cancel = useCallback(async (): Promise<void> => {
    if (!sessionId || !activeTurn) {
      return;
    }
    try {
      await cancelTurn(workspaceId, projectId, sessionId, activeTurn.id);
      setError(null);
      // Отменённый ход закрывается без события потока: состояние уточняем с сервера.
      await loadSession();
    } catch (cause) {
      setError(errorMessage(cause));
    }
  }, [workspaceId, projectId, sessionId, activeTurn, loadSession]);

  const usageByTurn = useMemo(() => {
    const map = new Map<string, AgentUsage>();
    for (const row of usage) {
      if (!row.turn_id) {
        continue;
      }
      const existing = map.get(row.turn_id);
      if (!existing || row.purpose === 'turn') {
        map.set(row.turn_id, row);
      }
    }
    return map;
  }, [usage]);

  return {
    messages,
    activeTurn,
    streaming,
    usageByTurn,
    outcomes,
    totals,
    connection,
    error,
    loaded,
    hasMoreHistory,
    loadingHistory,
    loadOlder,
    send,
    cancel,
  };
}

/** Объединяет сообщения по идентификатору и сортирует по порядку добавления. */
function mergeMessages(current: AgentMessage[], incoming: AgentMessage[]): AgentMessage[] {
  const byId = new Map(current.map((message) => [message.id, message]));
  for (const message of incoming) {
    byId.set(message.id, message);
  }
  return [...byId.values()].sort((left, right) => left.seq - right.seq);
}

/** Клиентский идентификатор сообщения: повторная отправка не создаёт дубль. */
function newClientMessageId(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID();
  }
  return `msg-${Date.now()}-${Math.random().toString(16).slice(2)}`;
}
