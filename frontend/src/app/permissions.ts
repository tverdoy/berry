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
