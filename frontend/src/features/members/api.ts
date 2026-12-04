import { apiRequest } from '../../api/client';
import type { Member, MemberSession, Role } from '../../api/types';

/** Участники workspace. */
export function fetchMembers(workspaceId: string): Promise<Member[]> {
  return apiRequest<Member[]>(`/workspaces/${workspaceId}/members`);
}

/** Изменение роли участника: доступно owner и admin. */
export function changeMemberRole(workspaceId: string, userId: string, role: Role): Promise<Member> {
  return apiRequest<Member>(`/workspaces/${workspaceId}/members/${userId}`, {
    method: 'PATCH',
    body: { role },
  });
}

/** Исключение участника из workspace: доступно owner и admin. */
export function removeMember(workspaceId: string, userId: string): Promise<void> {
  return apiRequest<void>(`/workspaces/${workspaceId}/members/${userId}`, { method: 'DELETE' });
}

/** Активные сессии участников workspace: доступно owner и admin. */
export function fetchMemberSessions(workspaceId: string): Promise<MemberSession[]> {
  return apiRequest<MemberSession[]>(`/workspaces/${workspaceId}/sessions`);
}

/** Отзыв сессии участника: доступно owner и admin. */
export function revokeMemberSession(workspaceId: string, sessionId: string): Promise<void> {
  return apiRequest<void>(`/workspaces/${workspaceId}/sessions/${sessionId}`, { method: 'DELETE' });
}
