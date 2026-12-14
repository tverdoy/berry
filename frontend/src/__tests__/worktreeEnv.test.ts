import { describe, expect, it } from 'vitest';

import {
  buildComposeBaseArgs,
  buildComposeResetArgs,
  parseDotenvSafeKeys,
  parseSafeWorktreeEnv,
  resolveApiTarget,
  resolveBaseUrl,
  resolveFakeGitHostUrl,
  resolvePlaywrightProcessEnv,
} from '../../e2e/worktree-env-pure.ts';

describe('e2e worktree-env isolation', () => {
  it('parses only whitelisted non-secret keys and ignores secrets from .env', () => {
    const dotenv = [
      '# comment',
      'COMPOSE_PROJECT_NAME=berry-wt-auth',
      'POSTGRES_USER="berry"',
      "POSTGRES_DB='berry_wt_auth'",
      'BERRY_API_PORT=8020',
      'BERRY_FAKE_GIT_HOST_PORT=8022',
      'BERRY_FRONTEND_PORT=5193',
      'BERRY_MASTER_KEY=super-secret-master-key',
      'BERRY_DATABASE_URL=postgresql+asyncpg://berry:secret@localhost:5453/berry_wt_auth',
    ].join('\n');

    const parsed = parseSafeWorktreeEnv(dotenv, {});
    expect(parsed).toEqual({
      COMPOSE_PROJECT_NAME: 'berry-wt-auth',
      POSTGRES_USER: 'berry',
      POSTGRES_DB: 'berry_wt_auth',
      BERRY_API_PORT: '8020',
      BERRY_FAKE_GIT_HOST_PORT: '8022',
      BERRY_FRONTEND_PORT: '5193',
    });
    expect(Object.keys(parsed)).not.toContain('BERRY_MASTER_KEY');
    expect(Object.keys(parsed)).not.toContain('BERRY_DATABASE_URL');
  });

  it('gives shell port overrides priority over .env derived URLs', () => {
    const dotenv = parseDotenvSafeKeys(
      [
        'BERRY_FRONTEND_PORT=5183',
        'BERRY_E2E_FRONTEND_PORT=5183',
        'BERRY_E2E_BASE_URL=http://localhost:5183',
        'BERRY_API_PORT=8010',
        'BERRY_API_URL=http://localhost:8010',
        'BERRY_FAKE_GIT_HOST_PORT=8012',
        'BERRY_E2E_FAKE_GIT_HOST_URL=http://localhost:8012',
      ].join('\n'),
    );
    const shell = {
      BERRY_FRONTEND_PORT: '5299',
      BERRY_API_PORT: '8099',
      BERRY_FAKE_GIT_HOST_PORT: '8192',
    };
    expect(resolveBaseUrl(dotenv, shell)).toBe('http://localhost:5299');
    expect(resolveApiTarget(dotenv, shell)).toBe('http://localhost:8099');
    expect(resolveFakeGitHostUrl(dotenv, shell)).toBe('http://localhost:8192');
  });

  it('propagates complete Playwright worker env from worktree .env without secrets', () => {
    const dotenv = parseDotenvSafeKeys(
      [
        'COMPOSE_PROJECT_NAME=berry-wt-auth',
        'POSTGRES_DB=berry_wt_auth',
        'POSTGRES_USER=berry',
        'BERRY_API_PORT=8020',
        'BERRY_FAKE_GIT_HOST_PORT=8022',
        'BERRY_FRONTEND_PORT=5193',
        'BERRY_MASTER_KEY=secret',
      ].join('\n'),
    );
    expect(resolvePlaywrightProcessEnv(dotenv, {})).toEqual({
      BERRY_E2E_BASE_URL: 'http://localhost:5193',
      BERRY_API_URL: 'http://localhost:8020',
      BERRY_E2E_FAKE_GIT_HOST_URL: 'http://localhost:8022',
      BERRY_E2E_FRONTEND_PORT: '5193',
      COMPOSE_PROJECT_NAME: 'berry-wt-auth',
      POSTGRES_DB: 'berry_wt_auth',
      POSTGRES_USER: 'berry',
    });
  });

  it('builds docker compose args targeting worktree project and DB and ignores unsafe identifiers', () => {
    const args = buildComposeResetArgs('/repo/.worktrees/auth/.env', {
      COMPOSE_PROJECT_NAME: 'berry-wt-auth',
      POSTGRES_USER: 'berry',
      POSTGRES_DB: 'berry_wt_auth',
    });
    expect(args).toEqual([
      'compose',
      '-f',
      'deploy/compose.yaml',
      '-p',
      'berry-wt-auth',
      '--env-file',
      '/repo/.worktrees/auth/.env',
      'exec',
      '-T',
      'postgres',
      'psql',
      '-U',
      'berry',
      '-d',
      'berry_wt_auth',
    ]);

    // Небезопасные значения с ведущим `-` или спецсимволами отбрасываются.
    expect(
      buildComposeBaseArgs(null, {
        COMPOSE_PROJECT_NAME: '--evil',
      }),
    ).toEqual(['compose', '-f', 'deploy/compose.yaml']);
    expect(
      buildComposeResetArgs(null, {
        POSTGRES_USER: '--evil',
        POSTGRES_DB: '$(cat .env)',
      }),
    ).toEqual([
      'compose',
      '-f',
      'deploy/compose.yaml',
      'exec',
      '-T',
      'postgres',
      'psql',
      '-U',
      'berry',
      '-d',
      'berry',
    ]);
  });
});
