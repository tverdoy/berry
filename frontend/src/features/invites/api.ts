import { apiRequest } from '../../api/client';
import type { Invite, IssuedInvite, Role } from '../../api/types';

/** Список приглашений workspace: токен в списке не показывается. */
export function fetchInvites(workspaceId: string): Promise<Invite[]> {
  return apiRequest<Invite[]>(`/workspaces/${workspaceId}/invites`);
}

/** Выпуск приглашения: ссылка показывается один раз. */
export function issueInvite(workspaceId: string, role: Role): Promise<IssuedInvite> {
  return apiRequest<IssuedInvite>(`/workspaces/${workspaceId}/invites`, {
    method: 'POST',
    body: { role },
  });
}

/** Отзыв приглашения. */
export function revokeInvite(workspaceId: string, inviteId: string): Promise<void> {
  return apiRequest<void>(`/workspaces/${workspaceId}/invites/${inviteId}`, { method: 'DELETE' });
}
