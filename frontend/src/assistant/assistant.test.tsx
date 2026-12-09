import { StrictMode } from 'react';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { setupServer } from 'msw/node';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from 'vitest';

import { setCsrfToken } from '../api/client';
import { SessionContext } from '../app/session/session-context';
import { AssistantPage } from './AssistantPage';
import { MessageThread } from './MessageThread';
import { mergeApprovalViews } from './views';

let createSessionCalls = 0;
let patchedMode: string | null = null;

const server = setupServer(
  http.get('/api/workspaces/ws-1/projects/p-1/agent-sessions', () => HttpResponse.json([])),
  http.post('/api/workspaces/ws-1/projects/p-1/agent-sessions', () => {
    createSessionCalls += 1;
    return HttpResponse.json({
      id: 'sess-1',
      workspace_id: 'ws-1',
      project_id: 'p-1',
      title: 'Главная сессия',
      status: 'active',
      assistant_mode: 'coordinator',
      created_by: 'u-1',
      created_at: '2026-01-01T00:00:00Z',
      updated_at: '2026-01-01T00:00:00Z',
    });
  }),
  http.patch('/api/workspaces/ws-1/projects/p-1/agent-sessions/sess-1', async ({ request }) => {
    const body = (await request.json()) as { assistant_mode?: string };
    patchedMode = body.assistant_mode ?? null;
    return HttpResponse.json({
      id: 'sess-1',
      workspace_id: 'ws-1',
      project_id: 'p-1',
      title: 'Главная сессия',
      status: 'active',
      assistant_mode: patchedMode ?? 'coordinator',
      created_by: 'u-1',
      created_at: '2026-01-01T00:00:00Z',
      updated_at: '2026-01-01T00:00:00Z',
    });
  }),
  http.get('/api/workspaces/ws-1/projects/p-1/agent-sessions/sess-1', () =>
    HttpResponse.json({
      session: {
        id: 'sess-1',
        workspace_id: 'ws-1',
        project_id: 'p-1',
        title: 'Главная сессия',
        status: 'active',
        assistant_mode: 'coordinator',
        created_by: 'u-1',
        created_at: '2026-01-01T00:00:00Z',
        updated_at: '2026-01-01T00:00:00Z',
      },
      active_turn: null,
    }),
  ),
  http.get('/api/workspaces/ws-1/projects/p-1/agent-sessions/sess-1/messages', () =>
    HttpResponse.json({ messages: [], has_more: false, next_before_seq: null }),
  ),
  http.get('/api/workspaces/ws-1/projects/p-1/agent-sessions/sess-1/usage', () =>
    HttpResponse.json([]),
  ),
  http.get('/api/workspaces/ws-1/projects/p-1/agent-sessions/sess-1/totals', () =>
    HttpResponse.json({ input_tokens: 0, output_tokens: 0, costs: {} }),
  ),
  http.get('/api/workspaces/ws-1/projects/p-1/agent-sessions/sess-1/tool-calls', () =>
    HttpResponse.json({ tool_calls: [] }),
  ),
  http.get('/api/workspaces/ws-1/projects/p-1/agent-sessions/sess-1/sandbox', () =>
    HttpResponse.json(null),
  ),
  http.get('/api/projects/p-1/questions', () =>
    HttpResponse.json({
      questions: [
        {
          id: 'q-1',
          task_id: 't-1',
          step_id: null,
          status: 'pending',
          question: 'Уточните формат?',
          context: null,
          answer: null,
          answered_by: null,
          asked_at: '2026-01-01T00:00:00Z',
          expires_at: '2026-01-02T00:00:00Z',
          answered_at: null,
        },
      ],
    }),
  ),
  http.get('/api/approvals', () => HttpResponse.json({ approvals: [] })),
  http.get('/api/workspaces/ws-1/projects/p-1/agent-sessions/sess-1/stream', () => {
    const stream = new ReadableStream({
      start() {
        // Держим поток открытым без закрытия.
      },
    });
    return new HttpResponse(stream, { headers: { 'Content-Type': 'text/event-stream' } });
  }),
);

beforeAll(() => {
  setCsrfToken('test-csrf-token');
  server.listen();
});
afterEach(() => {
  server.resetHandlers();
  createSessionCalls = 0;
  patchedMode = null;
});
afterAll(() => server.close());

describe('Assistant v2 (9.5)', () => {
  it('mergeApprovalViews excludes task_acceptance and plan_change events (no duplicates)', () => {
    const events = new Map([
      [
        'a1',
        {
          id: 'a1',
          kind: 'task_acceptance' as const,
          tool_call_id: null,
          turn_id: null,
          tool_name: null,
          status: 'pending' as const,
          expires_at: null,
          decided_at: null,
          decided_by: null,
          comment: null,
          task_id: 't-1',
          step_id: null,
          run_id: null,
          plan_version_id: null,
          summary: 'Принять задачу',
        },
      ],
      [
        'a2',
        {
          id: 'a2',
          kind: 'tool_call' as const,
          tool_call_id: 'tc-1',
          turn_id: 'turn-1',
          tool_name: 'shell_exec',
          status: 'pending' as const,
          expires_at: null,
          decided_at: null,
          decided_by: null,
          comment: null,
          task_id: null,
          step_id: null,
          run_id: null,
          plan_version_id: null,
          summary: null,
        },
      ],
    ]);
    const views = mergeApprovalViews(new Map(), events, new Map());
    expect(views).toHaveLength(1);
    expect(views[0]?.id).toBe('a2');
  });

  it('MessageThread renders AST Markdown and binds SurfaceLinkCard to its turn seq', () => {
    render(
      <MemoryRouter>
        <MessageThread
          ready={true}
          messages={[
            {
              id: 'm1',
              session_id: 's1',
              turn_id: 'turn-1',
              role: 'assistant',
              content: 'Вот решение:\n\n```ts\nconst x = 1;\n```',
              seq: 1,
              client_message_id: null,
              covers_through_seq: null,
              created_at: '2026-01-01T00:00:00Z',
            },
            {
              id: 'm2',
              session_id: 's1',
              turn_id: 'turn-2',
              role: 'user',
              content: 'Следующий вопрос',
              seq: 2,
              client_message_id: null,
              covers_through_seq: null,
              created_at: '2026-01-01T00:01:00Z',
            },
          ]}
          streaming={null}
          usageByTurn={new Map()}
          outcomes={new Map()}
          toolCalls={[]}
          approvals={[]}
          subagents={[]}
          questions={[]}
          acceptances={[]}
          planVersions={[]}
          surfaceLinks={[
            {
              key: '10',
              surface: 'board',
              path: '/workspaces/ws-1/projects/p-1/board',
              task_id: null,
              turn_id: 'turn-1',
            },
          ]}
          canDecide={true}
          canAnswerQuestions={true}
          submittedDecisions={new Map()}
          busyDecisionId={null}
          submittedAnswers={new Set()}
          busyQuestionId={null}
          submittedAcceptances={new Map()}
          busyAcceptanceId={null}
          submittedPlanVersions={new Map()}
          busyPlanVersionId={null}
          hasMoreHistory={false}
          loadingHistory={false}
          onLoadOlder={vi.fn()}
          onDecide={vi.fn()}
          onAnswer={vi.fn()}
          onDecideAcceptance={vi.fn()}
          onDecidePlanVersion={vi.fn()}
          onExpandToolCall={vi.fn()}
        />
      </MemoryRouter>,
    );

    expect(screen.getByRole('button', { name: /Копировать/i })).toBeInTheDocument();
    // SurfaceLinkCard от turn-1 стоит в DOM раньше m2 (turn-2).
    const log = screen.getByRole('log');
    const html = log.innerHTML;
    expect(html.indexOf('/workspaces/ws-1/projects/p-1/board')).toBeLessThan(
      html.indexOf('Следующий вопрос'),
    );
  });

  it('AssistantPage prevents StrictMode double-create, toggles Pair mode, and pins waitings banner', async () => {
    const user = userEvent.setup();
    render(
      <StrictMode>
        <SessionContext.Provider
          value={{
            status: 'authenticated',
            csrfToken: 'test-csrf-token',
            user: {
              id: 'u-1',
              username: 'alice',
            },
            workspaces: [{ workspace_id: 'ws-1', name: 'WS', slug: 'ws', role: 'owner' }],
            sessionError: null,
            signIn: vi.fn(),
            signOut: vi.fn(),
            refresh: vi.fn(),
          }}
        >
          <MemoryRouter initialEntries={['/workspaces/ws-1/projects/p-1/board']}>
            <Routes>
              <Route
                path="/workspaces/:workspaceId/projects/:projectId/*"
                element={<AssistantPage />}
              />
            </Routes>
          </MemoryRouter>
        </SessionContext.Provider>
      </StrictMode>,
    );

    expect(await screen.findByTestId('assistant-mode-toggle')).toHaveAttribute(
      'data-mode',
      'coordinator',
    );
    expect(createSessionCalls).toBe(1);
    expect(await screen.findByTestId('assistant-waitings-banner')).toHaveTextContent(
      'Ждут решения: 1',
    );

    await user.click(screen.getByTestId('assistant-mode-pair'));
    await waitFor(() => {
      expect(patchedMode).toBe('pair');
      expect(screen.getByTestId('assistant-mode-toggle')).toHaveAttribute('data-mode', 'pair');
    });
  });
});
