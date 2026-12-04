/** Типы контракта API berry. Роли и права описаны в docs/ACCESS.md. */

export type Role = 'owner' | 'admin' | 'member' | 'viewer';

export const ROLES: readonly Role[] = ['owner', 'admin', 'member', 'viewer'] as const;

export type InviteStatus = 'pending' | 'used' | 'revoked' | 'expired';

export type ProjectVisibility = 'workspace' | 'restricted';

export interface UserSummary {
  id: string;
  username: string;
}

export interface WorkspaceMembership {
  workspace_id: string;
  name: string;
  slug: string;
  role: Role;
}

export interface SessionResponse {
  user: UserSummary;
  csrf_token: string;
}

export interface MeResponse {
  user: UserSummary;
  csrf_token: string | null;
  workspaces: WorkspaceMembership[];
}

export interface BootstrapStatusResponse {
  open: boolean;
}

export interface InviteInfoResponse {
  workspace_name: string;
  role: Role;
  expires_at: string;
  status: InviteStatus;
}

export interface Workspace {
  id: string;
  name: string;
  slug: string;
  role: Role | null;
  created_at: string;
}

export interface Project {
  id: string;
  workspace_id: string;
  name: string;
  visibility: ProjectVisibility;
  created_at: string;
}

export interface Member {
  user_id: string;
  username: string;
  role: Role;
  joined_at: string;
}

export interface Invite {
  id: string;
  role: Role;
  status: InviteStatus;
  expires_at: string;
  created_at: string;
}

export interface IssuedInvite extends Invite {
  token: string;
  invite_path: string;
}

export interface MemberSession {
  id: string;
  user_id: string;
  username: string;
  ip_address: string | null;
  user_agent: string | null;
  created_at: string;
  last_seen_at: string;
  expires_at: string;
}

export interface AccessToken {
  id: string;
  name: string;
  scopes: string[];
  created_at: string;
  expires_at: string | null;
  revoked_at: string | null;
  last_used_at: string | null;
}

export interface IssuedAccessToken extends AccessToken {
  token: string;
}

export const TOKEN_SCOPES = [
  'workspaces:read',
  'workspaces:write',
  'members:read',
  'members:write',
  'sessions:read',
  'sessions:write',
  'projects:read',
  'projects:write',
  'tasks:write',
  'events:read',
] as const;

export type TokenScope = (typeof TOKEN_SCOPES)[number];

/** Человекочитаемые названия ролей. */
export const ROLE_LABELS: Record<Role, string> = {
  owner: 'owner',
  admin: 'admin',
  member: 'member',
  viewer: 'viewer',
};

/** Человекочитаемые названия статусов приглашения. */
export const INVITE_STATUS_LABELS: Record<InviteStatus, string> = {
  pending: 'активно',
  used: 'использовано',
  revoked: 'отозвано',
  expired: 'просрочено',
};
