import path from 'node:path';
import { fileURLToPath } from 'node:url';

import { defineConfig, devices } from '@playwright/test';

import { applyWorktreeEnvToProcessEnv } from './e2e/worktree-env.ts';

/**
 * Конфигурация браузерных e2e-тестов berry.
 *
 * Сценарии работают с dev-БД текущего дерева/worktree и идут последовательно (workers: 1),
 * поэтому перед прогоном её нужно очистить: `make e2e` вызывает `make e2e-reset`.
 *
 * Сброс БД в CI можно пропустить — есть два режима:
 *  - `BERRY_E2E_RESET_DB=1`: Playwright сам очищает БД перед прогоном
 *    (нужен docker compose текущего дерева/worktree);
 *  - переменная не задана: сброс не выполняется, глобальная подготовка только
 *    проверяет, что владелец из `BERRY_E2E_OWNER_USERNAME` существует и может войти.
 *
 * Переменные окружения (shell приоритетнее `../.env` worktree):
 *  - `BERRY_E2E_BASE_URL` — адрес фронтенда (по умолчанию `http://localhost:${BERRY_FRONTEND_PORT ?? 5173}`);
 *  - `BERRY_API_URL` / `BERRY_API_PORT` — адрес API (по умолчанию http://localhost:8000);
 *  - `BERRY_E2E_OWNER_USERNAME` / `BERRY_E2E_OWNER_PASSWORD` — учётная запись владельца.
 */
const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const resolvedEnv = applyWorktreeEnvToProcessEnv(repoRoot);
const baseURL = resolvedEnv.BERRY_E2E_BASE_URL;

export default defineConfig({
  testDir: './e2e',
  globalSetup: './e2e/global-setup.ts',
  fullyParallel: false,
  workers: 1,
  forbidOnly: Boolean(process.env.CI),
  retries: process.env.CI ? 1 : 0,
  reporter: [['list']],
  timeout: 30_000,
  expect: { timeout: 7_000 },
  use: {
    baseURL,
    locale: 'ru-RU',
    trace: 'on-first-retry',
    screenshot: 'only-on-failure',
  },
  projects: [
    // Сценарий bootstrap требует пустой установки, поэтому вход идёт первым:
    // остальные спеки создают владельца через API, если установка пуста.
    { name: 'auth', testMatch: /auth\.spec\.ts/, use: { ...devices['Desktop Chrome'] } },
    {
      name: 'chromium',
      testIgnore: /auth\.spec\.ts/,
      dependencies: ['auth'],
      use: { ...devices['Desktop Chrome'] },
    },
  ],
  webServer: {
    command: 'pnpm dev',
    url: baseURL,
    reuseExistingServer: !process.env.CI,
    timeout: 120_000,
    stdout: 'ignore',
    stderr: 'pipe',
  },
});
