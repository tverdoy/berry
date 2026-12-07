/**
 * Поверхность графа воркфлоу: ноды, рёбра, текущая нода, счётчики и расход (D5).
 *
 * Граф — проекция плана и прогона, а не отдельная сущность: ноды и рёбра
 * берутся из `GET /tasks/{id}/workflow`, статусы нод — из попыток прогона
 * `GET /tasks/{id}/workflow/run`. Текущая нода, счётчики и расход — из прогона.
 *
 * Статусы нод, текущая нода и счётчики меняются по событиям потока поверхностей:
 * страница не перезагружается (D5).
 */

import { useMemo, useState } from 'react';
import { Link, useParams } from 'react-router-dom';

import { formatCost, formatTokens } from '../../app/format';
import { canReadArtifacts, canReadWorkflow } from '../../app/permissions';
import { useWorkspaceRole } from '../../app/use-workspace-role';
import { Badge, Card } from '../../design/components';
import type { BadgeVariant } from '../../design/components';
import { WORKFLOW_EDGE_CONDITION_LABELS, WORKFLOW_RUN_STATUS_LABELS } from '../../api/types';
import type { WorkflowRunStatus } from '../../api/types';
import { SurfaceEmpty, SurfaceError, SurfaceForbidden, SurfaceLoading } from '../surface-state';
import { useTaskArtifacts } from '../task/use-task-artifacts';
import type { SurfaceComponentProps } from '../registry';
import { useWorkflowGraph } from './use-workflow-graph';
import {
  deriveEdgeStates,
  deriveNodeStates,
  layoutWorkflowGraph,
  WORKFLOW_NODE_STATUS_LABELS,
} from './workflow-model';
import type { WorkflowNodeState, WorkflowNodeStatus } from './workflow-model';
import './workflow-graph.css';

/** Метка статуса прогона. */
const RUN_STATUS_VARIANTS: Record<WorkflowRunStatus, BadgeVariant> = {
  running: 'accent',
  waiting_human: 'warning',
  completed: 'success',
  failed: 'danger',
  cancelled: 'neutral',
};

/** Метка статуса ноды. */
const NODE_STATUS_VARIANTS: Record<WorkflowNodeStatus, BadgeVariant> = {
  pending: 'neutral',
  running: 'accent',
  waiting_human: 'warning',
  succeeded: 'success',
  failed: 'danger',
  cancelled: 'neutral',
};

export function WorkflowGraphSurface({ params: routeParams }: SurfaceComponentProps) {
  const params = useParams<{ workspaceId: string; projectId: string }>();
  const workspaceId = params.workspaceId ?? '';
  const projectId = params.projectId ?? '';
  // Идентификатор задачи приходит из реестра поверхностей: под сплат-маршрутом
  // `useParams` отдаёт только workspace и проект.
  const taskId = routeParams.taskId ?? '';
  const role = useWorkspaceRole(workspaceId);

  const canRead = canReadWorkflow(role);
  const canReadArtifactList = canReadArtifacts(role);

  const graph = useWorkflowGraph({ taskId, workspaceId, projectId });
  const artifacts = useTaskArtifacts(taskId, []);
  const [selectedKey, setSelectedKey] = useState<string | null>(null);

  const definition = graph.plan?.active_version?.definition ?? null;
  const attempts = useMemo(() => graph.run?.attempts ?? [], [graph.run]);

  const nodeStates = useMemo(() => deriveNodeStates(definition, attempts), [definition, attempts]);
  const edgeStates = useMemo(() => deriveEdgeStates(definition, attempts), [definition, attempts]);
  const layout = useMemo(() => layoutWorkflowGraph(definition), [definition]);

  const nodesByKey = useMemo(
    () => new Map(nodeStates.map((state) => [state.key, state])),
    [nodeStates],
  );
  const edgesByKey = useMemo(
    () =>
      new Map(
        edgeStates.map((state) => [edgeKey(state.fromKey, state.toKey, state.condition), state]),
      ),
    [edgeStates],
  );

  const run = graph.run?.run ?? null;
  const currentNodeKey = run?.current_node_key ?? null;
  const selected = selectedKey === null ? null : (nodesByKey.get(selectedKey) ?? null);
  const taskPath = `/workspaces/${workspaceId}/projects/${projectId}/tasks/${taskId}`;

  if (!taskId) {
    return (
      <div className="page" data-testid="workflow-graph-surface">
        <SurfaceForbidden title="Задача не указана">
          В адресе поверхности нет идентификатора задачи.
        </SurfaceForbidden>
      </div>
    );
  }

  if (!canRead) {
    return (
      <div className="page" data-testid="workflow-graph-surface">
        <SurfaceForbidden title="Граф недоступен" permission="workflow.read">
          В этой роли план и прогон задачи недоступны.
        </SurfaceForbidden>
      </div>
    );
  }

  if (graph.loading && !graph.plan) {
    return (
      <div className="page" data-testid="workflow-graph-surface">
        <SurfaceLoading label="Загрузка графа воркфлоу…" />
      </div>
    );
  }

  if (graph.planMissing) {
    return (
      <div className="page" data-testid="workflow-graph-surface">
        <header className="page__header">
          <div className="page__title-row">
            <h1>Граф воркфлоу</h1>
          </div>
        </header>
        <div data-testid="workflow-graph-plan-empty">
          <SurfaceEmpty title="Плана нет">
            У задачи нет плана воркфлоу: графа пока не из чего собрать.
          </SurfaceEmpty>
        </div>
      </div>
    );
  }

  if (graph.error) {
    return (
      <div className="page" data-testid="workflow-graph-surface">
        <SurfaceError
          title="Граф не загрузился"
          message={graph.error}
          onRetry={() => void graph.reload()}
        />
      </div>
    );
  }

  if (!definition) {
    return (
      <div className="page" data-testid="workflow-graph-surface">
        <header className="page__header">
          <div className="page__title-row">
            <h1>Граф воркфлоу</h1>
          </div>
        </header>
        <div data-testid="workflow-graph-version-empty">
          <SurfaceEmpty title="Активной версии плана нет">
            У задачи есть план, но активной версии ещё нет: граф ждёт подтверждения.
          </SurfaceEmpty>
        </div>
      </div>
    );
  }

  return (
    <div className="page" data-testid="workflow-graph-surface">
      <header className="page__header">
        <div className="page__title-row">
          <h1>Граф воркфлоу</h1>
          <div className="bd-row">
            {run ? (
              <span data-testid="workflow-graph-run-status" data-status={run.status}>
                <Badge variant={RUN_STATUS_VARIANTS[run.status]}>
                  {WORKFLOW_RUN_STATUS_LABELS[run.status]}
                </Badge>
              </span>
            ) : (
              <span data-testid="workflow-graph-run-status" data-status="none">
                <Badge variant="neutral">прогона нет</Badge>
              </span>
            )}
          </div>
        </div>
        <p className="page__subtitle">
          Ноды и рёбра — из плана задачи, статусы — из попыток прогона.
        </p>
      </header>

      {graph.streamError ? (
        <SurfaceForbidden title="Поток событий недоступен">{graph.streamError}</SurfaceForbidden>
      ) : null}

      <div className="wf-graph">
        <Card title="Прогон" description="Текущая нода, счётчики и накопленный расход.">
          <dl className="wf-graph__stats">
            <div className="wf-graph__stat">
              <dt>Текущая нода</dt>
              <dd data-testid="workflow-graph-current-node">{currentNodeKey ?? '—'}</dd>
            </div>
            <div className="wf-graph__stat">
              <dt>Итерации</dt>
              <dd data-testid="workflow-graph-iterations">{run?.iterations ?? 0}</dd>
            </div>
            <div className="wf-graph__stat">
              <dt>Доработки</dt>
              <dd data-testid="workflow-graph-rework">{run?.rework_count ?? 0}</dd>
            </div>
            <div className="wf-graph__stat">
              <dt>Расход</dt>
              <dd data-testid="workflow-graph-cost">
                {formatCost(run?.spent_cost_usd ?? null, 'USD') ?? '—'}
              </dd>
            </div>
            <div className="wf-graph__stat">
              <dt>Токены</dt>
              <dd data-testid="workflow-graph-tokens">{formatTokens(run?.spent_tokens ?? 0)}</dd>
            </div>
          </dl>
          {graph.runMissing ? (
            <p className="wf-graph__note" data-testid="workflow-graph-run-empty">
              Прогона ещё нет: все ноды плана показаны как ожидающие.
            </p>
          ) : null}
          {run?.error_code ? (
            <p className="wf-graph__note" data-testid="workflow-graph-run-error">
              Код отказа прогона: <span>{run.error_code}</span>
            </p>
          ) : null}
        </Card>

        <Card
          title="Граф"
          description="Слой ноды — длина наибольшего пути от стартовой ноды, циклы обходят сбоку."
        >
          <svg
            className="wf-graph__canvas bd-pattern bd-pattern--grid"
            viewBox={`0 0 ${layout.width} ${layout.height}`}
            role="group"
            aria-label="Граф воркфлоу"
            data-testid="workflow-graph-canvas"
          >
            {layout.edges.map((edge) => {
              const state = edgesByKey.get(edgeKey(edge.fromKey, edge.toKey, edge.condition));
              const taken = state?.taken ?? false;
              const classes = [
                'wf-graph__edge',
                edge.bypass ? 'wf-graph__edge--bypass' : '',
                taken ? 'wf-graph__edge--taken' : '',
              ]
                .filter(Boolean)
                .join(' ');
              return (
                <g
                  key={edgeKey(edge.fromKey, edge.toKey, edge.condition)}
                  data-testid="workflow-graph-edge"
                  data-edge-condition={edge.condition}
                  data-bypass={edge.bypass ? 'true' : 'false'}
                  data-taken={taken ? 'true' : 'false'}
                >
                  <polyline className={classes} points={edge.points} />
                  <text
                    className="wf-graph__edge-label"
                    x={edge.labelX}
                    y={edge.labelY}
                    textAnchor="middle"
                  >
                    {WORKFLOW_EDGE_CONDITION_LABELS[edge.condition]}
                  </text>
                </g>
              );
            })}
            {layout.nodes.map((node) => {
              const state = nodesByKey.get(node.key);
              if (!state) {
                return null;
              }
              const isCurrent = currentNodeKey === node.key;
              const classes = [
                'wf-graph__node',
                `wf-graph__node--${state.status}`,
                isCurrent ? 'wf-graph__node--current' : '',
              ]
                .filter(Boolean)
                .join(' ');
              return (
                <g
                  key={node.key}
                  className={classes}
                  data-testid="workflow-graph-node"
                  data-node-key={node.key}
                  data-node-type={state.type}
                  data-status={state.status}
                  data-current={isCurrent ? 'true' : 'false'}
                  role="button"
                  tabIndex={0}
                  aria-pressed={selectedKey === node.key}
                  aria-label={nodeLabel(state, isCurrent)}
                  onClick={() => setSelectedKey(node.key)}
                  onKeyDown={(event) => {
                    if (event.key === 'Enter' || event.key === ' ') {
                      event.preventDefault();
                      setSelectedKey(node.key);
                    }
                  }}
                >
                  <rect
                    className="wf-graph__node-box"
                    x={node.x}
                    y={node.y}
                    width={node.width}
                    height={node.height}
                  />
                  <text className="wf-graph__node-title" x={node.x + 12} y={node.y + 28}>
                    {shortTitle(state.title)}
                  </text>
                  <text className="wf-graph__node-status" x={node.x + 12} y={node.y + 52}>
                    {WORKFLOW_NODE_STATUS_LABELS[state.status]}
                  </text>
                  {isCurrent ? (
                    <text
                      className="wf-graph__node-current"
                      x={node.x + node.width - 12}
                      y={node.y + 52}
                      textAnchor="end"
                    >
                      текущая
                    </text>
                  ) : null}
                  {state.errorCode ? (
                    <text className="wf-graph__node-error" x={node.x + 12} y={node.y + 68}>
                      {state.errorCode}
                    </text>
                  ) : null}
                </g>
              );
            })}
          </svg>
        </Card>

        {selected ? (
          <Card title="Попытка" description="Роль ноды, номер попытки, статус и код отказа.">
            <div
              data-testid="workflow-graph-attempt"
              data-node-key={selected.key}
              data-status={selected.status}
            >
              <dl className="wf-graph__stats">
                <div className="wf-graph__stat">
                  <dt>Нода</dt>
                  <dd data-testid="workflow-graph-attempt-node">{selected.key}</dd>
                </div>
                <div className="wf-graph__stat">
                  <dt>Роль</dt>
                  <dd data-testid="workflow-graph-attempt-role">{selected.role ?? '—'}</dd>
                </div>
                <div className="wf-graph__stat">
                  <dt>Попытка</dt>
                  <dd data-testid="workflow-graph-attempt-number">
                    {selected.attemptNumber ?? '—'}
                  </dd>
                </div>
                <div className="wf-graph__stat">
                  <dt>Статус</dt>
                  <dd data-testid="workflow-graph-attempt-status">
                    <Badge variant={NODE_STATUS_VARIANTS[selected.status]}>
                      {WORKFLOW_NODE_STATUS_LABELS[selected.status]}
                    </Badge>
                  </dd>
                </div>
                <div className="wf-graph__stat">
                  <dt>Код отказа</dt>
                  <dd data-testid="workflow-graph-attempt-error">{selected.errorCode ?? '—'}</dd>
                </div>
              </dl>
            </div>
          </Card>
        ) : null}

        <Card title="Артефакты задачи" description="Переход к артефакту открывает его поверхность.">
          {!canReadArtifactList ? (
            <p className="wf-graph__note">В этой роли артефакты задачи недоступны.</p>
          ) : artifacts.length === 0 ? (
            <p className="wf-graph__note" data-testid="workflow-graph-artifacts-empty">
              Артефактов у задачи нет.
            </p>
          ) : (
            <ul className="wf-graph__list">
              {artifacts.map((artifact) => (
                <li key={artifact.id}>
                  <Link
                    data-testid="workflow-graph-artifact"
                    to={`/workspaces/${workspaceId}/projects/${projectId}/tasks/${taskId}/artifacts/${artifact.id}`}
                  >
                    {artifact.title}
                  </Link>
                </li>
              ))}
            </ul>
          )}
          <p className="wf-graph__note">
            <Link to={taskPath} data-testid="workflow-graph-task-link">
              Вернуться к задаче
            </Link>
          </p>
        </Card>
      </div>
    </div>
  );
}

/** Ключ ребра: нода, нода и условие перехода. */
function edgeKey(fromKey: string, toKey: string, condition: string): string {
  return fromKey + '>' + toKey + ':' + condition;
}

/** Подпись ноды для доступности: название, статус и признак текущей. */
function nodeLabel(state: WorkflowNodeState, isCurrent: boolean): string {
  const parts = [state.title, WORKFLOW_NODE_STATUS_LABELS[state.status]];
  if (isCurrent) {
    parts.push('текущая нода');
  }
  if (state.errorCode) {
    parts.push('код отказа ' + state.errorCode);
  }
  return parts.join(', ');
}

/** Короткое название ноды: длинное не помещается в блок. */
function shortTitle(title: string, limit = 26): string {
  if (title.length <= limit) {
    return title;
  }
  return title.slice(0, limit - 1) + '…';
}
