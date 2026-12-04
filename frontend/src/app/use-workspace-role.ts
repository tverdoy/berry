import { useSession } from './session/session-context';
import type { Role } from '../api/types';

/** Роль текущего пользователя в workspace: роль проверяет backend, UI её скрывает. */
export function useWorkspaceRole(workspaceId: string | undefined): Role | null {
  const { workspaces } = useSession();
  return workspaces.find((item) => item.workspace_id === workspaceId)?.role ?? null;
}
