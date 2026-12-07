/**
 * Клиент офиса: задачи, шаги, вопросы, подтверждения, артефакты, роли и уведомления (D13).
 *
 * Пути заданы без префикса `/api`: его добавляет `apiRequest`. Маршруты задач, вопросов,
 * подтверждений и артефактов не содержат workspace: он берётся из проекта или самой
 * сущности, а чужой workspace отвечает 404.
 */

import { apiRequest } from './client';
import type {
  ApprovalKind,
  ApprovalQueue,
  ApprovalQueueItem,
  ApprovalStatus,
  Artifact,
  ArtifactList,
  Notification,
  NotificationList,
  ProjectQuestion,
  QuestionList,
  QuestionStatus,
  ReadAllResult,
  RoleAssignment,
  RoleCatalogItem,
  SurfaceDescriptor,
  Task,
  TaskCard,
  TaskComment,
  TaskStep,
  TaskSummary,
  UnreadCount,
  WorkflowBudgetResponse,
  WorkflowLimits,
  WorkflowPlanDefinition,
  WorkflowPlanResponse,
  WorkflowRunResponse,
  WorkflowVersion,
} from './types';

/** Решение по подтверждению: подтвердить или отклонить. */
export type ApprovalDecision = 'approve' | 'deny';

/** Задачи проекта для доски: статус, текущая роль и активный шаг. */
export function listProjectTasks(projectId: string): Promise<TaskSummary[]> {
  return apiRequest<TaskSummary[]>(`/projects/${projectId}/tasks`);
}

/** Новая задача проекта со статусом `new`. */
export function createProjectTask(
  projectId: string,
  input: { title: string; description?: string },
): Promise<Task> {
  return apiRequest<Task>(`/projects/${projectId}/tasks`, {
    method: 'POST',
    body: { title: input.title, description: input.description ?? '' },
  });
}

/** Карточка задачи: шаги, handoff, вопросы, подтверждения, артефакты и комментарии. */
export function getTaskCard(taskId: string): Promise<TaskCard> {
  return apiRequest<TaskCard>(`/tasks/${taskId}`);
}

/** Комментарий к задаче от участника. */
export function addTaskComment(taskId: string, content: string): Promise<TaskComment> {
  return apiRequest<TaskComment>(`/tasks/${taskId}/comments`, {
    method: 'POST',
    body: { content },
  });
}

/** Отмена задачи: активный шаг, вопросы и подтверждения переходят в `cancelled`. */
export function cancelTask(taskId: string): Promise<Task> {
  return apiRequest<Task>(`/tasks/${taskId}/cancel`, { method: 'POST' });
}

/** Запуск шага человеком: источник шага — `human`. */
export function startTaskStep(
  taskId: string,
  input: { role_key: string; input_payload?: Record<string, unknown> | null },
): Promise<TaskStep> {
  return apiRequest<TaskStep>(`/tasks/${taskId}/steps`, {
    method: 'POST',
    body: { role_key: input.role_key, input_payload: input.input_payload ?? null },
  });
}

/** Вопросы проекта с фильтром по статусу и лимитом. */
export function listProjectQuestions(
  projectId: string,
  options: { status?: QuestionStatus; limit?: number } = {},
): Promise<QuestionList> {
  return apiRequest<QuestionList>(`/projects/${projectId}/questions`, {
    query: { status: options.status, limit: options.limit ?? 50 },
  });
}

/** Ответ человека на ожидающий вопрос: ход роли продолжается после ответа. */
export function answerQuestion(questionId: string, answer: string): Promise<ProjectQuestion> {
  return apiRequest<ProjectQuestion>(`/questions/${questionId}/answer`, {
    method: 'POST',
    body: { answer },
  });
}

/** Общая очередь подтверждений workspace с фильтрами по статусу, виду и проекту. */
export function listApprovals(
  options: {
    status?: ApprovalStatus | 'all';
    kind?: ApprovalKind;
    project_id?: string;
    limit?: number;
  } = {},
): Promise<ApprovalQueue> {
  return apiRequest<ApprovalQueue>('/approvals', {
    query: {
      status: options.status ?? 'pending',
      kind: options.kind,
      project_id: options.project_id,
      limit: options.limit ?? 50,
    },
  });
}

/** Решение по подтверждению любого вида: вызов тулза или приёмка задачи. */
export function decideApproval(
  approvalId: string,
  decision: ApprovalDecision,
  comment?: string,
): Promise<ApprovalQueueItem> {
  return apiRequest<ApprovalQueueItem>(`/approvals/${approvalId}/decide`, {
    method: 'POST',
    body: { decision, comment: comment ?? null },
  });
}

/** Артефакты задачи в порядке создания. */
export function listTaskArtifacts(taskId: string): Promise<ArtifactList> {
  return apiRequest<ArtifactList>(`/tasks/${taskId}/artifacts`);
}

/** Один артефакт: содержимое, адрес и метаданные. */
export function getArtifact(artifactId: string): Promise<Artifact> {
  return apiRequest<Artifact>(`/artifacts/${artifactId}`);
}

/** Каталог ролей офиса с эффективной цепочкой моделей каждой роли. */
export function listProjectRoles(projectId: string): Promise<RoleCatalogItem[]> {
  return apiRequest<RoleCatalogItem[]>(`/projects/${projectId}/roles`);
}

/** Назначение цепочки моделей на роль проекта. */
export function getRoleAssignment(projectId: string, roleKey: string): Promise<RoleAssignment> {
  return apiRequest<RoleAssignment>(`/projects/${projectId}/roles/${roleKey}/assignment`);
}

/** Задаёт цепочку моделей роли проекта. */
export function setRoleAssignment(
  projectId: string,
  roleKey: string,
  modelIds: string[],
): Promise<RoleAssignment> {
  return apiRequest<RoleAssignment>(`/projects/${projectId}/roles/${roleKey}/assignment`, {
    method: 'PUT',
    body: { model_ids: modelIds },
  });
}

/** Свои уведомления от новых к старым. */
export function listNotifications(
  options: { limit?: number; offset?: number } = {},
): Promise<NotificationList> {
  return apiRequest<NotificationList>('/notifications', {
    query: { limit: options.limit ?? 50, offset: options.offset ?? 0 },
  });
}

/** Счётчик непрочитанных уведомлений для шапки. */
export function fetchUnreadCount(): Promise<UnreadCount> {
  return apiRequest<UnreadCount>('/notifications/unread-count');
}

/** Отмечает своё уведомление прочитанным. */
export function markNotificationRead(notificationId: string): Promise<Notification> {
  return apiRequest<Notification>(`/notifications/${notificationId}/read`, { method: 'POST' });
}

/** Отмечает все свои непрочитанные уведомления прочитанными. */
export function markAllNotificationsRead(): Promise<ReadAllResult> {
  return apiRequest<ReadAllResult>('/notifications/read-all', { method: 'POST' });
}

/* Phase 5: движок workflow — план, версии, прогон и бюджет (D12, D15). */

/**
 * План задачи: активная версия, ноды, рёбра, лимиты и история версий.
 *
 * 404 — у задачи нет плана: это обычное состояние, а не ошибка.
 */
export function getTaskWorkflowPlan(taskId: string): Promise<WorkflowPlanResponse> {
  return apiRequest<WorkflowPlanResponse>(`/tasks/${taskId}/workflow`);
}

/**
 * Новая версия плана.
 *
 * Версия во время прогона ждёт подтверждения человека (D7); без прогона она
 * становится активной сразу.
 */
export function createTaskWorkflowVersion(
  taskId: string,
  input: { definition: WorkflowPlanDefinition; summary?: string | null },
): Promise<WorkflowVersion> {
  return apiRequest<WorkflowVersion>(`/tasks/${taskId}/workflow/versions`, {
    method: 'POST',
    body: { definition: input.definition, summary: input.summary ?? null },
  });
}

/** Прогон задачи: статус, текущая нода, счётчики, расход и попытки. */
export function getTaskWorkflowRun(taskId: string): Promise<WorkflowRunResponse> {
  return apiRequest<WorkflowRunResponse>(`/tasks/${taskId}/workflow/run`);
}

/**
 * Перезапуск прогона: новый прогон начинается с ноды остановки прежнего,
 * накопленный расход сохраняется (D12).
 */
export function restartTaskWorkflowRun(taskId: string): Promise<WorkflowRunResponse> {
  return apiRequest<WorkflowRunResponse>(`/tasks/${taskId}/workflow/restart`, {
    method: 'POST',
  });
}

/** Изменение бюджета прогона: лимиты по стоимости, токенам, итерациям и rework (D12). */
export function updateTaskWorkflowBudget(
  taskId: string,
  limits: WorkflowLimits,
): Promise<WorkflowBudgetResponse> {
  return apiRequest<WorkflowBudgetResponse>(`/tasks/${taskId}/workflow/budget`, {
    method: 'PUT',
    body: { limits },
  });
}

/* Phase 6: реестр поверхностей (D11). */

/**
 * Реестр поверхностей проекта: ключ, область, маршрут, право на чтение и параметры.
 *
 * Клиентский реестр поверхностей повторяет этот список: ключи и маршруты должны
 * совпадать, иначе deep-link из ответа ассистента откроет не ту поверхность.
 */
export function listProjectSurfaces(projectId: string): Promise<SurfaceDescriptor[]> {
  return apiRequest<SurfaceDescriptor[]>(`/projects/${projectId}/surfaces`);
}
