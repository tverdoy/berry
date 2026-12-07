import type { Role } from '../api/types';

/**
 * Клиентская копия таблицы прав из docs/ACCESS.md.
 * UI прячет недоступные действия, но решение о доступе принимает backend:
 * принудительный вызов вернёт 403, и UI покажет это сообщением об ошибке.
 */

export function canManageWorkspace(role: Role | null | undefined): boolean {
  return role === 'owner' || role === 'admin';
}

export function canDeleteWorkspace(role: Role | null | undefined): boolean {
  return role === 'owner';
}

export function canManageMembers(role: Role | null | undefined): boolean {
  return role === 'owner' || role === 'admin';
}

export function canManageProjects(role: Role | null | undefined): boolean {
  return role === 'owner' || role === 'admin';
}

export function canManageSessions(role: Role | null | undefined): boolean {
  return role === 'owner' || role === 'admin';
}

export function canAssignOwner(role: Role | null | undefined): boolean {
  return role === 'owner';
}

/** Чтение провайдеров, моделей и назначений доступно всем ролям workspace. */
export function canReadProviders(role: Role | null | undefined): boolean {
  return role === 'owner' || role === 'admin' || role === 'member' || role === 'viewer';
}

/** Управление провайдерами и проверка подключения: owner и admin. */
export function canManageProviders(role: Role | null | undefined): boolean {
  return role === 'owner' || role === 'admin';
}

/** Чтение сессий агентов и потока доступно всем ролям workspace. */
export function canReadAgentSessions(role: Role | null | undefined): boolean {
  return role === 'owner' || role === 'admin' || role === 'member' || role === 'viewer';
}

/** Отправка сообщений и отмена хода: owner, admin и member. */
export function canWriteAgentSessions(role: Role | null | undefined): boolean {
  return role === 'owner' || role === 'admin' || role === 'member';
}

/* Phase 3: тулзы, подтверждения, репозиторий и MCP (D13). */

/** Чтение каталога тулзов и политики проекта доступно всем ролям workspace. */
export function canReadTools(role: Role | null | undefined): boolean {
  return role === 'owner' || role === 'admin' || role === 'member' || role === 'viewer';
}

/** Изменение режима тулза проекта: owner и admin. */
export function canManageTools(role: Role | null | undefined): boolean {
  return role === 'owner' || role === 'admin';
}

/** Чтение запросов подтверждения доступно всем ролям workspace. */
export function canReadApprovals(role: Role | null | undefined): boolean {
  return role === 'owner' || role === 'admin' || role === 'member' || role === 'viewer';
}

/** Решение по запросу подтверждения: owner и admin. */
export function canDecideApprovals(role: Role | null | undefined): boolean {
  return role === 'owner' || role === 'admin';
}

/** Чтение настроек репозитория проекта доступно всем ролям workspace. */
export function canReadRepository(role: Role | null | undefined): boolean {
  return role === 'owner' || role === 'admin' || role === 'member' || role === 'viewer';
}

/** Настройка репозитория проекта: owner и admin. */
export function canManageRepository(role: Role | null | undefined): boolean {
  return role === 'owner' || role === 'admin';
}

/** Чтение списка MCP-серверов доступно всем ролям workspace. */
export function canReadMcpServers(role: Role | null | undefined): boolean {
  return role === 'owner' || role === 'admin' || role === 'member' || role === 'viewer';
}

/** Создание, изменение, удаление и проверка MCP-серверов: owner и admin. */
export function canManageMcpServers(role: Role | null | undefined): boolean {
  return role === 'owner' || role === 'admin';
}

/* Phase 4: офис — задачи, вопросы, роли, артефакты и уведомления (D12). */

/** Чтение задач, шагов, handoff и комментариев доступно всем ролям workspace. */
export function canReadTasks(role: Role | null | undefined): boolean {
  return role === 'owner' || role === 'admin' || role === 'member' || role === 'viewer';
}

/** Создание задачи, комментарий, отмена и запуск шага: owner, admin и member. */
export function canWriteTasks(role: Role | null | undefined): boolean {
  return role === 'owner' || role === 'admin' || role === 'member';
}

/** Чтение вопросов ролей доступно всем ролям workspace. */
export function canReadQuestions(role: Role | null | undefined): boolean {
  return role === 'owner' || role === 'admin' || role === 'member' || role === 'viewer';
}

/** Ответ на вопрос роли: owner, admin и member. */
export function canAnswerQuestions(role: Role | null | undefined): boolean {
  return role === 'owner' || role === 'admin' || role === 'member';
}

/** Чтение каталога ролей офиса доступно всем ролям workspace. */
export function canReadRoles(role: Role | null | undefined): boolean {
  return role === 'owner' || role === 'admin' || role === 'member' || role === 'viewer';
}

/** Чтение артефактов задачи доступно всем ролям workspace. */
export function canReadArtifacts(role: Role | null | undefined): boolean {
  return role === 'owner' || role === 'admin' || role === 'member' || role === 'viewer';
}

/** Чтение своих уведомлений доступно всем ролям workspace. */
export function canReadNotifications(role: Role | null | undefined): boolean {
  return role === 'owner' || role === 'admin' || role === 'member' || role === 'viewer';
}

/** Отметка уведомления прочитанным доступна всем ролям workspace. */
export function canWriteNotifications(role: Role | null | undefined): boolean {
  return role === 'owner' || role === 'admin' || role === 'member' || role === 'viewer';
}

/* Phase 5: движок workflow — планы, прогоны, попытки и бюджет (D12, D14). */

/* Phase 6: поверхности, очереди человека, граф и артефакты (D14). */

/** Чтение реестра поверхностей доступно всем ролям workspace. */
export function canReadSurfaces(role: Role | null | undefined): boolean {
  return role === 'owner' || role === 'admin' || role === 'member' || role === 'viewer';
}

/**
 * Чтение плана, версий, прогона и попыток доступно всем ролям workspace.
 * Чтение графа воркфлоу доступно всем ролям workspace.
 */
export function canReadWorkflow(role: Role | null | undefined): boolean {
  return role === 'owner' || role === 'admin' || role === 'member' || role === 'viewer';
}

/**
 * Создание версии плана, перезапуск прогона и изменение бюджета:
 * owner, admin и member.
 */
export function canWriteWorkflow(role: Role | null | undefined): boolean {
  return role === 'owner' || role === 'admin' || role === 'member';
}

/** Назначение цепочки моделей роли: owner и admin (право provider.manage). */
export function canManageRoleAssignments(role: Role | null | undefined): boolean {
  return role === 'owner' || role === 'admin';
}

/* Phase 7: метрики и находки COO, предложения улучшения (D14). */

/** Чтение метрик и находок COO доступно всем ролям workspace (право coo.read). */
export function canReadCoo(role: Role | null | undefined): boolean {
  return role === 'owner' || role === 'admin' || role === 'member' || role === 'viewer';
}

/** Ручной запуск анализа COO: owner и admin (право coo.run). */
export function canRunCooAnalysis(role: Role | null | undefined): boolean {
  return role === 'owner' || role === 'admin';
}

/** Чтение предложений улучшения доступно всем ролям workspace (право imp.read). */
export function canReadImprovements(role: Role | null | undefined): boolean {
  return role === 'owner' || role === 'admin' || role === 'member' || role === 'viewer';
}

/** Решение по предложению улучшения: owner, admin и member (право imp.triage). */
export function canTriageImprovements(role: Role | null | undefined): boolean {
  return role === 'owner' || role === 'admin' || role === 'member';
}
