import { expect, test } from '@playwright/test';
import type { APIRequestContext, Locator, Page } from '@playwright/test';

import {
  createApiContext,
  createProject,
  ensureOwnerSession,
  getOwnerWorkspaceId,
  seedModelChain,
  seedUserWithRole,
  signInOwner,
} from './helpers';

const BASE_URL = process.env.BERRY_E2E_BASE_URL ?? 'http://localhost:5173';

/** Имя для общей dev-БД: сценарии идут последовательно, имена должны быть уникальными. */
function uniqueName(prefix: string): string {
  return `${prefix}-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 6)}`;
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

/** API-контекст владельца: сессия, workspace и CSRF-токен. */
async function setupWorkspace(): Promise<WorkspaceFixture> {
  const api = await createApiContext();
  const csrf = await ensureOwnerSession(api);
  const workspaceId = await getOwnerWorkspaceId(api);
  return { api, workspaceId, csrf };
}

/** Сессия агента создаётся через API: так сценарий не зависит от состояния интерфейса. */
async function createAgentSession(
  api: APIRequestContext,
  csrf: string,
  workspaceId: string,
  projectId: string,
  title: string,
): Promise<string> {
  const response = await api.post(
    `/api/workspaces/${workspaceId}/projects/${projectId}/agent-sessions`,
    { headers: { 'X-CSRF-Token': csrf }, data: { title } },
  );
  if (!response.ok()) {
    throw new Error(`Сессия не создана (${response.status()}): ${await response.text()}`);
  }
  const body = (await response.json()) as { id: string };
  return body.id;
}

/** Ответ ассистента появляется после хода воркера: ждём его в истории. */
async function waitForAssistantMessage(
  api: APIRequestContext,
  workspaceId: string,
  projectId: string,
  sessionId: string,
): Promise<void> {
  const deadline = Date.now() + 30_000;
  while (Date.now() < deadline) {
    const response = await api.get(
      `/api/workspaces/${workspaceId}/projects/${projectId}/agent-sessions/${sessionId}/messages?limit=50`,
    );
    if (response.ok()) {
      const page = (await response.json()) as { messages: Array<{ role: string }> };
      if (page.messages.some((message) => message.role === 'assistant')) {
        return;
      }
    }
    await new Promise((resolve) => {
      setTimeout(resolve, 250);
    });
  }
  throw new Error('Ответ ассистента не появился в истории сессии');
}

/** Сообщение через API с ожиданием завершения хода: так сценарий не зависит от UI. */
async function sendMessageAndWait(
  api: APIRequestContext,
  csrf: string,
  workspaceId: string,
  projectId: string,
  sessionId: string,
  content: string,
): Promise<void> {
  const response = await api.post(
    `/api/workspaces/${workspaceId}/projects/${projectId}/agent-sessions/${sessionId}/messages`,
    { headers: { 'X-CSRF-Token': csrf }, data: { content } },
  );
  if (!response.ok()) {
    throw new Error(`Сообщение не отправлено (${response.status()}): ${await response.text()}`);
  }
  const deadline = Date.now() + 20_000;
  while (Date.now() < deadline) {
    const detail = await api.get(
      `/api/workspaces/${workspaceId}/projects/${projectId}/agent-sessions/${sessionId}`,
    );
    if (detail.ok()) {
      const body = (await detail.json()) as { active_turn: unknown | null };
      if (!body.active_turn) {
        return;
      }
    }
    await new Promise((resolve) => {
      setTimeout(resolve, 150);
    });
  }
  throw new Error('Ход не завершился');
}

/**
 * Обрыв соединения во время хода: ответ тела потока закрывается после первого
 * фрагмента, и клиент вынужден переподключаться с последнего полученного seq.
 */
async function installStreamBreak(page: Page): Promise<void> {
  await page.addInitScript(() => {
    const state = { enabled: false, breakAfterDeltas: 1, deltas: 0, broken: false };
    (globalThis as unknown as { __berryStreamBreak?: typeof state }).__berryStreamBreak = state;

    const scope = globalThis as unknown as {
      fetch: typeof fetch;
      __berryStreamBreak?: typeof state;
    };
    const originalFetch = scope.fetch.bind(scope);
    scope.fetch = async (
      input: Parameters<typeof fetch>[0],
      init?: Parameters<typeof fetch>[1],
    ): Promise<Response> => {
      const url =
        typeof input === 'string'
          ? input
          : input instanceof URL
            ? input.href
            : (input as Request).url;
      const response = await originalFetch(input, init);
      if (!state.enabled || !url.includes('/stream') || !response.body) {
        return response;
      }

      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = '';
      const stream = new ReadableStream<Uint8Array>({
        async pull(controller) {
          const { done, value } = await reader.read();
          if (done) {
            controller.close();
            return;
          }
          buffer += decoder.decode(value, { stream: true });
          let boundary = buffer.indexOf('\n\n');
          while (boundary !== -1) {
            const frame = buffer.slice(0, boundary);
            buffer = buffer.slice(boundary + 2);
            if (frame.includes('event: delta')) {
              state.deltas += 1;
              if (!state.broken && state.deltas > state.breakAfterDeltas) {
                // Обрыв один раз: переподключение должно доставить ход до конца.
                state.broken = true;
                controller.error(new Error('Соединение прервано'));
                await reader.cancel();
                return;
              }
            }
            boundary = buffer.indexOf('\n\n');
          }
          controller.enqueue(value);
        },
      });
      return new Response(stream, {
        status: response.status,
        statusText: response.statusText,
        headers: response.headers,
      });
    };
  });
}

/** Включает обрыв соединения в уже открытой странице. */
async function enableStreamBreak(page: Page): Promise<void> {
  await page.evaluate(() => {
    const state = (globalThis as unknown as { __berryStreamBreak?: { enabled: boolean } })
      .__berryStreamBreak;
    if (state) {
      state.enabled = true;
    }
  });
}

test('owner открывает сессию, отправляет сообщение и видит ответ с моделью, токенами и стоимостью', async ({
  page,
}) => {
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект чата'));
    await seedModelChain(api, csrf, workspaceId, {
      providerName: uniqueName('Фиктивный провайдер'),
      modelIds: ['fake-gpt'],
      withPrices: true,
    });

    await signInOwner(page);
    await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/board`);

    // Основная сессия проекта создаётся оболочкой: пустая переписка видна сразу.
    await expect(assistantPanel(page).getByTestId('empty-thread')).toBeVisible();

    const input = assistantPanel(page).getByTestId('composer-input');
    await input.fill('Привет, агент');
    await input.press('Shift+Enter');
    await expect(input).toHaveValue(/\n/);
    await input.press('Enter');

    const userMessage = assistantPanel(page).locator(
      '[data-testid="chat-message"][data-role="user"]',
    );
    await expect(userMessage).toHaveCount(1);
    await expect(userMessage).toHaveAttribute('data-message-id', /[0-9a-fA-F-]{36}/);

    const assistantMessage = assistantPanel(page).locator(
      '[data-testid="chat-message"][data-role="assistant"]',
    );
    await expect(assistantMessage).toHaveCount(1);
    await expect(assistantMessage.locator('[data-testid="message-text"]')).toContainText(
      'Ответ фиктивного провайдера',
    );

    const usage = assistantMessage.locator('[data-testid="message-usage"]');
    await expect(usage).toHaveAttribute('data-model', 'fake-gpt');
    await expect(usage).toHaveAttribute('data-input-tokens', /\d+/);
    await expect(usage).toHaveAttribute('data-output-tokens', /\d+/);
    await expect(usage).toHaveAttribute('data-cost', /\d/);

    const totals = assistantPanel(page).getByTestId('session-totals');
    await expect(totals).toBeVisible();
    await expect(totals).toHaveAttribute('data-cost', /\d/);

    // Фокус остаётся в поле ввода после отправки.
    await expect(input).toBeFocused();
  } finally {
    await api.dispose();
  }
});

test('чат показывает модель, которая ответила, и настроенную рядом', async ({ page }) => {
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект модели'));
    // Фиктивный провайдер для этой модели отвечает от другой модели: шлюз мог
    // маршрутизировать диалог, и клиент должен видеть, кто ответил на самом деле.
    await seedModelChain(api, csrf, workspaceId, {
      providerName: uniqueName('Фиктивный провайдер'),
      modelIds: ['fake-served-gpt'],
    });

    await signInOwner(page);
    await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/board`);
    const input = assistantPanel(page).getByTestId('composer-input');
    await input.fill('Какая ты модель?');
    await input.press('Enter');

    const assistantMessage = assistantPanel(page).locator(
      '[data-testid="chat-message"][data-role="assistant"]',
    );
    await expect(assistantMessage).toHaveCount(1);
    const usage = assistantMessage.locator('[data-testid="message-usage"]');
    await expect(usage).toHaveAttribute('data-model', 'fake-served-gpt');
    await expect(usage).toHaveAttribute('data-served-model', 'served-gpt-1');
    await expect(usage).toContainText('served-gpt-1');
    await expect(usage).toContainText('настроена: fake-served-gpt');
  } finally {
    await api.dispose();
  }
});

test('viewer видит переписку, но не может отправить сообщение', async ({ browser }) => {
  const { api, workspaceId, csrf } = await setupWorkspace();
  const viewer = await seedUserWithRole(browser, 'viewer', uniqueName('viewer'));
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект чата'));
    await seedModelChain(api, csrf, workspaceId, {
      providerName: uniqueName('Фиктивный провайдер'),
      modelIds: ['fake-gpt'],
    });

    const sessionId = await createAgentSession(
      api,
      csrf,
      workspaceId,
      projectId,
      'Сессия для просмотра',
    );
    const sent = await api.post(
      `/api/workspaces/${workspaceId}/projects/${projectId}/agent-sessions/${sessionId}/messages`,
      { headers: { 'X-CSRF-Token': csrf }, data: { content: 'Привет' } },
    );
    if (!sent.ok()) {
      throw new Error(`Сообщение не отправлено (${sent.status()}): ${await sent.text()}`);
    }
    await waitForAssistantMessage(api, workspaceId, projectId, sessionId);

    await viewer.page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/board`);

    await expect(
      assistantPanel(viewer.page).locator('[data-testid="chat-message"][data-role="user"]'),
    ).toHaveCount(1);
    await expect(
      assistantPanel(viewer.page).locator('[data-testid="chat-message"][data-role="assistant"]'),
    ).toHaveCount(1);
    await expect(assistantPanel(viewer.page).getByTestId('composer-input')).toHaveCount(0);
    await expect(assistantPanel(viewer.page).getByTestId('composer-cancel')).toHaveCount(0);
    await expect(assistantPanel(viewer.page).getByTestId('read-only-notice')).toBeVisible();
  } finally {
    await viewer.context.close();
    await api.dispose();
  }
});

test('обрыв соединения во время хода: клиент переподключается и не дублирует фрагменты', async ({
  page,
}) => {
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект чата'));
    await seedModelChain(api, csrf, workspaceId, {
      providerName: uniqueName('Фиктивный провайдер'),
      modelIds: ['fake-gpt'],
    });

    await installStreamBreak(page);
    await signInOwner(page);
    await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/board`);
    // Обрыв включаем до подписки на поток: иначе соединение успеет установиться.
    await enableStreamBreak(page);
    await expect(assistantPanel(page).getByTestId('empty-thread')).toBeVisible();

    const input = assistantPanel(page).getByTestId('composer-input');
    await input.fill('Привет после обрыва [chunks:20]');
    await input.press('Enter');

    const assistantMessage = assistantPanel(page).locator(
      '[data-testid="chat-message"][data-role="assistant"]',
    );
    const status = assistantPanel(page).getByTestId('connection-status');
    const seen = new Set<string>();
    const deadline = Date.now() + 25_000;
    while (Date.now() < deadline) {
      const text = await status.textContent().catch(() => null);
      if (text) {
        seen.add(text.trim());
      }
      if ((await assistantMessage.count()) > 0) {
        break;
      }
      await page.waitForTimeout(50);
    }

    // Во время переподключения показывается состояние восстановления.
    expect([...seen].some((value) => value.includes('Восстановление соединения'))).toBe(true);

    await expect(assistantMessage).toHaveCount(1);
    const messageText = assistantMessage.locator('[data-testid="message-text"]');
    await expect(messageText).toContainText('Ответ фиктивного провайдера: Привет после обрыва');

    // Фрагменты не дублируются: префикс ответа встречается ровно один раз.
    const text = await messageText.innerText();
    expect(text.match(/Ответ фиктивного провайдера/g) ?? []).toHaveLength(1);
  } finally {
    await api.dispose();
  }
});

test('прокрутка в начало догружает более старые сообщения без повторов', async ({ page }) => {
  test.setTimeout(90_000);
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект чата'));
    await seedModelChain(api, csrf, workspaceId, {
      providerName: uniqueName('Фиктивный провайдер'),
      modelIds: ['fake-gpt'],
    });

    const sessionId = await createAgentSession(
      api,
      csrf,
      workspaceId,
      projectId,
      'Сессия с историей',
    );
    const turnCount = 11;
    for (let index = 1; index <= turnCount; index += 1) {
      await sendMessageAndWait(
        api,
        csrf,
        workspaceId,
        projectId,
        sessionId,
        `Сообщение номер ${index}`,
      );
    }

    await signInOwner(page);
    await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/board`);
    await assistantPanel(page).getByTestId('session-item').first().click();
    await expect(assistantPanel(page).getByTestId('history-hint')).toBeVisible();

    const messages = assistantPanel(page).locator('[data-testid="chat-message"]');
    const pageSize = 20;
    await expect(messages).toHaveCount(pageSize);

    // Прокрутка к началу подгружает более старые сообщения.
    const thread = assistantPanel(page).locator('.assistant-thread');
    await thread.evaluate((element) => {
      element.scrollTop = 0;
      element.dispatchEvent(new Event('scroll'));
    });
    // В ходе без вызовов тулзов на каждое сообщение пользователя приходится один ответ:
    // сообщения роли tool появляются только у вызовов тулзов.
    await expect(
      assistantPanel(page).locator('[data-testid="chat-message"][data-role="user"]'),
    ).toHaveCount(turnCount);
    await expect(
      assistantPanel(page).locator('[data-testid="chat-message"][data-role="assistant"]'),
    ).toHaveCount(turnCount);

    const texts = await assistantPanel(page)
      .locator('[data-testid="message-text"]')
      .allTextContents();
    expect(new Set(texts).size).toBe(texts.length);
    await expect(messages.first()).toContainText('Сообщение номер 1');
  } finally {
    await api.dispose();
  }
});

test('сжатие истории помечается в переписке', async ({ page }) => {
  test.setTimeout(90_000);
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект чата'));
    const chain = await seedModelChain(api, csrf, workspaceId, {
      providerName: uniqueName('Фиктивный провайдер'),
      modelIds: ['fake-gpt'],
    });
    // Малое окно модели: история сжимается уже на четвёртом ходу.
    const patched = await api.patch(
      `/api/workspaces/${workspaceId}/providers/${chain.providerId}/models/${chain.modelIds[0]}`,
      { headers: { 'X-CSRF-Token': csrf }, data: { context_window: 100 } },
    );
    if (!patched.ok()) {
      throw new Error(`Окно модели не изменено: ${await patched.text()}`);
    }

    const sessionId = await createAgentSession(
      api,
      csrf,
      workspaceId,
      projectId,
      'Сессия со сжатием',
    );
    for (let index = 1; index <= 4; index += 1) {
      await sendMessageAndWait(
        api,
        csrf,
        workspaceId,
        projectId,
        sessionId,
        `Сообщение номер ${index}`,
      );
    }

    await signInOwner(page);
    await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/board`);
    await assistantPanel(page).getByTestId('session-item').first().click();

    await expect(assistantPanel(page).getByTestId('compaction-marker')).toBeVisible();
    await expect(assistantPanel(page).getByTestId('compaction-marker')).toContainText(
      'История сжата',
    );
  } finally {
    await api.dispose();
  }
});

test('отмена хода прекращает вывод и оставляет частичный ответ', async ({ page }) => {
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект чата'));
    await seedModelChain(api, csrf, workspaceId, {
      providerName: uniqueName('Фиктивный провайдер'),
      modelIds: ['fake-gpt'],
    });

    await signInOwner(page);
    await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/board`);
    await expect(assistantPanel(page).getByTestId('empty-thread')).toBeVisible();

    const input = assistantPanel(page).getByTestId('composer-input');
    // Длинный поток: ход должен длиться дольше, чем клик по отмене.
    await input.fill('Очень длинный запрос для проверки отмены хода агента [chunks:200]');
    await input.press('Enter');

    // Пока ход активен, поле ввода и отправка заблокированы.
    await expect(assistantPanel(page).getByTestId('stream-text')).toContainText('Ответ');
    await expect(input).toHaveAttribute('readonly', '');
    await expect(assistantPanel(page).getByTestId('composer-send')).toBeDisabled();

    await assistantPanel(page).getByTestId('composer-cancel').click();

    const assistantMessage = assistantPanel(page).locator(
      '[data-testid="chat-message"][data-role="assistant"]',
    );
    await expect(assistantMessage).toHaveCount(1);
    await expect(assistantMessage.locator('[data-testid="message-status"]')).toContainText(
      'Отменён',
    );
    await expect(input).not.toHaveAttribute('readonly', '');
  } finally {
    await api.dispose();
  }
});

test('отказ хода показывает причину и сохраняет полученный текст', async ({ page }) => {
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект чата'));
    await seedModelChain(api, csrf, workspaceId, {
      providerName: uniqueName('Фиктивный отказ'),
      modelIds: ['fake-fail-after-first-chunk'],
    });

    await signInOwner(page);
    await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/board`);
    await expect(assistantPanel(page).getByTestId('empty-thread')).toBeVisible();

    const input = assistantPanel(page).getByTestId('composer-input');
    await input.fill('Проверка отказа');
    await input.press('Enter');

    const assistantMessage = assistantPanel(page).locator(
      '[data-testid="chat-message"][data-role="assistant"]',
    );
    await expect(assistantMessage).toHaveCount(1);
    await expect(assistantMessage.locator('[data-testid="message-status"]')).toContainText(
      'Отказ хода',
    );
    // Полученный до отказа текст сохраняется (частично — по последнему фрагменту).
    await expect(assistantMessage.locator('[data-testid="message-text"]')).toHaveText(/Ответ/);
  } finally {
    await api.dispose();
  }
});

test('отказ первой модели цепочки: ход переключается на вторую и фиксирует попытки', async ({
  page,
}) => {
  const { api, workspaceId, csrf } = await setupWorkspace();
  try {
    const projectId = await createProject(api, csrf, workspaceId, uniqueName('Проект чата'));
    const chain = await seedModelChain(api, csrf, workspaceId, {
      providerName: uniqueName('Фиктивный провайдер'),
      modelIds: ['fake-fail-unavailable', 'fake-gpt'],
      withPrices: true,
    });

    await signInOwner(page);
    await page.goto(`${BASE_URL}/workspaces/${workspaceId}/projects/${projectId}/board`);
    await expect(assistantPanel(page).getByTestId('empty-thread')).toBeVisible();

    const input = assistantPanel(page).getByTestId('composer-input');
    await input.fill('Проверка fallback');
    await input.press('Enter');

    const assistantMessage = assistantPanel(page).locator(
      '[data-testid="chat-message"][data-role="assistant"]',
    );
    await expect(assistantMessage).toHaveCount(1);
    await expect(assistantMessage.locator('[data-testid="message-text"]')).toContainText(
      'Ответ фиктивного провайдера: Проверка fallback',
    );
    // Ответ пришёл от второй модели цепочки: первая отказала до первого фрагмента.
    await expect(assistantMessage.locator('[data-testid="message-usage"]')).toHaveAttribute(
      'data-model',
      'fake-gpt',
    );

    // Журнал событий фиксирует обе попытки цепочки и фактически использованную модель.
    const events = await api.get(
      `/api/events?workspace_id=${workspaceId}&type=agent.turn_completed&limit=100`,
    );
    if (!events.ok()) {
      throw new Error(`События не прочитаны (${events.status()}): ${await events.text()}`);
    }
    const completed = (await events.json()) as Array<{
      payload: { model_id?: string | null; attempts?: number };
    }>;
    const turnEvent = completed.find((event) => event.payload.model_id === chain.modelIds[1]);
    expect(turnEvent).toBeDefined();
    expect(turnEvent?.payload.attempts).toBe(2);
  } finally {
    await api.dispose();
  }
});
