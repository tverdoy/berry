import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { setupServer } from 'msw/node';
import { MemoryRouter } from 'react-router-dom';
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from 'vitest';

import { NotificationsMenu } from './NotificationsMenu';

const server = setupServer(
  http.get('/api/notifications/unread-count', () => HttpResponse.json({ unread_count: 2 })),
  http.get('/api/notifications', () =>
    HttpResponse.json({
      notifications: [
        {
          id: 'n1',
          kind: 'imp_proposed',
          imp_id: 'imp-1',
          task_id: null,
          read_at: null,
          created_at: '2026-01-01T00:00:00Z',
        },
      ],
    }),
  ),
);

beforeAll(() => server.listen());
afterEach(() => server.resetHandlers());
afterAll(() => server.close());

describe('NotificationsMenu (9.4)', () => {
  it('loads unread count via React Query without 30s setInterval polling and closes on Escape', async () => {
    const setIntervalSpy = vi.spyOn(window, 'setInterval');
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const user = userEvent.setup();

    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter>
          <NotificationsMenu role="owner" />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    await waitFor(() => {
      expect(screen.getByTestId('notifications-unread-count')).toHaveTextContent('2');
    });

    // Никакого 30с polling setInterval (waitFor использует свой 50ms таймер).
    const pollingCalls = setIntervalSpy.mock.calls.filter(([, delay]) => Number(delay) >= 5000);
    expect(pollingCalls).toHaveLength(0);

    const trigger = screen.getByTestId('notifications-trigger');
    await user.click(trigger);
    expect(await screen.findByTestId('notifications-panel')).toBeInTheDocument();

    await user.keyboard('{Escape}');
    expect(screen.queryByTestId('notifications-panel')).not.toBeInTheDocument();
    expect(trigger).toHaveFocus();

    setIntervalSpy.mockRestore();
  });
});
