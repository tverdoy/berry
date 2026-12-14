import { apiRequest } from '../api/client';
import type {
  AgentMessagePage,
  AgentSession,
  AgentSessionDetail,
  AgentSessionTotals,
  AgentTurn,
  AgentUsage,
  AssistantMode,
  SandboxRun,
  SendMessageResponse,
  ToolCallList,
} from '../api/types';

/** Путь сессий агента проекта: все вызовы идут под префиксом /api. */
export function sessionsPath(workspaceId: string, projectId: string): string {
  return `/workspaces/${workspaceId}/projects/${projectId}/agent-sessions`;
}

/** Сессии агента проекта: активные и, по запросу, архивные. */
export function fetchSessions(
  workspaceId: string,
  projectId: string,
  options: { includeArchived?: boolean; limit?: number; signal?: AbortSignal } = {},
): Promise<AgentSession[]> {
  return apiRequest<AgentSession[]>(sessionsPath(workspaceId, projectId), {
    query: {
      include_archived: options.includeArchived ?? false,
      limit: options.limit ?? 50,
    },
    signal: options.signal,
  });
}

/** Новая сессия агента в проекте. */
export function createSession(
  workspaceId: string,
  projectId: string,
  title?: string,
  assistantMode: AssistantMode = 'coordinator',
): Promise<AgentSession> {
  return apiRequest<AgentSession>(sessionsPath(workspaceId, projectId), {
    method: 'POST',
    body: { title: title ?? null, assistant_mode: assistantMode },
  });
}

/** Переключение режима основной сессии (`coordinator` / `pair`). */
export function updateSessionMode(
  workspaceId: string,
  projectId: string,
  sessionId: string,
  assistantMode: AssistantMode,
): Promise<AgentSession> {
  return apiRequest<AgentSession>(`${sessionsPath(workspaceId, projectId)}/${sessionId}`, {
    method: 'PATCH',
    body: { assistant_mode: assistantMode },
  });
}

/** Сессия с состоянием активного хода. */
export function fetchSession(
  workspaceId: string,
  projectId: string,
  sessionId: string,
  signal?: AbortSignal,
): Promise<AgentSessionDetail> {
  return apiRequest<AgentSessionDetail>(`${sessionsPath(workspaceId, projectId)}/${sessionId}`, {
    signal,
  });
}

/** Страница истории сессии: сообщения по возрастанию seq и курсор более старых. */
export function fetchMessages(
  workspaceId: string,
  projectId: string,
  sessionId: string,
  options: { limit?: number; beforeSeq?: number | null; signal?: AbortSignal } = {},
): Promise<AgentMessagePage> {
  return apiRequest<AgentMessagePage>(
    `${sessionsPath(workspaceId, projectId)}/${sessionId}/messages`,
    {
      query: {
        limit: options.limit ?? 50,
        before_seq: options.beforeSeq ?? undefined,
      },
      signal: options.signal,
    },
  );
}

/** Отправка сообщения: ход ставится в очередь, ответ приходит сразу. */
export function sendMessage(
  workspaceId: string,
  projectId: string,
  sessionId: string,
  content: string,
  clientMessageId?: string,
): Promise<SendMessageResponse> {
  return apiRequest<SendMessageResponse>(
    `${sessionsPath(workspaceId, projectId)}/${sessionId}/messages`,
    {
      method: 'POST',
      body: {
        content,
        client_message_id: clientMessageId ?? null,
      },
    },
  );
}

/** Вызовы моделей сессии: токены и стоимость каждого ответа. */
export function fetchUsage(
  workspaceId: string,
  projectId: string,
  sessionId: string,
  signal?: AbortSignal,
): Promise<AgentUsage[]> {
  return apiRequest<AgentUsage[]>(`${sessionsPath(workspaceId, projectId)}/${sessionId}/usage`, {
    signal,
  });
}

/** Итоги сессии: суммарные токены и стоимость по валютам. */
export function fetchTotals(
  workspaceId: string,
  projectId: string,
  sessionId: string,
  signal?: AbortSignal,
): Promise<AgentSessionTotals> {
  return apiRequest<AgentSessionTotals>(
    `${sessionsPath(workspaceId, projectId)}/${sessionId}/totals`,
    { signal },
  );
}

/** Отмена активного хода: частичный ответ сохраняется. */
export function cancelTurn(
  workspaceId: string,
  projectId: string,
  sessionId: string,
  turnId: string,
): Promise<AgentTurn> {
  return apiRequest<AgentTurn>(
    `${sessionsPath(workspaceId, projectId)}/${sessionId}/turns/${turnId}/cancel`,
    { method: 'POST' },
  );
}

/** Вызовы тулзов сессии: имя, статус, аргументы и результат каждого вызова. */
export function fetchToolCalls(
  workspaceId: string,
  projectId: string,
  sessionId: string,
  options: { limit?: number; signal?: AbortSignal } = {},
): Promise<ToolCallList> {
  return apiRequest<ToolCallList>(
    `${sessionsPath(workspaceId, projectId)}/${sessionId}/tool-calls`,
    { query: { limit: options.limit ?? 200 }, signal: options.signal },
  );
}

/** Последняя песочница сессии: контейнер, рабочая копия и ветка. */
export function fetchSandbox(
  workspaceId: string,
  projectId: string,
  sessionId: string,
  signal?: AbortSignal,
): Promise<SandboxRun | null> {
  return apiRequest<SandboxRun | null>(
    `${sessionsPath(workspaceId, projectId)}/${sessionId}/sandbox`,
    { signal },
  );
}
