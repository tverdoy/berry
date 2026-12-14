import { useCallback, useEffect, useState } from 'react';
import { useParams } from 'react-router-dom';

import { errorMessage } from '../../api/client';
import {
  createProjectTask,
  listProjectPlaybooks,
  listProjectTasks,
  type PlaybookSummary,
} from '../../api/office';
import type { TaskSummary } from '../../api/types';
import { TASK_STATUSES, TASK_STATUS_LABELS } from '../../api/types';
import { formatRelative, plural } from '../../app/format';
import { canReadTasks, canWriteTasks } from '../../app/permissions';
import { useSession } from '../../app/session/session-context';
import { useProject } from '../../app/use-project';
import { useResource } from '../../app/use-resource';
import { useWorkspaceRole } from '../../app/use-workspace-role';
import {
  Alert,
  Badge,
  Button,
  Dialog,
  EmptyState,
  ErrorState,
  Glyph,
  Skeleton,
  StatusGlyph,
  SurfaceHeader,
} from '../../design/components';
import { statusTone } from '../../design/status';
import { useSurfaceStream } from '../use-surface-stream';
import { TaskCard } from './TaskCard';
import { groupByStatus, isWaitingForHuman } from './board-model';
import './board.css';

/**
 * Живая поверхность доски проекта: задачи по статусам, подписка на единый SSE-поток
 * и модальная форма создания задачи с выбором шаблона плейбука (D13, 9.6).
 */
export function BoardSurface() {
  const { workspaceId = '', projectId = '' } = useParams<{
    workspaceId: string;
    projectId: string;
  }>();
  const { status: sessionStatus } = useSession();
  const role = useWorkspaceRole(workspaceId);
  const canRead = canReadTasks(role);
  const canCreate = canWriteTasks(role);
  const sessionReady = sessionStatus !== 'loading';
  const project = useProject(workspaceId, projectId);

  const tasks = useResource<TaskSummary[]>(
    () => (canRead ? listProjectTasks(projectId) : Promise.resolve<TaskSummary[]>([])),
    [projectId, canRead],
  );

  // Живое обновление доски по событиям единого потока workspace.
  const reloadTasks = tasks.reload;
  const handleStreamEvent = useCallback(
    (event: { type: string }) => {
      if (
        event.type.startsWith('task.') ||
        event.type.startsWith('workflow.') ||
        event.type.startsWith('question.') ||
        event.type.startsWith('approval.')
      ) {
        void reloadTasks();
      }
    },
    [reloadTasks],
  );
  useSurfaceStream({
    workspaceId: canRead ? workspaceId : '',
    projectId,
    onEvent: handleStreamEvent,
    onGap: () => void reloadTasks(),
  });

  // Модальное создание задачи с выбором плейбука.
  const [createOpen, setCreateOpen] = useState(false);
  const [title, setTitle] = useState('');
  const [description, setDescription] = useState('');
  const [playbookId, setPlaybookId] = useState('');
  const [playbooks, setPlaybooks] = useState<PlaybookSummary[]>([]);
  const [submitting, setSubmitting] = useState(false);
  const [createError, setCreateError] = useState<string | null>(null);

  useEffect(() => {
    if (!createOpen || !projectId) return;
    let active = true;
    listProjectPlaybooks(projectId)
      .then((items) => {
        if (!active) return;
        setPlaybooks(items);
        const def = items.find((item) => item.is_default);
        setPlaybookId((current) => current || def?.id || '');
      })
      .catch(() => {
        if (active) setPlaybooks([]);
      });
    return () => {
      active = false;
    };
  }, [createOpen, projectId]);

  const handleCreateTask = async () => {
    const trimmed = title.trim();
    if (!trimmed) {
      setCreateError('Укажите название задачи.');
      return;
    }
    setSubmitting(true);
    setCreateError(null);
    try {
      await createProjectTask(projectId, {
        title: trimmed,
        description: description.trim(),
        playbook_id: playbookId || null,
      });
      setTitle('');
      setDescription('');
      setPlaybookId('');
      setCreateOpen(false);
      await tasks.reload();
    } catch (cause) {
      setCreateError(errorMessage(cause));
    } finally {
      setSubmitting(false);
    }
  };

  const allTasks = tasks.data ?? [];
  const columns = groupByStatus(allTasks);
  const waitingCount = allTasks.filter(isWaitingForHuman).length;
  const latest = allTasks.reduce<string | null>(
    (current, task) => (current === null || task.updated_at > current ? task.updated_at : current),
    null,
  );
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
            {canCreate ? (
              <Button
                variant="primary"
                size="sm"
                data-testid="board-create-task"
                onClick={() => {
                  setCreateError(null);
                  setCreateOpen(true);
                }}
              >
                <Glyph name="plus" size="sm" />
                Создать задачу
              </Button>
            ) : null}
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
            description="Создайте первую задачу кнопкой выше или опишите её ассистенту слева — он заведёт задачу и подберёт плейбук."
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

      <Dialog
        open={createOpen}
        onClose={() => setCreateOpen(false)}
        title="Новая задача"
        description="Задача появится на доске; при выборе плейбука план воркфлоу прикрепится автоматически."
        testId="board-create-task-dialog"
        footer={
          <>
            <Button variant="ghost" size="sm" onClick={() => setCreateOpen(false)}>
              Отмена
            </Button>
            <Button
              variant="primary"
              size="sm"
              loading={submitting}
              data-testid="board-create-task-submit"
              onClick={() => void handleCreateTask()}
            >
              Создать
            </Button>
          </>
        }
      >
        <div className="bd-stack">
          {createError ? (
            <Alert variant="error" title="Не удалось создать задачу" role="alert">
              {createError}
            </Alert>
          ) : null}
          <div className="bd-field">
            <label className="bd-field__label" htmlFor="board-task-title">
              Название
            </label>
            <input
              id="board-task-title"
              type="text"
              className="bd-field__control"
              data-testid="board-create-task-title"
              placeholder="Например: Добавить экспорт отчёта в CSV"
              value={title}
              onChange={(event) => setTitle(event.target.value)}
            />
          </div>
          <div className="bd-field">
            <label className="bd-field__label" htmlFor="board-task-description">
              Описание
            </label>
            <textarea
              id="board-task-description"
              className="bd-field__control"
              rows={3}
              data-testid="board-create-task-description"
              placeholder="Контекст, критерии приёмки и ограничения"
              value={description}
              onChange={(event) => setDescription(event.target.value)}
            />
          </div>
          <div className="bd-field">
            <label className="bd-field__label" htmlFor="board-task-playbook">
              Плейбук воркфлоу
            </label>
            <select
              id="board-task-playbook"
              className="bd-field__control"
              data-testid="board-create-task-playbook"
              value={playbookId}
              onChange={(event) => setPlaybookId(event.target.value)}
            >
              <option value="">Без плейбука (ручной запуск)</option>
              {playbooks.map((pb) => (
                <option key={pb.id} value={pb.id}>
                  {pb.name} ({pb.key})
                </option>
              ))}
            </select>
          </div>
        </div>
      </Dialog>
    </div>
  );
}

/** Распределение задач по статусам: полоса из сегментов разной плотности дизера. */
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
