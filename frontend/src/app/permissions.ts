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
