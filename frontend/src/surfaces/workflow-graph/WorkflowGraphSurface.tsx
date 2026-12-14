/**
 * Поверхность графа воркфлоу на `@xyflow/react` + `@dagrejs/dagre` (D13, 9.6).
 *
 * Ноды и рёбра берутся из `GET /tasks/{id}/workflow`, попытки — из `GET /tasks/{id}/workflow/run`,
 * обновления приходят из единого потока `WorkspaceStreamProvider` (включая `run_started`,
 * `run_restarted` и `plan_version_activated`).
 */

import '@xyflow/react/dist/style.css';
import {
  Background,
  Handle,
  Position,
  ReactFlow,
  ReactFlowProvider,
  useReactFlow,
  type NodeProps,
} from '@xyflow/react';
import { useEffect, useMemo, useState } from 'react';
import { Link, useParams } from 'react-router-dom';

import type { WorkflowRunStatus } from '../../api/types';
import { WORKFLOW_RUN_STATUS_LABELS } from '../../api/types';
import { formatCost, formatTokens } from '../../app/format';
import { canReadArtifacts, canReadWorkflow } from '../../app/permissions';
import { useWorkspaceRole } from '../../app/use-workspace-role';
import {
  Badge,
  Card,
  Glyph,
  LiquidGlass,
  StatusGlyph,
  SurfaceHeader,
  useLiquidGlass,
} from '../../design/components';
import type { BadgeVariant } from '../../design/components';
import { statusGlyph } from '../../design/status';
import type { SurfaceComponentProps } from '../registry';
import { SurfaceEmpty, SurfaceError, SurfaceForbidden, SurfaceLoading } from '../surface-state';
import { useTaskArtifacts } from '../task/use-task-artifacts';
import { buildDagreFlowGraph, type FlowNodeData } from './dagre-layout';
import { useWorkflowGraph } from './use-workflow-graph';
import { deriveEdgeStates, deriveNodeStates, WORKFLOW_NODE_STATUS_LABELS } from './workflow-model';
import type { WorkflowNodeState, WorkflowNodeStatus } from './workflow-model';
import './workflow-graph.css';

const RUN_STATUS_VARIANTS: Record<WorkflowRunStatus, BadgeVariant> = {
  running: 'accent',
  waiting_human: 'warning',
  completed: 'success',
  failed: 'danger',
  cancelled: 'neutral',
};

const NODE_STATUS_VARIANTS: Record<WorkflowNodeStatus, BadgeVariant> = {
  pending: 'neutral',
  running: 'accent',
  waiting_human: 'warning',
  succeeded: 'success',
  failed: 'danger',
  cancelled: 'neutral',
};

function BerryFlowNode({ data }: NodeProps) {
  const { state, isCurrent, isSelected } = data as FlowNodeData;
  return (
    <div
      className={[
        'wf-flow-node',
        `wf-flow-node--${state.status}`,
        state.status === 'waiting_human' ? 'bd-glass-accent' : '',
        isCurrent ? 'wf-flow-node--current' : '',
        isSelected ? 'wf-flow-node--selected' : '',
      ]
        .filter(Boolean)
        .join(' ')}
      data-testid="workflow-graph-node"
      data-node-key={state.key}
      data-node-type={state.type}
      data-status={state.status}
      data-current={isCurrent ? 'true' : 'false'}
      aria-label={nodeLabel(state, isCurrent)}
    >
      <Handle type="target" position={Position.Left} className="wf-flow-node__handle" />
      <div className="wf-flow-node__head">
        <StatusGlyph status={state.status} />
        <span className="wf-flow-node__title" title={state.title}>
          {state.title}
        </span>
      </div>
      <div className="wf-flow-node__meta">
        <span>{WORKFLOW_NODE_STATUS_LABELS[state.status]}</span>
        {isCurrent ? <span className="wf-flow-node__current">текущая</span> : null}
      </div>
      {state.errorCode ? (
        <div className="wf-flow-node__error bd-mono" title={state.errorCode}>
          {state.errorCode}
        </div>
      ) : null}
      <Handle type="source" position={Position.Right} className="wf-flow-node__handle" />
    </div>
  );
}

const NODE_TYPES = { berryNode: BerryFlowNode };

/**
 * Плавающая оптическая панель управления масштабом графа поверх холста `@xyflow/react`.
 *
 * Рендерится соседом `<ReactFlow>` под общим `<ReactFlowProvider>`, чтобы inline
 * `z-index: 0` контейнера `.react-flow` изолировал внутренние ноды (`z-index: 1000`),
 * но не зажимал панель управления ниже `<canvas>` оптической линзы (`z-index: 9 < 10`).
 */
function WorkflowControlsDock() {
  const { zoomIn, zoomOut, fitView } = useReactFlow();
  const { requestRecapture } = useLiquidGlass();

  const recapture = () => requestRecapture('.wf-graph__flow-stage');

  return (
    <LiquidGlass
      preset="dock"
      snapshot=".wf-graph__flow-stage"
      zIndex={10}
      className="wf-graph__controls"
      role="group"
      aria-label="Управление масштабом графа"
      data-testid="workflow-graph-controls"
    >
      <button
        type="button"
        className="wf-graph__controls-btn"
        aria-label="Увеличить масштаб"
        title="Увеличить"
        onClick={() => void zoomIn().then(recapture)}
      >
        +
      </button>
      <button
        type="button"
        className="wf-graph__controls-btn"
        aria-label="Уменьшить масштаб"
        title="Уменьшить"
        onClick={() => void zoomOut().then(recapture)}
      >
        −
      </button>
      <button
        type="button"
        className="wf-graph__controls-btn"
        aria-label="По размеру холста"
        title="По размеру холста"
        onClick={() => void fitView().then(recapture)}
      >
        ⊡
      </button>
    </LiquidGlass>
  );
}

export function WorkflowGraphSurface({ params: routeParams }: SurfaceComponentProps) {
  const params = useParams<{ workspaceId: string; projectId: string }>();
  const workspaceId = params.workspaceId ?? '';
  const projectId = params.projectId ?? '';
  const taskId = routeParams.taskId ?? '';
  const role = useWorkspaceRole(workspaceId);

  const canRead = canReadWorkflow(role);
  const canReadArtifactList = canReadArtifacts(role);

  const graph = useWorkflowGraph({ taskId, workspaceId, projectId });
  const artifacts = useTaskArtifacts(taskId, []);
  const { requestRecapture } = useLiquidGlass();
  const [selectedKey, setSelectedKey] = useState<string | null>(null);

  const definition = graph.plan?.active_version?.definition ?? null;
  const attempts = useMemo(() => graph.run?.attempts ?? [], [graph.run]);

  const nodeStates = useMemo(() => deriveNodeStates(definition, attempts), [definition, attempts]);
  const edgeStates = useMemo(() => deriveEdgeStates(definition, attempts), [definition, attempts]);

  const nodesByKey = useMemo(
    () => new Map(nodeStates.map((state) => [state.key, state])),
    [nodeStates],
  );

  const run = graph.run?.run ?? null;
  const currentNodeKey = run?.current_node_key ?? null;
  const selected = selectedKey === null ? null : (nodesByKey.get(selectedKey) ?? null);
  const selectedAttempts = useMemo(
    () => (selected ? attempts.filter((attempt) => attempt.node_key === selected.key) : []),
    [attempts, selected],
  );

  const flowGraph = useMemo(
    () => buildDagreFlowGraph(definition, nodeStates, edgeStates, currentNodeKey, selectedKey),
    [definition, nodeStates, edgeStates, currentNodeKey, selectedKey],
  );

  // Синхронизируем оптический снимок контролов графа после обновления нод и статусов.
  useEffect(() => {
    if (definition) {
      requestRecapture('.wf-graph__flow-stage');
    }
  }, [definition, flowGraph, requestRecapture]);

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
        <SurfaceLoading label="Загрузка графа воркфлоу…" variant="cards" />
      </div>
    );
  }

  const eyebrow = (
    <>
      <Glyph name="graph" size="sm" />
      <span>Граф</span>
      <span className="bd-surface-header__context">
        <Link to={taskPath}>Задача</Link> / <span className="bd-mono">#{taskId.slice(0, 8)}</span>
      </span>
    </>
  );

  if (graph.planMissing) {
    return (
      <div className="page" data-testid="workflow-graph-surface">
        <SurfaceHeader eyebrow={eyebrow} title="Граф воркфлоу" />
        <div data-testid="workflow-graph-plan-empty">
          <SurfaceEmpty
            title="Плана нет"
            glyph="graph"
            action={
              <Link className="bd-button bd-button--secondary bd-button--sm" to={taskPath}>
                Вернуться к задаче
              </Link>
            }
          >
            У задачи нет плана воркфлоу: графа пока не из чего собрать.
          </SurfaceEmpty>
        </div>
      </div>
    );
  }

  if (graph.error) {
    return (
      <div className="page" data-testid="workflow-graph-surface">
        <SurfaceHeader eyebrow={eyebrow} title="Граф воркфлоу" />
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
        <SurfaceHeader eyebrow={eyebrow} title="Граф воркфлоу" />
        <div data-testid="workflow-graph-version-empty">
          <SurfaceEmpty
            title="Активной версии плана нет"
            glyph="waiting"
            action={
              <Link className="bd-button bd-button--secondary bd-button--sm" to={taskPath}>
                Открыть задачу
              </Link>
            }
          >
            У задачи есть план, но активной версии ещё нет: граф ждёт подтверждения.
          </SurfaceEmpty>
        </div>
      </div>
    );
  }

  return (
    <div className="page wf-graph-page" data-testid="workflow-graph-surface">
      <SurfaceHeader
        eyebrow={eyebrow}
        title="Граф воркфлоу"
        badges={
          run ? (
            <span data-testid="workflow-graph-run-status" data-status={run.status}>
              <Badge variant={RUN_STATUS_VARIANTS[run.status]} glyph={statusGlyph(run.status)}>
                {WORKFLOW_RUN_STATUS_LABELS[run.status]}
              </Badge>
            </span>
          ) : (
            <span data-testid="workflow-graph-run-status" data-status="none">
              <Badge variant="neutral" glyph="idle">
                прогона нет
              </Badge>
            </span>
          )
        }
        meta={
          <>
            <span>нод: {nodeStates.length}</span>
            <span>переходов: {edgeStates.length}</span>
            <span>раскладка Dagre · стрелки и петли доработки</span>
          </>
        }
        actions={
          <Link
            className="bd-button bd-button--secondary bd-button--sm"
            to={taskPath}
            data-testid="workflow-graph-task-link"
          >
            <Glyph name="board" size="sm" />
            Вернуться к задаче
          </Link>
        }
      />

      {graph.streamError ? (
        <SurfaceForbidden title="Поток событий недоступен">{graph.streamError}</SurfaceForbidden>
      ) : null}

      <div className="wf-graph">
        <dl className="wf-graph__metrics" aria-label="Сводка прогона">
          <div className="bd-metric wf-graph__metric">
            <dt className="bd-metric__label">Текущая нода</dt>
            <dd className="wf-graph__metric-code bd-mono" data-testid="workflow-graph-current-node">
              {currentNodeKey ?? '—'}
            </dd>
          </div>
          <div className="bd-metric wf-graph__metric">
            <dt className="bd-metric__label">Итерации</dt>
            <dd className="bd-metric__value bd-num" data-testid="workflow-graph-iterations">
              {run?.iterations ?? 0}
            </dd>
          </div>
          <div className="bd-metric wf-graph__metric">
            <dt className="bd-metric__label">Доработки</dt>
            <dd className="bd-metric__value bd-num" data-testid="workflow-graph-rework">
              {run?.rework_count ?? 0}
            </dd>
          </div>
          <div className="bd-metric wf-graph__metric">
            <dt className="bd-metric__label">Расход</dt>
            <dd className="wf-graph__metric-code bd-mono bd-num" data-testid="workflow-graph-cost">
              {formatCost(run?.spent_cost_usd ?? null, 'USD') ?? '—'}
            </dd>
          </div>
          <div className="bd-metric wf-graph__metric">
            <dt className="bd-metric__label">Токены</dt>
            <dd
              className="wf-graph__metric-code bd-mono bd-num"
              data-testid="workflow-graph-tokens"
            >
              {formatTokens(run?.spent_tokens ?? 0)}
            </dd>
          </div>
        </dl>

        {graph.runMissing ? (
          <p className="wf-graph__banner" data-testid="workflow-graph-run-empty">
            <Glyph name="idle" size="sm" />
            Прогона ещё нет: все ноды плана показаны как ожидающие.
          </p>
        ) : null}
        {run?.error_code ? (
          <p
            className="wf-graph__banner wf-graph__banner--error"
            data-testid="workflow-graph-run-error"
          >
            <Glyph name="error" size="sm" />
            Код отказа прогона: <span className="bd-mono">{run.error_code}</span>
          </p>
        ) : null}

        <Card
          title="Схема прогона"
          description="Клик по ноде открывает инспектор её попыток."
          className="wf-graph__board-card"
        >
          <ReactFlowProvider>
            <div
              className="wf-graph__flow-stage"
              role="group"
              aria-label="Граф воркфлоу"
              data-testid="workflow-graph-canvas"
            >
              <ReactFlow
                nodes={flowGraph.nodes}
                edges={flowGraph.edges}
                nodeTypes={NODE_TYPES}
                onNodeClick={(_event, node) => setSelectedKey(node.id)}
                onMoveEnd={() => requestRecapture('.wf-graph__flow-stage')}
                fitView
                nodesDraggable={false}
                nodesConnectable={false}
                elementsSelectable={true}
                proOptions={{ hideAttribution: true }}
              >
                <Background />
              </ReactFlow>
              <WorkflowControlsDock />
            </div>
          </ReactFlowProvider>
        </Card>

        {selected ? (
          <Card title="Попытка ноды" description="Роль, история попыток, статус и код отказа.">
            <div
              data-testid="workflow-graph-attempt"
              data-node-key={selected.key}
              data-status={selected.status}
            >
              <dl className="wf-graph__stats">
                <div className="wf-graph__stat">
                  <dt>Нода</dt>
                  <dd className="bd-mono" data-testid="workflow-graph-attempt-node">
                    {selected.key}
                  </dd>
                </div>
                <div className="wf-graph__stat">
                  <dt>Роль</dt>
                  <dd data-testid="workflow-graph-attempt-role">{selected.role ?? '—'}</dd>
                </div>
                <div className="wf-graph__stat">
                  <dt>Попытка</dt>
                  <dd className="bd-mono bd-num" data-testid="workflow-graph-attempt-number">
                    {selected.attemptNumber ?? '—'}
                  </dd>
                </div>
                <div className="wf-graph__stat">
                  <dt>Статус</dt>
                  <dd data-testid="workflow-graph-attempt-status">
                    <Badge
                      variant={NODE_STATUS_VARIANTS[selected.status]}
                      glyph={statusGlyph(selected.status)}
                    >
                      {WORKFLOW_NODE_STATUS_LABELS[selected.status]}
                    </Badge>
                  </dd>
                </div>
                <div className="wf-graph__stat">
                  <dt>Код отказа</dt>
                  <dd className="bd-mono" data-testid="workflow-graph-attempt-error">
                    {selected.errorCode ?? '—'}
                  </dd>
                </div>
              </dl>

              {selectedAttempts.length > 1 ? (
                <ul className="wf-graph__list">
                  {selectedAttempts.map((item) => (
                    <li key={item.id} className="wf-graph__artifact-row">
                      <span className="bd-mono">#{item.attempt_number}</span>
                      <span>{item.status}</span>
                      {item.outcome ? <span className="bd-mono">{item.outcome}</span> : null}
                      {item.error_code ? <span className="bd-mono">{item.error_code}</span> : null}
                    </li>
                  ))}
                </ul>
              ) : null}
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
                <li key={artifact.id} className="wf-graph__artifact-row">
                  <Glyph name="artifact" size="sm" />
                  <Link
                    data-testid="workflow-graph-artifact"
                    to={`/workspaces/${workspaceId}/projects/${projectId}/tasks/${taskId}/artifacts/${artifact.id}`}
                  >
                    {artifact.title}
                  </Link>
                  <StatusGlyph status="done" label={artifact.kind} />
                </li>
              ))}
            </ul>
          )}
        </Card>
      </div>
    </div>
  );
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
