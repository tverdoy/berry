import { apiRequest } from '../../api/client';
import type { Workspace } from '../../api/types';

/** Список workspaces, в которых состоит текущий пользователь. */
export function fetchWorkspaces(): Promise<Workspace[]> {
  return apiRequest<Workspace[]>('/workspaces');
}

/** Создание workspace: создатель становится его owner. */
export function createWorkspace(name: string): Promise<Workspace> {
  return apiRequest<Workspace>('/workspaces', { method: 'POST', body: { name } });
}

/** Переименование workspace: доступно owner и admin. */
export function renameWorkspace(workspaceId: string, name: string): Promise<Workspace> {
  return apiRequest<Workspace>(`/workspaces/${workspaceId}`, { method: 'PATCH', body: { name } });
}

/** Удаление workspace: доступно только owner. */
export function deleteWorkspace(workspaceId: string): Promise<void> {
  return apiRequest<void>(`/workspaces/${workspaceId}`, { method: 'DELETE' });
}
