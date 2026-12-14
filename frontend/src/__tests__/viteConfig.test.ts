import { describe, expect, it } from 'vitest';

import { resolveViteServerOptions } from '../../e2e/worktree-env-pure.ts';
import viteConfigSource from '../../vite.config.ts?raw';

describe('vite.config.ts worktree isolation', () => {
  it('uses default ports and API target when env is empty', () => {
    expect(resolveViteServerOptions({}, {})).toEqual({
      frontendPort: 5173,
      previewPort: 4173,
      apiTarget: 'http://localhost:8000',
    });
  });

  it('reads BERRY_FRONTEND_PORT, BERRY_FRONTEND_PREVIEW_PORT and BERRY_API_PORT from worktree .env', () => {
    const resolved = resolveViteServerOptions(
      {
        BERRY_FRONTEND_PORT: '5183',
        BERRY_FRONTEND_PREVIEW_PORT: '4183',
        BERRY_API_PORT: '8010',
      },
      {},
    );
    expect(resolved).toEqual({
      frontendPort: 5183,
      previewPort: 4183,
      apiTarget: 'http://localhost:8010',
    });
  });

  it('prioritizes shell BERRY_FRONTEND_PORT and BERRY_API_PORT over worktree .env URLs/E2E vars', () => {
    const resolved = resolveViteServerOptions(
      {
        BERRY_FRONTEND_PORT: '5183',
        BERRY_E2E_FRONTEND_PORT: '5183',
        BERRY_API_PORT: '8010',
        BERRY_API_URL: 'http://localhost:8010',
      },
      {
        BERRY_FRONTEND_PORT: '5299',
        BERRY_API_PORT: '8099',
      },
    );
    expect(resolved).toEqual({
      frontendPort: 5299,
      previewPort: 4173,
      apiTarget: 'http://localhost:8099',
    });
  });

  it('prioritizes shell BERRY_E2E_FRONTEND_PORT and BERRY_API_URL over all fallbacks', () => {
    const resolved = resolveViteServerOptions(
      {
        BERRY_FRONTEND_PORT: '5183',
        BERRY_API_PORT: '8010',
        BERRY_API_URL: 'http://localhost:8010',
      },
      {
        BERRY_FRONTEND_PORT: '5200',
        BERRY_E2E_FRONTEND_PORT: '5199',
        BERRY_API_PORT: '8099',
        BERRY_API_URL: 'http://127.0.0.1:8500',
      },
    );
    expect(resolved).toEqual({
      frontendPort: 5199,
      previewPort: 4173,
      apiTarget: 'http://127.0.0.1:8500',
    });
  });

  it('reads only whitelisted non-secret keys and never exposes BERRY_* via envPrefix or loadEnv', () => {
    const codeOnly = viteConfigSource.replace(/\/\/.*$/gm, '');
    expect(codeOnly).toContain('loadDotenvSafeKeys(repoRoot)');
    expect(codeOnly).not.toMatch(/\bloadEnv\b/);
    expect(codeOnly).not.toMatch(/envPrefix\s*:/);
  });
});
