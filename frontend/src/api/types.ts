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
  'events:read',
  'providers:read',
  'providers:write',
  'agent_sessions:read',
  'agent_sessions:write',
  // Phase 4 / v2: задачи, вопросы, роли, артефакты и уведомления офиса.
  'tasks:read',
  'tasks:write',
  'questions:read',
  'questions:write',
  'roles:read',
  'roles:write',
  'artifacts:read',
  'artifacts:write',
  'notifications:read',
  'notifications:write',
  // Phase 3 / v2: тулзы, подтверждения, репозиторий, среды и MCP.
  'tools:read',
  'tools:write',
  'approvals:read',
  'approvals:write',
  'repositories:read',
  'repositories:write',
  'mcp:read',
  'mcp:write',
  'environments:read',
  'environments:write',
  // Phase 5 / v2: планы, версии, прогоны, поверхности.
  'workflows:read',
  'workflows:write',
  'surfaces:read',
  // Phase 7 / v2: Engineering Ops (COO) и предложения улучшения.
  'coo:read',
  'coo:write',
  'imp:read',
  'imp:write',
  // Диагностика и администрирование установки (is_superadmin).
  'diagnostics:read',
  'admin:write',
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
export type AgentTurnStatus =
  'queued' | 'running' | 'waiting_human' | 'succeeded' | 'failed' | 'cancelled';
export type AgentStreamEventType =
  | 'turn_started'
  | 'delta'
  | 'thinking'
  | 'tool_output_chunk'
  | 'turn_waiting_human'
  | 'turn_completed'
  | 'turn_failed'
  | 'turn_cancelled'
  // Phase 3: события тулзов, подтверждений и саб-агентов (D11).
  | 'tool_call_started'
  | 'tool_call_completed'
  | 'approval_requested'
  | 'approval_resolved'
  | 'subagent_started'
  | 'subagent_completed'
  // Phase 4: вопрос человеку, ответ на него и открытие поверхности (D5, D14).
  | 'question_asked'
  | 'question_answered'
  | 'surface_open';
export type AgentUsagePurpose = 'turn' | 'compaction';

export type AssistantMode = 'coordinator' | 'pair';

export interface AgentSession {
  id: string;
  workspace_id: string;
  project_id: string;
  title: string;
  status: AgentSessionStatus;
  assistant_mode?: AssistantMode;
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
  proxy_url_mask?: string | null;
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

/** Область назначения цепочки моделей: workspace, проект или роль проекта (D8). */
export type AssignmentScope = 'workspace' | 'project' | 'role';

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
/* Phase 4: офис — задачи, шаги, handoff, вопросы, подтверждения, артефакты, роли,
   уведомления и поверхности (D13, D14). */

/** Статус задачи на доске. */
export type TaskStatus =
  | 'new'
  | 'in_progress'
  | 'blocked_on_human'
  | 'awaiting_acceptance'
  | 'blocked'
  | 'done'
  | 'cancelled';

export const TASK_STATUSES: readonly TaskStatus[] = [
  'new',
  'in_progress',
  'blocked_on_human',
  'awaiting_acceptance',
  'blocked',
  'done',
  'cancelled',
] as const;

/** Итоговые статусы задачи: из них переход запрещён. */
export const TASK_FINAL_STATUSES: readonly TaskStatus[] = ['done', 'cancelled'] as const;

/** Статус шага задачи. */
export type StepStatus =
  'queued' | 'running' | 'waiting_human' | 'succeeded' | 'failed' | 'cancelled';

export const STEP_STATUSES: readonly StepStatus[] = [
  'queued',
  'running',
  'waiting_human',
  'succeeded',
  'failed',
  'cancelled',
] as const;

/** Активный шаг: у задачи не больше одного такого шага (D3). */
export const STEP_ACTIVE_STATUSES: readonly StepStatus[] = [
  'queued',
  'running',
  'waiting_human',
] as const;

/** Источник шага: передача от роли или запуск человеком. */
export type StepSource = 'agent' | 'human';

export interface Task {
  id: string;
  workspace_id: string;
  project_id: string;
  title: string;
  description: string;
  status: TaskStatus;
  current_role: string | null;
  created_by: string | null;
  created_at: string;
  updated_at: string;
}

/** Активный шаг задачи в списке доски. */
export interface ActiveStep {
  id: string;
  seq: number;
  role_key: string;
  status: StepStatus;
}

/** Задача в списке доски. */
export interface TaskSummary {
  id: string;
  title: string;
  status: TaskStatus;
  current_role: string | null;
  active_step: ActiveStep | null;
  updated_at: string;
}

/** Шаг задачи: роль, сессия, ход, входной payload и итог. */
export interface TaskStep {
  id: string;
  seq: number;
  role_key: string;
  status: StepStatus;
  source: StepSource;
  from_role: string | null;
  session_id: string | null;
  turn_id: string | null;
  input_payload: Record<string, unknown>;
  error_code: string | null;
  started_at: string | null;
  finished_at: string | null;
  created_at: string;
}

/** Передача задачи между ролями. */
export interface Handoff {
  from_step_id: string | null;
  from_role: string;
  to_step_id: string;
  to_role: string;
  created_at: string;
}

/** Статус вопроса человеку. */
export type QuestionStatus = 'pending' | 'answered' | 'expired' | 'cancelled';

export const QUESTION_STATUSES: readonly QuestionStatus[] = [
  'pending',
  'answered',
  'expired',
  'cancelled',
] as const;

/** Вопрос роли человеку в карточке задачи. */
export interface Question {
  id: string;
  status: QuestionStatus;
  question: string;
  context: string | null;
  answer: string | null;
  answered_by: string | null;
  asked_at: string;
  expires_at: string;
  answered_at: string | null;
}

/** Вопрос в списке проекта: с задачей и шагом (D13). */
export interface ProjectQuestion extends Question {
  task_id: string;
  step_id: string | null;
}

export interface QuestionList {
  questions: ProjectQuestion[];
}

/** Вид подтверждения: вызов тулза, приёмка задачи или смена версии плана (D6, D7). */
export type ApprovalKind = 'tool_call' | 'task_acceptance' | 'plan_change';

export const APPROVAL_KINDS: readonly ApprovalKind[] = [
  'tool_call',
  'task_acceptance',
  'plan_change',
] as const;

/** Подтверждение в карточке задачи. */
export interface Approval {
  id: string;
  kind: ApprovalKind;
  status: ApprovalStatus;
  tool_name: string | null;
  summary: string | null;
  task_id: string | null;
  step_id: string | null;
  requested_at: string;
  expires_at: string;
  decided_at: string | null;
  decided_by: string | null;
  comment: string | null;
  /** Версия плана, которую подтверждает запрос: только у вида `plan_change` (D7). */
  plan_version_id?: string | null;
  /** Прогон, во время которого создана версия плана: только у вида `plan_change` (D7). */
  run_id?: string | null;
}

/** Подтверждение в общей очереди: поля вида зависят от kind (D6, D13). */
export interface ApprovalQueueItem extends Approval {
  project_id: string;
  /** Сессия подтверждения: у вида `plan_change` её может не быть (D7). */
  session_id: string | null;
  /** Ход подтверждения: у вида `plan_change` его может не быть (D7). */
  turn_id: string | null;
  tool_call_id: string | null;
  arguments: Record<string, unknown> | string | null;
  /** Версия плана, которую подтверждает запрос: только у вида `plan_change` (D7). */
  plan_version_id: string | null;
  /** Прогон, во время которого создана версия плана: только у вида `plan_change` (D7). */
  run_id: string | null;
}

export interface ApprovalQueue {
  approvals: ApprovalQueueItem[];
}

/** Вид артефакта задачи (D9). */
export type ArtifactKind = 'spec' | 'report' | 'diff' | 'pull_request' | 'link' | 'file';

export const ARTIFACT_KINDS: readonly ArtifactKind[] = [
  'spec',
  'report',
  'diff',
  'pull_request',
  'link',
  'file',
] as const;

export interface Artifact {
  id: string;
  kind: ArtifactKind;
  title: string;
  content: string | null;
  url: string | null;
  metadata: Record<string, unknown>;
  created_at: string;
  /** Признак усечения: ответ вернул не всё содержимое артефакта (D6). */
  truncated?: boolean;
  /** Полный размер содержимого артефакта: при усечении больше отданного. */
  size?: number | null;
}

export interface ArtifactList {
  artifacts: Artifact[];
}

export interface TaskComment {
  id: string;
  author_id: string | null;
  content: string;
  created_at: string;
}

/** Запись таймлайна карточки: вид записи, идентификатор и время. */
export interface TimelineEntry {
  kind: string;
  id: string;
  created_at: string;
}

export interface TaskCard {
  task: Task;
  steps: TaskStep[];
  handoffs: Handoff[];
  questions: Question[];
  approvals: Approval[];
  artifacts: Artifact[];
  comments: TaskComment[];
  timeline: TimelineEntry[];
}

/** Роль каталога офиса с эффективной цепочкой моделей (D2, D8). */
export interface RoleCatalogItem {
  role_key: string;
  name: string;
  purpose: string;
  instructions: string;
  tool_names: string[];
  allow_mcp: boolean;
  handoff_targets: string[];
  can_request_acceptance: boolean;
  effective_model_ids: string[];
  effective_scope: string | null;
}

/** Назначение цепочки моделей на роль проекта. */
export interface RoleAssignment {
  scope: AssignmentScope;
  role_key: string;
  project_id: string;
  model_ids: string[];
  effective_model_ids: string[];
  effective_scope: string | null;
}

/** Вид уведомления участнику (D10). */
export type NotificationKind =
  | 'question_asked'
  | 'acceptance_requested'
  | 'task_blocked'
  | 'task_done'
  // Phase 7: уведомление о предложении улучшения (D17).
  | 'imp_proposed';

export interface Notification {
  id: string;
  kind: NotificationKind;
  task_id: string | null;
  /** Предложение улучшения: заполняется у вида `imp_proposed` (D17). */
  imp_id: string | null;
  created_at: string;
  read_at: string | null;
}

export interface NotificationList {
  notifications: Notification[];
}

export interface UnreadCount {
  unread_count: number;
}

export interface ReadAllResult {
  marked: number;
}

/* Phase 6: реестр поверхностей, поток событий, очереди человека и артефакты (D2, D7, D11). */

/** Ключ поверхности из реестра поверхностей (D11). */
export type SurfaceKey =
  | 'board'
  | 'task'
  | 'workflow'
  | 'artifact'
  | 'questions'
  | 'approvals'
  | 'settings'
  // Phase 7: метрики и находки COO, список предложений улучшения и его карточка.
  | 'coo'
  | 'improvements'
  | 'improvement';

export const SURFACE_KEYS: readonly SurfaceKey[] = [
  'board',
  'task',
  'workflow',
  'artifact',
  'questions',
  'approvals',
  'settings',
  'coo',
  'improvements',
  'improvement',
] as const;

/** Область поверхности: проект или workspace. */
export type SurfaceScope = 'project' | 'workspace';

/** Описание поверхности из реестра backend: GET /projects/{project_id}/surfaces (D11). */
export interface SurfaceDescriptor {
  key: SurfaceKey;
  scope: SurfaceScope;
  /** Маршрут поверхности с плейсхолдерами: {workspaceId}, {projectId}, {taskId}. */
  route: string;
  /** Право на чтение поверхности. */
  read_permission: string;
  /** Параметры, нужные для открытия поверхности. */
  params: string[];
}

/** Доменное событие журнала в потоке поверхностей (D3). */
export interface SurfaceStreamEvent {
  /** Порядковый номер события в журнале. */
  seq: number;
  /** Идентификатор транзакции xid8 (v2 D10): часть композитного курсора `<txid>:<seq>`. */
  txid?: string;
  /** Композитный курсор `<txid>:<seq>` или скалярный `seq`. */
  cursor?: string;
  /** Тип доменного события: task.*, workflow.*, question.*, approval.*, gap и другие. */
  type: string;
  /** Время публикации события. */
  occurred_at: string | null;
  /** Идентификатор проекта, если событие относится к проекту. */
  project_id?: string | null;
  /** Payload события: только идентификаторы, статусы, коды и счётчики (D3). */
  payload: Record<string, unknown>;
}

/** Типы доменных событий журнала, на которые реагируют поверхности (D3). */
export const SURFACE_EVENT_TYPES = [
  'task.status_changed',
  'task.step_resumed',
  'workflow.attempt_started',
  'workflow.attempt_finished',
  'workflow.run_started',
  'workflow.run_finished',
  'workflow.budget_changed',
  'workflow.limits_reached',
  'question.asked',
  'question.answered',
  'question.expired',
  'approval.requested',
  'approval.approved',
  'approval.denied',
  'approval.expired',
  'artifact.created',
  'notification.created',
  // Phase 7: анализ COO, находки и предложения улучшения (D16).
  'coo.analysis_started',
  'coo.analysis_finished',
  'coo.finding_detected',
  'imp.created',
  'imp.decided',
  'imp.converted',
] as const;

export type KnownSurfaceEventType = (typeof SURFACE_EVENT_TYPES)[number];

/** Вопрос в очереди workspace: текст, контекст, задача, проект и срок (D7). */
export interface QueueQuestion {
  id: string;
  task_id: string;
  project_id: string;
  step_id: string | null;
  status: QuestionStatus;
  question: string;
  context: string | null;
  asked_at: string;
  expires_at: string;
}

/** Счётчики очередей: ожидающие вопросы и подтверждения по видам (D7). */
export interface QueueCounts {
  questions: number;
  approvals: number;
  /** Ожидающих подтверждений по видам: tool_call, task_acceptance, plan_change. */
  approvals_by_kind: Record<string, number>;
}

/** Ответ очередей workspace: списки и счётчики одним запросом (D7). */
export interface WorkspaceQueues {
  questions: QueueQuestion[];
  approvals: ApprovalQueueItem[];
  counts: QueueCounts;
}

/**
 * Обновлённые статусы после действия человека (D8).
 *
 * Ответ на вопрос и решение по подтверждению возвращают состояние шага, задачи
 * и прогона: интерфейс показывает его без ожидания следующего события потока.
 */
export interface HumanActionResult {
  /** Идентификатор изменённой сущности: вопроса или подтверждения. */
  id: string | null;
  /** Новый статус шага, если он изменился. */
  step_status: string | null;
  /** Новый статус задачи, если он изменился. */
  task_status: string | null;
  /** Новый статус прогона, если он изменился. */
  run_status: string | null;
}

/** Метаданные артефакта diff: число добавленных и удалённых строк (D6). */
export interface DiffMetadata {
  added_lines: number | null;
  removed_lines: number | null;
}

/** Метаданные артефакта pull request: провайдер, репозиторий, номер, адрес, ветки (D6). */
export interface PullRequestMetadata {
  provider: string | null;
  repository: string | null;
  number: number | null;
  url: string | null;
  head_branch: string | null;
  base_branch: string | null;
}

/**
 * Поверхности, которые ассистент открывает из ответа (D11, D14).
 *
 * Это ключи реестра поверхностей: адрес приходит из события `surface_open`,
 * поэтому список совпадает с реестром и расширяется вместе с ним.
 */
export type SurfaceKind = SurfaceKey;

export const SURFACE_KINDS: readonly SurfaceKind[] = SURFACE_KEYS;

/** Данные события потока surface_open: поверхность проекта и её адрес (D14). */
export interface SurfaceOpenData {
  surface: SurfaceKind;
  path: string;
  /** Параметры deep-link: `task_id` для поверхности задачи. */
  params?: { task_id?: string } | null;
}

/** Данные события потока question_asked: вопрос человеку и срок ожидания (D5). */
export interface QuestionAskedData {
  question_id: string;
  task_id: string;
  step_id: string | null;
  question: string;
  context: string | null;
  expires_at: string;
}

/** Данные события потока question_answered: статус вопроса и ответ (D5). */
export interface QuestionAnsweredData {
  question_id: string;
  task_id: string;
  status: QuestionStatus;
  answer: string | null;
  answered_by: string | null;
  answered_at: string | null;
}

/** Данные события потока approval_requested: запрос подтверждения (D6). */
export interface ApprovalRequestedData {
  approval_id: string;
  kind: ApprovalKind;
  tool_call_id: string | null;
  turn_id: string;
  tool_name: string | null;
  summary: string | null;
  status: ApprovalStatus;
  expires_at: string;
}

/** Данные события потока approval_resolved: решение по подтверждению (D6). */
export interface ApprovalResolvedData {
  approval_id: string;
  kind: ApprovalKind;
  tool_call_id: string | null;
  turn_id: string;
  tool_name: string | null;
  status: ApprovalStatus;
  decided_at: string | null;
  decided_by: string | null;
  comment: string | null;
}

/** Человекочитаемые названия статусов задачи. */
export const TASK_STATUS_LABELS: Record<TaskStatus, string> = {
  new: 'новая',
  in_progress: 'в работе',
  blocked_on_human: 'ждёт человека',
  awaiting_acceptance: 'на приёмке',
  blocked: 'заблокирована',
  done: 'готова',
  cancelled: 'отменена',
};

/** Человекочитаемые названия статусов шага. */
export const STEP_STATUS_LABELS: Record<StepStatus, string> = {
  queued: 'в очереди',
  running: 'выполняется',
  waiting_human: 'ждёт человека',
  succeeded: 'успешно',
  failed: 'ошибка',
  cancelled: 'отменён',
};

/** Человекочитаемые названия статусов вопроса. */
export const QUESTION_STATUS_LABELS: Record<QuestionStatus, string> = {
  pending: 'ожидает ответа',
  answered: 'получен ответ',
  expired: 'истёк',
  cancelled: 'отменён',
};

/** Человекочитаемые названия видов уведомлений. */
export const NOTIFICATION_KIND_LABELS: Record<NotificationKind, string> = {
  question_asked: 'вопрос роли',
  acceptance_requested: 'запрошена приёмка',
  task_blocked: 'задача заблокирована',
  task_done: 'задача готова',
  imp_proposed: 'предложено улучшение',
};

/* Phase 7: слой COO — метрики, корзины, находки, анализы и предложения улучшения (D2, D4, D6, D7, D15). */

/** Вид метрики COO: цикл, переделки, ожидание человека, стоимость и отказы (D2). */
export type CooMetricKey =
  'cycle_time' | 'step_cycle_time' | 'rework_rate' | 'human_wait' | 'task_cost' | 'failure_reason';

export const COO_METRIC_KEYS: readonly CooMetricKey[] = [
  'cycle_time',
  'step_cycle_time',
  'rework_rate',
  'human_wait',
  'task_cost',
  'failure_reason',
] as const;

/** Согласованность чтения проекции: журнал догнан или проекция отстаёт (D4). */
export type CooConsistency = 'current' | 'eventual';

/** Гистограмма корзины метрики: границы и число наблюдений не выше каждой границы. */
export interface CooHistogram {
  bounds: number[];
  counts: number[];
}

/** Корзина метрики: сутки проекта по одной метрике и одному разрезу. */
export interface CooMetricBucket {
  bucket_start: string;
  metric_key: CooMetricKey;
  dimension: string;
  count: number;
  sum_value: number;
  histogram: CooHistogram | null;
}

/** Ряд метрики по разрезу: число наблюдений, сумма, среднее и перцентили. */
export interface CooMetricSeries {
  metric_key: CooMetricKey;
  dimension: string;
  count: number;
  sum_value: number;
  mean: number | null;
  p50: number | null;
  p90: number | null;
  histogram: Record<string, unknown> | null;
}

/** Метрики проекта за окно закрытых суток с пометкой свежести проекции (D4). */
export interface CooMetricsResponse {
  project_id: string;
  window_start: string;
  window_end: string;
  consistency: CooConsistency;
  /** Сколько событий журнала проекция ещё не применила. */
  lag_events: number;
  /** Позиция проекции, по которой построены числа ответа. */
  base_seq: number;
  series: CooMetricSeries[];
}

/** Вид находки правила детекции (D5, D6). */
export type CooFindingKind =
  | 'stuck'
  | 'cycle_time_outlier'
  | 'rework_spike'
  | 'human_wait_overrun'
  | 'cost_overrun'
  | 'failure_cluster'
  | 'imp_triage_stalled';

/** Статус находки: открыта, сведена в задачу или отклонена. */
export type CooFindingStatus = 'open' | 'converted' | 'dismissed';

/** Уровень серьёзности находки и предложения улучшения. */
export type CooSeverity = 'info' | 'warning' | 'critical';

/** Объект, к которому относится находка. */
export type CooFindingSubjectType =
  'task' | 'run' | 'attempt' | 'question' | 'approval' | 'node_type' | 'project' | 'imp';

/** Находка правила детекции: объект, метрика, числа и признак предварительности (D6). */
export interface CooFinding {
  id: string;
  kind: CooFindingKind;
  severity: CooSeverity;
  status: CooFindingStatus;
  subject_type: CooFindingSubjectType;
  subject_id: string;
  task_id: string | null;
  run_id: string | null;
  metric_key: string | null;
  dimension?: string | null;
  observed_value: number | null;
  baseline_value: number | null;
  threshold: number | null;
  /** Доказательства находки: только идентификаторы, числа, пороги и окно (D7). */
  evidence: Record<string, unknown>;
  /** Предварительность вывода: проекция отстала от журнала (D4). */
  tentative: boolean;
  detected_at: string;
}

/** Находки проекта с фильтрами по виду, серьёзности и статусу (D15). */
export interface CooFindingsResponse {
  project_id: string;
  findings: CooFinding[];
}

/** Статус анализа COO. */
export type CooAnalysisStatus = 'running' | 'succeeded' | 'failed';

/** Источник запуска анализа: расписание или запрос участника. */
export type CooAnalysisTrigger = 'periodic' | 'manual';

/** Анализ COO: окно, статус, число находок и позиция проекции (D5). */
export interface CooAnalysis {
  id: string;
  workspace_id: string;
  project_id: string;
  window_start: string;
  window_end: string;
  status: CooAnalysisStatus;
  trigger: CooAnalysisTrigger;
  findings_count: number;
  consistency: CooConsistency | null;
  base_seq: number | null;
  started_at: string | null;
  finished_at: string | null;
}

/** Статус предложения улучшения (IMP). */
export type ImprovementStatus = 'proposed' | 'accepted' | 'rejected' | 'converted';

/** Решение человека по предложению улучшения. */
export type ImprovementDecision = 'accepted' | 'rejected';

export type ImprovementCategory =
  'prompt' | 'playbook' | 'model' | 'environment' | 'policy' | 'process';

export type ImpactStatus = 'pending' | 'improved' | 'no_change' | 'regressed' | 'insufficient_data';

export interface HealthAlert {
  kind: string;
  severity: CooSeverity;
  subject_type: string;
  subject_id: string;
  task_id: string | null;
  run_id: string | null;
  idle_seconds: number;
  threshold_seconds: number;
  status: string;
  last_event_at: string | null;
}

export interface BoardHealthResponse {
  project_id: string;
  checked_at: string;
  total_alerts: number;
  stalled_tasks: HealthAlert[];
  stalled_runs: HealthAlert[];
  stalled_imp_triage: HealthAlert[];
  expired_human_waits: HealthAlert[];
  expired_leases: HealthAlert[];
}

/** Строка списка предложений: с категорией и статусом эффекта (v2, D12). */
export interface ImprovementSummary {
  id: string;
  workspace_id: string;
  project_id: string;
  title: string;
  summary: string;
  category?: ImprovementCategory | null;
  status: ImprovementStatus;
  severity: CooSeverity;
  impact_status?: ImpactStatus | null;
  findings_count: number;
  task_id: string | null;
  result_task_id: string | null;
  created_at: string;
  decided_at: string | null;
}

/** Находка в карточке предложения: вид, серьёзность, объект и числа (D6, D7). */
export interface ImprovementFinding {
  id: string;
  analysis_id: string;
  kind: CooFindingKind;
  severity: CooSeverity;
  status: CooFindingStatus;
  subject_type: CooFindingSubjectType;
  subject_id: string;
  task_id: string | null;
  run_id: string | null;
  metric_key: string | null;
  dimension?: string | null;
  observed_value: number | null;
  baseline_value: number | null;
  threshold: number | null;
  tentative: boolean;
  detected_at: string;
}

/** Доказательство предложения по одной находке: только числа и ссылки (D7). */
export interface ImprovementEvidenceFinding {
  finding_id?: string;
  kind?: string;
  severity?: string;
  metric_key?: string | null;
  observed_value?: number | null;
  baseline_value?: number | null;
  threshold?: number | null;
}

/** Доказательство предложения по одному агрегату метрики: только числа и коды (D7). */
export interface ImprovementEvidenceMetric {
  metric_key?: string;
  dimension?: string;
  count?: number;
  mean?: number | null;
  p50?: number | null;
  p90?: number | null;
}

/** Доказательства предложения: окно, позиция проекции, находки и агрегаты (D7). */
export interface ImprovementEvidence {
  analysis_id?: string | null;
  window?: { start?: string; end?: string } | null;
  base_seq?: number | null;
  consistency?: CooConsistency | null;
  findings_count?: number;
  severity?: CooSeverity;
  findings?: ImprovementEvidenceFinding[];
  metrics?: ImprovementEvidenceMetric[];
}

/** Карточка предложения: тексты, доказательства из чисел и находки (D7, D15). */
export interface ImprovementCard {
  id: string;
  workspace_id: string;
  project_id: string;
  title: string;
  summary: string;
  problem: string;
  category?: ImprovementCategory | null;
  proposed_change?: string | null;
  dedup_key?: string | null;
  cooldown_until?: string | null;
  metric_snapshot_before?: Record<string, unknown> | null;
  metric_snapshot_after?: Record<string, unknown> | null;
  impact_status?: ImpactStatus | null;
  impact_checked_at?: string | null;
  status: ImprovementStatus;
  severity: CooSeverity;
  finding_ids: string[];
  evidence: ImprovementEvidence;
  task_id: string | null;
  result_task_id: string | null;
  created_by_user_id: string | null;
  decided_by: string | null;
  decided_at: string | null;
  decision_comment: string | null;
  created_at: string;
  updated_at: string;
  findings: ImprovementFinding[];
}

/** Человекочитаемые названия видов метрик. */
export const COO_METRIC_LABELS: Record<CooMetricKey, string> = {
  cycle_time: 'Цикл ноды',
  step_cycle_time: 'Цикл шага',
  rework_rate: 'Доля переделок',
  human_wait: 'Ожидание человека',
  task_cost: 'Стоимость задачи',
  failure_reason: 'Причины отказов',
};

/** Человекочитаемые названия согласованности чтения проекции. */
export const COO_CONSISTENCY_LABELS: Record<CooConsistency, string> = {
  current: 'актуально',
  eventual: 'предварительно',
};

/** Человекочитаемые названия видов находок. */
export const COO_FINDING_KIND_LABELS: Record<CooFindingKind, string> = {
  stuck: 'застревание',
  cycle_time_outlier: 'выброс по циклу',
  rework_spike: 'всплеск переделок',
  human_wait_overrun: 'перебор ожидания',
  cost_overrun: 'перебор стоимости',
  failure_cluster: 'кластер отказов',
  imp_triage_stalled: 'задержка триажа',
};

/** Человекочитаемые названия статусов находки. */
export const COO_FINDING_STATUS_LABELS: Record<CooFindingStatus, string> = {
  open: 'открыта',
  converted: 'сведена в задачу',
  dismissed: 'отклонена',
};

/** Человекочитаемые названия уровней серьёзности. */
export const COO_SEVERITY_LABELS: Record<CooSeverity, string> = {
  info: 'инфо',
  warning: 'предупреждение',
  critical: 'критично',
};

/** Человекочитаемые названия статусов предложения улучшения. */
export const IMPROVEMENT_STATUS_LABELS: Record<ImprovementStatus, string> = {
  proposed: 'на рассмотрении',
  accepted: 'принято',
  rejected: 'отклонено',
  converted: 'превращено в задачу',
};

/** Человекочитаемые названия объектов находки. */
export const COO_SUBJECT_TYPE_LABELS: Record<CooFindingSubjectType, string> = {
  task: 'задача',
  run: 'прогон',
  attempt: 'попытка',
  question: 'вопрос',
  approval: 'подтверждение',
  node_type: 'тип ноды',
  project: 'проект',
  imp: 'предложение',
};

/* Phase 5: движок workflow — планы, версии, прогоны, попытки и бюджет (D12, D14, D15). */

/** Тип ноды плана: роль, приёмка человеком, проверка без модели или вопрос человеку (D3). */
export type WorkflowNodeType = 'agent' | 'human_approval' | 'gate' | 'question';

export const WORKFLOW_NODE_TYPES: readonly WorkflowNodeType[] = [
  'agent',
  'human_approval',
  'gate',
  'question',
] as const;

/** Условие ребра плана: исход попытки ноды (D4). */
export type WorkflowEdgeCondition = 'success' | 'rework' | 'failure' | 'human_reject';

export const WORKFLOW_EDGE_CONDITIONS: readonly WorkflowEdgeCondition[] = [
  'success',
  'rework',
  'failure',
  'human_reject',
] as const;

/** Статус версии плана: подтверждение человека переводит версию в `active` (D7). */
export type WorkflowVersionStatus = 'pending_approval' | 'active' | 'superseded' | 'rejected';

export const WORKFLOW_VERSION_STATUSES: readonly WorkflowVersionStatus[] = [
  'pending_approval',
  'active',
  'superseded',
  'rejected',
] as const;

/** Статус прогона плана на задаче (D10). */
export type WorkflowRunStatus = 'running' | 'waiting_human' | 'completed' | 'failed' | 'cancelled';

export const WORKFLOW_RUN_STATUSES: readonly WorkflowRunStatus[] = [
  'running',
  'waiting_human',
  'completed',
  'failed',
  'cancelled',
] as const;

/** Статус попытки ноды (D8). */
export type WorkflowAttemptStatus =
  'queued' | 'running' | 'waiting_human' | 'succeeded' | 'failed' | 'cancelled';

export const WORKFLOW_ATTEMPT_STATUSES: readonly WorkflowAttemptStatus[] = [
  'queued',
  'running',
  'waiting_human',
  'succeeded',
  'failed',
  'cancelled',
] as const;

/** Исход попытки ноды: условие ребра, по которому выбирается следующая нода (D4). */
export type WorkflowAttemptOutcome = 'success' | 'rework' | 'failure' | 'human_reject';

export const WORKFLOW_ATTEMPT_OUTCOMES: readonly WorkflowAttemptOutcome[] = [
  'success',
  'rework',
  'failure',
  'human_reject',
] as const;

/** Проверка ноды типа `gate`: вид проверки, вид артефакта и минимальное число (D3, D9). */
export interface WorkflowGateCheck {
  kind: 'artifact_exists' | 'artifact_count_min';
  artifact_kind?: string | null;
  min_count?: number | null;
}

/**
 * Нода плана: общие поля и параметры типа.
 *
 * Параметры типа необязательны в клиентском типе: план приходит как JSON, и
 * лишние поля конкретной ноды не обязаны присутствовать (D2, D3).
 */
export interface WorkflowPlanNode {
  key: string;
  type: WorkflowNodeType;
  title: string;
  max_attempts?: number | null;
  /** Роль ноды типа `agent`. */
  role?: string | null;
  /** Вопрос ноды типа `question`. */
  question?: string | null;
  /** Контекст ноды типа `question`. */
  context?: string | null;
  /** Проверки ноды типа `gate`. */
  checks?: WorkflowGateCheck[] | null;
}

/** Ребро плана: переход из ноды в ноду по условию исхода (D4). */
export interface WorkflowPlanEdge {
  from_key: string;
  to_key: string;
  condition: WorkflowEdgeCondition;
}

/** Лимиты плана и прогона: план может только снизить лимиты настроек (D12). */
export interface WorkflowLimits {
  cost_usd?: number | null;
  tokens?: number | null;
  max_iterations?: number | null;
  max_rework?: number | null;
}

/** Определение версии плана: стартовая нода, ноды, рёбра и лимиты (D2). */
export interface WorkflowPlanDefinition {
  start: string;
  nodes: WorkflowPlanNode[];
  edges: WorkflowPlanEdge[];
  limits: WorkflowLimits;
}

/** План задачи: у задачи не больше одного плана (D2). */
export interface WorkflowPlan {
  id: string;
  task_id: string;
  created_at: string;
}

/** Версия плана: неизменяемый документ нод, рёбер и лимитов (D2, D7). */
export interface WorkflowVersion {
  id: string;
  version: number;
  status: WorkflowVersionStatus;
  definition: WorkflowPlanDefinition;
  created_at: string;
  decided_at: string | null;
  approval_id: string | null;
  created_by_step_id: string | null;
  created_by_user_id: string | null;
}

/** Ответ чтения плана: активная версия и история версий (D15). */
export interface WorkflowPlanResponse {
  plan: WorkflowPlan;
  active_version: WorkflowVersion | null;
  versions: WorkflowVersion[];
}

/** Прогон плана на задаче: статус, текущая нода, счётчики и расход (D10, D12). */
export interface WorkflowRun {
  id: string;
  task_id: string;
  plan_id: string;
  version_id: string;
  status: WorkflowRunStatus;
  current_node_key: string | null;
  iterations: number;
  rework_count: number;
  /** Накопленный расход по стоимости: точная сумма приходит строкой. */
  spent_cost_usd: number | string;
  spent_tokens: number;
  limits: WorkflowLimits;
  error_code: string | null;
  started_at: string;
  finished_at: string | null;
}

/** Попытка ноды: номер попытки, статус, исход и ссылки на шаг и ход (D8). */
export interface WorkflowAttempt {
  id: string;
  node_key: string;
  node_type: WorkflowNodeType;
  role_key: string | null;
  attempt_number: number;
  status: WorkflowAttemptStatus;
  outcome: WorkflowAttemptOutcome | null;
  error_code: string | null;
  step_id: string | null;
  session_id: string | null;
  turn_id: string | null;
  started_at: string | null;
  finished_at: string | null;
}

/** Ответ чтения прогона: прогон и его попытки (D15). */
export interface WorkflowRunResponse {
  run: WorkflowRun;
  attempts: WorkflowAttempt[];
}

/** Ответ изменения бюджета: обновлённый прогон (D12). */
export interface WorkflowBudgetResponse {
  run: WorkflowRun;
}

/** Человекочитаемые названия видов подтверждения. */
export const APPROVAL_KIND_LABELS: Record<ApprovalKind, string> = {
  tool_call: 'вызов тулза',
  task_acceptance: 'приёмка задачи',
  plan_change: 'версия плана',
};

/** Человекочитаемые названия типов нод плана. */
export const WORKFLOW_NODE_TYPE_LABELS: Record<WorkflowNodeType, string> = {
  agent: 'роль',
  human_approval: 'приёмка',
  gate: 'проверка',
  question: 'вопрос',
};

/** Человекочитаемые названия условий рёбер плана. */
export const WORKFLOW_EDGE_CONDITION_LABELS: Record<WorkflowEdgeCondition, string> = {
  success: 'успех',
  rework: 'доработка',
  failure: 'отказ',
  human_reject: 'отклонение человеком',
};

/** Человекочитаемые названия статусов версии плана. */
export const WORKFLOW_VERSION_STATUS_LABELS: Record<WorkflowVersionStatus, string> = {
  pending_approval: 'ждёт подтверждения',
  active: 'активная',
  superseded: 'заменена',
  rejected: 'отклонена',
};

/** Человекочитаемые названия статусов прогона. */
export const WORKFLOW_RUN_STATUS_LABELS: Record<WorkflowRunStatus, string> = {
  running: 'выполняется',
  waiting_human: 'ждёт человека',
  completed: 'завершён',
  failed: 'ошибка',
  cancelled: 'отменён',
};

/** Человекочитаемые названия статусов попытки ноды. */
export const WORKFLOW_ATTEMPT_STATUS_LABELS: Record<WorkflowAttemptStatus, string> = {
  queued: 'в очереди',
  running: 'выполняется',
  waiting_human: 'ждёт человека',
  succeeded: 'успешно',
  failed: 'ошибка',
  cancelled: 'отменён',
};

/** Человекочитаемые названия исходов попытки ноды. */
export const WORKFLOW_ATTEMPT_OUTCOME_LABELS: Record<WorkflowAttemptOutcome, string> = {
  success: 'успех',
  rework: 'доработка',
  failure: 'отказ',
  human_reject: 'отклонение человеком',
};
