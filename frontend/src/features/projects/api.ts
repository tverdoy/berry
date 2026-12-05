import { apiRequest } from '../../api/client';
import type { Project, ProjectVisibility } from '../../api/types';

/** Проекты workspace, доступные текущему пользователю. */
export function fetchProjects(workspaceId: string): Promise<Project[]> {
  return apiRequest<Project[]>(`/workspaces/${workspaceId}/projects`);
}

/** Создание проекта: доступно owner и admin. */
export function createProject(
  workspaceId: string,
  name: string,
  visibility: ProjectVisibility,
): Promise<Project> {
  return apiRequest<Project>(`/workspaces/${workspaceId}/projects`, {
    method: 'POST',
    body: { name, visibility },
  });
}

/** Изменение проекта: доступно owner и admin. */
export function updateProject(
  workspaceId: string,
  projectId: string,
  name: string,
  visibility: ProjectVisibility,
): Promise<Project> {
  return apiRequest<Project>(`/workspaces/${workspaceId}/projects/${projectId}`, {
    method: 'PATCH',
    body: { name, visibility },
  });
}

/** Удаление проекта: доступно owner и admin. */
export function deleteProject(workspaceId: string, projectId: string): Promise<void> {
  return apiRequest<void>(`/workspaces/${workspaceId}/projects/${projectId}`, { method: 'DELETE' });
}
