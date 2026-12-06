import { useParams } from 'react-router-dom';

import { listProjectTasks } from '../../api/office';
import type { TaskSummary } from '../../api/types';
import { TASK_STATUS_LABELS } from '../../api/types';
import { canReadTasks } from '../../app/permissions';
import { useSession } from '../../app/session/session-context';
import { useResource } from '../../app/use-resource';
import { useWorkspaceRole } from '../../app/use-workspace-role';
import { Alert, Badge, Button } from '../../design/components';
import { TaskCard } from './TaskCard';
import { groupByStatus } from './board-model';
import './board.css';

/**
 * Поверхность доски проекта: задачи по статусам.
 *
 * Данные берутся из списка задач проекта (D13). Колонка доски — статус задачи,
 * карточка показывает название, текущую роль, состояние активного шага и признак
 * ожидания человека. Переход к задаче ведёт на поверхность задачи (D14).
 *
 * Чтение доски доступно участникам workspace; решение о доступе принимает backend,
 * поэтому принудительный вызов вернёт 403, и UI покажет это сообщением об ошибке.
 */
export function BoardSurface() {
  const { workspaceId = '', projectId = '' } = useParams<{
    workspaceId: string;
    projectId: string;
  }>();
  const { status: sessionStatus } = useSession();
  const role = useWorkspaceRole(workspaceId);
  const canRead = canReadTasks(role);
  // Пока сессия грузится, роль участника ещё не определена: доска не запрашивается.
  const sessionReady = sessionStatus !== 'loading';

  const tasks = useResource<TaskSummary[]>(
    () => (canRead ? listProjectTasks(projectId) : Promise.resolve<TaskSummary[]>([])),
    [projectId, canRead],
  );

  const columns = groupByStatus(tasks.data ?? []);

  return (
    <div className="page" data-testid="board-surface">
      <header className="page__header">
        <div className="page__title-row">
          <h1>Доска задач</h1>
          <div className="bd-row">
            {role ? <Badge variant="accent">{role}</Badge> : null}
            {canRead ? (
              <Button
                variant="ghost"
                size="sm"
                loading={tasks.loading}
                onClick={() => void tasks.reload()}
              >
                Обновить
              </Button>
            ) : null}
          </div>
        </div>
        <p className="page__subtitle">
          Задачи проекта по статусам: текущая роль, состояние активного шага и признак ожидания
          человека.
        </p>
      </header>

      {sessionReady && !canRead ? (
        <div data-testid="board-forbidden">
          <Alert variant="warning" title="Недостаточно прав" role="alert">
            Чтение доски доступно участникам workspace. Запросы к задачам отклоняются сервером.
          </Alert>
        </div>
      ) : null}

      {tasks.error ? (
        <div data-testid="board-error">
          <Alert variant="error" title="Не удалось загрузить задачи" role="alert">
            {tasks.error}
          </Alert>
        </div>
      ) : null}

      {canRead && tasks.loading && !tasks.error ? (
        <p className="page__subtitle" data-testid="board-loading">
          Загрузка задач…
        </p>
      ) : null}

      {canRead && !tasks.loading && !tasks.error && columns.length === 0 ? (
        <div data-testid="board-empty">
          <Alert variant="info" title="Задач пока нет" role="status">
            В проекте ещё нет задач. Они появятся на доске, как только их создаст ассистент или
            участник проекта.
          </Alert>
        </div>
      ) : null}

      {columns.length > 0 ? (
        <div className="board" data-testid="board-columns">
          {columns.map((column) => (
            <section
              key={column.status}
              className="board__column"
              data-testid={`board-column-${column.status}`}
            >
              <header className="board__column-header">
                <h2 className="board__column-title">{TASK_STATUS_LABELS[column.status]}</h2>
                <Badge>{column.items.length}</Badge>
              </header>
              <ul className="board__items">
                {column.items.map((task) => (
                  <TaskCard
                    key={task.id}
                    task={task}
                    taskPath={`/workspaces/${workspaceId}/projects/${projectId}/tasks/${task.id}`}
                  />
                ))}
              </ul>
            </section>
          ))}
        </div>
      ) : null}
    </div>
  );
}
