import type { Notification } from '../api/types';

/** Сущность уведомления: идентификаторы workspace, проекта и самой сущности. */
export interface NotificationSubject {
  workspace_id: string;
  project_id: string;
  id: string;
}

/** Адрес карточки предложения внутри проекта. */
export function improvementPath(workspaceId: string, projectId: string, impId: string): string {
  return `/workspaces/${workspaceId}/projects/${projectId}/improvements/${impId}`;
}

/** Адрес поверхности задачи внутри проекта. */
export function taskPath(workspaceId: string, projectId: string, taskId: string): string {
  return `/workspaces/${workspaceId}/projects/${projectId}/tasks/${taskId}`;
}

/**
 * Адрес поверхности, к которой ведёт уведомление.
 *
 * Уведомление о предложении улучшения открывает карточку предложения,
 * остальные уведомления — карточку задачи.
 */
export function notificationPath(notification: Notification, subject: NotificationSubject): string {
  if (notification.kind === 'imp_proposed') {
    return improvementPath(subject.workspace_id, subject.project_id, subject.id);
  }
  return taskPath(subject.workspace_id, subject.project_id, subject.id);
}
