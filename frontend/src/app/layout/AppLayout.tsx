import { useMemo } from 'react';
import { NavLink, Outlet, useMatch, useNavigate } from 'react-router-dom';

import { Alert, Badge, Button } from '../../design/components';
import { canManageMembers, canManageProviders, canManageSessions } from '../permissions';
import { useSession } from '../session/session-context';
import { useWorkspaceRole } from '../use-workspace-role';
import { NotificationsMenu } from './NotificationsMenu';

interface NavItem {
  to: string;
  label: string;
  end?: boolean;
}

/** Каркас приложения: навигация, переключение workspace, выход и область страниц. */
export function AppLayout() {
  const { user, workspaces, signOut, sessionError } = useSession();
  const navigate = useNavigate();

  const sectionMatch = useMatch('/workspaces/:workspaceId/*');
  const rootMatch = useMatch('/workspaces/:workspaceId');
  const activeWorkspaceId =
    sectionMatch?.params['workspaceId'] ?? rootMatch?.params['workspaceId'] ?? null;
  const activeMembership =
    workspaces.find((item) => item.workspace_id === activeWorkspaceId) ?? null;
  const role = activeMembership?.role ?? null;

  // Роль для уведомлений: активный workspace, иначе первый участник workspace.
  // Уведомления личные и не привязаны к одному workspace, поэтому счётчик виден
  // и на страницах вне workspace.
  const activeWorkspaceRole = useWorkspaceRole(activeWorkspaceId ?? undefined);
  const notificationsRole = activeWorkspaceRole ?? workspaces[0]?.role ?? null;

  const navItems = useMemo(() => {
    const items: NavItem[] = [{ to: '/workspaces', label: 'Workspaces', end: true }];
    if (activeMembership) {
      const base = `/workspaces/${activeMembership.workspace_id}`;
      items.push({ to: `${base}/projects`, label: 'Projects' });
      if (canManageProviders(role)) {
        items.push({ to: `${base}/providers`, label: 'Providers' });
      }
      items.push({ to: `${base}/members`, label: 'Members' });
      if (canManageMembers(role)) {
        items.push({ to: `${base}/invites`, label: 'Invites' });
      }
      if (canManageSessions(role)) {
        items.push({ to: `${base}/sessions`, label: 'Sessions' });
      }
    }
    items.push({ to: '/tokens', label: 'Tokens' });
    return items;
  }, [activeMembership, role]);

  const handleWorkspaceChange = (value: string) => {
    if (value) {
      navigate(`/workspaces/${value}/projects`);
    }
  };

  const handleSignOut = async () => {
    await signOut();
    navigate('/login', { replace: true });
  };

  return (
    <div className="app-layout">
      <header className="app-header">
        <span className="app-header__brand">berry</span>
        <nav className="app-header__nav" aria-label="Основная навигация">
          {navItems.map((item) => (
            <NavLink
              key={item.to}
              to={item.to}
              end={item.end}
              className={({ isActive }) =>
                isActive ? 'app-nav-link app-nav-link--active' : 'app-nav-link'
              }
            >
              {item.label}
            </NavLink>
          ))}
        </nav>
        <div className="app-header__actions">
          <NotificationsMenu role={notificationsRole} />
          {workspaces.length > 0 ? (
            <div className="app-workspace-switcher">
              <label className="bd-visually-hidden" htmlFor="workspace-switcher">
                Workspace
              </label>
              <select
                id="workspace-switcher"
                className="bd-field__control"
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
              {activeMembership ? <Badge variant="accent">{activeMembership.role}</Badge> : null}
            </div>
          ) : null}
          {user ? <span className="app-header__user">{user.username}</span> : null}
          <Button variant="ghost" size="sm" onClick={() => void handleSignOut()}>
            Выйти
          </Button>
        </div>
      </header>
      <main className="app-main">
        {sessionError ? (
          <div className="app-main__notice">
            <Alert variant="error" title="Ошибка сессии">
              {sessionError}
            </Alert>
          </div>
        ) : null}
        <Outlet />
      </main>
    </div>
  );
}
