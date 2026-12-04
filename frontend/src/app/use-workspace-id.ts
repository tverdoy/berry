import { useParams } from 'react-router-dom';

/**
 * Идентификатор workspace из маршрута.
 * Маршруты вида /workspaces/:workspaceId всегда содержат параметр;
 * пустая строка — защита на случай вызова вне такого маршрута.
 */
export function useWorkspaceId(): string {
  const params = useParams<{ workspaceId: string }>();
  return params['workspaceId'] ?? '';
}
