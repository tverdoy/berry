/**
 * Чистая логика разбора несекретных параметров изоляции worktree из `.env`
 * и вычисления портов/адресов для Vite и Playwright.
 *
 * Секретные переменные (`BERRY_MASTER_KEY`, `BERRY_DATABASE_URL`, пароли и токены)
 * намеренно не входят в белый список и никогда не читаются этим модулем.
 */

export const SAFE_WORKTREE_ENV_KEYS = [
  'COMPOSE_PROJECT_NAME',
  'POSTGRES_DB',
  'POSTGRES_USER',
  'BERRY_POSTGRES_PORT',
  'BERRY_API_PORT',
  'BERRY_API_URL',
  'BERRY_FAKE_GIT_HOST_PORT',
  'BERRY_E2E_FAKE_GIT_HOST_URL',
  'BERRY_FRONTEND_PORT',
  'BERRY_FRONTEND_PREVIEW_PORT',
  'BERRY_E2E_FRONTEND_PORT',
  'BERRY_E2E_BASE_URL',
] as const;

export type SafeWorktreeEnvKey = (typeof SAFE_WORKTREE_ENV_KEYS)[number];
export type WorktreeEnv = Partial<Record<SafeWorktreeEnvKey, string>>;

const SAFE_KEY_SET: ReadonlySet<string> = new Set<string>(SAFE_WORKTREE_ENV_KEYS);
const SAFE_IDENT_RE = /^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$/;

export interface ViteServerOptions {
  frontendPort: number;
  previewPort: number;
  apiTarget: string;
}

export interface PlaywrightProcessEnv {
  BERRY_E2E_BASE_URL: string;
  BERRY_API_URL: string;
  BERRY_E2E_FAKE_GIT_HOST_URL: string;
  BERRY_E2E_FRONTEND_PORT: string;
  COMPOSE_PROJECT_NAME?: string;
  POSTGRES_DB?: string;
  POSTGRES_USER?: string;
}

function cleanValue(raw: string | undefined): string | undefined {
  if (raw === undefined) {
    return undefined;
  }
  const trimmed = raw.trim();
  if (!trimmed) {
    return undefined;
  }
  if (
    trimmed.length >= 2 &&
    ((trimmed.startsWith('"') && trimmed.endsWith('"')) ||
      (trimmed.startsWith("'") && trimmed.endsWith("'")))
  ) {
    const inner = trimmed.slice(1, -1).trim();
    return inner || undefined;
  }
  return trimmed;
}

function cleanIdentifier(raw: string | undefined, fallback: string): string {
  const cleaned = cleanValue(raw);
  if (!cleaned || !SAFE_IDENT_RE.test(cleaned)) {
    return fallback;
  }
  return cleaned;
}

export function parsePort(raw: string | undefined, fallback: number): number {
  const cleaned = cleanValue(raw);
  if (!cleaned || !/^\d+$/.test(cleaned)) {
    return fallback;
  }
  const parsed = Number(cleaned);
  if (!Number.isInteger(parsed) || parsed < 1 || parsed > 65535) {
    return fallback;
  }
  return parsed;
}

/**
 * Разбирает текст `.env`, извлекая строго белый список несекретных ключей
 * (без подмешивания `processEnv` — приоритет shell применяется на уровне резолверов).
 */
export function parseDotenvSafeKeys(rawDotenvText: string): WorktreeEnv {
  const result: WorktreeEnv = {};

  for (const line of rawDotenvText.split(/\r?\n/)) {
    const trimmed = line.trim();
    if (!trimmed || trimmed.startsWith('#')) {
      continue;
    }
    const eqIndex = trimmed.indexOf('=');
    if (eqIndex <= 0) {
      continue;
    }
    const key = trimmed.slice(0, eqIndex).trim();
    if (!SAFE_KEY_SET.has(key)) {
      continue;
    }
    const val = cleanValue(trimmed.slice(eqIndex + 1));
    if (val !== undefined) {
      result[key as SafeWorktreeEnvKey] = val;
    }
  }

  return result;
}

/**
 * Разбирает текст `.env` и накладывает поверх значения из `processEnv` (shell выше `.env`).
 */
export function parseSafeWorktreeEnv(
  rawDotenvText: string,
  processEnv: Record<string, string | undefined> = {},
): WorktreeEnv {
  const result = parseDotenvSafeKeys(rawDotenvText);
  for (const key of SAFE_WORKTREE_ENV_KEYS) {
    const override = cleanValue(processEnv[key]);
    if (override !== undefined) {
      result[key] = override;
    }
  }
  return result;
}

function resolvePortFromLayer(
  layer: Record<string, string | undefined>,
  keys: readonly SafeWorktreeEnvKey[],
): number | undefined {
  for (const key of keys) {
    const val = cleanValue(layer[key]);
    if (val !== undefined && /^\d+$/.test(val)) {
      const parsed = Number(val);
      if (Number.isInteger(parsed) && parsed >= 1 && parsed <= 65535) {
        return parsed;
      }
    }
  }
  return undefined;
}

/**
 * Вычисляет порты dev/preview и прокси API для `vite.config.ts`.
 * Приоритет: любой явный параметр из shell `processEnv` целиком перекрывает `dotenvValues`.
 */
export function resolveViteServerOptions(
  dotenvValues: Record<string, string | undefined>,
  processEnv: Record<string, string | undefined> = {},
): ViteServerOptions {
  const frontendPort =
    resolvePortFromLayer(processEnv, ['BERRY_E2E_FRONTEND_PORT', 'BERRY_FRONTEND_PORT']) ??
    resolvePortFromLayer(dotenvValues, ['BERRY_E2E_FRONTEND_PORT', 'BERRY_FRONTEND_PORT']) ??
    5173;

  const previewPort =
    resolvePortFromLayer(processEnv, ['BERRY_FRONTEND_PREVIEW_PORT']) ??
    resolvePortFromLayer(dotenvValues, ['BERRY_FRONTEND_PREVIEW_PORT']) ??
    4173;

  const apiTarget = resolveApiTarget(dotenvValues, processEnv);

  return { frontendPort, previewPort, apiTarget };
}

/**
 * Вычисляет адрес API с приоритетом shell (`BERRY_API_URL` > `BERRY_API_PORT`) над `.env`.
 */
export function resolveApiTarget(
  dotenvValues: Record<string, string | undefined>,
  processEnv: Record<string, string | undefined> = {},
): string {
  const shellUrl = cleanValue(processEnv.BERRY_API_URL);
  if (shellUrl) {
    return shellUrl;
  }
  const shellPort = resolvePortFromLayer(processEnv, ['BERRY_API_PORT']);
  if (shellPort !== undefined) {
    return `http://localhost:${shellPort}`;
  }
  const dotenvUrl = cleanValue(dotenvValues.BERRY_API_URL);
  if (dotenvUrl) {
    return dotenvUrl;
  }
  const dotenvPort = resolvePortFromLayer(dotenvValues, ['BERRY_API_PORT']);
  if (dotenvPort !== undefined) {
    return `http://localhost:${dotenvPort}`;
  }
  return 'http://localhost:8000';
}

/**
 * Вычисляет адрес фронтенда с приоритетом shell (`BERRY_E2E_BASE_URL` > порты) над `.env`.
 */
export function resolveBaseUrl(
  dotenvValues: Record<string, string | undefined>,
  processEnv: Record<string, string | undefined> = {},
): string {
  const shellUrl = cleanValue(processEnv.BERRY_E2E_BASE_URL);
  if (shellUrl) {
    return shellUrl;
  }
  const shellPort = resolvePortFromLayer(processEnv, [
    'BERRY_E2E_FRONTEND_PORT',
    'BERRY_FRONTEND_PORT',
  ]);
  if (shellPort !== undefined) {
    return `http://localhost:${shellPort}`;
  }
  const dotenvUrl = cleanValue(dotenvValues.BERRY_E2E_BASE_URL);
  if (dotenvUrl) {
    return dotenvUrl;
  }
  const dotenvPort = resolvePortFromLayer(dotenvValues, [
    'BERRY_E2E_FRONTEND_PORT',
    'BERRY_FRONTEND_PORT',
  ]);
  if (dotenvPort !== undefined) {
    return `http://localhost:${dotenvPort}`;
  }
  return 'http://localhost:5173';
}

/**
 * Вычисляет адрес фиктивного git-хоста с приоритетом shell над `.env`.
 */
export function resolveFakeGitHostUrl(
  dotenvValues: Record<string, string | undefined>,
  processEnv: Record<string, string | undefined> = {},
): string {
  const shellUrl = cleanValue(processEnv.BERRY_E2E_FAKE_GIT_HOST_URL);
  if (shellUrl) {
    return shellUrl;
  }
  const shellPort = resolvePortFromLayer(processEnv, ['BERRY_FAKE_GIT_HOST_PORT']);
  if (shellPort !== undefined) {
    return `http://localhost:${shellPort}`;
  }
  const dotenvUrl = cleanValue(dotenvValues.BERRY_E2E_FAKE_GIT_HOST_URL);
  if (dotenvUrl) {
    return dotenvUrl;
  }
  const dotenvPort = resolvePortFromLayer(dotenvValues, ['BERRY_FAKE_GIT_HOST_PORT']);
  if (dotenvPort !== undefined) {
    return `http://localhost:${dotenvPort}`;
  }
  return 'http://localhost:8002';
}

/**
 * Вычисляет набор несекретных переменных для прокидывания в `process.env` Playwright-воркеров.
 */
export function resolvePlaywrightProcessEnv(
  dotenvValues: Record<string, string | undefined>,
  processEnv: Record<string, string | undefined> = {},
): PlaywrightProcessEnv {
  const viteOpts = resolveViteServerOptions(dotenvValues, processEnv);
  const out: PlaywrightProcessEnv = {
    BERRY_E2E_BASE_URL: resolveBaseUrl(dotenvValues, processEnv),
    BERRY_API_URL: viteOpts.apiTarget,
    BERRY_E2E_FAKE_GIT_HOST_URL: resolveFakeGitHostUrl(dotenvValues, processEnv),
    BERRY_E2E_FRONTEND_PORT: String(viteOpts.frontendPort),
  };

  const composeProject =
    cleanValue(processEnv.COMPOSE_PROJECT_NAME) ?? cleanValue(dotenvValues.COMPOSE_PROJECT_NAME);
  if (composeProject && SAFE_IDENT_RE.test(composeProject)) {
    out.COMPOSE_PROJECT_NAME = composeProject;
  }
  const pgDb = cleanValue(processEnv.POSTGRES_DB) ?? cleanValue(dotenvValues.POSTGRES_DB);
  if (pgDb && SAFE_IDENT_RE.test(pgDb)) {
    out.POSTGRES_DB = pgDb;
  }
  const pgUser = cleanValue(processEnv.POSTGRES_USER) ?? cleanValue(dotenvValues.POSTGRES_USER);
  if (pgUser && SAFE_IDENT_RE.test(pgUser)) {
    out.POSTGRES_USER = pgUser;
  }

  return out;
}

/**
 * Формирует базовые аргументы `docker compose -f deploy/compose.yaml [-p ...] [--env-file ...]`.
 */
export function buildComposeBaseArgs(
  dotenvPath: string | null,
  dotenvValues: Record<string, string | undefined>,
  processEnv: Record<string, string | undefined> = {},
): string[] {
  const args = ['compose', '-f', 'deploy/compose.yaml'];
  const rawProject =
    cleanValue(processEnv.COMPOSE_PROJECT_NAME) ?? cleanValue(dotenvValues.COMPOSE_PROJECT_NAME);
  if (rawProject && SAFE_IDENT_RE.test(rawProject)) {
    args.push('-p', rawProject);
  }
  if (dotenvPath) {
    args.push('--env-file', dotenvPath);
  }
  return args;
}

/**
 * Формирует аргументы `docker compose ... psql` для сброса БД текущего дерева/worktree.
 */
export function buildComposeResetArgs(
  dotenvPath: string | null,
  dotenvValues: Record<string, string | undefined>,
  processEnv: Record<string, string | undefined> = {},
): string[] {
  const args = buildComposeBaseArgs(dotenvPath, dotenvValues, processEnv);
  const pgUser = cleanIdentifier(
    cleanValue(processEnv.POSTGRES_USER) ?? cleanValue(dotenvValues.POSTGRES_USER),
    'berry',
  );
  const pgDb = cleanIdentifier(
    cleanValue(processEnv.POSTGRES_DB) ?? cleanValue(dotenvValues.POSTGRES_DB),
    'berry',
  );
  args.push('exec', '-T', 'postgres', 'psql', '-U', pgUser, '-d', pgDb);
  return args;
}
