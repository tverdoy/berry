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
  // Phase 3: тулзы, подтверждения, репозиторий и MCP (D13).
  'tools:read',
  'tools:write',
  'approvals:read',
  'approvals:write',
  'repositories:read',
  'repositories:write',
  'mcp:read',
  'mcp:write',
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
export type AgentMessageRole = 'user' | 'assistant' | 'summary' | 'tool';
export type AgentTurnStatus = 'queued' | 'running' | 'succeeded' | 'failed' | 'cancelled';
export type AgentStreamEventType =
  | 'turn_started'
  | 'delta'
  | 'turn_completed'
  | 'turn_failed'
  | 'turn_cancelled'
  // Phase 3: события тулзов, подтверждений и саб-агентов (D11).
  | 'tool_call_started'
  | 'tool_call_completed'
  | 'approval_requested'
  | 'approval_resolved'
  | 'subagent_started'
  | 'subagent_completed';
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

/* Phase 3: тулзы, подтверждения, песочница, репозиторий, MCP и pull request (D14). */

/** Режим тулза в проекте: отключён, разрешён или требует подтверждения. */
export type ToolMode = 'disabled' | 'allowed' | 'approval_required';

export const TOOL_MODES: readonly ToolMode[] = [
  'disabled',
  'allowed',
  'approval_required',
] as const;

/** Вид тулза: встроенный, тулз MCP-сервера или порождение саб-агента. */
export type ToolKind = 'builtin' | 'mcp' | 'subagent';

/** Позиция каталога тулзов проекта с эффективным режимом. */
export interface ToolCatalogEntry {
  name: string;
  description: string;
  kind: ToolKind;
  /** Режим по умолчанию из каталога тулзов. */
  default_mode: ToolMode;
  /** Эффективный режим проекта: переопределение или режим по умолчанию. */
  mode: ToolMode;
  /** Тулз всегда требует человека: режим allowed сервер не принимает. */
  approval_mandatory: boolean;
  /** Тулз исполняется в песочнице. */
  requires_sandbox: boolean;
}

export interface ToolCatalogResponse {
  tools: ToolCatalogEntry[];
}

/** Ответ смены режима тулза: имя тулза и сохранённый режим. */
export interface ToolPolicyResponse {
  name: string;
  mode: ToolMode;
}

/** Статус вызова тулза. */
export type ToolCallStatus =
  'pending_approval' | 'running' | 'succeeded' | 'failed' | 'denied' | 'cancelled';

/** Статус запроса подтверждения опасного вызова. */
export type ApprovalStatus = 'pending' | 'approved' | 'denied' | 'expired' | 'cancelled';

export interface ToolApproval {
  id: string;
  session_id: string;
  turn_id: string;
  tool_call_id: string;
  tool_name: string;
  arguments: Record<string, unknown> | string | null;
  status: ApprovalStatus;
  requested_at: string;
  expires_at: string;
  decided_at: string | null;
  decided_by: string | null;
  comment: string | null;
}

export interface ToolApprovalList {
  approvals: ToolApproval[];
}

/** Решение по подтверждению внутри записи вызова тулза. */
export interface ToolCallApproval {
  id: string;
  status: ApprovalStatus;
  decided_by: string | null;
  decided_at: string | null;
  comment: string | null;
}

/** Вызов тулза сессии: аргументы и результат читаются по запросу пользователя. */
export interface AgentToolCall {
  id: string;
  turn_id: string;
  seq: number;
  iteration: number;
  name: string;
  kind: ToolKind;
  arguments: Record<string, unknown> | string | null;
  status: ToolCallStatus;
  result: string | null;
  result_length: number;
  is_error: boolean;
  error_code: string | null;
  approval: ToolCallApproval | null;
  sandbox_run_id: string | null;
  subagent_session_id: string | null;
  mcp_server_id: string | null;
  started_at: string | null;
  finished_at: string | null;
  created_at: string;
}

export interface ToolCallList {
  tool_calls: AgentToolCall[];
}

/** Статус песочницы хода. */
export type SandboxRunStatus = 'creating' | 'running' | 'stopping' | 'stopped' | 'failed';

/** Песочница сессии: контейнер, рабочая копия и ветка (ответ D14). */
export interface SandboxRun {
  id: string;
  turn_id: string;
  status: SandboxRunStatus;
  image: string;
  container_name: string | null;
  /** Рабочая копия песочницы на диске воркера. */
  workspace_path: string;
  branch: string | null;
  base_commit: string | null;
  started_at: string | null;
  finished_at: string | null;
  created_at: string;
}

/** Настройки репозитория проекта: значение токена API не возвращает. */
export interface ProjectRepository {
  configured: boolean;
  provider: string | null;
  url: string | null;
  default_branch: string | null;
  /** Маска токена: значение доступно только один раз при вводе. */
  token_mask: string | null;
  updated_at: string | null;
}

/** Транспорт MCP-сервера. */
export type McpTransport = 'http' | 'stdio';

export const MCP_TRANSPORTS: readonly McpTransport[] = ['http', 'stdio'] as const;

export interface McpServer {
  id: string;
  name: string;
  transport: McpTransport;
  url: string | null;
  command: string | null;
  args: string[];
  /** Имена заголовков: значения секретов API не возвращает. */
  header_names: string[];
  /** Имена переменных окружения: значения секретов API не возвращает. */
  env_names: string[];
  enabled: boolean;
  requires_approval: boolean;
  timeout_seconds: number | null;
  created_at: string;
  updated_at: string;
}

export interface McpServerList {
  servers: McpServer[];
}

/** Тулз MCP-сервера, обнаруженный при проверке подключения. */
export interface McpToolDescriptor {
  name: string;
  description: string;
}

export interface McpCheckResult {
  ok: boolean;
  tools: McpToolDescriptor[];
  error_code: string | null;
  message: string | null;
}

/** Открытый pull request проекта (ответ D14). */
export interface PullRequest {
  id: string;
  session_id: string | null;
  turn_id: string | null;
  provider: string;
  repository: string;
  number: number | null;
  url: string | null;
  title: string | null;
  head_branch: string;
  base_branch: string;
  status: string;
  created_at: string;
}

export interface PullRequestList {
  pull_requests: PullRequest[];
}

/** Человекочитаемые названия режимов тулза. */
export const TOOL_MODE_LABELS: Record<ToolMode, string> = {
  disabled: 'отключён',
  allowed: 'разрешён',
  approval_required: 'требует подтверждения',
};

/** Человекочитаемые названия статусов вызова тулза. */
export const TOOL_CALL_STATUS_LABELS: Record<ToolCallStatus, string> = {
  pending_approval: 'ждёт подтверждения',
  running: 'выполняется',
  succeeded: 'успешно',
  failed: 'ошибка',
  denied: 'отклонён',
  cancelled: 'отменён',
};

/** Человекочитаемые названия статусов запроса подтверждения. */
export const APPROVAL_STATUS_LABELS: Record<ApprovalStatus, string> = {
  pending: 'ожидает решения',
  approved: 'подтверждён',
  denied: 'отклонён',
  expired: 'истёк',
  cancelled: 'отменён',
};
