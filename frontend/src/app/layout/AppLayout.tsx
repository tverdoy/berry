import { useCallback, useEffect, useMemo, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { NavLink, Outlet, useLocation, useMatch, useNavigate } from 'react-router-dom';

import { fetchProjectQueueCount } from '../../api/office';
import type { Project, Role } from '../../api/types';
import { fetchProjects } from '../../features/projects/api';
import {
  Alert,
  Glyph,
  Kbd,
  LIQUID_GLASS_LABELS,
  PanelErrorBoundary,
  Popover,
  useLiquidGlass,
} from '../../design/components';
import type { LiquidGlassPreference } from '../../design/components';
import type { GlyphName } from '../../design/glyphs';
import { CommandPalette, ShortcutsDialog } from '../commands/CommandPalette';
import { MOD_LABEL, useCommands, useRegisterCommands } from '../commands/commands-context';
import { CommandsProvider } from '../commands/CommandsProvider';
import type { Command } from '../commands/commands-context';
import {
  canManageMembers,
  canManageProviders,
  canManageSessions,
  canReadApprovals,
  canReadCoo,
  canReadImprovements,
  canReadQuestions,
  canReadTools,
} from '../permissions';
import { useSession } from '../session/session-context';
import { WorkspaceStreamProvider } from '../stream/WorkspaceStreamProvider';
import { THEME_LABELS, useTheme } from '../theme/theme-context';
import type { ThemeMode } from '../theme/theme-context';
import { useWorkspaceRole } from '../use-workspace-role';
import { NotificationsMenu } from './NotificationsMenu';

/** Ключ свёрнутости боковой панели: несекретное предпочтение раскладки. */
const SIDEBAR_KEY = 'berry.sidebar.collapsed';
/** Сколько проектов показывать в боковой панели. */
const SIDEBAR_PROJECTS = 4;

interface NavItem {
  to: string;
  label: string;
  glyph: GlyphName;
  end?: boolean;
  /** Дополнительные префиксы адреса, при которых пункт активен. */
  activePrefixes?: string[];
  count?: number | null;
  testId?: string;
}

function readCollapsed(): boolean {
  try {
    return window.localStorage.getItem(SIDEBAR_KEY) === '1';
  } catch {
    return false;
  }
}

/** Каркас приложения: единый SSE workspace, боковая панель, палитра команд и область экранов. */
export function AppLayout() {
  const { workspaces } = useSession();
  const sectionMatch = useMatch('/workspaces/:workspaceId/*');
  const rootMatch = useMatch('/workspaces/:workspaceId');
  const activeWorkspaceId =
    sectionMatch?.params['workspaceId'] ?? rootMatch?.params['workspaceId'] ?? null;
  const streamWorkspaceId = activeWorkspaceId ?? workspaces[0]?.workspace_id ?? null;

  return (
    <WorkspaceStreamProvider workspaceId={streamWorkspaceId}>
      <CommandsProvider>
        <Shell />
        <CommandPalette />
        <ShortcutsDialog />
      </CommandsProvider>
    </WorkspaceStreamProvider>
  );
}

function Shell() {
  const { user, workspaces, signOut, sessionError } = useSession();
  const navigate = useNavigate();
  const location = useLocation();
  const { setPaletteOpen } = useCommands();
  const { mode, setMode } = useTheme();
  const { preference: glassPreference, setPreference: setGlassPreference } = useLiquidGlass();
  const [collapsed, setCollapsed] = useState(readCollapsed);

  const sectionMatch = useMatch('/workspaces/:workspaceId/*');
  const rootMatch = useMatch('/workspaces/:workspaceId');
  const projectMatch = useMatch('/workspaces/:workspaceId/projects/:projectId/*');
  const activeWorkspaceId =
    sectionMatch?.params['workspaceId'] ?? rootMatch?.params['workspaceId'] ?? null;
  const activeProjectId = projectMatch?.params['projectId'] ?? null;
  const activeMembership =
    workspaces.find((item) => item.workspace_id === activeWorkspaceId) ?? null;
  const role = activeMembership?.role ?? null;

  // Роль для уведомлений: активный workspace, иначе первый участник workspace.
  const activeWorkspaceRole = useWorkspaceRole(activeWorkspaceId ?? undefined);
  const notificationsRole = activeWorkspaceRole ?? workspaces[0]?.role ?? null;

  const toggleCollapsed = useCallback(() => {
    setCollapsed((value) => {
      const next = !value;
      try {
        window.localStorage.setItem(SIDEBAR_KEY, next ? '1' : '0');
      } catch {
        // Хранилище недоступно: свёрнутость действует до перезагрузки.
      }
      return next;
    });
  }, []);

  const projects = useWorkspaceProjects(
    activeMembership ? activeWorkspaceId : null,
    location.pathname,
  );
  const activeProject = projects.find((project) => project.id === activeProjectId) ?? null;
  const queueCount = useProjectQueueCount(activeWorkspaceId, activeProjectId, role);

  const workspaceBase = activeMembership ? `/workspaces/${activeMembership.workspace_id}` : null;
  const projectBase =
    workspaceBase && activeProjectId ? `${workspaceBase}/projects/${activeProjectId}` : null;

  const projectItems = useMemo<NavItem[]>(() => {
    if (!projectBase) return [];
    const items: NavItem[] = [
      {
        to: `${projectBase}/board`,
        label: 'Доска',
        glyph: 'board',
        activePrefixes: [`${projectBase}/tasks`],
        testId: 'project-nav-board',
      },
    ];
    if (canReadQuestions(role) || canReadApprovals(role)) {
      items.push({
        to: `${projectBase}/queues/questions`,
        label: 'Очереди',
        glyph: 'queue',
        activePrefixes: [`${projectBase}/queues`],
        count: queueCount,
        testId: 'project-nav-queues',
      });
    }
    if (canReadCoo(role)) {
      items.push({
        to: `${projectBase}/coo`,
        label: 'COO',
        glyph: 'chart',
        testId: 'project-nav-coo',
      });
    }
    if (canReadImprovements(role)) {
      items.push({
        to: `${projectBase}/improvements`,
        label: 'Улучшения',
        glyph: 'spark',
        testId: 'project-nav-improvements',
      });
    }
    if (canReadTools(role)) {
      items.push({
        to: `${projectBase}/settings`,
        label: 'Настройки',
        glyph: 'settings',
        testId: 'project-nav-settings',
      });
      items.push({
        to: `${projectBase}/settings?section=tools`,
        label: 'Тулзы',
        glyph: 'terminal',
        testId: 'project-nav-tools',
      });
    }
    return items;
  }, [projectBase, role, queueCount]);

  const workspaceItems = useMemo<NavItem[]>(() => {
    if (!workspaceBase) return [];
    const items: NavItem[] = [
      { to: `${workspaceBase}/projects`, label: 'Проекты', glyph: 'project', end: true },
    ];
    if (canManageProviders(role)) {
      items.push({ to: `${workspaceBase}/providers`, label: 'Провайдеры', glyph: 'provider' });
    }
    items.push({ to: `${workspaceBase}/members`, label: 'Участники', glyph: 'members' });
    if (canManageMembers(role)) {
      items.push({ to: `${workspaceBase}/invites`, label: 'Приглашения', glyph: 'invite' });
    }
    if (canManageSessions(role)) {
      items.push({ to: `${workspaceBase}/sessions`, label: 'Сессии', glyph: 'session' });
    }
    return items;
  }, [workspaceBase, role]);

  const accountItems: NavItem[] = [
    { to: '/workspaces', label: 'Все workspaces', glyph: 'workspace', end: true },
    { to: '/tokens', label: 'Токены', glyph: 'token' },
  ];

  const handleWorkspaceChange = (workspaceId: string) => {
    if (workspaceId) {
      navigate(`/workspaces/${workspaceId}/projects`);
    } else {
      navigate('/workspaces');
    }
  };

  const handleSignOut = async () => {
    await signOut();
    navigate('/login', { replace: true });
  };

  // Команды каркаса: разделы, проекты, тема и панель.
  const commands = useMemo<Command[]>(() => {
    const list: Command[] = [];
    for (const item of projectItems) {
      list.push({
        id: `project:${item.to}`,
        title: item.label,
        group: 'Проект',
        glyph: item.glyph,
        hint: activeProject?.name,
        keywords: 'поверхность проект',
        hotkey:
          item.label === 'Доска'
            ? { prefix: 'g', key: 'b' }
            : item.label === 'Очереди'
              ? { prefix: 'g', key: 'q' }
              : undefined,
        run: () => navigate(item.to),
      });
    }
    for (const item of [...workspaceItems, ...accountItems]) {
      list.push({
        id: `nav:${item.to}`,
        title: item.label,
        group: 'Перейти',
        glyph: item.glyph,
        run: () => navigate(item.to),
      });
    }
    if (workspaceBase) {
      for (const project of projects) {
        list.push({
          id: `open-project:${project.id}`,
          title: project.name,
          group: 'Workspace',
          glyph: 'project',
          keywords: 'проект открыть',
          run: () => navigate(`${workspaceBase}/projects/${project.id}/board`),
        });
      }
    }
    for (const workspace of workspaces) {
      if (workspace.workspace_id === activeWorkspaceId) continue;
      list.push({
        id: `workspace:${workspace.workspace_id}`,
        title: `Перейти в ${workspace.name}`,
        group: 'Workspace',
        glyph: 'workspace',
        keywords: 'workspace переключить',
        run: () => navigate(`/workspaces/${workspace.workspace_id}/projects`),
      });
    }
    (['light', 'dark', 'system'] as ThemeMode[]).forEach((value) => {
      list.push({
        id: `theme:${value}`,
        title: `Тема: ${THEME_LABELS[value].toLowerCase()}`,
        group: 'Действия',
        glyph: value === 'dark' ? 'moon' : value === 'light' ? 'sun' : 'system',
        keywords: 'тема оформление theme',
        hint: mode === value ? 'сейчас' : undefined,
        run: () => setMode(value),
      });
    });
    (['auto', 'css'] as LiquidGlassPreference[]).forEach((value) => {
      list.push({
        id: `liquid-glass:${value}`,
        title: `Оптическое стекло: ${LIQUID_GLASS_LABELS[value]}`,
        group: 'Действия',
        glyph: 'spark',
        keywords: 'стекло liquid glass webgl webgpu css оптика',
        hint: glassPreference === value ? 'сейчас' : undefined,
        run: () => setGlassPreference(value),
      });
    });
    list.push({
      id: 'sidebar:toggle',
      title: collapsed ? 'Развернуть боковую панель' : 'Свернуть боковую панель',
      group: 'Действия',
      glyph: 'panel',
      hotkey: { key: 'b', mod: true },
      run: toggleCollapsed,
    });
    list.push({
      id: 'session:sign-out',
      title: 'Выйти из berry',
      group: 'Действия',
      glyph: 'logout',
      run: () => void handleSignOut(),
    });
    return list;
    // handleSignOut пересоздаётся на каждый рендер; команда читает актуальную через замыкание.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [
    projectItems,
    workspaceItems,
    workspaceBase,
    projects,
    workspaces,
    activeWorkspaceId,
    activeProject,
    mode,
    glassPreference,
    collapsed,
    navigate,
    setMode,
    setGlassPreference,
    toggleCollapsed,
  ]);
  useRegisterCommands('shell', commands);

  const otherProjects = projects.filter((project) => project.id !== activeProjectId);

  return (
    <div className="shell" data-sidebar={collapsed ? 'collapsed' : 'expanded'}>
      <aside className="sidebar bd-glass-subtle" aria-label="Боковая панель" data-testid="sidebar">
        <div className="sidebar__top">
          <NavLink to="/workspaces" className="sidebar__brand" aria-label="berry — на главную">
            <Glyph name="berry" size="lg" className="sidebar__logo" />
            <span className="sidebar__wordmark">berry</span>
          </NavLink>
          <button
            type="button"
            className="sidebar__icon-button sidebar__collapse"
            onClick={toggleCollapsed}
            aria-label={collapsed ? 'Развернуть боковую панель' : 'Свернуть боковую панель'}
            aria-pressed={collapsed}
            data-testid="sidebar-toggle"
            data-tooltip={collapsed ? `Развернуть · ${MOD_LABEL}B` : undefined}
          >
            <Glyph name="panel" size="sm" />
          </button>
        </div>

        <button
          type="button"
          className="sidebar__search"
          onClick={() => setPaletteOpen(true)}
          data-testid="command-palette-trigger"
          aria-label="Поиск и команды"
          data-tooltip={collapsed ? `Поиск · ${MOD_LABEL}K` : undefined}
        >
          <Glyph name="search" size="sm" />
          <span className="sidebar__search-label">Поиск и команды</span>
          <Kbd keys={[MOD_LABEL, 'K']} className="sidebar__search-kbd" />
        </button>

        {workspaces.length > 0 ? (
          <div className="sidebar__workspace">
            <label className="sidebar__caption" htmlFor="workspace-switcher">
              Workspace
            </label>
            <div className="sidebar__workspace-row">
              <Glyph name="workspace" size="sm" className="sidebar__workspace-glyph" />
              <select
                id="workspace-switcher"
                className="bd-field__control sidebar__workspace-select"
                value={activeWorkspaceId ?? ''}
                onChange={(event) => handleWorkspaceChange(event.target.value)}
              >
                <option value="">Выберите workspace</option>
                {workspaces.map((workspace) => (
                  <option key={workspace.workspace_id} value={workspace.workspace_id}>
                    {workspace.name}
                  </option>
                ))}
              </select>
            </div>
          </div>
        ) : null}

        <div className="sidebar__scroll">
          {activeProject || projectBase ? (
            <nav className="sidebar__group" aria-label="Проект" data-testid="project-nav">
              <div className="sidebar__group-label">
                <span className="sidebar__group-title">Проект</span>
                <span className="sidebar__group-name" title={activeProject?.name}>
                  {activeProject?.name ?? '…'}
                </span>
              </div>
              <ul className="sidebar__list">
                {projectItems.map((item) => (
                  <SidebarLink key={item.to} item={item} pathname={location.pathname} />
                ))}
              </ul>
            </nav>
          ) : null}

          {workspaceItems.length > 0 ? (
            <nav className="sidebar__group" aria-label="Основная навигация">
              <div className="sidebar__group-label">
                <span className="sidebar__group-title">Workspace</span>
                <span className="sidebar__group-name" title={activeMembership?.name}>
                  {activeMembership?.name}
                </span>
              </div>
              <ul className="sidebar__list">
                {workspaceItems.map((item) => (
                  <SidebarLink key={item.to} item={item} pathname={location.pathname} />
                ))}
              </ul>
              {otherProjects.length > 0 ? (
                <ul className="sidebar__list sidebar__projects" aria-label="Проекты workspace">
                  {otherProjects.slice(0, SIDEBAR_PROJECTS).map((project) => (
                    <li key={project.id}>
                      <NavLink
                        to={`${workspaceBase}/projects/${project.id}/board`}
                        className="sidebar__link sidebar__link--project"
                        title={project.name}
                      >
                        <span className="sidebar__project-mark" aria-hidden="true">
                          {project.name.trim().charAt(0).toUpperCase() || '·'}
                        </span>
                        <span className="sidebar__link-label">{project.name}</span>
                      </NavLink>
                    </li>
                  ))}
                </ul>
              ) : null}
            </nav>
          ) : null}

          <nav
            className="sidebar__group"
            aria-label={workspaceItems.length > 0 ? 'Аккаунт' : 'Основная навигация'}
          >
            <div className="sidebar__group-label">
              <span className="sidebar__group-title">Аккаунт</span>
            </div>
            <ul className="sidebar__list">
              {accountItems.map((item) => (
                <SidebarLink key={item.to} item={item} pathname={location.pathname} />
              ))}
            </ul>
          </nav>
        </div>

        <div className="sidebar__footer">
          <NotificationsMenu role={notificationsRole} />
          <ThemeSwitcher />
          <div className="sidebar__user">
            <span className="sidebar__avatar" aria-hidden="true">
              {user?.username.charAt(0).toUpperCase() ?? '·'}
            </span>
            <span className="sidebar__user-text">
              <span className="sidebar__user-name">{user?.username}</span>
              {role ? <span className="sidebar__user-role">{role}</span> : null}
            </span>
            <button
              type="button"
              className="sidebar__icon-button"
              onClick={() => void handleSignOut()}
              aria-label="Выйти"
              data-tooltip={collapsed ? 'Выйти' : undefined}
            >
              <Glyph name="logout" size="sm" />
            </button>
          </div>
        </div>
      </aside>

      <main className="shell__main" id="main">
        {sessionError ? (
          <div className="shell__notice">
            <Alert variant="error" title="Ошибка сессии">
              {sessionError}
            </Alert>
          </div>
        ) : null}
        <PanelErrorBoundary label="Экран" resetKey={location.pathname}>
          <Outlet />
        </PanelErrorBoundary>
      </main>
    </div>
  );
}

function SidebarLink({ item, pathname }: { item: NavItem; pathname: string }) {
  const extraActive = item.activePrefixes?.some((prefix) => pathname.startsWith(prefix)) ?? false;
  return (
    <li>
      <NavLink
        to={item.to}
        end={item.end}
        data-testid={item.testId}
        className={({ isActive }) =>
          isActive || extraActive ? 'sidebar__link sidebar__link--active' : 'sidebar__link'
        }
        aria-current={extraActive ? 'page' : undefined}
        data-tooltip={item.label}
      >
        <Glyph name={item.glyph} size="sm" className="sidebar__link-glyph" />
        <span className="sidebar__link-label">{item.label}</span>
        {item.count ? (
          <span
            className="sidebar__count"
            data-testid={item.testId ? `${item.testId}-count` : undefined}
          >
            {item.count}
          </span>
        ) : null}
      </NavLink>
    </li>
  );
}

const THEME_GLYPH: Record<ThemeMode, GlyphName> = { light: 'sun', dark: 'moon', system: 'system' };

/** Переключатель темы и режима оптического стекла (спеки `design-language`, `app-shell`). */
function ThemeSwitcher() {
  const { mode, setMode } = useTheme();
  const { preference, setPreference } = useLiquidGlass();
  return (
    <Popover
      label={`Тема: ${THEME_LABELS[mode].toLowerCase()}`}
      side="right"
      triggerClassName="sidebar__theme-trigger bd-button bd-button--ghost bd-button--sm"
      testId="theme-switcher"
      panelTestId="theme-menu"
      trigger={
        <>
          <Glyph name={THEME_GLYPH[mode]} size="sm" className="sidebar__link-glyph" />
          <span className="sidebar__link-label">Тема · {THEME_LABELS[mode].toLowerCase()}</span>
        </>
      }
    >
      {(close) => (
        <div className="bd-menu" role="menu" aria-label="Тема и оформление интерфейса">
          <div className="bd-menu__label">Тема</div>
          {(['light', 'dark', 'system'] as ThemeMode[]).map((value) => (
            <button
              key={value}
              type="button"
              role="menuitemradio"
              aria-checked={mode === value}
              className="bd-menu__item"
              data-theme-option={value}
              onClick={() => {
                setMode(value);
                close();
              }}
            >
              <Glyph name={THEME_GLYPH[value]} size="sm" />
              {THEME_LABELS[value]}
            </button>
          ))}
          <div className="bd-menu__separator" role="separator" />
          <div className="bd-menu__label">Оптическое стекло</div>
          {(['auto', 'css'] as LiquidGlassPreference[]).map((value) => (
            <button
              key={value}
              type="button"
              role="menuitemradio"
              aria-checked={preference === value}
              className="bd-menu__item"
              data-liquid-option={value}
              onClick={() => {
                setPreference(value);
                close();
              }}
            >
              <Glyph name={value === 'auto' ? 'spark' : 'panel'} size="sm" />
              {LIQUID_GLASS_LABELS[value]}
            </button>
          ))}
        </div>
      )}
    </Popover>
  );
}

/** Проекты активного workspace для навигации; обновляются при переходах. */
function useWorkspaceProjects(workspaceId: string | null, pathname: string): Project[] {
  const [projects, setProjects] = useState<Project[]>([]);
  // Список перечитывается при смене раздела: проект мог быть создан или удалён.
  const section = pathname.split('/').slice(0, 5).join('/');
  useEffect(() => {
    if (!workspaceId) {
      setProjects([]);
      return undefined;
    }
    let cancelled = false;
    fetchProjects(workspaceId)
      .then((items) => {
        if (!cancelled) setProjects(items);
      })
      .catch(() => {
        // Навигация не падает: список проектов доступен на экране проектов.
        if (!cancelled) setProjects([]);
      });
    return () => {
      cancelled = true;
    };
  }, [workspaceId, section]);
  return projects;
}

/** Число ожиданий человека в проекте: обновляется через React Query и единый SSE. */
function useProjectQueueCount(
  workspaceId: string | null,
  projectId: string | null,
  role: Role | null,
): number | null {
  const allowed = canReadQuestions(role) || canReadApprovals(role);
  const { data } = useQuery<number>({
    queryKey: ['queues', workspaceId, 'count', projectId],
    queryFn: () => fetchProjectQueueCount(workspaceId!, projectId!),
    enabled: Boolean(workspaceId && projectId && allowed),
  });
  return typeof data === 'number' ? data : null;
}
