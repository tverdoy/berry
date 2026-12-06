import { apiRequest } from '../api/client';
import type {
  AgentMessagePage,
  AgentSession,
  AgentSessionDetail,
  AgentSessionTotals,
  AgentTurn,
  AgentUsage,
  ApprovalStatus,
  SandboxRun,
  SendMessageResponse,
  ToolApproval,
  ToolApprovalList,
  ToolCallList,
} from '../api/types';

/** Путь сессий агента проекта: все вызовы идут под префиксом /api. */
export function sessionsPath(workspaceId: string, projectId: string): string {
  return `/workspaces/${workspaceId}/projects/${projectId}/agent-sessions`;
}

/** Путь запросов подтверждения проекта. */
export function approvalsPath(workspaceId: string, projectId: string): string {
  return `/workspaces/${workspaceId}/projects/${projectId}/approvals`;
}

/** Сессии агента проекта: активные и, по запросу, архивные. */
export function fetchSessions(
  workspaceId: string,
  projectId: string,
  options: { includeArchived?: boolean; limit?: number } = {},
): Promise<AgentSession[]> {
  return apiRequest<AgentSession[]>(sessionsPath(workspaceId, projectId), {
    query: {
      include_archived: options.includeArchived ?? false,
      limit: options.limit ?? 50,
    },
  });
}

/** Новая сессия агента в проекте. */
export function createSession(
  workspaceId: string,
  projectId: string,
  title?: string,
): Promise<AgentSession> {
  return apiRequest<AgentSession>(sessionsPath(workspaceId, projectId), {
    method: 'POST',
    body: { title: title ?? null },
  });
}

/** Сессия с состоянием активного хода. */
export function fetchSession(
  workspaceId: string,
  projectId: string,
  sessionId: string,
): Promise<AgentSessionDetail> {
  return apiRequest<AgentSessionDetail>(`${sessionsPath(workspaceId, projectId)}/${sessionId}`);
}

/** Страница истории сессии: сообщения по возрастанию seq и курсор более старых. */
export function fetchMessages(
  workspaceId: string,
  projectId: string,
  sessionId: string,
  options: { limit?: number; beforeSeq?: number | null } = {},
): Promise<AgentMessagePage> {
  return apiRequest<AgentMessagePage>(
    `${sessionsPath(workspaceId, projectId)}/${sessionId}/messages`,
    {
      query: {
        limit: options.limit ?? 50,
        before_seq: options.beforeSeq ?? undefined,
      },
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
): Promise<AgentUsage[]> {
  return apiRequest<AgentUsage[]>(`${sessionsPath(workspaceId, projectId)}/${sessionId}/usage`);
}

/** Итоги сессии: суммарные токены и стоимость по валютам. */
export function fetchTotals(
  workspaceId: string,
  projectId: string,
  sessionId: string,
): Promise<AgentSessionTotals> {
  return apiRequest<AgentSessionTotals>(
    `${sessionsPath(workspaceId, projectId)}/${sessionId}/totals`,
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
  options: { limit?: number } = {},
): Promise<ToolCallList> {
  return apiRequest<ToolCallList>(
    `${sessionsPath(workspaceId, projectId)}/${sessionId}/tool-calls`,
    { query: { limit: options.limit ?? 200 } },
  );
}

/**
 * Запросы подтверждения проекта.
 *
 * По умолчанию запрашиваются ожидающие решения: карточка в переписке показывает
 * именно их, а решённые приходят событием потока `approval_resolved`.
 */
export function fetchApprovals(
  workspaceId: string,
  projectId: string,
  options: { status?: ApprovalStatus; limit?: number } = {},
): Promise<ToolApprovalList> {
  return apiRequest<ToolApprovalList>(approvalsPath(workspaceId, projectId), {
    query: { status: options.status ?? 'pending', limit: options.limit ?? 50 },
  });
}

/**
 * Решение по запросу подтверждения: подтверждение или отклонение с комментарием.
 *
 * Ответ сервера не используется: итоговый статус карточки приходит событием потока.
 */
export function decideApproval(
  workspaceId: string,
  projectId: string,
  approvalId: string,
  decision: 'approve' | 'deny',
  comment: string,
): Promise<ToolApproval | undefined> {
  return apiRequest<ToolApproval | undefined>(
    `${approvalsPath(workspaceId, projectId)}/${approvalId}/${decision}`,
    { method: 'POST', body: { comment } },
  );
}

/** Последняя песочница сессии: контейнер, рабочая копия и ветка. */
export function fetchSandbox(
  workspaceId: string,
  projectId: string,
  sessionId: string,
): Promise<SandboxRun | null> {
  return apiRequest<SandboxRun | null>(
    `${sessionsPath(workspaceId, projectId)}/${sessionId}/sandbox`,
  );
}
