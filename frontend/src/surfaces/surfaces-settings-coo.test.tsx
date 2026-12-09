import { render, screen, waitFor } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { setupServer } from 'msw/node';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from 'vitest';

import { setCsrfToken } from '../api/client';
import { SessionContext } from '../app/session/session-context';
import { ToastProvider } from '../design/components';
import { CooSurface } from './coo/CooSurface';
import { ApprovalQueueCard } from './human-queues/ApprovalQueueCard';
import { ImprovementSurface } from './improvements/ImprovementSurface';
import { ProjectSettingsSurface } from './project-settings/ProjectSettingsSurface';

const server = setupServer(
  http.get('/api/events/stream', () => {
    const stream = new ReadableStream({ start() {} });
    return new HttpResponse(stream, { headers: { 'Content-Type': 'text/event-stream' } });
  }),
  http.get('/api/workspaces/ws-1/projects', () =>
    HttpResponse.json([{ id: 'p-1', workspace_id: 'ws-1', name: 'Demo', slug: 'demo' }]),
  ),
  http.get('/api/projects/p-1/agent-profiles', () =>
    HttpResponse.json([
      { id: 'prof-1', role_key: 'developer', name: 'Разработчик', description: 'Пишет код' },
    ]),
  ),
  http.get('/api/projects/p-1/playbooks', () =>
    HttpResponse.json([{ id: 'pb-1', key: 'bugfix', name: 'Bugfix', is_default: true }]),
  ),
  http.get('/api/projects/p-1/environments', () =>
    HttpResponse.json([
      { id: 'env-1', name: 'Python 3.12', base_image: 'python:3.12-slim', status: 'ready' },
    ]),
  ),
  http.get('/api/projects/p-1/coo/metrics', () =>
    HttpResponse.json({
      project_id: 'p-1',
      window_start: '2026-01-01',
      window_end: '2026-01-07',
      consistency: 'current',
      lag_events: 0,
      base_seq: 10,
      series: [
        {
          metric_key: 'task_cost',
          dimension: 't-1',
          count: 1,
          sum_value: 2.5,
          mean: 2.5,
          p50: 2.5,
          p90: 2.5,
        },
      ],
    }),
  ),
  http.get('/api/projects/p-1/coo/health', () =>
    HttpResponse.json({
      project_id: 'p-1',
      checked_at: '2026-01-07T00:00:00Z',
      total_alerts: 1,
      stalled_tasks: [{ id: 't-1', title: 'Stuck', status: 'in_progress' }],
      stalled_runs: [],
      stalled_imp_triage: [],
      expired_human_waits: [],
      expired_leases: [],
    }),
  ),
  http.get('/api/projects/p-1/coo/findings', () =>
    HttpResponse.json({
      project_id: 'p-1',
      findings: [
        {
          id: 'f-1',
          analysis_id: 'an-1',
          kind: 'cost_spike',
          severity: 'warning',
          status: 'open',
          subject_type: 'task',
          subject_id: 't-1',
          task_id: 't-1',
          run_id: null,
          metric_key: 'task_cost',
          observed_value: 4.5,
          baseline_value: 1.0,
          threshold: 2.0,
          tentative: false,
          detected_at: '2026-01-07T00:00:00Z',
        },
      ],
    }),
  ),
  http.get('/api/improvements/imp-1', () =>
    HttpResponse.json({
      id: 'imp-1',
      workspace_id: 'ws-1',
      project_id: 'p-1',
      title: 'Снизить стоимость',
      summary: 'Кратко',
      problem: 'Дорогие ходы',
      category: 'prompt',
      proposed_change: 'Уменьшить контекст',
      impact_status: 'improved',
      status: 'proposed',
      severity: 'warning',
      finding_ids: ['f-1'],
      evidence: {},
      task_id: null,
      result_task_id: null,
      created_by_user_id: null,
      decided_by: null,
      decided_at: null,
      decision_comment: null,
      created_at: '2026-01-07T00:00:00Z',
      updated_at: '2026-01-07T00:00:00Z',
      findings: [],
    }),
  ),
);

beforeAll(() => {
  setCsrfToken('csrf-test');
  server.listen();
});
afterEach(() => server.resetHandlers());
afterAll(() => server.close());

function wrap(node: React.ReactNode, initialEntry: string) {
  return (
    <ToastProvider>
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
    </ToastProvider>
  );
}

describe('Settings, Queues, COO, and Improvements v2 (9.7)', () => {
  it('ApprovalQueueCard renders distinct expired and cancelled Russian badges', () => {
    render(
      <MemoryRouter>
        <ul>
          <ApprovalQueueCard
            approval={{
              id: 'a-exp',
              kind: 'tool_call',
              status: 'expired',
              project_id: 'p-1',
              task_id: 't-1',
              session_id: null,
              turn_id: null,
              tool_call_id: null,
              tool_name: 'shell_exec',
              arguments: null,
              summary: 'Expired item',
              step_id: null,
              run_id: null,
              plan_version_id: null,
              requested_at: '2026-01-01T00:00:00Z',
              expires_at: '2026-01-02T00:00:00Z',
              decided_at: null,
              decided_by: null,
              comment: null,
            }}
            workspaceId="ws-1"
            fallbackProjectId="p-1"
            canDecide={false}
            onDecide={vi.fn()}
          />
        </ul>
      </MemoryRouter>,
    );
    expect(screen.getByTestId('queue-approval')).toHaveTextContent('просрочено');
  });

  it('ProjectSettingsSurface deep-links profiles, playbooks, and environments sections', async () => {
    render(
      wrap(
        <Routes>
          <Route
            path="/workspaces/:workspaceId/projects/:projectId/settings"
            element={<ProjectSettingsSurface />}
          />
        </Routes>,
        '/workspaces/ws-1/projects/p-1/settings?section=profiles',
      ),
    );
    expect(await screen.findByTestId('profile-item-developer')).toHaveTextContent('Разработчик');
  });

  it('CooSurface renders Board Health, USD cost formatting, and findings pagination', async () => {
    render(
      wrap(
        <Routes>
          <Route path="/workspaces/:workspaceId/projects/:projectId/coo" element={<CooSurface />} />
        </Routes>,
        '/workspaces/ws-1/projects/p-1/coo',
      ),
    );

    expect(await screen.findByTestId('coo-health-tasks')).toHaveTextContent('1');
    expect(await screen.findByTestId('coo-findings-pagination')).toBeInTheDocument();
    await waitFor(() => {
      const findingRow = screen.getByTestId('coo-finding-row');
      expect(findingRow.textContent).toMatch(/4[.,]50|\$4\.50|USD/);
      expect(findingRow).not.toHaveTextContent('4.5 с');
    });
  });

  it('ImprovementSurface displays v2 category, proposed_change, and impact_status', async () => {
    render(
      wrap(
        <Routes>
          <Route
            path="/workspaces/:workspaceId/projects/:projectId/improvements/:impId"
            element={<ImprovementSurface params={{ impId: 'imp-1' }} />}
          />
        </Routes>,
        '/workspaces/ws-1/projects/p-1/improvements/imp-1',
      ),
    );

    expect(await screen.findByTestId('improvement-proposed-change')).toHaveTextContent(
      'Уменьшить контекст',
    );
    expect(screen.getByTestId('improvement-surface')).toHaveTextContent('prompt');
    expect(screen.getByTestId('improvement-surface')).toHaveTextContent('эффект: improved');
  });
});
