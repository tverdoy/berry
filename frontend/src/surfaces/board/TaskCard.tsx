import { Link } from 'react-router-dom';

import type { TaskSummary } from '../../api/types';
import { STEP_STATUS_LABELS } from '../../api/types';
import { formatRelative } from '../../app/format';
import { Glyph, PixelProgress, StatusGlyph } from '../../design/components';
import type { ProgressCell } from '../../design/components';
import { isWaitingForHuman, officeRoleLabel } from './board-model';

export interface TaskCardProps {
  /** Задача из списка доски. */
  task: TaskSummary;
  /** Адрес поверхности задачи. */
  taskPath: string;
}

/**
 * Карточка задачи на доске: название, текущая роль, состояние активного шага
 * и признак ожидания человека.
 *
 * Карточка целиком ведёт на поверхность задачи: отдельной кнопки не нужно.
 */
export function TaskCard({ task, taskPath }: TaskCardProps) {
  const step = task.active_step;
  const currentRole = officeRoleLabel(task.current_role);
  const stepRole = step ? officeRoleLabel(step.role_key) : null;
  const waiting = isWaitingForHuman(task);

  return (
    <li
      className={`board__item${waiting ? ' board__item--waiting' : ''}`}
      data-testid="task-card"
      data-status={task.status}
    >
      <Link className="board__card" to={taskPath} data-testid={`task-card-${task.id}`}>
        <span className="board__card-top">
          <span className="board__card-id">#{task.id.slice(0, 6)}</span>
          {waiting ? (
            <span className="board__card-flag" data-testid="task-card-waiting">
              <Glyph name="waiting" size="sm" />
              ждёт человека
            </span>
          ) : null}
        </span>

        <span className="board__card-title">{task.title}</span>

        <span className="board__card-row">
          <Glyph name={currentRole ? 'agent' : 'idle'} size="sm" className="board__card-glyph" />
          {currentRole ? (
            <span className="board__card-role">Роль: {currentRole}</span>
          ) : (
            <span className="board__card-note">Роль не назначена</span>
          )}
        </span>

        {step ? (
          <span className="board__card-row board__card-step">
            <StatusGlyph status={step.status} />
            <span className="board__card-step-text">
              Шаг {step.seq}: {stepRole} · {STEP_STATUS_LABELS[step.status]}
            </span>
          </span>
        ) : (
          <span className="board__card-row board__card-note">
            <Glyph name="dot" size="sm" className="board__card-glyph" />
            Активного шага нет
          </span>
        )}

        <span className="board__card-foot">
          {step ? <PixelProgress cells={stepCells(task)} label="Шаги задачи" /> : <span />}
          <span className="board__card-time">{formatRelative(task.updated_at)}</span>
        </span>
      </Link>
    </li>
  );
}

/** Ячейки прогресса: пройденные шаги и текущий шаг в его состоянии. */
function stepCells(task: TaskSummary): ProgressCell[] {
  const step = task.active_step;
  if (!step) return [];
  const count = Math.min(Math.max(step.seq, 1), 12);
  const current: ProgressCell =
    task.status === 'done' || step.status === 'succeeded'
      ? 'done'
      : step.status === 'waiting_human'
        ? 'waiting'
        : step.status === 'failed'
          ? 'failed'
          : step.status === 'running'
            ? 'active'
            : 'pending';
  return [...Array.from({ length: count - 1 }, () => 'done' as const), current];
}
