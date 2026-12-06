import { apiRequest } from '../../api/client';
import type {
  McpCheckResult,
  McpServer,
  McpServerList,
  McpTransport,
  ProjectRepository,
  PullRequestList,
  ToolCatalogResponse,
  ToolMode,
  ToolPolicyResponse,
} from '../../api/types';

/**
 * Клиент поверхности тулзов проекта.
 *
 * Значения секретов (токен репозитория, заголовки и переменные MCP) API не
 * возвращает: сервер отдаёт только маску или имена. Поэтому секрет отправляется
 * один раз, а пустое поле означает «не менять».
 */

/** Путь проекта: все маршруты идут под префиксом /api. */
export function projectPath(workspaceId: string, projectId: string): string {
  return '/workspaces/' + workspaceId + '/projects/' + projectId;
}

/** Данные настроек репозитория. */
export interface RepositoryInput {
  url: string;
  default_branch: string;
  /** Токен: пустое или отсутствующее значение означает «не менять». */
  token?: string;
}

/** Данные MCP-сервера: значения секретов — только то, что ввёл пользователь. */
export interface McpServerInput {
  name: string;
  transport: McpTransport;
  url?: string | null;
  command?: string | null;
  args?: string[];
  headers?: Record<string, string>;
  env?: Record<string, string>;
  enabled?: boolean;
  requires_approval?: boolean;
  timeout_seconds?: number;
}

/** Каталог тулзов проекта с эффективным режимом. */
export function fetchToolCatalog(
  workspaceId: string,
  projectId: string,
): Promise<ToolCatalogResponse> {
  return apiRequest<ToolCatalogResponse>(projectPath(workspaceId, projectId) + '/tools');
}

/** Режим тулза в проекте: обязательный approval не допускает режима allowed. */
export function updateToolMode(
  workspaceId: string,
  projectId: string,
  toolName: string,
  mode: ToolMode,
): Promise<ToolPolicyResponse> {
  return apiRequest<ToolPolicyResponse>(
    projectPath(workspaceId, projectId) + '/tools/' + encodeURIComponent(toolName),
    { method: 'PUT', body: { mode } },
  );
}

/** Настройки репозитория проекта: значение токена API не возвращает. */
export function fetchRepository(
  workspaceId: string,
  projectId: string,
): Promise<ProjectRepository> {
  return apiRequest<ProjectRepository>(projectPath(workspaceId, projectId) + '/repository');
}

/** Сохранение настроек репозитория. */
export function saveRepository(
  workspaceId: string,
  projectId: string,
  payload: RepositoryInput,
): Promise<ProjectRepository> {
  return apiRequest<ProjectRepository>(projectPath(workspaceId, projectId) + '/repository', {
    method: 'PUT',
    body: payload,
  });
}

/** Удаление настроек репозитория проекта. */
export function deleteRepository(workspaceId: string, projectId: string): Promise<void> {
  return apiRequest<void>(projectPath(workspaceId, projectId) + '/repository', {
    method: 'DELETE',
  });
}

/** MCP-серверы проекта. */
export function fetchMcpServers(workspaceId: string, projectId: string): Promise<McpServerList> {
  return apiRequest<McpServerList>(projectPath(workspaceId, projectId) + '/mcp-servers');
}

/** Создание MCP-сервера. */
export function createMcpServer(
  workspaceId: string,
  projectId: string,
  payload: McpServerInput,
): Promise<McpServer> {
  return apiRequest<McpServer>(projectPath(workspaceId, projectId) + '/mcp-servers', {
    method: 'POST',
    body: payload,
  });
}

/** Изменение MCP-сервера. */
export function updateMcpServer(
  workspaceId: string,
  projectId: string,
  serverId: string,
  payload: Partial<McpServerInput>,
): Promise<McpServer> {
  return apiRequest<McpServer>(projectPath(workspaceId, projectId) + '/mcp-servers/' + serverId, {
    method: 'PATCH',
    body: payload,
  });
}

/** Удаление MCP-сервера. */
export function deleteMcpServer(
  workspaceId: string,
  projectId: string,
  serverId: string,
): Promise<void> {
  return apiRequest<void>(projectPath(workspaceId, projectId) + '/mcp-servers/' + serverId, {
    method: 'DELETE',
  });
}

/** Проверка подключения к MCP-серверу: список тулзов или код ошибки. */
export function checkMcpServer(
  workspaceId: string,
  projectId: string,
  serverId: string,
): Promise<McpCheckResult> {
  return apiRequest<McpCheckResult>(
    projectPath(workspaceId, projectId) + '/mcp-servers/' + serverId + '/check',
    { method: 'POST' },
  );
}

/** Открытые pull request проекта. */
export function fetchPullRequests(
  workspaceId: string,
  projectId: string,
  options: { limit?: number } = {},
): Promise<PullRequestList> {
  return apiRequest<PullRequestList>(projectPath(workspaceId, projectId) + '/pull-requests', {
    query: { limit: options.limit ?? 50 },
  });
}
