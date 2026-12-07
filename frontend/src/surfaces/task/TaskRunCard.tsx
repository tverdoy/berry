import { useState } from 'react';

import type { WorkflowAttempt, WorkflowLimits, WorkflowRun } from '../../api/types';
import {
  WORKFLOW_ATTEMPT_OUTCOME_LABELS,
  WORKFLOW_ATTEMPT_STATUS_LABELS,
  WORKFLOW_NODE_TYPE_LABELS,
  WORKFLOW_RUN_STATUS_LABELS,
} from '../../api/types';
import { formatDateTime, formatTokens } from '../../app/format';
import { Alert, Badge, Button, Card } from '../../design/components';
import type { BadgeVariant } from '../../design/components';

const RUN_VARIANTS: Record<WorkflowRun['status'], BadgeVariant> = {
  running: 'accent',
  waiting_human: 'warning',
  completed: 'success',
  failed: 'danger',
  cancelled: 'neutral',
};

const ATTEMPT_VARIANTS: Record<WorkflowAttempt['status'], BadgeVariant> = {
  queued: 'neutral',
  running: 'accent',
  waiting_human: 'warning',
  succeeded: 'success',
  failed: 'danger',
  cancelled: 'neutral',
};

export interface TaskRunCardProps {
  run: WorkflowRun | null;
  attempts: WorkflowAttempt[];
  loading: boolean;
  error: string | null;
  /** У задачи нет прогона: задача может работать без плана (D15). */
  notFound: boolean;
  /** Право `workflow.write`: перезапуск и изменение бюджета (D12). */
  canWrite: boolean;
  onRestart: () => Promise<void>;
  onBudgetChange: (limits: WorkflowLimits) => Promise<void>;
}

/**
 * Прогон плана на задаче: статус, текущая нода, счётчики, расход и попытки (D15).
 *
 * Кнопки перезапуска и изменения бюджета видны только участнику с правом
 * `workflow.write`: право проверяет backend, UI лишь скрывает недоступное.
 */
export function TaskRunCard({
  run,
  attempts,
  loading,
  error,
  notFound,
  canWrite,
  onRestart,
  onBudgetChange,
}: TaskRunCardProps) {
  const [actionError, setActionError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const handleRestart = async (): Promise<void> => {
    setBusy(true);
    try {
      await onRestart();
      setActionError(null);
    } catch (cause) {
      setActionError(errorText(cause));
    } finally {
      setBusy(false);
    }
  };

  const handleBudget = async (limits: WorkflowLimits): Promise<void> => {
    setBusy(true);
    try {
      await onBudgetChange(limits);
      setActionError(null);
    } catch (cause) {
      setActionError(errorText(cause));
    } finally {
      setBusy(false);
    }
  };

  if (loading && !run) {
    return (
      <Card title="Прогон" description="Состояние прогона плана, расход и попытки нод.">
        <p className="task-empty" data-testid="task-run-loading">
          Загрузка прогона…
        </p>
      </Card>
    );
  }

  if (error) {
    return (
      <Card title="Прогон" description="Состояние прогона плана, расход и попытки нод.">
        <Alert variant="error" title="Прогон недоступен" role="alert">
          {error}
        </Alert>
      </Card>
    );
  }

  if (notFound || !run) {
    return (
      <Card title="Прогон" description="Состояние прогона плана, расход и попытки нод.">
        <p className="task-empty" data-testid="task-run-empty">
          Прогона у задачи нет.
        </p>
      </Card>
    );
  }

  return (
    <Card title="Прогон" description="Состояние прогона плана, расход и попытки нод.">
      {actionError ? (
        <Alert variant="error" title="Действие не выполнено" role="alert">
          {actionError}
        </Alert>
      ) : null}

      <div className="task-run" data-testid="task-run" data-run-status={run.status}>
        <header className="task-run__head">
          <Badge variant={RUN_VARIANTS[run.status]}>{WORKFLOW_RUN_STATUS_LABELS[run.status]}</Badge>
          <span className="task-run__node bd-mono" data-testid="task-run-current-node">
            {run.current_node_key ?? '—'}
          </span>
          {run.error_code ? (
            <span className="bd-mono" data-testid="task-run-error-code">
              {run.error_code}
            </span>
          ) : null}
        </header>

        <dl className="task-run__facts">
          <div>
            <dt>Итерации</dt>
            <dd data-testid="task-run-iterations">{run.iterations}</dd>
          </div>
          <div>
            <dt>Доработки</dt>
            <dd data-testid="task-run-rework">{run.rework_count}</dd>
          </div>
          <div>
            <dt>Расход, $</dt>
            <dd data-testid="task-run-cost">{formatCost(run.spent_cost_usd)}</dd>
          </div>
          <div>
            <dt>Токены</dt>
            <dd data-testid="task-run-tokens">{formatTokens(run.spent_tokens)}</dd>
          </div>
          <div>
            <dt>Начало</dt>
            <dd>{formatDateTime(run.started_at)}</dd>
          </div>
          <div>
            <dt>Конец</dt>
            <dd>{run.finished_at ? formatDateTime(run.finished_at) : '—'}</dd>
          </div>
        </dl>

        {canWrite ? (
          <RunActions
            key={run.id + ':' + JSON.stringify(run.limits)}
            run={run}
            busy={busy}
            onRestart={handleRestart}
            onBudgetChange={handleBudget}
          />
        ) : (
          <p className="task-readonly" data-testid="task-run-readonly-notice">
            Перезапустить прогон и изменить бюджет могут owner, admin и member.
          </p>
        )}

        <RunAttempts attempts={attempts} />
      </div>
    </Card>
  );
}

interface RunActionsProps {
  run: WorkflowRun;
  busy: boolean;
  onRestart: () => Promise<void>;
  onBudgetChange: (limits: WorkflowLimits) => Promise<void>;
}

/**
 * Действия участника с правом `workflow.write`: перезапуск и смена бюджета.
 *
 * Бюджет меняется четырьмя полями лимитов прогона; пустое поле снимает лимит.
 */
function RunActions({ run, busy, onRestart, onBudgetChange }: RunActionsProps) {
  // Перезапуск возможен только у остановленного прогона: активный прогон
  // backend не перезапускает (D12).
  const restartable = run.status === 'failed' || run.status === 'cancelled';
  // Лимит может не быть задан: пустое поле в форме снимает его.
  const [cost, setCost] = useState(limitText(run.limits.cost_usd));
  const [tokens, setTokens] = useState(limitText(run.limits.tokens));
  const [iterations, setIterations] = useState(limitText(run.limits.max_iterations));
  const [rework, setRework] = useState(limitText(run.limits.max_rework));

  const submitBudget = async (): Promise<void> => {
    await onBudgetChange({
      cost_usd: readNumber(cost),
      tokens: readNumber(tokens),
      max_iterations: readNumber(iterations),
      max_rework: readNumber(rework),
    });
  };

  return (
    <div className="task-run__actions">
      {restartable ? (
        <div className="bd-row">
          <Button
            variant="secondary"
            loading={busy}
            data-testid="task-run-restart"
            onClick={() => void onRestart()}
          >
            Перезапустить прогон
          </Button>
        </div>
      ) : null}

      <fieldset className="task-run__budget">
        <legend className="bd-field__label">Бюджет прогона</legend>
        <div className="task-run__budget-fields">
          <BudgetField
            id="task-run-budget-cost"
            label="Бюджет, $"
            value={cost}
            onChange={setCost}
          />
          <BudgetField
            id="task-run-budget-tokens"
            label="Токены"
            value={tokens}
            onChange={setTokens}
          />
          <BudgetField
            id="task-run-budget-iterations"
            label="Итерации"
            value={iterations}
            onChange={setIterations}
          />
          <BudgetField
            id="task-run-budget-rework"
            label="Доработки"
            value={rework}
            onChange={setRework}
          />
        </div>
        <div className="bd-row">
          <Button
            variant="primary"
            loading={busy}
            data-testid="task-run-budget-save"
            onClick={() => void submitBudget()}
          >
            Сохранить бюджет
          </Button>
        </div>
      </fieldset>
    </div>
  );
}

interface BudgetFieldProps {
  id: string;
  label: string;
  value: string;
  onChange: (value: string) => void;
}

/** Поле лимита бюджета: число, пустое значение снимает лимит. */
function BudgetField({ id, label, value, onChange }: BudgetFieldProps) {
  return (
    <div className="bd-field">
      <label className="bd-field__label" htmlFor={id}>
        {label}
      </label>
      <input
        id={id}
        className="bd-field__control"
        type="number"
        min="0"
        step="any"
        value={value}
        onChange={(event) => onChange(event.target.value)}
      />
    </div>
  );
}

/** Попытки нод прогона: нода, номер попытки, статус и исход. */
function RunAttempts({ attempts }: { attempts: WorkflowAttempt[] }) {
  if (attempts.length === 0) {
    return (
      <p className="task-empty" data-testid="task-run-attempts-empty">
        Попыток нод ещё не было.
      </p>
    );
  }

  return (
    <section className="task-run__attempts">
      <h3 className="task-run__attempts-title">Попытки нод</h3>
      <ul className="task-run__attempt-list" data-testid="task-run-attempts">
        {attempts.map((attempt) => (
          <li
            key={attempt.id}
            className="task-run__attempt"
            data-testid="task-run-attempt"
            data-node-key={attempt.node_key}
            data-status={attempt.status}
            data-outcome={attempt.outcome ?? ''}
          >
            <div className="task-run__attempt-head">
              <span className="bd-mono">{attempt.node_key}</span>
              <Badge variant={ATTEMPT_VARIANTS[attempt.status]}>
                {WORKFLOW_ATTEMPT_STATUS_LABELS[attempt.status]}
              </Badge>
              {attempt.outcome ? (
                <Badge>{WORKFLOW_ATTEMPT_OUTCOME_LABELS[attempt.outcome]}</Badge>
              ) : null}
              <Badge>{WORKFLOW_NODE_TYPE_LABELS[attempt.node_type]}</Badge>
            </div>
            <dl className="task-run__attempt-facts">
              <div>
                <dt>Попытка</dt>
                <dd>{attempt.attempt_number}</dd>
              </div>
              {attempt.role_key ? (
                <div>
                  <dt>Роль</dt>
                  <dd>{attempt.role_key}</dd>
                </div>
              ) : null}
              <div>
                <dt>Начало</dt>
                <dd>{attempt.started_at ? formatDateTime(attempt.started_at) : '—'}</dd>
              </div>
              <div>
                <dt>Конец</dt>
                <dd>{attempt.finished_at ? formatDateTime(attempt.finished_at) : '—'}</dd>
              </div>
              {attempt.error_code ? (
                <div>
                  <dt>Код ошибки</dt>
                  <dd className="bd-mono" data-testid="task-run-attempt-error">
                    {attempt.error_code}
                  </dd>
                </div>
              ) : null}
            </dl>
          </li>
        ))}
      </ul>
    </section>
  );
}

/** Сумма расхода: точная строка приходит с сервера, поэтому переводится в число. */
function formatCost(value: number | string): string {
  const amount = typeof value === 'string' ? Number(value) : value;
  if (!Number.isFinite(amount)) {
    return '—';
  }
  return amount.toFixed(2);
}

/** Текст лимита для поля формы: незаданный лимит — пустое поле. */
function limitText(value: number | null | undefined): string {
  return value === null || value === undefined ? '' : String(value);
}

/** Число из поля бюджета: пустое значение снимает лимит (null). */
function readNumber(value: string): number | null {
  const trimmed = value.trim();
  if (trimmed === '') {
    return null;
  }
  const parsed = Number(trimmed);
  return Number.isFinite(parsed) ? parsed : null;
}

/** Текст ошибки действия: ответ API уже приходит готовым сообщением. */
function errorText(cause: unknown): string {
  if (cause instanceof Error) {
    return cause.message;
  }
  return 'Неизвестная ошибка';
}
