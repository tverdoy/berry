import { useEffect, useState } from 'react';

import type { Project } from '../api/types';
import { fetchProjects } from '../features/projects/api';

/** Кэш списков проектов по workspace: заголовки поверхностей не дёргают API на каждый переход. */
const cache = new Map<string, Promise<Project[]>>();

/** Сбрасывает кэш проектов workspace: после создания, переименования или удаления. */
export function invalidateProjects(workspaceId: string): void {
  cache.delete(workspaceId);
}

/** Проект по идентификатору для заголовков поверхностей; null — пока не загружен. */
export function useProject(workspaceId: string, projectId: string): Project | null {
  const [project, setProject] = useState<Project | null>(null);
  useEffect(() => {
    if (!workspaceId || !projectId) {
      setProject(null);
      return undefined;
    }
    let cancelled = false;
    let request = cache.get(workspaceId);
    if (!request) {
      request = fetchProjects(workspaceId);
      cache.set(workspaceId, request);
      request.catch(() => cache.delete(workspaceId));
    }
    request
      .then((items) => {
        if (!cancelled) setProject(items.find((item) => item.id === projectId) ?? null);
      })
      .catch(() => {
        if (!cancelled) setProject(null);
      });
    return () => {
      cancelled = true;
    };
  }, [workspaceId, projectId]);
  return project;
}
