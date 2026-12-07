import { useMemo } from 'react';
import type { ReactNode } from 'react';
import { useNavigate, useParams, useSearchParams } from 'react-router-dom';

import {
  canManageMcpServers,
  canManageProviders,
  canManageRepository,
  canManageTools,
  canReadMcpServers,
  canReadProviders,
  canReadRepository,
  canReadRoles,
  canReadTools,
} from '../../app/permissions';
import { useResource } from '../../app/use-resource';
import { useWorkspaceRole } from '../../app/use-workspace-role';
import { Badge, Tabs } from '../../design/components';
import type { TabItem } from '../../design/components';
import { McpServersCard } from '../project-tools/McpServersCard';
import { RepositoryCard } from '../project-tools/RepositoryCard';
import { ToolPolicyCard } from '../project-tools/ToolPolicyCard';
import { fetchMcpServers, fetchRepository, fetchToolCatalog } from '../project-tools/api';
import { SurfaceError, SurfaceForbidden, SurfaceLoading } from '../surface-state';
import { ModelsSection } from './ModelsSection';
import { RolesSection } from './RolesSection';
import {
  SETTINGS_SECTION_LABELS,
  SETTINGS_SECTION_PERMISSIONS,
  SETTINGS_SECTIONS,
  isSettingsSection,
} from './sections';
import type { SettingsSection } from './sections';
import './settings.css';

/**
 * Поверхность настроек проекта (D9).
 *
 * Разделы: тулзы, репозиторий, MCP-серверы, роли и модели. Раздел открывается
 * deep-link параметром `section`, неизвестный раздел открывает тулзы. Разделы без
 * права на чтение не показываются, а решение о доступе принимает backend.
 */
export function ProjectSettingsSurface() {
  const { workspaceId = '', projectId = '' } = useParams<{
    workspaceId: string;
    projectId: string;
  }>();
  const [searchParams] = useSearchParams();
  const navigate = useNavigate();
  const role = useWorkspaceRole(workspaceId);

  const requested = searchParams.get('section') ?? '';
  const section: SettingsSection = isSettingsSection(requested) ? requested : 'tools';

  const readTools = canReadTools(role);
  const readRepository = canReadRepository(role);
  const readMcp = canReadMcpServers(role);
  const readRoles = canReadRoles(role);
  const readModels = canReadProviders(role);

  const manageTools = canManageTools(role);
  const manageRepository = canManageRepository(role);
  const manageMcp = canManageMcpServers(role);
  const manageProviders = canManageProviders(role);

  const allowed = useMemo(() => {
    const map: Record<SettingsSection, boolean> = {
      tools: readTools,
      repository: readRepository,
      mcp: readMcp,
      roles: readRoles,
      models: readModels,
    };
    return map;
  }, [readTools, readRepository, readMcp, readRoles, readModels]);

  const visibleSections = SETTINGS_SECTIONS.filter((item) => allowed[item]);

  const catalog = useResource(
    () =>
      section === 'tools' && readTools
        ? fetchToolCatalog(workspaceId, projectId)
        : Promise.resolve({ tools: [] }),
    [workspaceId, projectId, section, readTools],
  );
  const repository = useResource(
    () =>
      section === 'repository' && readRepository
        ? fetchRepository(workspaceId, projectId)
        : Promise.resolve(null),
    [workspaceId, projectId, section, readRepository],
  );
  const servers = useResource(
    () =>
      section === 'mcp' && readMcp
        ? fetchMcpServers(workspaceId, projectId)
        : Promise.resolve({ servers: [] }),
    [workspaceId, projectId, section, readMcp],
  );

  const reloadAll = async (): Promise<void> => {
    await Promise.all([catalog.reload(), repository.reload(), servers.reload()]);
  };

  const basePath = `/workspaces/${workspaceId}/projects/${projectId}/settings`;

  const toolsPanel = (
    <div className="ps-stack" data-testid="settings-tools">
      {catalog.error ? (
        <SurfaceError
          title="Не удалось загрузить каталог тулзов"
          message={catalog.error}
          onRetry={() => void catalog.reload()}
        />
      ) : null}
      {catalog.loading && !catalog.data ? <SurfaceLoading label="Загрузка тулзов…" /> : null}
      <ToolPolicyCard
        workspaceId={workspaceId}
        projectId={projectId}
        tools={catalog.data?.tools ?? []}
        canManage={manageTools}
        onChanged={reloadAll}
      />
    </div>
  );

  const repositoryPanel = (
    <div className="ps-stack" data-testid="settings-repository">
      {repository.error ? (
        <SurfaceError
          title="Не удалось загрузить настройки репозитория"
          message={repository.error}
          onRetry={() => void repository.reload()}
        />
      ) : null}
      <RepositoryCard
        workspaceId={workspaceId}
        projectId={projectId}
        repository={repository.data}
        loading={repository.loading}
        canManage={manageRepository}
        onChanged={reloadAll}
      />
    </div>
  );

  const mcpPanel = (
    <div className="ps-stack" data-testid="settings-mcp">
      {servers.error ? (
        <SurfaceError
          title="Не удалось загрузить MCP-серверы"
          message={servers.error}
          onRetry={() => void servers.reload()}
        />
      ) : null}
      {servers.loading && !servers.data ? <SurfaceLoading label="Загрузка MCP-серверов…" /> : null}
      <McpServersCard
        workspaceId={workspaceId}
        projectId={projectId}
        servers={servers.data?.servers ?? []}
        canManage={manageMcp}
        onChanged={reloadAll}
      />
    </div>
  );

  const rolesPanel = (
    <RolesSection
      workspaceId={workspaceId}
      projectId={projectId}
      canRead={readRoles}
      canManage={manageProviders}
    />
  );

  const modelsPanel = (
    <ModelsSection
      workspaceId={workspaceId}
      projectId={projectId}
      canRead={readModels}
      canManage={manageProviders}
    />
  );

  const panels: Record<SettingsSection, ReactNode> = {
    tools: toolsPanel,
    repository: repositoryPanel,
    mcp: mcpPanel,
    roles: rolesPanel,
    models: modelsPanel,
  };

  const tabs: TabItem[] = visibleSections.map((item) => ({
    id: item,
    label: SETTINGS_SECTION_LABELS[item],
    panel: panels[item],
  }));

  return (
    <div className="page" data-testid="settings-surface" data-section={section}>
      <header className="page__header">
        <div className="page__title-row">
          <h1>Настройки проекта</h1>
          {role ? <Badge variant="accent">{role}</Badge> : null}
        </div>
        <p className="page__subtitle">
          Тулзы, репозиторий, MCP-серверы, роли и модели проекта. Секреты вводятся один раз и
          обратно не читаются.
        </p>
      </header>

      {allowed[section] ? (
        <Tabs
          items={tabs}
          activeId={section}
          onChange={(id) => navigate(`${basePath}?section=${id}`)}
          label="Разделы настроек"
        />
      ) : (
        <SurfaceForbidden
          title={`Нет доступа к разделу «${SETTINGS_SECTION_LABELS[section]}»`}
          permission={SETTINGS_SECTION_PERMISSIONS[section]}
        >
          Раздел настроек в этой роли недоступен.
        </SurfaceForbidden>
      )}
    </div>
  );
}
