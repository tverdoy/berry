import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { setupServer } from 'msw/node';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from 'vitest';

import { setCsrfToken } from '../../api/client';
import type { ModelProvider } from '../../api/types';
import { SessionContext } from '../../app/session/session-context';
import { ModelProvidersPage } from './ModelProvidersPage';

let providersStore: ModelProvider[] = [];
let lastCreateBody: Record<string, unknown> | null = null;
let lastPatchBody: Record<string, unknown> | null = null;

function makeProvider(overrides: Partial<ModelProvider> = {}): ModelProvider {
  return {
    id: 'prov-1',
    workspace_id: 'ws-1',
    name: 'OpenAI',
    type: 'openai_compatible',
    base_url: 'https://api.example.com/v1',
    key_mask: '********1234',
    proxy_url_mask: null,
    enabled: true,
    created_at: '2026-12-10T00:00:00Z',
    updated_at: '2026-12-10T00:00:00Z',
    ...overrides,
  };
}

const server = setupServer(
  http.get('/api/workspaces/ws-1/providers', () => HttpResponse.json(providersStore)),
  http.get('/api/workspaces/ws-1/providers/:providerId/models', () => HttpResponse.json([])),
  http.get('/api/workspaces/ws-1/projects', () => HttpResponse.json([])),
  http.get('/api/workspaces/ws-1/model-assignments', () =>
    HttpResponse.json({
      scope: 'workspace',
      project_id: null,
      model_ids: [],
      effective_model_ids: [],
    }),
  ),
  http.post('/api/workspaces/ws-1/providers', async ({ request }) => {
    lastCreateBody = (await request.json()) as Record<string, unknown>;
    const proxyUrl = lastCreateBody['proxy_url'];
    const created = makeProvider({
      id: 'prov-new',
      name: String(lastCreateBody['name']),
      base_url: String(lastCreateBody['base_url']),
      proxy_url_mask:
        typeof proxyUrl === 'string' && proxyUrl ? 'socks5://alice:********@127.0.0.1:1080' : null,
    });
    providersStore = [...providersStore, created];
    return HttpResponse.json(created, { status: 201 });
  }),
  http.patch('/api/workspaces/ws-1/providers/:providerId', async ({ params, request }) => {
    lastPatchBody = (await request.json()) as Record<string, unknown>;
    const existing = providersStore.find((item) => item.id === params['providerId']);
    if (!existing) {
      return new HttpResponse(null, { status: 404 });
    }
    let nextProxyMask = existing.proxy_url_mask ?? null;
    if ('proxy_url' in lastPatchBody) {
      const value = lastPatchBody['proxy_url'];
      nextProxyMask = value === null || value === '' ? null : 'http://bob:********@127.0.0.1:8080';
    }
    const updated: ModelProvider = {
      ...existing,
      name: typeof lastPatchBody['name'] === 'string' ? lastPatchBody['name'] : existing.name,
      proxy_url_mask: nextProxyMask,
    };
    providersStore = providersStore.map((item) => (item.id === updated.id ? updated : item));
    return HttpResponse.json(updated);
  }),
);

beforeAll(() => {
  setCsrfToken('csrf-test');
  server.listen();
});

afterEach(() => {
  server.resetHandlers();
  providersStore = [];
  lastCreateBody = null;
  lastPatchBody = null;
});

afterAll(() => server.close());

function renderPage() {
  return render(
    <SessionContext.Provider
      value={{
        status: 'authenticated',
        csrfToken: 'csrf-test',
        user: { id: 'u-1', username: 'alice' },
        workspaces: [{ workspace_id: 'ws-1', name: 'Acme', slug: 'acme', role: 'owner' }],
        sessionError: null,
        signIn: vi.fn(),
        signOut: vi.fn(),
        refresh: vi.fn(),
      }}
    >
      <MemoryRouter initialEntries={['/workspaces/ws-1/providers']}>
        <Routes>
          <Route path="/workspaces/:workspaceId/providers" element={<ModelProvidersPage />} />
        </Routes>
      </MemoryRouter>
    </SessionContext.Provider>,
  );
}

describe('ModelProvidersPage proxy support', () => {
  it('создаёт провайдера с Proxy URL и отображает маску в карточке без пароля', async () => {
    const user = userEvent.setup();
    providersStore = [makeProvider({ id: 'prov-direct', name: 'Direct', proxy_url_mask: null })];
    renderPage();

    const directProxy = await screen.findByTestId('provider-proxy-mask');
    expect(directProxy).toHaveTextContent('прямое подключение');

    await user.click(screen.getByRole('button', { name: /Добавить провайдера/i }));
    await user.type(screen.getByLabelText(/Название/i), 'Proxied');
    await user.type(screen.getByLabelText(/Base URL/i), 'https://api.openai.com/v1');
    await user.type(screen.getByLabelText(/API-ключ/i), 'sk-live-secret-123456');
    await user.type(screen.getByLabelText(/Proxy URL/i), 'socks5://alice:topsecret@127.0.0.1:1080');
    await user.click(screen.getByRole('button', { name: 'Создать провайдера' }));

    await waitFor(() => {
      expect(lastCreateBody).toMatchObject({
        name: 'Proxied',
        proxy_url: 'socks5://alice:topsecret@127.0.0.1:1080',
      });
    });

    await waitFor(() => {
      const masks = screen.getAllByTestId('provider-proxy-mask');
      expect(masks.map((node) => node.textContent)).toContain(
        'socks5://alice:********@127.0.0.1:1080',
      );
    });
    expect(document.body.textContent).not.toContain('topsecret');
  });

  it('редактирует провайдера без повторного ввода пароля прокси, сохраняя текущий прокси', async () => {
    const user = userEvent.setup();
    providersStore = [
      makeProvider({
        id: 'prov-1',
        name: 'OpenAI',
        proxy_url_mask: 'socks5://alice:********@127.0.0.1:1080',
      }),
    ];
    renderPage();

    const cardMask = await screen.findByTestId('provider-proxy-mask');
    expect(cardMask).toHaveTextContent('socks5://alice:********@127.0.0.1:1080');

    await user.click(screen.getByRole('button', { name: 'Изменить' }));
    const proxyInput = screen.getByLabelText(/Proxy URL/i);
    // Write-only: поле ввода при редактировании пустое, текущая маска показана отдельно.
    expect(proxyInput).toHaveValue('');
    expect(screen.getByTestId('provider-form-proxy-mask')).toHaveTextContent(
      'socks5://alice:********@127.0.0.1:1080',
    );

    const nameInput = screen.getByLabelText(/Название/i);
    await user.clear(nameInput);
    await user.type(nameInput, 'OpenAI Renamed');
    await user.click(screen.getByRole('button', { name: 'Сохранить провайдера' }));

    await waitFor(() => {
      expect(lastPatchBody).not.toBeNull();
    });
    expect(lastPatchBody).toMatchObject({ name: 'OpenAI Renamed' });
    expect(lastPatchBody).not.toHaveProperty('proxy_url');

    await waitFor(() => {
      expect(screen.getByTestId('provider-proxy-mask')).toHaveTextContent(
        'socks5://alice:********@127.0.0.1:1080',
      );
    });
  });

  it('поддерживает сброс прокси (proxy_url: null) и отмену сброса до сохранения', async () => {
    const user = userEvent.setup();
    providersStore = [
      makeProvider({
        id: 'prov-1',
        name: 'OpenAI',
        proxy_url_mask: 'socks5://alice:********@127.0.0.1:1080',
      }),
    ];
    renderPage();

    await screen.findByTestId('provider-proxy-mask');
    await user.click(screen.getByRole('button', { name: 'Изменить' }));

    // Нажимаем «Сбросить прокси», затем отменяем сброс — маска возвращается.
    await user.click(screen.getByRole('button', { name: 'Сбросить прокси' }));
    expect(screen.getByText(/Прокси будет сброшен при сохранении/i)).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Отменить сброс' }));
    expect(screen.getByTestId('provider-form-proxy-mask')).toHaveTextContent(
      'socks5://alice:********@127.0.0.1:1080',
    );

    // Снова сбрасываем и сохраняем: PATCH отправляет proxy_url: null.
    await user.click(screen.getByRole('button', { name: 'Сбросить прокси' }));
    await user.click(screen.getByRole('button', { name: 'Сохранить провайдера' }));

    await waitFor(() => {
      expect(lastPatchBody).toMatchObject({ proxy_url: null });
    });
    await waitFor(() => {
      expect(screen.getByTestId('provider-proxy-mask')).toHaveTextContent('прямое подключение');
    });
  });
});
