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

/** Agent runtime: сессии, сообщения, ходы, события потока и расход. */
export type AgentSessionStatus = 'active' | 'archived';
export type AgentMessageRole = 'user' | 'assistant' | 'summary';
export type AgentTurnStatus = 'queued' | 'running' | 'succeeded' | 'failed' | 'cancelled';
export type AgentStreamEventType =
  'turn_started' | 'delta' | 'turn_completed' | 'turn_failed' | 'turn_cancelled';
export type AgentUsagePurpose = 'turn' | 'compaction';

export interface AgentSession {
  id: string;
  workspace_id: string;
  project_id: string;
  title: string;
  status: AgentSessionStatus;
  created_by: string | null;
  created_at: string;
  updated_at: string;
}

/** Попытка вызова модели в цепочке fallback: состав полей задаёт рантайм. */
export interface AgentTurnAttempt {
  model_id?: string;
  provider_type?: string;
  model_identifier?: string;
  result?: string;
  error_code?: string | null;
  [key: string]: unknown;
}

export interface AgentTurn {
  id: string;
  session_id: string;
  status: AgentTurnStatus;
  model_id: string | null;
  /** Модель, которую провайдер обслужил на самом деле: может отличаться от настроенной. */
  served_model?: string | null;
  attempts: AgentTurnAttempt[];
  error_code: string | null;
  cancel_requested: boolean;
  started_at: string | null;
  finished_at: string | null;
  created_at: string;
}

export interface AgentSessionDetail extends AgentSession {
  active_turn: AgentTurn | null;
}

export interface AgentMessage {
  id: string;
  session_id: string;
  role: AgentMessageRole;
  content: string;
  seq: number;
  client_message_id: string | null;
  covers_through_seq: number | null;
  turn_id: string | null;
  created_at: string;
}

export interface AgentMessagePage {
  messages: AgentMessage[];
  has_more: boolean;
  next_before_seq: number | null;
}

export interface SendMessageResponse {
  message: AgentMessage;
  turn: AgentTurn;
  created: boolean;
}

export interface AgentSessionTotals {
  input_tokens: number;
  output_tokens: number;
  cached_tokens: number;
  costs: Record<string, number>;
}

/** Расход одного вызова модели: токены и стоимость (стоимость — точная строка). */
export interface AgentUsage {
  id: string;
  turn_id: string | null;
  model_id: string | null;
  provider_type: string;
  model_identifier: string;
  /** Модель, которую провайдер обслужил на самом деле: может отличаться от настроенной. */
  served_model_identifier?: string | null;
  input_tokens: number;
  output_tokens: number;
  cached_tokens: number;
  cost: string | null;
  currency: string | null;
  purpose: AgentUsagePurpose;
  created_at: string;
}

export interface AgentStreamEvent {
  seq: number;
  turn_id: string;
  type: AgentStreamEventType;
  data: Record<string, unknown>;
  created_at: string;
}

/** Провайдеры моделей, их модели и назначения цепочек. */
export type ProviderType = 'openai_compatible' | 'anthropic';

export const PROVIDER_TYPES: readonly ProviderType[] = ['openai_compatible', 'anthropic'] as const;

export interface ModelProvider {
  id: string;
  workspace_id: string;
  name: string;
  type: ProviderType;
  base_url: string;
  key_mask: string;
  enabled: boolean;
  created_at: string;
  updated_at: string;
}

export interface ProviderModel {
  id: string;
  provider_id: string;
  model_id: string;
  display_name: string;
  supports_streaming: boolean;
  supports_tools: boolean;
  supports_images: boolean;
  supports_prompt_caching: boolean;
  context_window: number;
  max_output_tokens: number;
  input_price_per_million: number | null;
  output_price_per_million: number | null;
  cached_price_per_million: number | null;
  currency: string;
  enabled: boolean;
  created_at: string;
  updated_at: string;
}

export type AssignmentScope = 'workspace' | 'project';

export interface ModelAssignment {
  scope: AssignmentScope;
  project_id: string | null;
  model_ids: string[];
  effective_model_ids: string[];
}

export interface ConnectionCheck {
  ok: boolean;
  error: string | null;
}
