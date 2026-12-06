import { useParams } from 'react-router-dom';

import {
  canManageMcpServers,
  canManageRepository,
  canManageTools,
  canReadMcpServers,
  canReadRepository,
  canReadTools,
} from '../../app/permissions';
import { useResource } from '../../app/use-resource';
import { useWorkspaceRole } from '../../app/use-workspace-role';
import { Alert, Badge } from '../../design/components';
import { McpServersCard } from './McpServersCard';
import { RepositoryCard } from './RepositoryCard';
import { ToolPolicyCard } from './ToolPolicyCard';
import { fetchMcpServers, fetchRepository, fetchToolCatalog } from './api';

/**
 * Поверхность тулзов проекта: репозиторий, политика тулзов и MCP-серверы.
 *
 * Чтение доступно всем ролям workspace, изменения — owner и admin (D13).
 * Решение о доступе принимает backend: принудительный вызов вернёт 403.
 */
export function ProjectToolsPage() {
  const params = useParams<{ workspaceId: string; projectId: string }>();
  const workspaceId = params.workspaceId ?? '';
  const projectId = params.projectId ?? '';
  const role = useWorkspaceRole(workspaceId);

  const canReadPolicy = canReadTools(role);
  const canReadRepo = canReadRepository(role);
  const canReadMcp = canReadMcpServers(role);
  const canManagePolicy = canManageTools(role);
  const canManageRepo = canManageRepository(role);
  const canManageMcp = canManageMcpServers(role);

  const catalog = useResource(
    () =>
      canReadPolicy ? fetchToolCatalog(workspaceId, projectId) : Promise.resolve({ tools: [] }),
    [workspaceId, projectId, canReadPolicy],
  );
  const repository = useResource(
    () => (canReadRepo ? fetchRepository(workspaceId, projectId) : Promise.resolve(null)),
    [workspaceId, projectId, canReadRepo],
  );
  const servers = useResource(
    () => (canReadMcp ? fetchMcpServers(workspaceId, projectId) : Promise.resolve({ servers: [] })),
    [workspaceId, projectId, canReadMcp],
  );

  const reloadAll = async (): Promise<void> => {
    await Promise.all([catalog.reload(), repository.reload(), servers.reload()]);
  };

  const tools = catalog.data?.tools ?? [];
  const mcpServers = servers.data?.servers ?? [];

  return (
    <div className="page">
      <header className="page__header">
        <div className="page__title-row">
          <h1>Тулзы и песочница</h1>
          {role ? <Badge variant="accent">{role}</Badge> : null}
        </div>
        <p className="page__subtitle">
          Настройки проекта для работы агента: репозиторий, режимы тулзов и MCP-серверы. Секреты
          вводятся один раз и обратно не читаются.
        </p>
      </header>

      {role !== null && !(canManagePolicy && canManageRepo && canManageMcp) ? (
        <Alert variant="warning" title="Только чтение" role="alert">
          Изменять настройки проекта могут owner и admin. Каталог, политика и MCP-серверы доступны
          для просмотра, а изменяющие запросы отклоняются сервером.
        </Alert>
      ) : null}

      {catalog.error ? (
        <Alert variant="error" title="Не удалось загрузить каталог тулзов" role="alert">
          {catalog.error}
        </Alert>
      ) : null}

      {repository.error ? (
        <Alert variant="error" title="Не удалось загрузить настройки репозитория" role="alert">
          {repository.error}
        </Alert>
      ) : null}

      {servers.error ? (
        <Alert variant="error" title="Не удалось загрузить MCP-серверы" role="alert">
          {servers.error}
        </Alert>
      ) : null}

      <div className="pt-stack">
        <RepositoryCard
          workspaceId={workspaceId}
          projectId={projectId}
          repository={repository.data}
          loading={repository.loading}
          canManage={canManageRepo}
          onChanged={reloadAll}
        />

        <ToolPolicyCard
          workspaceId={workspaceId}
          projectId={projectId}
          tools={tools}
          canManage={canManagePolicy}
          onChanged={reloadAll}
        />

        <McpServersCard
          workspaceId={workspaceId}
          projectId={projectId}
          servers={mcpServers}
          canManage={canManageMcp}
          onChanged={reloadAll}
        />
      </div>
    </div>
  );
}
