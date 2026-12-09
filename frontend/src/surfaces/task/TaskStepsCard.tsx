import type { Handoff, TaskStep } from '../../api/types';
import { STEP_STATUS_LABELS } from '../../api/types';
import { formatDateTime } from '../../app/format';
import { Badge, Card, Glyph } from '../../design/components';
import { statusGlyph, statusTone } from '../../design/status';
import { STEP_SOURCE_LABELS, STEP_STATUS_VARIANTS, roleLabel } from './labels';

export interface TaskStepsCardProps {
  steps: TaskStep[];
  handoffs: Handoff[];
}

/**
 * Шаги задачи по порядку и передачи между ролями.
 *
 * Шаг показывает роль, статус, источник, время и код ошибки; входной payload
 * шага — это payload handoff предыдущей роли, он показывается как есть (D7).
 */
export function TaskStepsCard({ steps, handoffs }: TaskStepsCardProps) {
  const ordered = [...steps].sort((left, right) => left.seq - right.seq);
  const handoffByStep = new Map<string, Handoff>();
  for (const handoff of handoffs) {
    handoffByStep.set(handoff.to_step_id, handoff);
  }

  return (
    <Card title="Шаги" description="Шаги задачи по порядку и передачи между ролями.">
      {ordered.length === 0 ? (
        <p className="task-empty" data-testid="task-steps-empty">
          <Glyph name="idle" size="sm" />
          Шагов пока нет. Первый шаг появится, когда роль возьмёт задачу.
        </p>
      ) : (
        <ol className="task-steps">
          {ordered.map((step) => {
            const handoff = handoffByStep.get(step.id);
            return (
              <li
                key={step.id}
                className={`task-step task-step--${statusTone(step.status)}`}
                data-testid="task-step"
              >
                <span className="task-step__node" aria-hidden="true">
                  <Glyph name={statusGlyph(step.status)} size="sm" />
                </span>
                {handoff ? (
                  <p className="task-step__handoff" data-testid="task-handoff">
                    <Glyph name="arrow" size="sm" />
                    Передача: {roleLabel(handoff.from_role)} → {roleLabel(handoff.to_role)}
                  </p>
                ) : null}

                <div className="task-step__head">
                  <span className="task-step__seq bd-mono">Шаг {step.seq}</span>
                  <span className="task-step__role">{roleLabel(step.role_key)}</span>
                  <Badge variant={STEP_STATUS_VARIANTS[step.status]}>
                    {STEP_STATUS_LABELS[step.status]}
                  </Badge>
                </div>

                <dl className="task-step__facts">
                  <div>
                    <dt>Источник</dt>
                    <dd>{STEP_SOURCE_LABELS[step.source]}</dd>
                  </div>
                  <div>
                    <dt>Начало</dt>
                    <dd>{step.started_at ? formatDateTime(step.started_at) : '—'}</dd>
                  </div>
                  <div>
                    <dt>Конец</dt>
                    <dd>{step.finished_at ? formatDateTime(step.finished_at) : '—'}</dd>
                  </div>
                  {step.error_code ? (
                    <div>
                      <dt>Код ошибки</dt>
                      <dd className="bd-mono" data-testid="task-step-error">
                        {step.error_code}
                      </dd>
                    </div>
                  ) : null}
                </dl>

                {step.input_payload && Object.keys(step.input_payload).length > 0 ? (
                  <details className="task-step__payload">
                    <summary>Входной payload</summary>
                    <pre className="task-payload bd-mono" data-testid="task-step-payload">
                      {JSON.stringify(step.input_payload, null, 2)}
                    </pre>
                  </details>
                ) : null}
              </li>
            );
          })}
        </ol>
      )}
    </Card>
  );
}
