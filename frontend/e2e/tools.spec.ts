import { expect, request, test } from '@playwright/test';
import type { APIRequestContext, BrowserContext, Locator, Page } from '@playwright/test';

import {
  API_BASE_URL,
  FAKE_GIT_HOST_URL,
  FAKE_MCP_URL,
  REPOSITORY_TOKEN,
  createApiContext,
  createProject,
  ensureOwnerSession,
  getOwnerWorkspaceId,
  seedLocalRepository,
  seedModelChain,
  seedUserWithRole,
  signInOwner,
  toolScenario,
  waitForApproval,
  waitForIdleTurn,
} from './helpers';

const BASE_URL = process.env.BERRY_E2E_BASE_URL ?? 'http://localhost:5173';

/** Имя для общей dev-БД: сценарии идут последовательно, имена должны быть уникальными. */
function uniqueName(prefix: string): string {
  return prefix + '-' + Date.now().toString(36) + '-' + Math.random().toString(36).slice(2, 6);
}

/** Имя локального репозитория: строчные буквы, цифры и дефис. */
function repositoryName(): string {
  return 'tools-' + Date.now().toString(36) + '-' + Math.random().toString(36).slice(2, 6);
}

/** Путь проекта в API: все маршруты тулзов лежат под ним. */
function projectPath(workspaceId: string, projectId: string): string {
  return '/api/workspaces/' + workspaceId + '/projects/' + projectId;
}

/** Адрес поверхности проекта во фронтенде. */
function projectUrl(workspaceId: string, projectId: string, page: string): string {
  return BASE_URL + '/workspaces/' + workspaceId + '/projects/' + projectId + '/' + page;
}

/** Панель ассистента в оболочке проекта: переписка живёт слева (D14). */
function assistantPanel(page: Page): Locator {
  return page.locator('[data-testid="office-assistant"]');
}

interface WorkspaceFixture {
  api: APIRequestContext;
  workspaceId: string;
  csrf: string;
}

interface ToolCallRecord {
  id: string;
  seq: number;
  name: string;
  kind: string;
  status: string;
  result: string | null;
  error_code: string | null;
  sandbox_run_id: string | null;
  mcp_server_id: string | null;
  approval: { id: string; status: string } | null;
}

interface SandboxRecord {
  id: string;
  status: string;
  branch: string | null;
  base_commit: string | null;
  workspace_path: string;
  container_name: string | null;
}

interface PullRequestRecord {
  session_id: string | null;
  repository: string;
  number: number | null;
  url: string | null;
  title: string | null;
  head_branch: string;
  base_branch: string;
  status: string;
}

interface FakePullRequest {
  number: number;
  title: string;
  html_url: string;
  head: { ref: string };
  base: { ref: string };
}

/** API-контекст владельца: сессия, workspace и CSRF-токен. */
async function setupWorkspace(): Promise<WorkspaceFixture> {
  const api = await createApiContext();
  const csrf = await ensureOwnerSession(api);
  const workspaceId = await getOwnerWorkspaceId(api);
  return { api, workspaceId, csrf };
}

/** Сессия агента создаётся через API: так сценарий знает её идентификатор. */
async function createAgentSession(
  api: APIRequestContext,
  csrf: string,
  workspaceId: string,
  projectId: string,
  title: string,
): Promise<string> {
  const response = await api.post(projectPath(workspaceId, projectId) + '/agent-sessions', {
    headers: { 'X-CSRF-Token': csrf },
    data: { title },
  });
  if (!response.ok()) {
    throw new Error('Сессия не создана (' + response.status() + '): ' + (await response.text()));
  }
  const body = (await response.json()) as { id: string };
  return body.id;
}

/** Вызовы тулзов сессии в порядке исполнения. */
async function fetchToolCalls(
  api: APIRequestContext,
  workspaceId: string,
  projectId: string,
  sessionId: string,
): Promise<ToolCallRecord[]> {
  const response = await api.get(
    projectPath(workspaceId, projectId) + '/agent-sessions/' + sessionId + '/tool-calls?limit=100',
  );
  if (!response.ok()) {
    throw new Error(
      'Вызовы тулзов не прочитаны (' + response.status() + '): ' + (await response.text()),
    );
  }
  const body = (await response.json()) as { tool_calls: ToolCallRecord[] };
  // API отдаёт последние вызовы сверху: сценарий читает их в порядке исполнения.
  return [...body.tool_calls].sort((left, right) => left.seq - right.seq);
}

/** Последняя песочница сессии или null, если песочницы не было. */
async function fetchSandbox(
  api: APIRequestContext,
  workspaceId: string,
  projectId: string,
  sessionId: string,
): Promise<SandboxRecord | null> {
  const response = await api.get(
    projectPath(workspaceId, projectId) + '/agent-sessions/' + sessionId + '/sandbox',
  );
  if (!response.ok()) {
    throw new Error(
      'Песочница не прочитана (' + response.status() + '): ' + (await response.text()),
    );
  }
  return (await response.json()) as SandboxRecord | null;
}

/**
 * Песочница хода остановлена.
 *
 * Событие завершения хода уходит раньше остановки песочницы, поэтому статус
 * дожидается отдельным опросом.
 */
async function waitForStoppedSandbox(
  api: APIRequestContext,
  workspaceId: string,
  projectId: string,
  sessionId: string,
): Promise<SandboxRecord> {
  await expect
    .poll(async () => (await fetchSandbox(api, workspaceId, projectId, sessionId))?.status, {
      timeout: 60_000,
    })
    .toBe('stopped');
  const sandbox = await fetchSandbox(api, workspaceId, projectId, sessionId);
  if (sandbox === null) {
    throw new Error('Песочница исчезла после остановки');
  }
  return sandbox;
}

/** Карточка подтверждения вызова по имени тулза. */
function approvalCard(page: Page, toolName: string) {
  return assistantPanel(page).locator(
    '[data-testid="approval-card"][data-tool-name="' + toolName + '"]',
  );
}

/** Блок вызова тулза по имени. */
function toolCallBlock(page: Page, toolName: string) {
  return assistantPanel(page).locator(
    '[data-testid="tool-call"][data-tool-name="' + toolName + '"]',
  );
}

/** Строка политики тулза по имени. */
function policyRow(page: Page, toolName: string) {
  return page.locator('[data-testid="tool-policy-row"][data-tool-name="' + toolName + '"]');
}

/** Подтверждение опасного вызова через карточку: комментарий уходит в журнал аудита. */
async function approveInUi(page: Page, toolName: string): Promise<void> {
  const card = approvalCard(page, toolName);
  await expect(card).toBeVisible({ timeout: 120_000 });
  await expect(card).toHaveAttribute('data-status', 'pending');
  await expect(card.getByTestId('approval-arguments')).not.toHaveText('—');
  await card.getByLabel('Комментарий').fill('e2e: подтверждено');
  await card.getByTestId('approval-approve').click();
  await expect(card).toHaveAttribute('data-status', 'approved', { timeout: 60_000 });
}

/** CSRF-токен сессии браузера: изменяющие запросы участника идут с ним. */
async function csrfToken(context: BrowserContext): Promise<string> {
  const cookies = await context.cookies();
  const csrf = cookies.find((cookie) => cookie.name === 'berry_csrf')?.value;
  if (!csrf) {
    throw new Error('У сессии браузера нет CSRF-токена');
  }
  return csrf;
}

const NOTE_PATH = 'e2e-note.txt';
const NOTE_CONTENT = 'Заметка e2e-сценария';
const PR_TITLE = 'e2e: заметка агента';
const MCP_ECHO_TEXT = 'привет из e2e';

test('владелец настраивает репозиторий и MCP, подтверждает опасные вызовы и открывает PR', async ({
  page,
}) => {
  test.setTimeout(600_000);
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект тулзов'));
    await seedModelChain(api, csrf, workspaceId, {
      providerName: uniqueName('Фиктивный провайдер'),
      modelIds: ['fake-gpt'],
      supportsTools: true,
    });
    const repository = seedLocalRepository(repositoryName());
    const serverName = uniqueName('e2e-mcp');
    const mcpTool = 'mcp__' + serverName + '__echo';
    const sessionId = await createAgentSession(api, csrf, workspaceId, projectId, 'Сессия тулзов');

    await signInOwner(page);
    // Устаревший маршрут `/tools` перенаправляет в раздел тулзов поверхности настроек.
    await page.goto(projectUrl(workspaceId, projectId, 'tools'));
    await expect(page).toHaveURL(/\/settings\?section=tools$/);

    // Политика v2: git_push и git_open_pr по умолчанию требуют подтверждения;
    // shell_exec в изолированной песочнице по умолчанию allowed, переводим его в approval_required для проверки.
    for (const name of ['git_push', 'git_open_pr']) {
      const row = policyRow(page, name);
      await expect(row.locator('select')).toHaveValue('approval_required');
    }
    const shellRow = policyRow(page, 'shell_exec');
    await shellRow.locator('select').selectOption('approval_required');
    await expect(shellRow.locator('select')).toHaveValue('approval_required');

    // Репозиторий: локальный bare-репозиторий воркера, ветка и токен.
    await page.getByRole('tab', { name: 'Репозиторий' }).click();
    await page.getByLabel('Адрес репозитория', { exact: true }).fill(repository.url);
    await page.getByLabel('Ветка по умолчанию', { exact: true }).fill('main');
    await page.getByLabel('Токен', { exact: true }).fill(REPOSITORY_TOKEN);
    await page.getByRole('button', { name: 'Настроить репозиторий' }).click();
    await expect(page.getByText('настроен', { exact: true })).toBeVisible();

    const repositoryResponse = await api.get(projectPath(workspaceId, projectId) + '/repository');
    const repositoryBody = (await repositoryResponse.json()) as {
      configured: boolean;
      url: string | null;
      default_branch: string | null;
      token_mask: string | null;
    };
    expect(repositoryBody.configured).toBe(true);
    expect(repositoryBody.url).toBe(repository.url);
    expect(repositoryBody.default_branch).toBe('main');
    // Значение токена не читается обратно: только маска.
    expect(repositoryBody.token_mask).toBeTruthy();
    expect(JSON.stringify(repositoryBody)).not.toContain(REPOSITORY_TOKEN);
    await expect(page.getByText(REPOSITORY_TOKEN)).toHaveCount(0);

    // MCP-сервер: транспорт http, проверка подключения и список тулзов.
    await page.getByRole('tab', { name: 'MCP-серверы' }).click();
    await page.getByRole('button', { name: 'Добавить сервер' }).click();
    await page.getByLabel('Название', { exact: true }).fill(serverName);
    await page.getByLabel('Адрес', { exact: true }).fill(FAKE_MCP_URL);
    await page.getByRole('button', { name: 'Создать сервер' }).click();

    const serverRow = page.locator(
      '[data-testid="mcp-server-row"][data-server-name="' + serverName + '"]',
    );
    await expect(serverRow).toBeVisible();
    await expect(serverRow).toContainText('с подтверждением');
    await serverRow.getByRole('button', { name: 'Проверить подключение' }).click();
    const check = serverRow.getByTestId('mcp-check');
    await expect(check).toContainText('подключение работает', { timeout: 30_000 });
    await expect(check).toContainText('echo');
    await expect(check).toContainText('sum');

    const serversResponse = await api.get(projectPath(workspaceId, projectId) + '/mcp-servers');
    const serversBody = (await serversResponse.json()) as {
      servers: Array<{ id: string; name: string; url: string | null; requires_approval: boolean }>;
    };
    const server = serversBody.servers.find((item) => item.name === serverName);
    expect(server).toBeDefined();
    expect(server?.url).toBe(FAKE_MCP_URL);
    expect(server?.requires_approval).toBe(true);

    // Ход в режиме Direct Pair Mode: запись файла, команда, коммит, PR и тулз MCP-сервера.
    await page.goto(projectUrl(workspaceId, projectId, 'board'));
    await expect(assistantPanel(page).getByTestId('session-item')).toHaveCount(1);
    await expect(assistantPanel(page).getByTestId('empty-thread')).toBeVisible();
    await assistantPanel(page).getByTestId('assistant-mode-pair').click();
    await expect(assistantPanel(page).getByTestId('assistant-mode-toggle')).toHaveAttribute(
      'data-mode',
      'pair',
    );

    const input = assistantPanel(page).getByTestId('composer-input');
    await input.fill(
      toolScenario([
        { name: 'fs_write', arguments: { path: NOTE_PATH, content: NOTE_CONTENT } },
        { name: 'shell_exec', arguments: { command: 'cat ' + NOTE_PATH } },
        { name: 'git_commit', arguments: { message: 'e2e: заметка' } },
        { name: 'git_open_pr', arguments: { title: PR_TITLE, body: 'Описание e2e' } },
        { name: mcpTool, arguments: { text: MCP_ECHO_TEXT } },
      ]),
    );
    await input.press('Enter');

    await approveInUi(page, 'shell_exec');
    await approveInUi(page, 'git_open_pr');
    await approveInUi(page, mcpTool);

    await waitForIdleTurn(api, workspaceId, projectId, sessionId);

    const assistantMessage = assistantPanel(page).locator(
      '[data-testid="chat-message"][data-role="assistant"]',
    );
    await expect(assistantMessage.last()).toBeVisible();
    await expect(assistantMessage.last().locator('[data-testid="message-text"]')).toContainText(
      'Ответ фиктивного провайдера',
    );

    // Блоки вызовов: все пять вызовов успешны, у опасных — решённые карточки.
    await expect(assistantPanel(page).locator('[data-testid="tool-call"]')).toHaveCount(5);
    for (const name of ['fs_write', 'shell_exec', 'git_commit', 'git_open_pr', mcpTool]) {
      await expect(toolCallBlock(page, name)).toHaveAttribute('data-status', 'succeeded');
    }
    for (const name of ['shell_exec', 'git_open_pr', mcpTool]) {
      await expect(approvalCard(page, name)).toHaveAttribute('data-status', 'approved');
      await expect(approvalCard(page, name).getByTestId('approval-decided')).toContainText(
        'Подтверждено',
      );
    }

    // Аргументы и результат читаются по запросу: вывод команды виден в блоке.
    const shellBlock = toolCallBlock(page, 'shell_exec');
    await shellBlock
      .getByRole('button', { name: 'Аргументы и результат' })
      .click({ timeout: 10_000 });
    await expect(shellBlock.getByTestId('tool-call-arguments')).toContainText(NOTE_PATH);
    await expect(shellBlock.getByTestId('tool-call-result')).toContainText(NOTE_CONTENT);

    // Песочница: остановлена после хода, персистентная ветка сессии.
    const sandbox = await waitForStoppedSandbox(api, workspaceId, projectId, sessionId);
    expect(sandbox.branch).toMatch(/^(berry\/session-[0-9a-f-]+|agent\/[0-9a-f]{8}\/[0-9a-f]{8})$/);
    expect(sandbox.base_commit).toMatch(/^[0-9a-f]{40}$/);
    await expect(assistantPanel(page).getByTestId('sandbox-summary')).toContainText(
      sandbox.branch ?? '',
    );

    // Вызовы: порядок, статусы, связи с песочницей и MCP-сервером, решения человека.
    const calls = await fetchToolCalls(api, workspaceId, projectId, sessionId);
    expect(calls.map((call) => call.name)).toEqual([
      'fs_write',
      'shell_exec',
      'git_commit',
      'git_open_pr',
      mcpTool,
    ]);
    for (const call of calls) {
      expect(call.status).toBe('succeeded');
      expect(call.result ?? '').not.toContain(REPOSITORY_TOKEN);
    }
    const byName = new Map(calls.map((call) => [call.name, call]));
    for (const name of ['fs_write', 'shell_exec', 'git_commit', 'git_open_pr']) {
      expect(byName.get(name)?.sandbox_run_id).toBeTruthy();
    }
    for (const name of ['shell_exec', 'git_open_pr', mcpTool]) {
      expect(byName.get(name)?.approval?.status).toBe('approved');
    }
    const mcpCall = byName.get(mcpTool);
    expect(mcpCall?.kind).toBe('mcp');
    expect(mcpCall?.mcp_server_id).toBe(server?.id);
    expect(mcpCall?.result).toContain(MCP_ECHO_TEXT);

    // Pull request: запись проекта и PR на фиктивном git-хосте.
    const pullsResponse = await api.get(projectPath(workspaceId, projectId) + '/pull-requests');
    if (!pullsResponse.ok()) {
      throw new Error(
        'PR не прочитаны (' + pullsResponse.status() + '): ' + (await pullsResponse.text()),
      );
    }
    const pulls = (await pullsResponse.json()) as { pull_requests: PullRequestRecord[] };
    expect(pulls.pull_requests).toHaveLength(1);
    const pull = pulls.pull_requests[0];
    expect(pull?.session_id).toBe(sessionId);
    expect(pull?.repository).toBe(repository.slug);
    expect(pull?.title).toBe(PR_TITLE);
    expect(pull?.base_branch).toBe('main');
    expect(pull?.head_branch).toBe(sandbox.branch);
    expect(pull?.url).toBe(
      'https://github.com/' + repository.slug + '/pull/' + String(pull?.number),
    );

    const host = await request.newContext({ baseURL: FAKE_GIT_HOST_URL });
    try {
      const hostResponse = await host.get('/repos/' + repository.slug + '/pulls', {
        headers: { Authorization: 'Bearer ' + REPOSITORY_TOKEN },
      });
      expect(hostResponse.ok()).toBe(true);
      const hostPulls = (await hostResponse.json()) as FakePullRequest[];
      expect(hostPulls).toHaveLength(1);
      expect(hostPulls[0]?.number).toBe(pull?.number);
      expect(hostPulls[0]?.title).toBe(PR_TITLE);
      expect(hostPulls[0]?.head.ref).toBe(sandbox.branch);
      expect(hostPulls[0]?.base.ref).toBe('main');
    } finally {
      await host.dispose();
    }
  } finally {
    await api.dispose();
  }
});

test('участник видит настройки только для чтения и не может решить запрос подтверждения', async ({
  browser,
}) => {
  test.setTimeout(300_000);
  const { api, workspaceId, csrf } = await setupWorkspace();
  const member = await seedUserWithRole(browser, 'member', uniqueName('member'));
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект участника'));
    await seedModelChain(api, csrf, workspaceId, {
      providerName: uniqueName('Фиктивный провайдер'),
      modelIds: ['fake-gpt'],
      supportsTools: true,
    });
    const repository = seedLocalRepository(repositoryName());
    const configured = await api.put(projectPath(workspaceId, projectId) + '/repository', {
      headers: { 'X-CSRF-Token': csrf },
      data: { url: repository.url, default_branch: 'main', token: REPOSITORY_TOKEN },
    });
    if (!configured.ok()) {
      throw new Error(
        'Репозиторий не настроен (' + configured.status() + '): ' + (await configured.text()),
      );
    }
    // Для сценария проверки прав подтверждения включаем approval_required на shell_exec.
    const shellPolicy = await api.put(projectPath(workspaceId, projectId) + '/tools/shell_exec', {
      headers: { 'X-CSRF-Token': csrf },
      data: { mode: 'approval_required' },
    });
    if (!shellPolicy.ok()) {
      throw new Error(
        'Политика shell_exec не обновлена (' +
          shellPolicy.status() +
          '): ' +
          (await shellPolicy.text()),
      );
    }
    const sessionId = await createAgentSession(
      api,
      csrf,
      workspaceId,
      projectId,
      'Сессия участника',
    );

    // Поверхность настроек (редирект с /tools): каталог, политика, репозиторий и MCP только для чтения.
    await member.page.goto(projectUrl(workspaceId, projectId, 'tools'));
    await expect(member.page).toHaveURL(/\/settings\?section=tools$/);
    await expect(member.page.getByTestId('office-surface').getByRole('alert')).toContainText(
      'Только чтение',
    );
    await expect(member.page.locator('[data-testid="tool-policy-row"]').first()).toBeVisible();
    await expect(member.page.locator('select[id^="tool-mode-"]')).toHaveCount(0);
    await expect(policyRow(member.page, 'shell_exec')).toContainText('требует подтверждения');

    await member.page.getByRole('tab', { name: 'Репозиторий' }).click();
    await expect(member.page.getByRole('button', { name: 'Настроить репозиторий' })).toHaveCount(0);
    await expect(member.page.getByText('Репозиторий настроен')).toBeVisible();

    await member.page.getByRole('tab', { name: 'MCP-серверы' }).click();
    await expect(member.page.getByRole('button', { name: 'Добавить сервер' })).toHaveCount(0);

    // Принудительные изменения отклоняются сервером: решение о доступе принимает backend.
    const memberCsrf = await csrfToken(member.context);
    const memberApi = member.context.request;
    const base = API_BASE_URL + projectPath(workspaceId, projectId);
    const headers = { 'X-CSRF-Token': memberCsrf };

    const modeResponse = await memberApi.put(base + '/tools/fs_write', {
      headers,
      data: { mode: 'disabled' },
    });
    expect(modeResponse.status()).toBe(403);

    const repositoryResponse = await memberApi.put(base + '/repository', {
      headers,
      data: { url: repository.url, default_branch: 'main', token: REPOSITORY_TOKEN },
    });
    expect(repositoryResponse.status()).toBe(403);

    const serverResponse = await memberApi.post(base + '/mcp-servers', {
      headers,
      data: { name: uniqueName('e2e-mcp'), transport: 'http', url: FAKE_MCP_URL },
    });
    expect(serverResponse.status()).toBe(403);

    // Ход участника в Direct Pair Mode: опасный вызов ждёт решения, кнопок у участника нет.
    await member.page.goto(projectUrl(workspaceId, projectId, 'board'));
    await expect(assistantPanel(member.page).getByTestId('session-item')).toHaveCount(1);
    await assistantPanel(member.page).getByTestId('assistant-mode-pair').click();
    await expect(assistantPanel(member.page).getByTestId('assistant-mode-toggle')).toHaveAttribute(
      'data-mode',
      'pair',
    );
    const input = assistantPanel(member.page).getByTestId('composer-input');
    await input.fill(toolScenario([{ name: 'shell_exec', arguments: { command: 'uname -a' } }]));
    await input.press('Enter');

    const card = approvalCard(member.page, 'shell_exec');
    await expect(card).toBeVisible({ timeout: 120_000 });
    await expect(card.getByTestId('approval-readonly-notice')).toContainText('owner или admin');
    await expect(card.getByTestId('approval-approve')).toHaveCount(0);
    await expect(card.getByTestId('approval-deny')).toHaveCount(0);

    const approval = await waitForApproval(api, projectId, sessionId, 'shell_exec');
    const forced = await memberApi.post(
      API_BASE_URL + '/api/approvals/' + approval.id + '/decide',
      {
        headers,
        data: { decision: 'approve', comment: 'принудительно' },
      },
    );
    expect(forced.status()).toBe(403);

    // Владелец отклоняет вызов: модель получает результат с ошибкой, ход продолжается.
    const denied = await api.post('/api/approvals/' + approval.id + '/decide', {
      headers: { 'X-CSRF-Token': csrf },
      data: { decision: 'deny', comment: 'e2e: отклонено' },
    });
    if (!denied.ok()) {
      throw new Error('Отклонение не принято (' + denied.status() + '): ' + (await denied.text()));
    }

    await waitForIdleTurn(api, workspaceId, projectId, sessionId);

    await expect(card).toHaveAttribute('data-status', 'denied');
    await expect(card.getByTestId('approval-decided')).toContainText('Отклонено');
    const shellBlock = toolCallBlock(member.page, 'shell_exec');
    await expect(shellBlock).toHaveAttribute('data-status', 'denied');
    await expect(shellBlock).toHaveAttribute('data-error-code', 'approval_denied');
    await expect(shellBlock.getByTestId('tool-call-error')).toContainText('approval_denied');

    const assistantMessage = assistantPanel(member.page).locator(
      '[data-testid="chat-message"][data-role="assistant"]',
    );
    await expect(assistantMessage.last()).toBeVisible();
    await expect(assistantMessage.last().locator('[data-testid="message-text"]')).toContainText(
      'Ответ фиктивного провайдера',
    );

    // Отклонённый вызов не исполнялся: песочница не создавалась.
    expect(await fetchSandbox(api, workspaceId, projectId, sessionId)).toBeNull();
    await expect(assistantPanel(member.page).getByTestId('sandbox-summary')).toHaveCount(0);

    const calls = await fetchToolCalls(api, workspaceId, projectId, sessionId);
    expect(calls).toHaveLength(1);
    expect(calls[0]?.status).toBe('denied');
    expect(calls[0]?.error_code).toBe('approval_denied');
    expect(calls[0]?.sandbox_run_id).toBeNull();
  } finally {
    await member.context.close();
    await api.dispose();
  }
});

test('форма репозитория не показывается до ответа сервера', async ({ page }) => {
  test.setTimeout(300_000);
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект загрузки'));
    const repository = seedLocalRepository(repositoryName());

    // Ответ сервера задерживаем: до него поверхность не должна показывать форму.
    let release = (): void => {};
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    let delayed = false;
    await page.route('**/api/workspaces/*/projects/*/repository', async (route) => {
      if (!delayed && route.request().method() === 'GET') {
        delayed = true;
        await gate;
      }
      await route.continue();
    });

    await signInOwner(page);
    await page.goto(projectUrl(workspaceId, projectId, 'settings?section=repository'));

    await expect(page.getByText('Загрузка настроек репозитория')).toBeVisible();
    await expect(page.getByLabel('Адрес репозитория', { exact: true })).toHaveCount(0);

    release();

    const urlField = page.getByLabel('Адрес репозитория', { exact: true });
    await expect(urlField).toBeVisible();
    await urlField.fill(repository.url);
    await page.getByLabel('Ветка по умолчанию', { exact: true }).fill('main');
    await page.getByLabel('Токен', { exact: true }).fill(REPOSITORY_TOKEN);
    await page.getByRole('button', { name: 'Настроить репозиторий' }).click();
    await expect(page.getByText('настроен', { exact: true })).toBeVisible();
  } finally {
    await api.dispose();
  }
});

test('ввод в форме репозитория переживает перезагрузку настроек', async ({ page }) => {
  test.setTimeout(300_000);
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(
      api,
      csrf,
      workspaceId,
      uniqueName('Проект перезагрузки'),
    );
    const repository = seedLocalRepository(repositoryName());

    await signInOwner(page);
    await page.goto(projectUrl(workspaceId, projectId, 'settings?section=repository'));

    const urlField = page.getByLabel('Адрес репозитория', { exact: true });
    await expect(urlField).toBeVisible();
    await urlField.fill(repository.url);

    // Перезагрузка настроек: ответ по репозиторию задерживаем.
    let release = (): void => {};
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    let delayed = false;
    await page.route('**/api/workspaces/*/projects/*/repository', async (route) => {
      if (!delayed && route.request().method() === 'GET') {
        delayed = true;
        await gate;
      }
      await route.continue();
    });

    // Кнопка «Обновить» перечитывает настройки проекта.
    await page.getByRole('button', { name: 'Обновить' }).click();
    await expect(page.getByText('Загрузка настроек репозитория')).toBeVisible();

    release();

    await expect(urlField).toBeVisible();
    await expect(urlField).toHaveValue(repository.url);

    await page.getByLabel('Ветка по умолчанию', { exact: true }).fill('main');
    await page.getByLabel('Токен', { exact: true }).fill(REPOSITORY_TOKEN);
    await page.getByRole('button', { name: 'Настроить репозиторий' }).click();
    await expect(page.getByText('настроен', { exact: true })).toBeVisible();
  } finally {
    await api.dispose();
  }
});
