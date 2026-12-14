import { http, HttpResponse } from 'msw';
import { setupServer } from 'msw/node';
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from 'vitest';

import { apiRequest, setUnauthorizedHandler } from './client';
import { TOKEN_SCOPES } from './types';
import { safeExternalUrl } from '../domain/url';

const server = setupServer();

beforeAll(() => server.listen());
afterEach(() => {
  server.resetHandlers();
  setUnauthorizedHandler(null);
});
afterAll(() => server.close());

describe('api/client v2', () => {
  it('rethrows AbortError without wrapping into network_error', async () => {
    const controller = new AbortController();
    controller.abort();

    await expect(apiRequest('/workspaces', { signal: controller.signal })).rejects.toMatchObject({
      name: 'AbortError',
    });
  });

  it('invokes global onUnauthorized handler on HTTP 401', async () => {
    server.use(
      http.get('/api/workspaces', () =>
        HttpResponse.json(
          { error: { code: 'authentication_error', message: 'Expired' } },
          { status: 401 },
        ),
      ),
    );
    const onUnauthorized = vi.fn();
    setUnauthorizedHandler(onUnauthorized);

    await expect(apiRequest('/workspaces')).rejects.toMatchObject({ status: 401 });
    expect(onUnauthorized).toHaveBeenCalledTimes(1);
  });

  it('safeExternalUrl accepts only http/https and rejects dangerous schemes', () => {
    expect(safeExternalUrl('https://github.com/tverdoy/berry')).toBe(
      'https://github.com/tverdoy/berry',
    );
    expect(safeExternalUrl('http://localhost:8000/docs')).toBe('http://localhost:8000/docs');
    expect(safeExternalUrl('javascript:alert(1)')).toBeNull();
    expect(safeExternalUrl('data:text/html,<script>alert(1)</script>')).toBeNull();
    expect(safeExternalUrl('vbscript:msgbox(1)')).toBeNull();
    expect(safeExternalUrl('   ')).toBeNull();
  });

  it('TOKEN_SCOPES contains all v2 backend scopes', () => {
    const scopes = new Set<string>(TOKEN_SCOPES);
    for (const required of [
      'events:read',
      'workspaces:read',
      'workspaces:write',
      'workflows:read',
      'workflows:write',
      'surfaces:read',
      'coo:read',
      'coo:write',
      'imp:read',
      'imp:write',
      'environments:read',
      'environments:write',
      'roles:write',
      'artifacts:write',
      'diagnostics:read',
      'admin:write',
    ]) {
      expect(scopes.has(required)).toBe(true);
    }
  });
});
