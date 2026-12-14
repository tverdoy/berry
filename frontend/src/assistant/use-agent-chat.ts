import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

import { errorMessage, notifyUnauthorized } from '../api/client';
import {
  answerQuestion as answerQuestionRequest,
  decideApproval as decideApprovalRequest,
  listApprovals,
  listProjectQuestions,
} from '../api/office';
import type {
  AgentMessage,
  AgentSessionTotals,
  AgentToolCall,
  AgentTurn,
  AgentUsage,
  ApprovalQueueItem,
  ProjectQuestion,
  SandboxRun,
} from '../api/types';
import {
  cancelTurn,
  fetchMessages,
  fetchSandbox,
  fetchSession,
  fetchToolCalls,
  fetchTotals,
  fetchUsage,
  sendMessage,
} from './api';
import { createStreamClient } from './stream-client';
import type { AgentStreamFrame, StreamClient, StreamStatus } from './stream-client';
import {
  parseApprovalEvent,
  parseQuestionEvent,
  parseSubagentEvent,
  parseSurfaceOpenEvent,
  parseToolCallEvent,
} from './stream-events';
import type { ApprovalEvent, QuestionEvent, SubagentEvent, ToolCallEvent } from './stream-events';
import {
  mergeAcceptanceViews,
  mergePlanVersionViews,
  mergeQuestionViews,
  toSurfaceLinkView,
} from './office-views';
import type {
  AcceptanceView,
  PlanVersionView,
  QuestionView,
  SurfaceLinkView,
} from './office-views';
import { mergeApprovalViews, mergeSubagentViews, mergeToolCallViews } from './views';
import type { ApprovalView, SubagentView, ToolCallView } from './views';

/** Размер страницы истории: столько сообщений клиент держит за один запрос. */
const MESSAGE_PAGE_SIZE = 20;

/** Итог хода, который клиент показывает у сообщения ассистента. */
export interface TurnOutcome {
  kind: 'failed' | 'cancelled' | 'completed';
  code: string | null;
  /** Число вызовов тулзов хода: событие turn_completed дополняется счётчиками (D11). */
  toolCalls?: number;
  /** Число итераций хода: вызовы модели с тулзами повторяют цикл. */
  iterations?: number;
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
  /** Вызовы тулзов сессии: блоки между сообщениями. */
  toolCalls: ToolCallView[];
  /** Запросы подтверждения сессии: карточки с решением. */
  approvals: ApprovalView[];
  /** Саб-агенты сессии: блоки порождения и итога. */
  subagents: SubagentView[];
  /** Последняя песочница сессии: контейнер, рабочая копия и ветка. */
  sandbox: SandboxRun | null;
  /** Ошибка чтения вызовов тулзов и подтверждений: переписка продолжает работать. */
  toolsError: string | null;
  /** Решения, отправленные вручную: итоговый статус приходит событием потока. */
  submittedDecisions: Map<string, 'approve' | 'deny'>;
  /** Решение по подтверждению, которое сейчас отправляется. */
  busyDecisionId: string | null;
  /** Ожидающие вопросы проекта: карточки с ответом (D5). */
  questions: QuestionView[];
  /** Ожидающие приёмки задач проекта: карточки с решением (D6). */
  acceptances: AcceptanceView[];
  /** Ожидающие подтверждения версий плана: карточки с решением (D7). */
  planVersions: PlanVersionView[];
  /** Ссылки на поверхности из событий потока `surface_open` (D14). */
  surfaceLinks: SurfaceLinkView[];
  /** Ответы, отправленные вручную: итоговый статус приходит событием потока. */
  submittedAnswers: Set<string>;
  /** Вопрос, на который сейчас отправляется ответ. */
  busyQuestionId: string | null;
  /** Решения по приёмке, отправленные вручную. */
  submittedAcceptances: Map<string, 'approve' | 'deny'>;
  /** Приёмка, по которой сейчас отправляется решение. */
  busyAcceptanceId: string | null;
  /** Решения по версии плана, отправленные вручную. */
  submittedPlanVersions: Map<string, 'approve' | 'deny'>;
  /** Версия плана, по которой сейчас отправляется решение. */
  busyPlanVersionId: string | null;
  loadOlder: () => Promise<void>;
  send: (content: string) => Promise<void>;
  cancel: () => Promise<void>;
  /** Подтверждение или отклонение вызова с комментарием. */
  decide: (approvalId: string, decision: 'approve' | 'deny', comment: string) => Promise<void>;
  /** Ответ на вопрос роли (D5). */
  answer: (questionId: string, answer: string) => Promise<void>;
  /** Решение по приёмке задачи с комментарием (D6). */
  decideAcceptance: (
    approvalId: string,
    decision: 'approve' | 'deny',
    comment: string,
  ) => Promise<void>;
  /** Решение по подтверждению версии плана с комментарием (D7). */
  decidePlanVersion: (
    approvalId: string,
    decision: 'approve' | 'deny',
    comment: string,
  ) => Promise<void>;
  /** Раскрытие блока вызова: аргументы и результат запрашиваются у API. */
  expandToolCall: (id: string) => void;
}

interface ChatParams {
  workspaceId: string;
  projectId: string;
  sessionId: string | null;
}

/**
 * Состояние переписки сессии: сообщения, поток, токены, стоимость и тулзы.
 *
 * Источник истины — сервер: накопленный текст потока показывается как живой
 * ответ, а по завершении хода заменяется итоговым сообщением с идентификатором
 * сервера. Обрыв потока не теряет фрагменты: клиент переподключается с
 * последнего полученного seq.
 *
 * Вызовы тулзов, подтверждения и саб-агенты приходят двумя путями: событиями
 * потока (статус, длительность, длина результата) и API (аргументы, результат,
 * порядковый номер). Событие обновляет статус сразу, API дополняет деталями.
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

  // Вызовы тулзов: записи из API и живое состояние из событий потока.
  const [toolCallRecords, setToolCallRecords] = useState<Map<string, AgentToolCall>>(new Map());
  const [toolCallEvents, setToolCallEvents] = useState<Map<string, ToolCallEvent>>(new Map());
  // Подтверждения: список запросов проекта и решения из событий потока.
  const [approvalRecords, setApprovalRecords] = useState<Map<string, ApprovalView>>(new Map());
  const [approvalEvents, setApprovalEvents] = useState<Map<string, ApprovalEvent>>(new Map());
  // Саб-агенты приходят только событиями потока: их текст в поток не попадает.
  const [subagentEvents, setSubagentEvents] = useState<Map<string, SubagentEvent>>(new Map());
  const [sandbox, setSandbox] = useState<SandboxRun | null>(null);
  const [toolsError, setToolsError] = useState<string | null>(null);
  const [submittedDecisions, setSubmittedDecisions] = useState<Map<string, 'approve' | 'deny'>>(
    new Map(),
  );
  const [busyDecisionId, setBusyDecisionId] = useState<string | null>(null);
  // Вопросы и приёмки проекта: списки API и живое состояние из событий потока.
  const [questionRecords, setQuestionRecords] = useState<Map<string, ProjectQuestion>>(new Map());
  const [questionEvents, setQuestionEvents] = useState<Map<string, QuestionEvent>>(new Map());
  const [acceptanceRecords, setAcceptanceRecords] = useState<Map<string, ApprovalQueueItem>>(
    new Map(),
  );
  const [surfaceLinks, setSurfaceLinks] = useState<SurfaceLinkView[]>([]);
  const [submittedAnswers, setSubmittedAnswers] = useState<Set<string>>(new Set());
  const [busyQuestionId, setBusyQuestionId] = useState<string | null>(null);
  const [submittedAcceptances, setSubmittedAcceptances] = useState<Map<string, 'approve' | 'deny'>>(
    new Map(),
  );
  const [busyAcceptanceId, setBusyAcceptanceId] = useState<string | null>(null);
  // Подтверждения версий плана: очередь проекта и решения из событий потока.
  const [planVersionRecords, setPlanVersionRecords] = useState<Map<string, ApprovalQueueItem>>(
    new Map(),
  );
  const [submittedPlanVersions, setSubmittedPlanVersions] = useState<
    Map<string, 'approve' | 'deny'>
  >(new Map());
  const [busyPlanVersionId, setBusyPlanVersionId] = useState<string | null>(null);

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

  const loadToolCalls = useCallback(async (): Promise<void> => {
    if (!sessionId) {
      return;
    }
    try {
      const page = await fetchToolCalls(workspaceId, projectId, sessionId);
      setToolCallRecords(new Map(page.tool_calls.map((call) => [call.id, call])));
      setToolsError(null);
    } catch (cause) {
      setToolsError(errorMessage(cause));
    }
  }, [workspaceId, projectId, sessionId]);

  const loadApprovals = useCallback(async (): Promise<void> => {
    if (!sessionId) {
      return;
    }
    try {
      const page = await listApprovals({
        status: 'pending',
        kind: 'tool_call',
        project_id: projectId,
      });
      const next = new Map<string, ApprovalView>();
      for (const item of page.approvals) {
        // Очередь подтверждений проектная: в переписке только запросы этой сессии.
        if (item.session_id && item.session_id !== sessionId) {
          continue;
        }
        // Подтверждение версии плана показывается отдельной карточкой (D7).
        if (item.kind !== 'tool_call') {
          continue;
        }
        next.set(item.id, toApprovalView(item));
      }
      // Список ожидающих запросов заменяется целиком: решённые подтверждения
      // остаются в карточке по событию потока и по записи вызова тулза.
      setApprovalRecords(next);
      setToolsError(null);
    } catch (cause) {
      setToolsError(errorMessage(cause));
    }
  }, [projectId, sessionId]);

  /** Ожидающие вопросы проекта: карточки вопроса в переписке (D5). */
  const loadQuestions = useCallback(async (): Promise<void> => {
    if (!projectId) {
      return;
    }
    try {
      const page = await listProjectQuestions(projectId, { status: 'pending' });
      setQuestionRecords(new Map(page.questions.map((item) => [item.id, item])));
      setToolsError(null);
    } catch (cause) {
      setToolsError(errorMessage(cause));
    }
  }, [projectId]);

  /** Ожидающие приёмки задач проекта: карточки приёмки в переписке (D6). */
  const loadAcceptances = useCallback(async (): Promise<void> => {
    if (!projectId) {
      return;
    }
    try {
      const page = await listApprovals({
        status: 'pending',
        kind: 'task_acceptance',
        project_id: projectId,
      });
      setAcceptanceRecords(new Map(page.approvals.map((item) => [item.id, item])));
      setToolsError(null);
    } catch (cause) {
      setToolsError(errorMessage(cause));
    }
  }, [projectId]);

  /**
   * Ожидающие подтверждения версий плана: карточки в очереди проекта (D7).
   *
   * Очередь фильтруется по виду `plan_change`: такие подтверждения не привязаны
   * к сессии, их создаёт модель или человек во время прогона.
   */
  const loadPlanVersions = useCallback(async (): Promise<void> => {
    if (!projectId) {
      return;
    }
    try {
      const page = await listApprovals({
        status: 'pending',
        kind: 'plan_change',
        project_id: projectId,
      });
      setPlanVersionRecords(new Map(page.approvals.map((item) => [item.id, item])));
      setToolsError(null);
    } catch (cause) {
      setToolsError(errorMessage(cause));
    }
  }, [projectId]);

  const loadSandbox = useCallback(async (): Promise<void> => {
    if (!sessionId) {
      return;
    }
    try {
      const run = await fetchSandbox(workspaceId, projectId, sessionId);
      setSandbox(run);
    } catch {
      // Песочница — справочные данные: отсутствие не мешает показывать переписку.
    }
  }, [workspaceId, projectId, sessionId]);

  const loadSession = useCallback(
    async (signal?: AbortSignal): Promise<void> => {
      if (!sessionId) {
        return;
      }
      try {
        const [detail, page, usageRows, sessionTotals] = await Promise.all([
          fetchSession(workspaceId, projectId, sessionId, signal),
          fetchMessages(workspaceId, projectId, sessionId, { limit: MESSAGE_PAGE_SIZE, signal }),
          fetchUsage(workspaceId, projectId, sessionId, signal),
          fetchTotals(workspaceId, projectId, sessionId, signal),
        ]);
        if (signal?.aborted) {
          return;
        }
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
        if (signal?.aborted || isAbortError(cause)) {
          return;
        }
        setError(errorMessage(cause));
      }
      if (signal?.aborted) {
        return;
      }
      // Вызовы тулзов и подтверждения читаются отдельно: их отсутствие не ломает переписку.
      void loadToolCalls();
      void loadApprovals();
      void loadSandbox();
    },
    [
      workspaceId,
      projectId,
      sessionId,
      markCompletedTurns,
      loadToolCalls,
      loadApprovals,
      loadSandbox,
    ],
  );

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
      // События тулзов, подтверждений и саб-агентов несут собственные
      // идентификаторы, поэтому обрабатываются до проверки хода.
      if (frame.type === 'tool_call_started' || frame.type === 'tool_call_completed') {
        const event = parseToolCallEvent(frame.data);
        if (event) {
          setToolCallEvents((current) => {
            const next = new Map(current);
            next.set(event.id, mergeEvent(current.get(event.id), event));
            return next;
          });
          void loadToolCalls();
          if (frame.type === 'tool_call_started') {
            // Песочница создаётся лениво при первом обращении к тулзу.
            void loadSandbox();
          }
        }
        return;
      }

      if (frame.type === 'approval_requested' || frame.type === 'approval_resolved') {
        const event = parseApprovalEvent(frame.data);
        if (event) {
          setApprovalEvents((current) => {
            const next = new Map(current);
            next.set(event.id, mergeEvent(current.get(event.id), event));
            return next;
          });
          if (frame.type === 'approval_requested') {
            void loadApprovals();
            void loadAcceptances();
            void loadPlanVersions();
          }
        }
        return;
      }

      if (frame.type === 'subagent_started' || frame.type === 'subagent_completed') {
        const event = parseSubagentEvent(frame.data);
        if (event) {
          setSubagentEvents((current) => {
            const next = new Map(current);
            next.set(event.id, mergeEvent(current.get(event.id), event));
            return next;
          });
          void loadToolCalls();
        }
        return;
      }

      if (frame.type === 'question_asked' || frame.type === 'question_answered') {
        const event = parseQuestionEvent(frame.data);
        if (event) {
          setQuestionEvents((current) => {
            const next = new Map(current);
            next.set(event.id, mergeEvent(current.get(event.id), event));
            return next;
          });
          if (frame.type === 'question_asked') {
            void loadQuestions();
          }
        }
        return;
      }

      if (frame.type === 'surface_open') {
        const event = parseSurfaceOpenEvent(frame.data);
        if (event) {
          const link = toSurfaceLinkView(String(frame.seq), event, frame.turnId);
          setSurfaceLinks((current) =>
            current.some((item) => item.key === link.key) ? current : [...current, link],
          );
        }
        return;
      }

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

      if (
        frame.type !== 'turn_completed' &&
        frame.type !== 'turn_failed' &&
        frame.type !== 'turn_cancelled'
      ) {
        // Неизвестное событие: состояние переписки не меняется.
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
      } else {
        const toolCalls = readCount(frame.data, ['tool_calls', 'tool_call_count']);
        const iterations = readCount(frame.data, ['iterations', 'iteration']);
        if (toolCalls !== null || iterations !== null) {
          // Итог хода дополняется счётчиками вызовов и итераций (D11).
          setOutcomes((current) =>
            new Map(current).set(turnId, {
              kind: 'completed',
              code: null,
              ...(toolCalls === null ? {} : { toolCalls }),
              ...(iterations === null ? {} : { iterations }),
            }),
          );
        }
      }
      void loadSession();
    },
    [
      loadSession,
      loadToolCalls,
      loadApprovals,
      loadQuestions,
      loadAcceptances,
      loadPlanVersions,
      loadSandbox,
      refreshActiveTurn,
    ],
  );

  const handleCursorExpired = useCallback(async (): Promise<void> => {
    // Курсор истёк: перечитываем историю и восстанавливаем поток с начала.
    await loadSession();
    streamRef.current?.start(0);
  }, [loadSession]);

  useEffect(() => {
    handlersRef.current = { frame: handleFrame, cursorExpired: handleCursorExpired };
  }, [handleFrame, handleCursorExpired]);

  // Смена проекта: очищаем проектные подтверждения версий плана и очереди.
  useEffect(() => {
    setPlanVersionRecords(new Map());
    setSubmittedPlanVersions(new Map());
    setBusyPlanVersionId(null);
  }, [workspaceId, projectId]);

  // Смена сессии: состояние переписки начинается заново, но проектные planVersionRecords сохраняются.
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
    setToolCallRecords(new Map());
    setToolCallEvents(new Map());
    setApprovalRecords(new Map());
    setApprovalEvents(new Map());
    setSubagentEvents(new Map());
    setSandbox(null);
    setToolsError(null);
    setSubmittedDecisions(new Map());
    setBusyDecisionId(null);
    // События потока привязаны к сессии: при её смене они начинаются заново.
    setQuestionEvents(new Map());
    setSurfaceLinks([]);
    setSubmittedAnswers(new Set());
    setBusyQuestionId(null);
    setSubmittedAcceptances(new Map());
    setBusyAcceptanceId(null);
    completedTurnsRef.current = new Set();
    setLoaded(false);
    if (!sessionId) {
      return undefined;
    }
    const controller = new AbortController();
    void loadSession(controller.signal);
    return () => {
      controller.abort();
    };
  }, [sessionId, loadSession]);

  // Поток сессии: курсор, переподключение и восстановление по истёкшему курсору.
  useEffect(() => {
    if (!sessionId) {
      setConnection('idle');
      return;
    }
    const client = createStreamClient({
      path:
        '/workspaces/' +
        workspaceId +
        '/projects/' +
        projectId +
        '/agent-sessions/' +
        sessionId +
        '/stream',
      onFrame: (frame) => handlersRef.current.frame(frame),
      onStatus: (nextStatus) => {
        setConnection(nextStatus);
        if (nextStatus === 'live') {
          setError(null);
        }
      },
      onCursorExpired: () => handlersRef.current.cursorExpired(),
      onError: (message) => setError(message),
      onTerminalStatus: (httpStatus) => {
        if (httpStatus === 401) {
          notifyUnauthorized();
        }
      },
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

  const decide = useCallback(
    async (approvalId: string, decision: 'approve' | 'deny', comment: string): Promise<void> => {
      setBusyDecisionId(approvalId);
      try {
        await decideApprovalRequest(approvalId, decision, comment);
        // Итоговый статус приходит событием потока: решение отмечается как отправленное.
        setSubmittedDecisions((current) => new Map(current).set(approvalId, decision));
        setError(null);
      } catch (cause) {
        setError(errorMessage(cause));
        throw cause;
      } finally {
        setBusyDecisionId(null);
      }
    },
    [],
  );

  /** Ответ на вопрос роли: карточка обновляется из ответа API и по событию потока. */
  const answer = useCallback(async (questionId: string, text: string): Promise<void> => {
    setBusyQuestionId(questionId);
    try {
      const updated = await answerQuestionRequest(questionId, text);
      setQuestionRecords((current) => new Map(current).set(updated.id, updated));
      setSubmittedAnswers((current) => new Set(current).add(questionId));
      setError(null);
    } catch (cause) {
      setError(errorMessage(cause));
      throw cause;
    } finally {
      setBusyQuestionId(null);
    }
  }, []);

  /** Решение по приёмке задачи: подтверждение или отклонение с комментарием. */
  const decideAcceptance = useCallback(
    async (approvalId: string, decision: 'approve' | 'deny', comment: string): Promise<void> => {
      setBusyAcceptanceId(approvalId);
      try {
        const updated = await decideApprovalRequest(approvalId, decision, comment);
        setAcceptanceRecords((current) => new Map(current).set(updated.id, updated));
        setSubmittedAcceptances((current) => new Map(current).set(approvalId, decision));
        setError(null);
      } catch (cause) {
        setError(errorMessage(cause));
        throw cause;
      } finally {
        setBusyAcceptanceId(null);
      }
    },
    [],
  );

  /**
   * Решение по подтверждению версии плана: подтвердить или отклонить (D7).
   *
   * Итоговый статус приходит событием потока `approval_resolved`, поэтому
   * отправленное решение отмечается только как отправленное.
   */
  const decidePlanVersion = useCallback(
    async (approvalId: string, decision: 'approve' | 'deny', comment: string): Promise<void> => {
      setBusyPlanVersionId(approvalId);
      try {
        const updated = await decideApprovalRequest(approvalId, decision, comment);
        setPlanVersionRecords((current) => new Map(current).set(updated.id, updated));
        setSubmittedPlanVersions((current) => new Map(current).set(approvalId, decision));
        setError(null);
      } catch (cause) {
        setError(errorMessage(cause));
        throw cause;
      } finally {
        setBusyPlanVersionId(null);
      }
    },
    [],
  );

  const expandToolCall = useCallback(
    (id: string): void => {
      const record = toolCallRecords.get(id);
      // Детали уже загружены: повторный запрос не нужен.
      if (record && (record.arguments !== null || record.result !== null)) {
        return;
      }
      void loadToolCalls();
    },
    [toolCallRecords, loadToolCalls],
  );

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

  const toolCalls = useMemo(
    () => mergeToolCallViews(toolCallRecords, toolCallEvents),
    [toolCallRecords, toolCallEvents],
  );

  const approvals = useMemo(
    () => mergeApprovalViews(approvalRecords, approvalEvents, toolCallRecords),
    [approvalRecords, approvalEvents, toolCallRecords],
  );

  const subagents = useMemo(() => mergeSubagentViews(subagentEvents), [subagentEvents]);

  const questions = useMemo(
    () => mergeQuestionViews(questionRecords, questionEvents),
    [questionRecords, questionEvents],
  );

  const acceptances = useMemo(
    () => mergeAcceptanceViews(acceptanceRecords, approvalEvents),
    [acceptanceRecords, approvalEvents],
  );

  const planVersions = useMemo(
    () => mergePlanVersionViews(planVersionRecords, approvalEvents),
    [planVersionRecords, approvalEvents],
  );

  // Вопросы, приёмки и подтверждения версий плана проектные: они не зависят
  // от выбранной сессии.
  useEffect(() => {
    void loadQuestions();
    void loadAcceptances();
    void loadPlanVersions();
  }, [loadQuestions, loadAcceptances, loadPlanVersions]);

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
    toolCalls,
    approvals,
    subagents,
    sandbox,
    toolsError,
    submittedDecisions,
    busyDecisionId,
    questions,
    acceptances,
    planVersions,
    surfaceLinks,
    submittedAnswers,
    busyQuestionId,
    submittedAcceptances,
    busyAcceptanceId,
    submittedPlanVersions,
    busyPlanVersionId,
    loadOlder,
    send,
    cancel,
    decide,
    answer,
    decideAcceptance,
    decidePlanVersion,
    expandToolCall,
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

/**
 * Сливает состояние события с предыдущим: пустые значения не затирают известные.
 * Событие `tool_call_started` не содержит длительности, а `tool_call_completed` —
 * имени: важные поля накапливаются.
 */
function mergeEvent<T extends object>(previous: T | undefined, next: T): T {
  const merged: Record<string, unknown> = { ...(previous ?? {}) };
  for (const [key, value] of Object.entries(next)) {
    if (value !== null && value !== undefined) {
      merged[key] = value;
    }
  }
  return merged as T;
}

/** Счётчик из payload события: null, если поля нет или оно не число. */
function readCount(data: Record<string, unknown>, keys: string[]): number | null {
  for (const key of keys) {
    const value = data[key];
    if (typeof value === 'number' && Number.isFinite(value)) {
      return value;
    }
  }
  return null;
}

/** Запрос подтверждения из единой очереди в вид карточки переписки. */
function toApprovalView(approval: ApprovalQueueItem): ApprovalView {
  return {
    id: approval.id,
    session_id: approval.session_id,
    turn_id: approval.turn_id,
    tool_call_id: approval.tool_call_id,
    tool_name: approval.tool_name ?? '',
    arguments: approval.arguments,
    status: approval.status,
    requested_at: approval.requested_at,
    expires_at: approval.expires_at,
    decided_at: approval.decided_at,
    decided_by: approval.decided_by,
    comment: approval.comment,
  };
}

/** Проверка отмены запроса через AbortController. */
function isAbortError(cause: unknown): boolean {
  return cause instanceof DOMException && cause.name === 'AbortError';
}

/** Клиентский идентификатор сообщения: повторная отправка не создаёт дубль. */
function newClientMessageId(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID();
  }
  return 'msg-' + Date.now() + '-' + Math.random().toString(16).slice(2);
}
