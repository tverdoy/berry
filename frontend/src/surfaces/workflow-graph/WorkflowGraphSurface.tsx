/**
 * Поверхность графа воркфлоу: ноды, рёбра, текущая нода, счётчики и расход (D5).
 *
 * Граф — проекция плана и прогона, а не отдельная сущность: ноды и рёбра
 * берутся из `GET /tasks/{id}/workflow`, статусы нод — из попыток прогона
 * `GET /tasks/{id}/workflow/run`. Текущая нода, счётчики и расход — из прогона.
 *
 * Статусы нод, текущая нода и счётчики меняются по событиям потока поверхностей:
 * страница не перезагружается (D5). Оформление — язык Dither/Bitmap: холст на
 * сетке, ноды с пиксельными засечками, дизерной тенью и битмап-глифами статусов.
 */

import { useMemo, useState } from 'react';
import { Link, useParams } from 'react-router-dom';

import { formatCost, formatTokens } from '../../app/format';
import { canReadArtifacts, canReadWorkflow } from '../../app/permissions';
import { useWorkspaceRole } from '../../app/use-workspace-role';
import { Badge, Card, Glyph, StatusGlyph, SurfaceHeader } from '../../design/components';
import type { BadgeVariant } from '../../design/components';
import { GLYPHS, framePath } from '../../design/glyphs';
import { statusGlyph } from '../../design/status';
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

/** Размер пиксельной засечки на углах ноды, единицы viewBox. */
const NOTCH = 3;
/** Смещение дизерной тени ноды, единицы viewBox. */
const SHADOW_OFFSET = 4;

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
            <span>слой — путь от старта, циклы вынесены сбоку</span>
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
          description="Клик по ноде открывает детали её последней попытки."
          className="wf-graph__board-card"
        >
          <div className="wf-graph__stage bd-pattern bd-pattern--grid">
            <svg
              className="wf-graph__canvas"
              width={layout.width + SHADOW_OFFSET}
              height={layout.height + SHADOW_OFFSET}
              viewBox={`0 0 ${layout.width + SHADOW_OFFSET} ${layout.height + SHADOW_OFFSET}`}
              role="group"
              aria-label="Граф воркфлоу"
              data-testid="workflow-graph-canvas"
            >
              <defs>
                {/* Дизерная тень 50% (Bayer 4×4): смещённая подложка нод. */}
                <pattern id="wf-dither-shadow" width="4" height="4" patternUnits="userSpaceOnUse">
                  <path
                    className="wf-graph__pat-shadow"
                    d="M0 0h1v1H0zM2 0h1v1H2zM1 1h1v1H1zM3 1h1v1H3zM0 2h1v1H0zM2 2h1v1H2zM1 3h1v1H1zM3 3h1v1H3z"
                  />
                </pattern>
                {/* Дизер 25% для активной ноды в работе. */}
                <pattern id="wf-dither-running" width="4" height="4" patternUnits="userSpaceOnUse">
                  <path
                    className="wf-graph__pat-running"
                    d="M0 0h1v1H0zM2 0h1v1H2zM0 2h1v1H0zM2 2h1v1H2z"
                  />
                </pattern>
                {/* Дизер 25% сигналом для ожидания человека. */}
                <pattern id="wf-dither-waiting" width="4" height="4" patternUnits="userSpaceOnUse">
                  <path
                    className="wf-graph__pat-waiting"
                    d="M0 0h1v1H0zM2 0h1v1H2zM0 2h1v1H0zM2 2h1v1H2z"
                  />
                </pattern>
                {/* Пиксельные наконечники рёбер. */}
                <marker
                  id="wf-arrow"
                  viewBox="0 0 6 6"
                  refX="5"
                  refY="3"
                  markerWidth="6"
                  markerHeight="6"
                  orient="auto-start-reverse"
                >
                  <path className="wf-graph__arrow" d="M0 1h2v1h2v1H2v1H0z" />
                </marker>
                <marker
                  id="wf-arrow-taken"
                  viewBox="0 0 6 6"
                  refX="5"
                  refY="3"
                  markerWidth="6"
                  markerHeight="6"
                  orient="auto-start-reverse"
                >
                  <path
                    className="wf-graph__arrow wf-graph__arrow--taken"
                    d="M0 1h2v1h2v1H2v1H0z"
                  />
                </marker>
              </defs>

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
                const labelText = WORKFLOW_EDGE_CONDITION_LABELS[edge.condition];
                const pillWidth = Math.max(44, labelText.length * 6.5 + 12);
                return (
                  <g
                    key={edgeKey(edge.fromKey, edge.toKey, edge.condition)}
                    data-testid="workflow-graph-edge"
                    data-edge-condition={edge.condition}
                    data-bypass={edge.bypass ? 'true' : 'false'}
                    data-taken={taken ? 'true' : 'false'}
                  >
                    <polyline
                      className={classes}
                      points={edge.points}
                      markerEnd={taken ? 'url(#wf-arrow-taken)' : 'url(#wf-arrow)'}
                    />
                    <rect
                      className={`wf-graph__edge-pill${taken ? ' wf-graph__edge-pill--taken' : ''}`}
                      x={edge.labelX - pillWidth / 2}
                      y={edge.labelY - 11}
                      width={pillWidth}
                      height={15}
                    />
                    <text
                      className={`wf-graph__edge-label${taken ? ' wf-graph__edge-label--taken' : ''}`}
                      x={edge.labelX}
                      y={edge.labelY}
                      textAnchor="middle"
                    >
                      {labelText}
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
                const isSelected = selectedKey === node.key;
                const glyph = statusGlyph(state.status);
                const glyphD = framePath(GLYPHS[glyph][0]);
                const classes = [
                  'wf-graph__node',
                  `wf-graph__node--${state.status}`,
                  isCurrent ? 'wf-graph__node--current' : '',
                  isSelected ? 'wf-graph__node--selected' : '',
                ]
                  .filter(Boolean)
                  .join(' ');
                const isRunning = state.status === 'running';
                const isWaiting = state.status === 'waiting_human';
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
                    aria-pressed={isSelected}
                    aria-label={nodeLabel(state, isCurrent)}
                    onClick={() => setSelectedKey(node.key)}
                    onKeyDown={(event) => {
                      if (event.key === 'Enter' || event.key === ' ') {
                        event.preventDefault();
                        setSelectedKey(node.key);
                      }
                    }}
                  >
                    {/* Смещённая дизерная тень ноды. */}
                    <rect
                      className="wf-graph__node-shadow"
                      x={node.x + SHADOW_OFFSET}
                      y={node.y + SHADOW_OFFSET}
                      width={node.width}
                      height={node.height}
                      fill="url(#wf-dither-shadow)"
                    />
                    {/* Основной контур ноды. */}
                    <rect
                      className="wf-graph__node-box"
                      x={node.x}
                      y={node.y}
                      width={node.width}
                      height={node.height}
                    />
                    {/* Дизерная верхняя полоса для активной / ожидающей человека ноды. */}
                    {isRunning || isWaiting ? (
                      <rect
                        className={`wf-graph__node-band${isRunning ? ' wf-graph__node-band--running' : ''}`}
                        x={node.x + 1}
                        y={node.y + 1}
                        width={node.width - 2}
                        height={8}
                        fill={isWaiting ? 'url(#wf-dither-waiting)' : 'url(#wf-dither-running)'}
                      />
                    ) : null}
                    {/* Пиксельные угловые засечки 3×3. */}
                    <rect
                      className="wf-graph__notch"
                      x={node.x - 1}
                      y={node.y - 1}
                      width={NOTCH}
                      height={NOTCH}
                    />
                    <rect
                      className="wf-graph__notch"
                      x={node.x + node.width - NOTCH + 1}
                      y={node.y - 1}
                      width={NOTCH}
                      height={NOTCH}
                    />
                    <rect
                      className="wf-graph__notch"
                      x={node.x - 1}
                      y={node.y + node.height - NOTCH + 1}
                      width={NOTCH}
                      height={NOTCH}
                    />
                    <rect
                      className="wf-graph__notch"
                      x={node.x + node.width - NOTCH + 1}
                      y={node.y + node.height - NOTCH + 1}
                      width={NOTCH}
                      height={NOTCH}
                    />
                    {/* Битмап-глиф статуса 8×8. */}
                    <g
                      className="wf-graph__node-glyph"
                      transform={`translate(${node.x + 12}, ${node.y + 18}) scale(1.5)`}
                      shapeRendering="crispEdges"
                    >
                      <path d={glyphD} />
                    </g>
                    <text className="wf-graph__node-title" x={node.x + 30} y={node.y + 29}>
                      {shortTitle(state.title, 20)}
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
                        {shortTitle(state.errorCode, 24)}
                      </text>
                    ) : null}
                  </g>
                );
              })}
            </svg>
          </div>
        </Card>

        {selected ? (
          <Card title="Попытка ноды" description="Роль, номер попытки, статус и код отказа.">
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
