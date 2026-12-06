import { Navigate, Route, Routes } from 'react-router-dom';

import { InvitePage } from '../features/auth/InvitePage';
import { LoginPage } from '../features/auth/LoginPage';
import { InvitesPage } from '../features/invites/InvitesPage';
import { MembersPage } from '../features/members/MembersPage';
import { SessionsPage } from '../features/members/SessionsPage';
import { ProjectsPage } from '../features/projects/ProjectsPage';
import { TokensPage } from '../features/tokens/TokensPage';
import { WorkspacesPage } from '../features/workspaces/WorkspacesPage';
import { ModelProvidersPage } from '../surfaces/model-providers/ModelProvidersPage';
import { AppLayout } from './layout/AppLayout';
import { OfficeLayout } from './layout/OfficeLayout';
import { NotFoundPage } from './NotFoundPage';
import { RequireAuth } from './RequireAuth';

/**
 * Маршруты berry: публичные экраны входа, защищённое рабочее пространство
 * и оболочка проекта с поверхностями (D14).
 *
 * Поверхности проекта (`board`, `tasks/:taskId`, `tools`) выбирает
 * `surfaces/router.tsx`; маршрут ассистента открывает доску.
 */
export function AppRoutes() {
  return (
    <Routes>
      <Route path="/login" element={<LoginPage />} />
      <Route path="/invite/:token" element={<InvitePage />} />
      <Route element={<RequireAuth />}>
        <Route element={<AppLayout />}>
          <Route index element={<Navigate to="/workspaces" replace />} />
          <Route path="workspaces" element={<WorkspacesPage />} />
          <Route path="workspaces/:workspaceId" element={<Navigate to="projects" replace />} />
          <Route path="workspaces/:workspaceId/projects" element={<ProjectsPage />} />
          <Route path="workspaces/:workspaceId/projects/:projectId/*" element={<OfficeLayout />} />
          <Route path="workspaces/:workspaceId/providers" element={<ModelProvidersPage />} />
          <Route path="workspaces/:workspaceId/members" element={<MembersPage />} />
          <Route path="workspaces/:workspaceId/invites" element={<InvitesPage />} />
          <Route path="workspaces/:workspaceId/sessions" element={<SessionsPage />} />
          <Route path="tokens" element={<TokensPage />} />
        </Route>
      </Route>
      <Route path="*" element={<NotFoundPage />} />
    </Routes>
  );
}
