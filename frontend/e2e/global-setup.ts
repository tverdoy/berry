import { execFileSync } from 'node:child_process';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

import { request } from '@playwright/test';

import {
  buildComposeResetArgs,
  loadDotenvSafeKeys,
  resolveApiTarget,
  resolveDotenvPath,
} from './worktree-env.ts';

const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');
const dotenvValues = loadDotenvSafeKeys(repoRoot);
const API_BASE_URL = resolveApiTarget(dotenvValues, process.env);
const OWNER_USERNAME = process.env.BERRY_E2E_OWNER_USERNAME ?? 'owner';
const OWNER_PASSWORD = process.env.BERRY_E2E_OWNER_PASSWORD ?? 'owner-password-123';

// Список таблиц берётся из схемы, а не зашивается в коде: зашитый список отстаёт от
// схемы, и таблицы новых фаз остаются заполненными — сценарий «с пустой установки»
// начинается не с пустой базы. Версия миграций не очищается.
const LIST_TABLES_SQL =
  "SELECT coalesce(string_agg(quote_ident(tablename), ', ' ORDER BY tablename), '') " +
  "FROM pg_tables WHERE schemaname = 'public' AND tablename <> 'alembic_version'";

/**
 * Подготовка окружения перед прогоном: опциональный сброс БД и проверка владельца.
 * Результат проверки передаётся в тесты через переменную окружения.
 */
async function globalSetup(): Promise<void> {
  if (process.env.BERRY_E2E_RESET_DB === '1') {
    resetDatabase();
  }

  const api = await request.newContext({ baseURL: API_BASE_URL });
  try {
    const statusResponse = await api.get('/api/auth/bootstrap/status');
    if (!statusResponse.ok()) {
      throw new Error(
        `API недоступен (${statusResponse.status()}): ${await statusResponse.text()}`,
      );
    }
    const status = (await statusResponse.json()) as { open: boolean };
    process.env.BERRY_E2E_INSTALLATION_EMPTY = status.open ? '1' : '0';

    if (status.open) {
      // Установка пуста: первого пользователя создаёт UI-тест bootstrap.
      return;
    }

    const login = await api.post('/api/auth/login', {
      data: { username: OWNER_USERNAME, password: OWNER_PASSWORD },
    });
    if (!login.ok()) {
      throw new Error(
        `В dev-БД есть пользователи, но владелец «${OWNER_USERNAME}» не может войти. ` +
          'Выполните «make e2e-reset», чтобы начать с пустой установки.',
      );
    }
  } finally {
    await api.dispose();
  }
}

function resetDatabase(): void {
  const dotenvPath = resolveDotenvPath(repoRoot);
  const psql = buildComposeResetArgs(dotenvPath, dotenvValues, process.env);
  const tables = execFileSync('docker', [...psql, '-At', '-c', LIST_TABLES_SQL], {
    cwd: repoRoot,
    encoding: 'utf-8',
  }).trim();
  if (!tables) {
    throw new Error('В базе нет таблиц для сброса: миграции не применены');
  }
  execFileSync('docker', [...psql, '-c', `TRUNCATE ${tables} RESTART IDENTITY CASCADE`], {
    cwd: repoRoot,
    stdio: 'inherit',
  });
}

export default globalSetup;
