import { useParams } from 'react-router-dom';

import { listProjectTasks } from '../../api/office';
import type { TaskSummary } from '../../api/types';
import { TASK_STATUSES, TASK_STATUS_LABELS } from '../../api/types';
import { canReadTasks } from '../../app/permissions';
import { useSession } from '../../app/session/session-context';
import { useResource } from '../../app/use-resource';
import { useWorkspaceRole } from '../../app/use-workspace-role';
import { formatRelative, plural } from '../../app/format';
import { useProject } from '../../app/use-project';
import {
  Alert,
  Badge,
  Button,
  EmptyState,
  ErrorState,
  Glyph,
  Skeleton,
  StatusGlyph,
  SurfaceHeader,
} from '../../design/components';
import { statusTone } from '../../design/status';
import { TaskCard } from './TaskCard';
import { groupByStatus, isWaitingForHuman } from './board-model';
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
  const project = useProject(workspaceId, projectId);

  const tasks = useResource<TaskSummary[]>(
    () => (canRead ? listProjectTasks(projectId) : Promise.resolve<TaskSummary[]>([])),
    [projectId, canRead],
  );

  const allTasks = tasks.data ?? [];
  const columns = groupByStatus(allTasks);
  const waitingCount = allTasks.filter(isWaitingForHuman).length;
  const latest = allTasks.reduce<string | null>(
    (current, task) => (current === null || task.updated_at > current ? task.updated_at : current),
    null,
  );
  // Скелетон — только при первой загрузке: обновление не прячет показанную доску.
  const firstLoad = canRead && tasks.loading && tasks.data === null && !tasks.error;

  return (
    <div className="page board-page" data-testid="board-surface">
      <SurfaceHeader
        eyebrow={
          <>
            <Glyph name="board" size="sm" />
            <span>Проект</span>
            <span className="bd-surface-header__context">{project?.name ?? '…'}</span>
          </>
        }
        title="Доска задач"
        meta={
          canRead && tasks.data ? (
            <>
              <span>{plural(allTasks.length, 'задача', 'задачи', 'задач')}</span>
              {waitingCount > 0 ? (
                <span className="board-page__waiting">
                  <Glyph name="waiting" size="sm" />
                  {plural(waitingCount, 'ждёт', 'ждут', 'ждут')} человека
                </span>
              ) : null}
              {latest ? <span>обновлено {formatRelative(latest)}</span> : null}
            </>
          ) : (
            'Задачи проекта по статусам: текущая роль, состояние активного шага и ожидание человека.'
          )
        }
        actions={
          <>
            {role ? <Badge variant="accent">{role}</Badge> : null}
            {canRead ? (
              <Button
                variant="secondary"
                size="sm"
                loading={tasks.loading && tasks.data !== null}
                onClick={() => void tasks.reload()}
              >
                Обновить
              </Button>
            ) : null}
          </>
        }
      />

      {sessionReady && !canRead ? (
        <div data-testid="board-forbidden">
          <Alert variant="warning" title="Недостаточно прав" role="alert">
            Чтение доски доступно участникам workspace. Запросы к задачам отклоняются сервером.
          </Alert>
        </div>
      ) : null}

      {tasks.error ? (
        <div data-testid="board-error">
          <ErrorState title="Не удалось загрузить задачи" onRetry={() => void tasks.reload()}>
            {tasks.error}
          </ErrorState>
        </div>
      ) : null}

      {firstLoad ? (
        <Skeleton variant="columns" count={3} testId="board-loading" label="Загрузка задач…" />
      ) : null}

      {canRead && !tasks.loading && !tasks.error && columns.length === 0 ? (
        <div data-testid="board-empty">
          <EmptyState
            glyph="board"
            title="Задач пока нет"
            description="Они появятся на доске, как только их создаст ассистент или участник проекта. Опишите задачу ассистенту слева — он заведёт её и раздаст ролям."
          />
        </div>
      ) : null}

      {allTasks.length > 0 ? <StatusDistribution tasks={allTasks} /> : null}

      {columns.length > 0 ? (
        <div className="board" data-testid="board-columns">
          {columns.map((column) => (
            <section
              key={column.status}
              className={`board__column board__column--${statusTone(column.status)}`}
              data-testid={`board-column-${column.status}`}
            >
              <header className="board__column-header">
                <StatusGlyph status={column.status} />
                <h2 className="board__column-title">{TASK_STATUS_LABELS[column.status]}</h2>
                <span className="board__column-count">{column.items.length}</span>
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

/**
 * Распределение задач по статусам: полоса из сегментов разной плотности дизера.
 * Вид статуса читается по узору и подписи, а не только по цвету.
 */
function StatusDistribution({ tasks }: { tasks: readonly TaskSummary[] }) {
  const counts = TASK_STATUSES.map((status) => ({
    status,
    count: tasks.filter((task) => task.status === status).length,
  })).filter((item) => item.count > 0);
  return (
    <div className="board-dist" data-testid="board-distribution">
      <div className="board-dist__bar" aria-hidden="true">
        {counts.map((item) => (
          <span
            key={item.status}
            className={`board-dist__segment board-dist__segment--${item.status}`}
            style={{ flexGrow: item.count }}
          />
        ))}
      </div>
      <ul className="board-dist__legend">
        {counts.map((item) => (
          <li key={item.status} className="board-dist__item">
            <span className="board-dist__swatch" aria-hidden="true">
              <span className={`board-dist__segment board-dist__segment--${item.status}`} />
            </span>
            <span>{TASK_STATUS_LABELS[item.status]}</span>
            <span className="board-dist__count">{item.count}</span>
          </li>
        ))}
      </ul>
    </div>
  );
}
