import { execFileSync } from 'node:child_process';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

import { expect, request } from '@playwright/test';
import type { APIRequestContext, Browser, BrowserContext, Page } from '@playwright/test';

import {
  getComposeBaseArgs,
  loadDotenvSafeKeys,
  resolveApiTarget,
  resolveFakeGitHostUrl,
} from './worktree-env.ts';

const REPO_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');
const DOTENV_VALUES = loadDotenvSafeKeys(REPO_ROOT);

export const API_BASE_URL = resolveApiTarget(DOTENV_VALUES, process.env);
export const OWNER_USERNAME = process.env.BERRY_E2E_OWNER_USERNAME ?? 'owner';
export const OWNER_PASSWORD = process.env.BERRY_E2E_OWNER_PASSWORD ?? 'owner-password-123';
export const OWNER_WORKSPACE_NAME = 'Основной workspace';
export const MEMBER_PASSWORD = 'member-password-123';

export type WorkspaceRole = 'owner' | 'admin' | 'member' | 'viewer';

/** Контекст API для подготовки данных. */
export async function createApiContext(): Promise<APIRequestContext> {
  return request.newContext({ baseURL: API_BASE_URL });
}

/**
 * Гарантирует наличие владельца и возвращает его CSRF-токен.
 * На пустой установке владелец создаётся через API, иначе выполняется вход.
 */
export async function ensureOwnerSession(api: APIRequestContext): Promise<string> {
  const statusResponse = await api.get('/api/auth/bootstrap/status');
  if (!statusResponse.ok()) {
    throw new Error(`Статус установки недоступен: ${statusResponse.status()}`);
  }
  const status = (await statusResponse.json()) as { open: boolean };

  const response = status.open
    ? await api.post('/api/auth/bootstrap', {
        data: {
          username: OWNER_USERNAME,
          password: OWNER_PASSWORD,
          workspace_name: OWNER_WORKSPACE_NAME,
        },
      })
    : await api.post('/api/auth/login', {
        data: { username: OWNER_USERNAME, password: OWNER_PASSWORD },
      });

  if (!response.ok()) {
    throw new Error(`Вход владельца не выполнен (${response.status()}): ${await response.text()}`);
  }
  const body = (await response.json()) as { csrf_token: string };
  return body.csrf_token;
}

/** Идентификатор рабочего workspace владельца. */
export async function getOwnerWorkspaceId(api: APIRequestContext): Promise<string> {
  const response = await api.get('/api/workspaces');
  if (!response.ok()) {
    throw new Error(`Список workspaces недоступен: ${response.status()}`);
  }
  const workspaces = (await response.json()) as Array<{ id: string; name: string }>;
  const workspace = workspaces.find((item) => item.name === OWNER_WORKSPACE_NAME) ?? workspaces[0];
  if (!workspace) {
    throw new Error('У владельца нет ни одного workspace');
  }
  return workspace.id;
}

/** Вход владельца через UI: bootstrap на пустой установке, иначе форма входа. */
export async function signInOwner(page: Page): Promise<void> {
  await page.goto('/login');
  await page
    .locator('[data-testid="bootstrap-form"], [data-testid="login-form"]')
    .first()
    .waitFor();

  const bootstrapForm = page.getByTestId('bootstrap-form');
  if (await bootstrapForm.isVisible()) {
    await bootstrapForm.getByLabel('Имя пользователя').fill(OWNER_USERNAME);
    await bootstrapForm.getByLabel('Пароль').fill(OWNER_PASSWORD);
    await bootstrapForm.getByLabel('Название workspace').fill(OWNER_WORKSPACE_NAME);
    await bootstrapForm.getByRole('button', { name: 'Создать установку' }).click();
  } else {
    const loginForm = page.getByTestId('login-form');
    await loginForm.getByLabel('Имя пользователя').fill(OWNER_USERNAME);
    await loginForm.getByLabel('Пароль').fill(OWNER_PASSWORD);
    await loginForm.getByRole('button', { name: 'Войти' }).click();
  }

  await expect(page).toHaveURL(/\/workspaces$/);
}

export interface SeededUser {
  username: string;
  context: BrowserContext;
  page: Page;
}

/**
 * Создаёт пользователя с заданной ролью в рабочем workspace:
 * владелец выпускает приглашение, пользователь регистрируется по нему.
 * Возвращает готовое окно браузера с активной сессией.
 */
export async function seedUserWithRole(
  browser: Browser,
  role: WorkspaceRole,
  username: string,
): Promise<SeededUser> {
  const ownerApi = await createApiContext();
  let userApi: APIRequestContext | null = null;
  try {
    const csrf = await ensureOwnerSession(ownerApi);
    const workspaceId = await getOwnerWorkspaceId(ownerApi);

    const inviteResponse = await ownerApi.post(`/api/workspaces/${workspaceId}/invites`, {
      headers: { 'X-CSRF-Token': csrf },
      data: { role },
    });
    if (!inviteResponse.ok()) {
      throw new Error(
        `Приглашение (${role}) не выпущено: ${inviteResponse.status()} ${await inviteResponse.text()}`,
      );
    }
    const invite = (await inviteResponse.json()) as { token: string };

    userApi = await createApiContext();
    const registerResponse = await userApi.post('/api/auth/register', {
      data: { invite_token: invite.token, username, password: MEMBER_PASSWORD },
    });
    if (!registerResponse.ok()) {
      throw new Error(
        `Регистрация ${username} не выполнена: ${registerResponse.status()} ${await registerResponse.text()}`,
      );
    }

    const storageState = await userApi.storageState();
    const context = await browser.newContext({ storageState });
    const page = await context.newPage();
    return { username, context, page };
  } finally {
    await ownerApi.dispose();
    if (userApi) {
      await userApi.dispose();
    }
  }
}

export const FAKE_PROVIDER_BASE_URL =
  process.env.BERRY_E2E_FAKE_PROVIDER_URL ?? 'http://fake-provider:8001/v1';
export const FAKE_PROVIDER_API_KEY = 'fake-key';

/** Фиктивный git-хост: PR открывается без внешнего GitHub (D7). */
export const FAKE_GIT_HOST_URL = resolveFakeGitHostUrl(DOTENV_VALUES, process.env);
/** Фиктивный MCP-сервер: адрес, доступный API и воркеру внутри сети compose (D8). */
export const FAKE_MCP_URL = process.env.BERRY_E2E_FAKE_MCP_URL ?? 'http://fake-mcp:8003/mcp';
/** Токен репозитория: фиктивный git-хост принимает любой непустой Bearer-токен. */
export const REPOSITORY_TOKEN = 'ghp_e2e-token';

/** Пауза между опросами API. */
export function delay(ms: number): Promise<void> {
  return new Promise((resolve) => {
    setTimeout(resolve, ms);
  });
}

/** Вызов тулза в сценарии фиктивного провайдера. */
export interface ScenarioToolCall {
  name: string;
  arguments: Record<string, unknown>;
}

/**
 * Сообщение пользователя со сценарием вызовов тулзов.
 *
 * Фиктивный провайдер отдаёт вызовы по порядку блоков вида
 * "tool имя {json}" в угловых скобках, а когда блоки кончились — отвечает текстом.
 */
export function toolScenario(calls: ScenarioToolCall[]): string {
  const blocks = calls.map((call) => `<tool>${call.name} ${JSON.stringify(call.arguments)}</tool>`);
  return ['Задача для агента:', ...blocks].join(' ');
}

/** Команда в контейнере воркера текущего дерева/worktree: у него есть каталог песочниц и git. */
function composeExec(args: string[]): string {
  return execFileSync(
    'docker',
    [...getComposeBaseArgs(REPO_ROOT), 'exec', '-T', 'worker', ...args],
    { cwd: REPO_ROOT, encoding: 'utf8' },
  );
}

/**
 * Локальный bare-репозиторий с одним коммитом в каталоге песочниц воркера.
 *
 * Зеркало, рабочая копия и публикация ветки идут в окружении воркера, поэтому
 * репозиторий создаётся там же. slug — имя репозитория для фиктивного git-хоста
 * в форме owner/repo, выведенное из адреса.
 *
 * Режим выбирается по окружению процесса тестов:
 *  - `BERRY_SANDBOX_ROOT` задана — каталог песочниц доступен процессу тестов,
 *    и репозиторий создаётся локально;
 *  - переменной нет — воркер работает в контейнере compose, и репозиторий создаётся
 *    через `docker compose exec`.
 *
 * Пути каталога песочниц различаются, когда воркер работает в контейнере, а хост — нет:
 *  - `BERRY_SANDBOX_ROOT` — путь, который видит воркер: он попадает в адрес
 *    репозитория, поэтому адрес должен быть верным и для воркера;
 *  - `BERRY_SANDBOX_HOST_ROOT` — путь на хосте: в нём репозиторий создаётся.
 *    Если он не задан, берётся `BERRY_SANDBOX_ROOT`.
 */
export function seedLocalRepository(name: string): { url: string; slug: string } {
  if (!/^[a-z0-9-]+$/.test(name)) {
    throw new Error(`Имя репозитория для e2e: строчные буквы, цифры и дефис (${name})`);
  }
  const script = [
    'set -eu',
    'root="$BERRY_SANDBOX_ROOT/e2e"',
    'mkdir -p "$root"',
    `rm -rf "$root/${name}.git" "$root/${name}-seed"`,
    `git init -q --bare "$root/${name}.git"`,
    `git init -q -b main "$root/${name}-seed"`,
    `cd "$root/${name}-seed"`,
    'git config user.email seed@localhost',
    'git config user.name seed',
    "printf 'основа\\n' > README.md",
    'git add -A',
    'git commit -qm init',
    `git push -q "$root/${name}.git" main:refs/heads/main`,
    // Рабочая копия удаляется не изнутри себя: удалять текущий каталог нельзя.
    'cd "$root"',
    `rm -rf "$root/${name}-seed"`,
  ].join('\n');
  const workerRoot = process.env.BERRY_SANDBOX_ROOT;
  let sandboxRoot: string;
  if (workerRoot) {
    const hostRoot = process.env.BERRY_SANDBOX_HOST_ROOT ?? workerRoot;
    if (!path.isAbsolute(hostRoot)) {
      throw new Error(
        `BERRY_SANDBOX_HOST_ROOT в окружении тестов должен быть абсолютным путём (${hostRoot})`,
      );
    }
    // Каталог песочниц доступен процессу тестов: репозиторий создаётся локально.
    execFileSync('sh', ['-c', script], {
      cwd: REPO_ROOT,
      encoding: 'utf8',
      env: { ...process.env, BERRY_SANDBOX_ROOT: hostRoot },
    });
    sandboxRoot = workerRoot;
  } else {
    sandboxRoot = composeExec(['printenv', 'BERRY_SANDBOX_ROOT']).trim();
    if (!sandboxRoot) {
      throw new Error('В воркере не задана настройка BERRY_SANDBOX_ROOT');
    }
    composeExec(['sh', '-lc', script]);
  }
  return { url: `${sandboxRoot}/e2e/${name}.git`, slug: `e2e/${name}` };
}

/** Ожидающий запрос подтверждения: идентификатор и имя тулза. */
export interface PendingApproval {
  id: string;
  tool_name: string;
}

/** Запрос подтверждения сессии по имени тулза: ход ждёт решения человека (D4). */
export async function waitForApproval(
  api: APIRequestContext,
  projectId: string,
  sessionId: string,
  toolName: string,
): Promise<PendingApproval> {
  const deadline = Date.now() + 60_000;
  while (Date.now() < deadline) {
    const response = await api.get(
      `/api/approvals?status=pending&kind=tool_call&project_id=${projectId}&limit=100`,
    );
    if (response.ok()) {
      const page = (await response.json()) as {
        approvals: Array<{ id: string; session_id: string; tool_name: string | null }>;
      };
      const found = page.approvals.find(
        (item) => item.session_id === sessionId && item.tool_name === toolName,
      );
      if (found) {
        return { id: found.id, tool_name: found.tool_name ?? toolName };
      }
    }
    await delay(250);
  }
  throw new Error(`Запрос подтверждения ${toolName} не появился`);
}

/** Ход сессии завершён: активного хода больше нет. */
export async function waitForIdleTurn(
  api: APIRequestContext,
  workspaceId: string,
  projectId: string,
  sessionId: string,
): Promise<void> {
  const deadline = Date.now() + 120_000;
  while (Date.now() < deadline) {
    const response = await api.get(
      `/api/workspaces/${workspaceId}/projects/${projectId}/agent-sessions/${sessionId}`,
    );
    if (response.ok()) {
      const body = (await response.json()) as { active_turn: unknown | null };
      if (!body.active_turn) {
        return;
      }
    }
    await delay(250);
  }
  throw new Error('Ход не завершился');
}

export interface SeededProvider {
  providerId: string;
  modelIds: string[];
}

/** Создаёт проект в workspace и возвращает его идентификатор. */
export async function createProject(
  api: APIRequestContext,
  csrf: string,
  workspaceId: string,
  name: string,
): Promise<string> {
  const response = await api.post(`/api/workspaces/${workspaceId}/projects`, {
    headers: { 'X-CSRF-Token': csrf },
    data: { name, visibility: 'workspace' },
  });
  if (!response.ok()) {
    throw new Error(`Проект не создан (${response.status()}): ${await response.text()}`);
  }
  const body = (await response.json()) as { id: string };
  return body.id;
}

/**
 * Провайдер на фиктивном сервере, его модели и назначение цепочки на workspace.
 * Имя провайдера должно быть уникальным: сценарии работают с общей dev-БД.
 */
export async function seedModelChain(
  api: APIRequestContext,
  csrf: string,
  workspaceId: string,
  options: {
    providerName: string;
    modelIds: string[];
    withPrices?: boolean;
    /** Модель умеет вызывать тулзы: без этого ход не получает реестра (D1). */
    supportsTools?: boolean;
  },
): Promise<SeededProvider> {
  const headers = { 'X-CSRF-Token': csrf };
  const provider = await api.post(`/api/workspaces/${workspaceId}/providers`, {
    headers,
    data: {
      name: options.providerName,
      type: 'openai_compatible',
      base_url: FAKE_PROVIDER_BASE_URL,
      api_key: FAKE_PROVIDER_API_KEY,
    },
  });
  if (!provider.ok()) {
    throw new Error(`Провайдер не создан (${provider.status()}): ${await provider.text()}`);
  }
  const providerBody = (await provider.json()) as { id: string };

  const modelIds: string[] = [];
  for (const modelId of options.modelIds) {
    const model = await api.post(
      `/api/workspaces/${workspaceId}/providers/${providerBody.id}/models`,
      {
        headers,
        data: {
          model_id: modelId,
          display_name: modelId,
          context_window: 128000,
          max_output_tokens: 4096,
          supports_tools: options.supportsTools ?? false,
          input_price_per_million: options.withPrices ? 3 : null,
          output_price_per_million: options.withPrices ? 15 : null,
        },
      },
    );
    if (!model.ok()) {
      throw new Error(`Модель не создана (${model.status()}): ${await model.text()}`);
    }
    const modelBody = (await model.json()) as { id: string };
    modelIds.push(modelBody.id);
  }

  const assignment = await api.put(`/api/workspaces/${workspaceId}/model-assignments`, {
    headers,
    data: { model_ids: modelIds },
  });
  if (!assignment.ok()) {
    throw new Error(`Назначение не сохранено (${assignment.status()}): ${await assignment.text()}`);
  }
  return { providerId: providerBody.id, modelIds };
}

/** Модели офиса: идентификатор в БД по имени модели у провайдера. */
export interface OfficeModels {
  providerId: string;
  /** Имя модели у провайдера → идентификатор модели в БД. */
  idsByName: Record<string, string>;
}

/**
 * Провайдер фиктивного сервера с моделями офиса и цепочкой workspace.
 *
 * Сообщение шага задачи собирает офис, поэтому меток `[office:...]` в нём нет: сценарий
 * шага задаёт модель с именем `fake-office-*`, назначенная на роль проекта. Цепочку
 * workspace получает только `workspaceModel` — основная сессия проекта идёт по ней.
 */
export async function seedOfficeModels(
  api: APIRequestContext,
  csrf: string,
  workspaceId: string,
  options: { providerName: string; workspaceModel: string; officeModels: string[] },
): Promise<OfficeModels> {
  const headers = { 'X-CSRF-Token': csrf };
  const provider = await api.post(`/api/workspaces/${workspaceId}/providers`, {
    headers,
    data: {
      name: options.providerName,
      type: 'openai_compatible',
      base_url: FAKE_PROVIDER_BASE_URL,
      api_key: FAKE_PROVIDER_API_KEY,
    },
  });
  if (!provider.ok()) {
    throw new Error(`Провайдер не создан (${provider.status()}): ${await provider.text()}`);
  }
  const providerBody = (await provider.json()) as { id: string };

  const idsByName: Record<string, string> = {};
  for (const modelId of [options.workspaceModel, ...options.officeModels]) {
    const model = await api.post(
      `/api/workspaces/${workspaceId}/providers/${providerBody.id}/models`,
      {
        headers,
        data: {
          model_id: modelId,
          display_name: modelId,
          context_window: 128000,
          max_output_tokens: 4096,
          // Ход роли получает реестр тулзов только у модели с поддержкой тулзов (D1).
          supports_tools: true,
        },
      },
    );
    if (!model.ok()) {
      throw new Error(`Модель ${modelId} не создана (${model.status()}): ${await model.text()}`);
    }
    const modelBody = (await model.json()) as { id: string };
    idsByName[modelId] = modelBody.id;
  }

  const workspaceModelId = idsByName[options.workspaceModel];
  if (!workspaceModelId) {
    throw new Error(`Модель ${options.workspaceModel} не зарегистрирована`);
  }
  const assignment = await api.put(`/api/workspaces/${workspaceId}/model-assignments`, {
    headers,
    data: { model_ids: [workspaceModelId] },
  });
  if (!assignment.ok()) {
    throw new Error(`Назначение не сохранено (${assignment.status()}): ${await assignment.text()}`);
  }
  return { providerId: providerBody.id, idsByName };
}

/** Цепочка моделей роли проекта: шаг этой роли идёт по ней (D8). */
export async function assignRoleModels(
  api: APIRequestContext,
  csrf: string,
  projectId: string,
  roleKey: string,
  modelIds: string[],
): Promise<void> {
  const response = await api.put(`/api/projects/${projectId}/roles/${roleKey}/assignment`, {
    headers: { 'X-CSRF-Token': csrf },
    data: { model_ids: modelIds },
  });
  if (!response.ok()) {
    throw new Error(
      `Назначение роли ${roleKey} не сохранено (${response.status()}): ${await response.text()}`,
    );
  }
}

/** Ожидающий вопрос роли человеку. */
export interface PendingQuestion {
  id: string;
  task_id: string;
  step_id: string;
  question: string;
}

/** Ожидающий вопрос проекта: ход роли ждёт ответа человека. */
export async function waitForPendingQuestion(
  api: APIRequestContext,
  projectId: string,
  timeoutMs = 90_000,
): Promise<PendingQuestion> {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const response = await api.get(`/api/projects/${projectId}/questions?status=pending&limit=50`);
    if (response.ok()) {
      const page = (await response.json()) as { questions: PendingQuestion[] };
      const found = page.questions[0];
      if (found) {
        return found;
      }
    }
    await delay(250);
  }
  throw new Error('Вопрос роли человеку не появился');
}

/** Ожидающая приёмка задачи. */
export interface PendingAcceptance {
  id: string;
  task_id: string | null;
  summary: string | null;
}

/** Ожидающая приёмка задачи проекта: ход роли ждёт решения человека. */
export async function waitForPendingAcceptance(
  api: APIRequestContext,
  projectId: string,
  timeoutMs = 90_000,
): Promise<PendingAcceptance> {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const response = await api.get(
      `/api/approvals?status=pending&kind=task_acceptance&project_id=${projectId}&limit=100`,
    );
    if (response.ok()) {
      const page = (await response.json()) as { approvals: PendingAcceptance[] };
      const found = page.approvals[0];
      if (found) {
        return found;
      }
    }
    await delay(250);
  }
  throw new Error('Запрос приёмки задачи не появился');
}

/** Статус задачи дошёл до одного из ожидаемых. */
export async function waitForTaskStatus(
  api: APIRequestContext,
  taskId: string,
  statuses: string[],
  timeoutMs = 90_000,
): Promise<string> {
  const deadline = Date.now() + timeoutMs;
  let last = 'unknown';
  while (Date.now() < deadline) {
    const response = await api.get(`/api/tasks/${taskId}`);
    if (response.ok()) {
      const card = (await response.json()) as { task: { status: string } };
      last = card.task.status;
      if (statuses.includes(last)) {
        return last;
      }
    }
    await delay(250);
  }
  throw new Error(`Статус задачи не дошёл до ${statuses.join(' или ')}: ${last}`);
}

/** Задача проекта по названию: её создаёт ассистент, идентификатор заранее неизвестен. */
export async function findProjectTaskByTitle(
  api: APIRequestContext,
  projectId: string,
  title: string,
  timeoutMs = 90_000,
): Promise<string> {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const response = await api.get(`/api/projects/${projectId}/tasks`);
    if (response.ok()) {
      const tasks = (await response.json()) as Array<{ id: string; title: string }>;
      const found = tasks.find((task) => task.title === title);
      if (found) {
        return found.id;
      }
    }
    await delay(250);
  }
  throw new Error(`Задача «${title}» не появилась в проекте`);
}

/** Основная сессия проекта: её идентификатор и отсутствие активного хода. */
export async function waitForMainSessionIdle(
  api: APIRequestContext,
  workspaceId: string,
  projectId: string,
  timeoutMs = 120_000,
): Promise<string> {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const response = await api.get(
      `/api/workspaces/${workspaceId}/projects/${projectId}/agent-sessions`,
    );
    if (response.ok()) {
      const sessions = (await response.json()) as Array<{ id: string }>;
      const sessionId = sessions[0]?.id;
      if (sessionId) {
        const detail = await api.get(
          `/api/workspaces/${workspaceId}/projects/${projectId}/agent-sessions/${sessionId}`,
        );
        if (detail.ok()) {
          const body = (await detail.json()) as { active_turn: unknown | null };
          if (!body.active_turn) {
            return sessionId;
          }
        }
      }
    }
    await delay(250);
  }
  throw new Error('Ход основной сессии проекта не завершился');
}

/**
 * Запускает шаг задачи и ждёт, пока воркер создаст сессию узла (`ExecutionRun`).
 * В v2 `POST /tasks/{id}/steps` возвращает `session_id: null` до взятия узла воркером.
 */
export async function startStepSession(
  api: APIRequestContext,
  csrf: string,
  taskId: string,
  roleKey: string,
  timeoutMs = 60_000,
): Promise<string> {
  const response = await api.post(`/api/tasks/${taskId}/steps`, {
    headers: { 'X-CSRF-Token': csrf },
    data: { role_key: roleKey },
  });
  if (!response.ok()) {
    throw new Error(`Шаг не запущен (${response.status()}): ${await response.text()}`);
  }
  const body = (await response.json()) as { id: string; session_id?: string | null };
  if (body.session_id) {
    return body.session_id;
  }
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const cardResponse = await api.get(`/api/tasks/${taskId}`);
    if (cardResponse.ok()) {
      const card = (await cardResponse.json()) as {
        steps: Array<{ id: string; session_id: string | null }>;
      };
      const match = card.steps.find((step) => step.id === body.id) ?? card.steps.at(-1);
      if (match?.session_id) {
        return match.session_id;
      }
    }
    await delay(200);
  }
  throw new Error('У шага не появилась сессия хода');
}

/** Создаёт и активирует DAG-версию плана задачи через API. */
export async function createWorkflowVersion(
  api: APIRequestContext,
  csrf: string,
  taskId: string,
  definition: Record<string, unknown>,
  summary = 'План e2e-сценария.',
): Promise<void> {
  const response = await api.post(`/api/tasks/${taskId}/workflow/versions`, {
    headers: { 'X-CSRF-Token': csrf },
    data: { definition, summary },
  });
  if (!response.ok()) {
    throw new Error(`Версия плана не создана (${response.status()}): ${await response.text()}`);
  }
}
