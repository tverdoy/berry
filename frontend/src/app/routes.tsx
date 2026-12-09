import { Suspense, lazy } from 'react';
import { Navigate, Route, Routes } from 'react-router-dom';

import { Skeleton } from '../design/components';
import { LoginPage } from '../features/auth/LoginPage';
import { AppLayout } from './layout/AppLayout';
import { NotFoundPage } from './NotFoundPage';
import { RequireAuth } from './RequireAuth';

const InvitePage = lazy(() =>
  import('../features/auth/InvitePage').then((m) => ({ default: m.InvitePage })),
);
const InvitesPage = lazy(() =>
  import('../features/invites/InvitesPage').then((m) => ({ default: m.InvitesPage })),
);
const MembersPage = lazy(() =>
  import('../features/members/MembersPage').then((m) => ({ default: m.MembersPage })),
);
const SessionsPage = lazy(() =>
  import('../features/members/SessionsPage').then((m) => ({ default: m.SessionsPage })),
);
const ProjectsPage = lazy(() =>
  import('../features/projects/ProjectsPage').then((m) => ({ default: m.ProjectsPage })),
);
const TokensPage = lazy(() =>
  import('../features/tokens/TokensPage').then((m) => ({ default: m.TokensPage })),
);
const WorkspacesPage = lazy(() =>
  import('../features/workspaces/WorkspacesPage').then((m) => ({ default: m.WorkspacesPage })),
);
const ModelProvidersPage = lazy(() =>
  import('../surfaces/model-providers/ModelProvidersPage').then((m) => ({
    default: m.ModelProvidersPage,
  })),
);
const OfficeLayout = lazy(() =>
  import('./layout/OfficeLayout').then((m) => ({ default: m.OfficeLayout })),
);

function RouteFallback() {
  return (
    <div className="page" aria-busy="true">
      <Skeleton variant="lines" count={4} label="экрана" />
    </div>
  );
}

/**
 * Маршруты berry с code-splitting экранов (начальный бандл < 150 КБ gzip).
 */
export function AppRoutes() {
  return (
    <Suspense fallback={<RouteFallback />}>
      <Routes>
        <Route path="/login" element={<LoginPage />} />
        <Route path="/invite/:token" element={<InvitePage />} />
        <Route element={<RequireAuth />}>
          <Route element={<AppLayout />}>
            <Route index element={<Navigate to="/workspaces" replace />} />
            <Route path="workspaces" element={<WorkspacesPage />} />
            <Route path="workspaces/:workspaceId" element={<Navigate to="projects" replace />} />
            <Route path="workspaces/:workspaceId/projects" element={<ProjectsPage />} />
            <Route
              path="workspaces/:workspaceId/projects/:projectId/*"
              element={<OfficeLayout />}
            />
            <Route path="workspaces/:workspaceId/providers" element={<ModelProvidersPage />} />
            <Route path="workspaces/:workspaceId/members" element={<MembersPage />} />
            <Route path="workspaces/:workspaceId/invites" element={<InvitesPage />} />
            <Route path="workspaces/:workspaceId/sessions" element={<SessionsPage />} />
            <Route path="tokens" element={<TokensPage />} />
          </Route>
        </Route>
        <Route path="*" element={<NotFoundPage />} />
      </Routes>
    </Suspense>
  );
}
