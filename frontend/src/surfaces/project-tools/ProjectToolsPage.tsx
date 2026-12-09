import { Link, useParams } from 'react-router-dom';

import { plural } from '../../app/format';
import {
  canManageMcpServers,
  canManageRepository,
  canManageTools,
  canReadMcpServers,
  canReadRepository,
  canReadTools,
} from '../../app/permissions';
import { useProject } from '../../app/use-project';
import { useResource } from '../../app/use-resource';
import { useWorkspaceRole } from '../../app/use-workspace-role';
import {
  Alert,
  Badge,
  Button,
  ErrorState,
  Glyph,
  Skeleton,
  StatusGlyph,
  SurfaceHeader,
} from '../../design/components';
import { McpServersCard } from './McpServersCard';
import { RepositoryCard } from './RepositoryCard';
import { ToolPolicyCard } from './ToolPolicyCard';
import { fetchMcpServers, fetchRepository, fetchToolCatalog } from './api';
import './project-tools.css';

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
  const project = useProject(workspaceId, projectId);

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
  const settingsPath = `/workspaces/${workspaceId}/projects/${projectId}/settings`;
  const refreshing =
    (catalog.loading && catalog.data !== null) ||
    (servers.loading && servers.data !== null) ||
    (repository.loading && repository.data !== null);

  return (
    <div className="page pt-page" data-testid="project-tools-page">
      <SurfaceHeader
        eyebrow={
          <>
            <Glyph name="terminal" size="sm" />
            <span>Тулзы</span>
            <span className="bd-surface-header__context">{project?.name ?? '…'}</span>
          </>
        }
        title="Тулзы и песочница"
        badges={role ? <Badge variant="accent">{role}</Badge> : null}
        meta={
          <>
            {!repository.loading && repository.data !== null ? (
              <StatusGlyph
                status={repository.data.configured ? 'done' : 'idle'}
                label={
                  repository.data.configured ? 'репозиторий подключён' : 'репозиторий не подключён'
                }
              />
            ) : null}
            {catalog.data ? (
              <span className="bd-num">{plural(tools.length, 'тулз', 'тулза', 'тулзов')}</span>
            ) : null}
            {servers.data ? (
              <span className="bd-num">
                {plural(mcpServers.length, 'MCP-сервер', 'MCP-сервера', 'MCP-серверов')}
              </span>
            ) : null}
            <Link to={settingsPath}>Все настройки проекта</Link>
          </>
        }
        actions={
          <Button
            variant="secondary"
            size="sm"
            loading={refreshing}
            onClick={() => void reloadAll()}
          >
            Обновить
          </Button>
        }
      />

      {role !== null && !(canManagePolicy && canManageRepo && canManageMcp) ? (
        <Alert variant="warning" title="Только чтение" role="alert">
          Изменять настройки проекта могут owner и admin. Каталог, политика и MCP-серверы доступны
          для просмотра, а изменяющие запросы отклоняются сервером.
        </Alert>
      ) : null}

      {catalog.error ? (
        <ErrorState
          title="Не удалось загрузить каталог тулзов"
          onRetry={() => void catalog.reload()}
        >
          {catalog.error}
        </ErrorState>
      ) : null}

      {repository.error ? (
        <ErrorState
          title="Не удалось загрузить настройки репозитория"
          onRetry={() => void repository.reload()}
        >
          {repository.error}
        </ErrorState>
      ) : null}

      {servers.error ? (
        <ErrorState title="Не удалось загрузить MCP-серверы" onRetry={() => void servers.reload()}>
          {servers.error}
        </ErrorState>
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

        {catalog.loading && !catalog.data ? (
          <Skeleton variant="rows" count={5} label="Загрузка каталога тулзов…" />
        ) : (
          <ToolPolicyCard
            workspaceId={workspaceId}
            projectId={projectId}
            tools={tools}
            canManage={canManagePolicy}
            onChanged={reloadAll}
          />
        )}

        {servers.loading && !servers.data ? (
          <Skeleton variant="rows" count={3} label="Загрузка MCP-серверов…" />
        ) : (
          <McpServersCard
            workspaceId={workspaceId}
            projectId={projectId}
            servers={mcpServers}
            canManage={canManageMcp}
            actionVariant="secondary"
            onChanged={reloadAll}
          />
        )}
      </div>
    </div>
  );
}
