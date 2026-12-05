import { defineConfig, devices } from '@playwright/test';

/**
 * Конфигурация браузерных e2e-тестов berry.
 *
 * Сценарии работают с общей dev-БД и идут последовательно (workers: 1),
 * поэтому перед прогоном её нужно очистить: `make e2e` вызывает `make e2e-reset`.
 *
 * Сброс БД в CI можно пропустить — есть два режима:
 *  - `BERRY_E2E_RESET_DB=1`: Playwright сам очищает БД перед прогоном
 *    (нужен docker compose из корня репозитория);
 *  - переменная не задана: сброс не выполняется, глобальная подготовка только
 *    проверяет, что владелец из `BERRY_E2E_OWNER_USERNAME` существует и может войти.
 *
 * Переменные окружения:
 *  - `BERRY_E2E_BASE_URL` — адрес фронтенда (по умолчанию http://localhost:5173);
 *  - `BERRY_API_URL` — адрес API (по умолчанию http://localhost:8000);
 *  - `BERRY_E2E_OWNER_USERNAME` / `BERRY_E2E_OWNER_PASSWORD` — учётная запись владельца.
 */
const baseURL = process.env.BERRY_E2E_BASE_URL ?? 'http://localhost:5173';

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
