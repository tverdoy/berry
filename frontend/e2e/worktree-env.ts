import fs from 'node:fs';
import path from 'node:path';

import {
  buildComposeBaseArgs,
  buildComposeResetArgs,
  parseDotenvSafeKeys,
  resolveApiTarget,
  resolveBaseUrl,
  resolveFakeGitHostUrl,
  resolvePlaywrightProcessEnv,
  type PlaywrightProcessEnv,
  type WorktreeEnv,
} from './worktree-env-pure.ts';

/**
 * Читает несекретные параметры изоляции из `<repoRoot>/.env` (без подмешивания `process.env`).
 */
export function loadDotenvSafeKeys(repoRoot: string): WorktreeEnv {
  const dotenvPath = path.join(repoRoot, '.env');
  if (!fs.existsSync(dotenvPath)) {
    return {};
  }
  return parseDotenvSafeKeys(fs.readFileSync(dotenvPath, 'utf-8'));
}

export function resolveDotenvPath(repoRoot: string): string | null {
  const candidate = path.join(repoRoot, '.env');
  return fs.existsSync(candidate) ? candidate : null;
}

/**
 * Заполняет безопасные переменные окружения для воркеров и спек Playwright с приоритетом shell.
 */
export function applyWorktreeEnvToProcessEnv(
  repoRoot: string,
  targetEnv: Record<string, string | undefined> = process.env,
): PlaywrightProcessEnv {
  const dotenvValues = loadDotenvSafeKeys(repoRoot);
  const resolved = resolvePlaywrightProcessEnv(dotenvValues, targetEnv);
  targetEnv.BERRY_E2E_BASE_URL = resolved.BERRY_E2E_BASE_URL;
  targetEnv.BERRY_API_URL = resolved.BERRY_API_URL;
  targetEnv.BERRY_E2E_FAKE_GIT_HOST_URL = resolved.BERRY_E2E_FAKE_GIT_HOST_URL;
  targetEnv.BERRY_E2E_FRONTEND_PORT = resolved.BERRY_E2E_FRONTEND_PORT;
  if (resolved.COMPOSE_PROJECT_NAME) {
    targetEnv.COMPOSE_PROJECT_NAME = resolved.COMPOSE_PROJECT_NAME;
  }
  if (resolved.POSTGRES_DB) {
    targetEnv.POSTGRES_DB = resolved.POSTGRES_DB;
  }
  if (resolved.POSTGRES_USER) {
    targetEnv.POSTGRES_USER = resolved.POSTGRES_USER;
  }
  return resolved;
}

export function getComposeBaseArgs(
  repoRoot: string,
  processEnv: Record<string, string | undefined> = process.env,
): string[] {
  return buildComposeBaseArgs(
    resolveDotenvPath(repoRoot),
    loadDotenvSafeKeys(repoRoot),
    processEnv,
  );
}

export {
  buildComposeBaseArgs,
  buildComposeResetArgs,
  resolveApiTarget,
  resolveBaseUrl,
  resolveFakeGitHostUrl,
  type PlaywrightProcessEnv,
  type WorktreeEnv,
};
