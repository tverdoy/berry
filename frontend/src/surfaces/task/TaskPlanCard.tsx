import type { WorkflowPlanResponse, WorkflowVersion } from '../../api/types';
import {
  WORKFLOW_EDGE_CONDITION_LABELS,
  WORKFLOW_NODE_TYPE_LABELS,
  WORKFLOW_VERSION_STATUS_LABELS,
} from '../../api/types';
import { formatDateTime } from '../../app/format';
import { Alert, Badge, Card } from '../../design/components';
import type { BadgeVariant } from '../../design/components';

const VERSION_VARIANTS: Record<WorkflowVersion['status'], BadgeVariant> = {
  pending_approval: 'warning',
  active: 'success',
  superseded: 'neutral',
  rejected: 'danger',
};

export interface TaskPlanCardProps {
  plan: WorkflowPlanResponse | null;
  loading: boolean;
  error: string | null;
  /** У задачи нет плана: это состояние блока, а не ошибка (D15). */
  notFound: boolean;
}

/**
 * План задачи: активная версия, ноды, рёбра, лимиты и история версий (D15).
 *
 * Блок показывает текущий маршрут задачи: стартовую ноду, переходы между
 * нодами и лимиты прогона. Содержимое плана не логируется в консоль.
 */
export function TaskPlanCard({ plan, loading, error, notFound }: TaskPlanCardProps) {
  if (loading && !plan) {
    return (
      <Card title="План" description="План задачи и его версии.">
        <p className="task-empty" data-testid="task-plan-loading">
          Загрузка плана задачи…
        </p>
      </Card>
    );
  }

  if (error) {
    return (
      <Card title="План" description="План задачи и его версии.">
        <Alert variant="error" title="План недоступен" role="alert">
          {error}
        </Alert>
      </Card>
    );
  }

  if (notFound || !plan) {
    return (
      <Card title="План" description="План задачи и его версии.">
        <p className="task-empty" data-testid="task-plan-empty">
          Плана у задачи нет.
        </p>
      </Card>
    );
  }

  const active = plan.active_version;

  return (
    <Card title="План" description="План задачи и его версии.">
      <div className="task-plan" data-testid="task-plan">
        {active ? (
          <section className="task-plan__active" data-testid="task-plan-active">
            <header className="task-plan__head">
              <span className="task-plan__version bd-mono">Версия {active.version}</span>
              <Badge variant={VERSION_VARIANTS[active.status]}>
                {WORKFLOW_VERSION_STATUS_LABELS[active.status]}
              </Badge>
              <span className="task-plan__date">{formatDateTime(active.created_at)}</span>
            </header>

            <dl className="task-plan__facts">
              <div>
                <dt>Стартовая нода</dt>
                <dd className="bd-mono" data-testid="task-plan-start">
                  {active.definition.start}
                </dd>
              </div>
              <div>
                <dt>Нод</dt>
                <dd data-testid="task-plan-nodes-count">{active.definition.nodes.length}</dd>
              </div>
              <div>
                <dt>Переходов</dt>
                <dd data-testid="task-plan-edges-count">{active.definition.edges.length}</dd>
              </div>
            </dl>

            <PlanNodes version={active} />
            <PlanEdges version={active} />
            <PlanLimits version={active} />
          </section>
        ) : (
          <p className="task-empty" data-testid="task-plan-no-active">
            Активной версии плана нет.
          </p>
        )}

        <PlanVersions versions={plan.versions} />
      </div>
    </Card>
  );
}

/** Ноды активной версии: ключ, название, тип и роль. */
function PlanNodes({ version }: { version: WorkflowVersion }) {
  const nodes = version.definition.nodes;

  if (nodes.length === 0) {
    return (
      <p className="task-empty" data-testid="task-plan-nodes-empty">
        Нод в плане нет.
      </p>
    );
  }

  return (
    <ol className="task-plan__nodes" data-testid="task-plan-nodes">
      {nodes.map((node) => (
        <li
          key={node.key}
          className="task-plan__node"
          data-testid="task-plan-node"
          data-node-key={node.key}
          data-node-type={node.type}
        >
          <div className="task-plan__node-head">
            <span className="task-plan__node-key bd-mono">{node.key}</span>
            <Badge>{WORKFLOW_NODE_TYPE_LABELS[node.type]}</Badge>
          </div>
          <p className="task-plan__node-title">{node.title}</p>
          {node.role ? (
            <p className="task-plan__node-role" data-testid="task-plan-node-role">
              Роль: {node.role}
            </p>
          ) : null}
        </li>
      ))}
    </ol>
  );
}

/** Рёбра активной версии: переход из ноды в ноду по условию. */
function PlanEdges({ version }: { version: WorkflowVersion }) {
  const edges = version.definition.edges;

  if (edges.length === 0) {
    return (
      <p className="task-empty" data-testid="task-plan-edges-empty">
        Переходов в плане нет.
      </p>
    );
  }

  return (
    <ul className="task-plan__edges" data-testid="task-plan-edges">
      {edges.map((edge) => (
        <li
          key={edge.from_key + ':' + edge.condition}
          className="task-plan__edge"
          data-testid="task-plan-edge"
          data-edge-condition={edge.condition}
        >
          <span className="bd-mono">{edge.from_key}</span>
          <span className="task-plan__edge-arrow" aria-hidden="true">
            →
          </span>
          <span className="bd-mono">{edge.to_key}</span>
          <Badge>{WORKFLOW_EDGE_CONDITION_LABELS[edge.condition]}</Badge>
        </li>
      ))}
    </ul>
  );
}

/** Лимиты активной версии: бюджет прогона и пределы итераций. */
function PlanLimits({ version }: { version: WorkflowVersion }) {
  const limits = version.definition.limits;

  return (
    <dl className="task-plan__facts" data-testid="task-plan-limits">
      <div>
        <dt>Бюджет, $</dt>
        <dd>{limits.cost_usd ?? '—'}</dd>
      </div>
      <div>
        <dt>Токены</dt>
        <dd>{limits.tokens ?? '—'}</dd>
      </div>
      <div>
        <dt>Итерации</dt>
        <dd>{limits.max_iterations ?? '—'}</dd>
      </div>
      <div>
        <dt>Доработки</dt>
        <dd>{limits.max_rework ?? '—'}</dd>
      </div>
    </dl>
  );
}

/** История версий плана: номер, статус и время решения. */
function PlanVersions({ versions }: { versions: WorkflowVersion[] }) {
  if (versions.length === 0) {
    return (
      <p className="task-empty" data-testid="task-plan-versions-empty">
        Версий плана нет.
      </p>
    );
  }

  return (
    <section className="task-plan__history">
      <h3 className="task-plan__history-title">История версий</h3>
      <ul className="task-plan__version-list" data-testid="task-plan-versions">
        {versions.map((version) => (
          <li
            key={version.id}
            className="task-plan__version-item"
            data-testid="task-plan-version"
            data-version={version.version}
            data-status={version.status}
          >
            <span className="bd-mono">Версия {version.version}</span>
            <Badge variant={VERSION_VARIANTS[version.status]}>
              {WORKFLOW_VERSION_STATUS_LABELS[version.status]}
            </Badge>
            <span className="task-plan__date">{formatDateTime(version.created_at)}</span>
            {version.decided_at ? (
              <span className="task-plan__date">Решение: {formatDateTime(version.decided_at)}</span>
            ) : null}
          </li>
        ))}
      </ul>
    </section>
  );
}
