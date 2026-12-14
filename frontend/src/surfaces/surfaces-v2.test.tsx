import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { setupServer } from 'msw/node';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from 'vitest';

import { setCsrfToken } from '../api/client';
import { SessionContext } from '../app/session/session-context';
import { ArtifactSurface } from './artifacts/ArtifactSurface';
import { parseDiff } from './artifacts/diff';
import { BoardSurface } from './board/BoardSurface';
import { TaskSurface } from './task/TaskSurface';
import { buildDagreFlowGraph } from './workflow-graph/dagre-layout';
import { needsGraphReload } from './workflow-graph/workflow-events';
import { deriveEdgeStates, deriveNodeStates } from './workflow-graph/workflow-model';

let createdTaskBody: Record<string, unknown> | null = null;
let steeringBody: Record<string, unknown> | null = null;
let patchedSpecBody: Record<string, unknown> | null = null;

const server = setupServer(
  http.get('/api/workspaces/ws-1/projects', () =>
    HttpResponse.json([{ id: 'p-1', workspace_id: 'ws-1', name: 'Demo', slug: 'demo' }]),
  ),
  http.get('/api/projects/p-1/tasks', () => HttpResponse.json([])),
  http.get('/api/projects/p-1/playbooks', () =>
    HttpResponse.json([{ id: 'pb-1', key: 'feature', name: 'Feature Delivery', is_default: true }]),
  ),
  http.post('/api/projects/p-1/tasks', async ({ request }) => {
    createdTaskBody = (await request.json()) as Record<string, unknown>;
    return HttpResponse.json({
      id: 't-new',
      workspace_id: 'ws-1',
      project_id: 'p-1',
      title: createdTaskBody['title'],
      description: createdTaskBody['description'],
      status: 'new',
      current_role: null,
      created_at: '2026-01-01T00:00:00Z',
      updated_at: '2026-01-01T00:00:00Z',
    });
  }),
  http.get('/api/tasks/t-1', () =>
    HttpResponse.json({
      task: {
        id: 't-1',
        workspace_id: 'ws-1',
        project_id: 'p-1',
        title: 'Собрать отчёт',
        description: 'Описание',
        status: 'in_progress',
        current_role: 'developer',
        created_at: '2026-01-01T00:00:00Z',
        updated_at: '2026-01-01T00:00:00Z',
      },
      steps: [
        {
          id: 'st-1',
          task_id: 't-1',
          seq: 1,
          role_key: 'developer',
          status: 'running',
          source: 'workflow',
          session_id: 'sess-step-1',
          turn_id: 'turn-1',
          input_payload: null,
          output_payload: null,
          error_code: null,
          started_at: '2026-01-01T00:00:00Z',
          finished_at: null,
          created_at: '2026-01-01T00:00:00Z',
        },
      ],
      handoffs: [],
      questions: [],
      approvals: [],
      artifacts: [
        {
          id: 'art-pr',
          task_id: 't-1',
          step_id: 'st-1',
          kind: 'pull_request',
          title: 'PR #42',
          content: null,
          url: 'https://github.com/org/repo/pull/42',
          metadata: { number: 42, ci_status: 'passed', url: 'https://github.com/org/repo/pull/42' },
          created_at: '2026-01-01T00:00:00Z',
        },
      ],
      comments: [],
    }),
  ),
  http.get('/api/tasks/t-1/artifacts', () =>
    HttpResponse.json({
      artifacts: [
        {
          id: 'art-pr',
          task_id: 't-1',
          step_id: 'st-1',
          kind: 'pull_request',
          title: 'PR #42',
          content: null,
          url: 'https://github.com/org/repo/pull/42',
          metadata: { number: 42, ci_status: 'passed', url: 'https://github.com/org/repo/pull/42' },
          created_at: '2026-01-01T00:00:00Z',
        },
      ],
    }),
  ),
  http.get('/api/tasks/t-1/workflow', () => new HttpResponse(null, { status: 404 })),
  http.get('/api/tasks/t-1/workflow/run', () => new HttpResponse(null, { status: 404 })),
  http.post('/api/tasks/t-1/steering', async ({ request }) => {
    steeringBody = (await request.json()) as Record<string, unknown>;
    return HttpResponse.json({ status: 'queued' });
  }),
  http.get('/api/workspaces/ws-1/projects/p-1/agent-sessions/sess-step-1/stream', () => {
    const stream = new ReadableStream({ start() {} });
    return new HttpResponse(stream, { headers: { 'Content-Type': 'text/event-stream' } });
  }),
  http.get('/api/artifacts/art-spec', () =>
    HttpResponse.json({
      id: 'art-spec',
      task_id: 't-1',
      step_id: null,
      kind: 'spec',
      title: 'Спецификация API',
      content: '# Заголовок\n\nСтарый текст',
      url: 'javascript:alert(1)',
      metadata: {},
      created_at: '2026-01-01T00:00:00Z',
    }),
  ),
  http.patch('/api/artifacts/art-spec', async ({ request }) => {
    patchedSpecBody = (await request.json()) as Record<string, unknown>;
    return HttpResponse.json({
      id: 'art-spec',
      task_id: 't-1',
      step_id: null,
      kind: 'spec',
      title: 'Спецификация API',
      content: String(patchedSpecBody['content_text'] ?? ''),
      url: null,
      metadata: {},
      created_at: '2026-01-01T00:00:00Z',
    });
  }),
);

beforeAll(() => {
  setCsrfToken('csrf-test');
  server.listen();
});
afterEach(() => {
  server.resetHandlers();
  createdTaskBody = null;
  steeringBody = null;
  patchedSpecBody = null;
});
afterAll(() => server.close());

function withSession(node: React.ReactNode, initialEntry: string) {
  return (
    <SessionContext.Provider
      value={{
        status: 'authenticated',
        csrfToken: 'csrf-test',
        user: { id: 'u-1', username: 'alice' },
        workspaces: [{ workspace_id: 'ws-1', name: 'WS', slug: 'ws', role: 'owner' }],
        sessionError: null,
        signIn: vi.fn(),
        signOut: vi.fn(),
        refresh: vi.fn(),
      }}
    >
      <MemoryRouter initialEntries={[initialEntry]}>{node}</MemoryRouter>
    </SessionContext.Provider>
  );
}

describe('Core surfaces v2 (9.6)', () => {
  it('BoardSurface creates a task with selected playbook', async () => {
    const user = userEvent.setup();
    render(
      withSession(
        <Routes>
          <Route
            path="/workspaces/:workspaceId/projects/:projectId/board"
            element={<BoardSurface />}
          />
        </Routes>,
        '/workspaces/ws-1/projects/p-1/board',
      ),
    );

    const createBtn = await screen.findByTestId('board-create-task');
    await user.click(createBtn);

    const titleInput = await screen.findByTestId('board-create-task-title');
    await user.type(titleInput, 'Новая фича');
    await waitFor(() => {
      expect(screen.getByTestId('board-create-task-playbook')).toHaveValue('pb-1');
    });
    await user.click(screen.getByTestId('board-create-task-submit'));

    await waitFor(() => {
      expect(createdTaskBody).toMatchObject({ title: 'Новая фича', playbook_id: 'pb-1' });
    });
  });

  it('TaskSurface displays PR/CI status, ConfirmDialog on cancel, and sends steering', async () => {
    const user = userEvent.setup();
    render(
      withSession(
        <Routes>
          <Route
            path="/workspaces/:workspaceId/projects/:projectId/tasks/:taskId"
            element={<TaskSurface params={{ taskId: 't-1' }} />}
          />
        </Routes>,
        '/workspaces/ws-1/projects/p-1/tasks/t-1',
      ),
    );

    expect(await screen.findByTestId('task-pr-status')).toHaveTextContent('PR #42 · CI: passed');

    await user.type(screen.getByTestId('task-steering-input'), 'Проверь пустой кейс');
    await user.click(screen.getByTestId('task-steering-submit'));
    await waitFor(() => {
      expect(steeringBody).toMatchObject({ note: 'Проверь пустой кейс' });
    });

    await user.click(screen.getByTestId('task-cancel'));
    expect(await screen.findByTestId('task-cancel-dialog')).toBeInTheDocument();
  });

  it('WorkflowGraph Dagre layout & reload trigger handle rework loops and plan_version_activated', () => {
    const def = {
      nodes: [
        { key: 'dev', type: 'agent' as const, role_key: 'developer', title: 'Разработка' },
        { key: 'qa', type: 'agent' as const, role_key: 'tester', title: 'Проверка' },
      ],
      edges: [
        { from_key: 'dev', to_key: 'qa', condition: 'success' as const },
        { from_key: 'qa', to_key: 'dev', condition: 'rework' as const },
      ],
      start: 'dev',
      limits: { cost_usd: null, tokens: null, max_iterations: 10, max_rework: 3 },
    };
    const nodes = deriveNodeStates(def, []);
    const edges = deriveEdgeStates(def, []);
    const flow = buildDagreFlowGraph(def, nodes, edges, 'dev', null);

    expect(flow.nodes).toHaveLength(2);
    expect(flow.edges).toHaveLength(2);
    expect(flow.edges[1]?.className).toContain('wf-flow-edge--rework');

    expect(
      needsGraphReload(
        {
          seq: 10,
          type: 'workflow.plan_version_activated',
          project_id: 'p-1',
          occurred_at: '2026-01-01T00:00:00Z',
          payload: { task_id: 't-1' },
        },
        't-1',
        'run-1',
      ),
    ).toBe(true);
  });

  it('ArtifactSurface blocks unsafe URLs, parses extended diff, and edits spec via PATCH', async () => {
    const diff = parseDiff(
      'diff --git a/a.ts b/b.ts\r\nrename from a.ts\r\nrename to b.ts\r\n@@ -1,1 +1,1 @@\r\n-old\r\n+new\r\n\\ No newline at end of file',
    );
    expect(diff.added).toBe(1);
    expect(diff.removed).toBe(1);

    const user = userEvent.setup();
    render(
      withSession(
        <Routes>
          <Route
            path="/workspaces/:workspaceId/projects/:projectId/tasks/:taskId/artifacts/:artifactId"
            element={<ArtifactSurface />}
          />
        </Routes>,
        '/workspaces/ws-1/projects/p-1/tasks/t-1/artifacts/art-spec',
      ),
    );

    const urlNode = await screen.findByTestId('artifact-url');
    expect(urlNode.tagName).toBe('SPAN');
    expect(urlNode).toHaveTextContent('небезопасный протокол заблокирован');

    await user.click(screen.getByTestId('artifact-edit-spec'));
    const editor = await screen.findByTestId('artifact-spec-editor');
    await user.clear(editor);
    await user.type(editor, '# Новый текст');
    await user.click(screen.getByTestId('artifact-save-spec'));

    await waitFor(() => {
      expect(patchedSpecBody).toMatchObject({ content_text: '# Новый текст' });
    });
  });
});
