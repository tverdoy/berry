import { useMemo } from 'react';
import type { ReactNode } from 'react';
import { Link, useNavigate, useParams, useSearchParams } from 'react-router-dom';

import {
  listProjectAgentProfiles,
  listProjectEnvironments,
  listProjectPlaybooks,
} from '../../api/office';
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
  canReadWorkflow,
} from '../../app/permissions';
import { useProject } from '../../app/use-project';
import { useResource } from '../../app/use-resource';
import { useWorkspaceRole } from '../../app/use-workspace-role';
import { Alert, Badge, Button, Card, Glyph, SurfaceHeader, Tabs } from '../../design/components';
import type { TabItem } from '../../design/components';
import { McpServersCard } from '../project-tools/McpServersCard';
import { RepositoryCard } from '../project-tools/RepositoryCard';
import { ToolPolicyCard } from '../project-tools/ToolPolicyCard';
import { fetchMcpServers, fetchRepository, fetchToolCatalog } from '../project-tools/api';
import { SurfaceError, SurfaceForbidden, SurfaceLoading } from '../surface-state';
import { ModelsSection } from './ModelsSection';
import { RolesSection } from './RolesSection';
import {
  SETTINGS_SECTION_GLYPHS,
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
  const project = useProject(workspaceId, projectId);

  const requested = searchParams.get('section') ?? '';
  const section: SettingsSection = isSettingsSection(requested) ? requested : 'tools';

  const readTools = canReadTools(role);
  const readRepository = canReadRepository(role);
  const readMcp = canReadMcpServers(role);
  const readRoles = canReadRoles(role);
  const readModels = canReadProviders(role);
  const readWorkflow = canReadWorkflow(role);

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
      profiles: readRoles,
      playbooks: readWorkflow,
      environments: readTools,
    };
    return map;
  }, [readTools, readRepository, readMcp, readRoles, readModels, readWorkflow]);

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
  const profiles = useResource(
    () =>
      section === 'profiles' && readRoles
        ? listProjectAgentProfiles(projectId)
        : Promise.resolve([]),
    [projectId, section, readRoles],
  );
  const playbooks = useResource(
    () =>
      section === 'playbooks' && readWorkflow
        ? listProjectPlaybooks(projectId)
        : Promise.resolve([]),
    [projectId, section, readWorkflow],
  );
  const environments = useResource(
    () =>
      section === 'environments' && readTools
        ? listProjectEnvironments(projectId)
        : Promise.resolve([]),
    [projectId, section, readTools],
  );

  const reloadAll = async (): Promise<void> => {
    await Promise.all([
      catalog.reload(),
      repository.reload(),
      servers.reload(),
      profiles.reload(),
      playbooks.reload(),
      environments.reload(),
    ]);
  };

  const basePath = `/workspaces/${workspaceId}/projects/${projectId}/settings`;
  const toolsPath = `/workspaces/${workspaceId}/projects/${projectId}/tools`;
  const providersPath = `/workspaces/${workspaceId}/providers`;

  const canRefreshActive = section === 'tools' || section === 'repository' || section === 'mcp';
  const refreshing =
    (section === 'tools' && catalog.loading && catalog.data !== null) ||
    (section === 'repository' && repository.loading && repository.data !== null) ||
    (section === 'mcp' && servers.loading && servers.data !== null);

  const toolsPanel = (
    <div className="ps-stack" data-testid="settings-tools">
      {!manageTools ? (
        <Alert variant="info" title="Только чтение" role="alert">
          Изменение политик тулзов доступно только owner и admin.
        </Alert>
      ) : null}
      {catalog.error ? (
        <SurfaceError
          title="Не удалось загрузить каталог тулзов"
          message={catalog.error}
          onRetry={() => void catalog.reload()}
        />
      ) : null}
      {catalog.loading && !catalog.data ? (
        <SurfaceLoading label="Загрузка тулзов…" variant="rows" />
      ) : !catalog.error ? (
        <ToolPolicyCard
          workspaceId={workspaceId}
          projectId={projectId}
          tools={catalog.data?.tools ?? []}
          canManage={manageTools}
          onChanged={reloadAll}
        />
      ) : null}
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
      {servers.loading && !servers.data ? (
        <SurfaceLoading label="Загрузка MCP-серверов…" variant="rows" />
      ) : !servers.error ? (
        <McpServersCard
          workspaceId={workspaceId}
          projectId={projectId}
          servers={servers.data?.servers ?? []}
          canManage={manageMcp}
          actionVariant="primary"
          onChanged={reloadAll}
        />
      ) : null}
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

  const profilesPanel = (
    <div className="ps-stack" data-testid="settings-profiles">
      {profiles.error ? (
        <SurfaceError
          title="Не удалось загрузить профили агентов"
          message={profiles.error}
          onRetry={() => void profiles.reload()}
        />
      ) : null}
      {profiles.loading && !profiles.data ? (
        <SurfaceLoading label="Загрузка профилей агентов…" variant="rows" />
      ) : !profiles.error ? (
        <Card
          title="Профили агентов"
          description="Настраиваемые роли, системные инструкции и группы тулзов проекта."
        >
          {(profiles.data ?? []).length === 0 ? (
            <p className="bd-muted">Профилей агентов пока нет.</p>
          ) : (
            <ul className="bd-stack">
              {(profiles.data ?? []).map((profile) => (
                <li key={profile.id} data-testid={`profile-item-${profile.role_key}`}>
                  <strong>{profile.name}</strong>{' '}
                  <span className="bd-mono">({profile.role_key})</span>
                  {profile.description ? <p className="bd-muted">{profile.description}</p> : null}
                </li>
              ))}
            </ul>
          )}
        </Card>
      ) : null}
    </div>
  );

  const playbooksPanel = (
    <div className="ps-stack" data-testid="settings-playbooks">
      {playbooks.error ? (
        <SurfaceError
          title="Не удалось загрузить плейбуки"
          message={playbooks.error}
          onRetry={() => void playbooks.reload()}
        />
      ) : null}
      {playbooks.loading && !playbooks.data ? (
        <SurfaceLoading label="Загрузка плейбуков…" variant="rows" />
      ) : !playbooks.error ? (
        <Card
          title="Плейбуки воркфлоу"
          description="Шаблоны DAG-графов, доступные при создании задач проекта."
        >
          {(playbooks.data ?? []).length === 0 ? (
            <p className="bd-muted">Плейбуков пока нет.</p>
          ) : (
            <ul className="bd-stack">
              {(playbooks.data ?? []).map((pb) => (
                <li key={pb.id} data-testid={`playbook-item-${pb.key}`}>
                  <strong>{pb.name}</strong> <span className="bd-mono">({pb.key})</span>
                  {pb.is_default ? <Badge variant="accent">по умолчанию</Badge> : null}
                  {pb.description ? <p className="bd-muted">{pb.description}</p> : null}
                </li>
              ))}
            </ul>
          )}
        </Card>
      ) : null}
    </div>
  );

  const environmentsPanel = (
    <div className="ps-stack" data-testid="settings-environments">
      {environments.error ? (
        <SurfaceError
          title="Не удалось загрузить среды выполнения"
          message={environments.error}
          onRetry={() => void environments.reload()}
        />
      ) : null}
      {environments.loading && !environments.data ? (
        <SurfaceLoading label="Загрузка сред выполнения…" variant="rows" />
      ) : !environments.error ? (
        <Card
          title="Среда выполнения"
          description="Базовые образы контейнеров песочницы и sidecar-сервисы (Postgres, Redis)."
        >
          {(environments.data ?? []).length === 0 ? (
            <p className="bd-muted">Среды выполнения ещё не настроены.</p>
          ) : (
            <ul className="bd-stack">
              {(environments.data ?? []).map((env) => (
                <li key={env.id} data-testid={`environment-item-${env.id}`}>
                  <strong>{env.name}</strong> <span className="bd-mono">{env.base_image}</span>
                  {env.status ? <Badge variant="neutral">{env.status}</Badge> : null}
                </li>
              ))}
            </ul>
          )}
        </Card>
      ) : null}
    </div>
  );

  const panels: Record<SettingsSection, ReactNode> = {
    tools: toolsPanel,
    repository: repositoryPanel,
    mcp: mcpPanel,
    roles: rolesPanel,
    models: modelsPanel,
    profiles: profilesPanel,
    playbooks: playbooksPanel,
    environments: environmentsPanel,
  };

  const tabs: TabItem[] = visibleSections.map((item) => ({
    id: item,
    label: (
      <span className="ps-tab-label">
        <Glyph name={SETTINGS_SECTION_GLYPHS[item]} size="sm" />
        <span>{SETTINGS_SECTION_LABELS[item]}</span>
      </span>
    ),
    panel: panels[item],
  }));

  return (
    <div className="page ps-page" data-testid="settings-surface" data-section={section}>
      <SurfaceHeader
        eyebrow={
          <>
            <Glyph name="settings" size="sm" />
            <span>Настройки</span>
            <span className="bd-surface-header__context">{project?.name ?? '…'}</span>
          </>
        }
        title="Настройки проекта"
        badges={role ? <Badge variant="accent">{role}</Badge> : null}
        meta={
          <>
            <span>Секреты вводятся один раз и обратно не читаются</span>
            <Link to={toolsPath}>Тулзы и песочница</Link>
            <Link to={providersPath}>Провайдеры workspace</Link>
          </>
        }
        actions={
          canRefreshActive && allowed[section] ? (
            <Button
              variant="secondary"
              size="sm"
              loading={refreshing}
              onClick={() => void reloadAll()}
            >
              Обновить
            </Button>
          ) : null
        }
      />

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
