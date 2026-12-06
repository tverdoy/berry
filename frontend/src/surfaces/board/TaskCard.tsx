import { Link } from 'react-router-dom';

import type { TaskSummary } from '../../api/types';
import { STEP_STATUS_LABELS } from '../../api/types';
import { Badge } from '../../design/components';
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
    <li className="board__item" data-testid="task-card">
      <Link className="board__card" to={taskPath} data-testid={`task-card-${task.id}`}>
        <span className="board__card-title">{task.title}</span>

        <span className="board__card-row">
          {currentRole ? (
            <Badge variant="accent">Роль: {currentRole}</Badge>
          ) : (
            <span className="board__card-note">Роль не назначена</span>
          )}
        </span>

        {step ? (
          <span className="board__card-row">
            <Badge>
              Шаг {step.seq}: {stepRole} · {STEP_STATUS_LABELS[step.status]}
            </Badge>
          </span>
        ) : (
          <span className="board__card-note">Активного шага нет</span>
        )}

        {waiting ? (
          <span className="board__card-row" data-testid="task-card-waiting">
            <Badge variant="warning">Ожидает человека</Badge>
          </span>
        ) : null}
      </Link>
    </li>
  );
}
