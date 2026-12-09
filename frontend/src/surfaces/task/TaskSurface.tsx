import { useCallback, useMemo, useState } from 'react';
import { Link, useParams } from 'react-router-dom';

import { errorMessage } from '../../api/client';
import {
  addTaskComment,
  answerQuestion,
  cancelTask,
  decideApproval,
  restartTaskWorkflowRun,
  updateTaskWorkflowBudget,
} from '../../api/office';
import type { TaskCard, WorkflowLimits } from '../../api/types';
import { TASK_FINAL_STATUSES, TASK_STATUS_LABELS } from '../../api/types';
import {
  canAnswerQuestions,
  canDecideApprovals,
  canReadArtifacts,
  canReadTasks,
  canReadWorkflow,
  canWriteTasks,
  canWriteWorkflow,
} from '../../app/permissions';
import { useWorkspaceRole } from '../../app/use-workspace-role';
import { formatRelative, plural } from '../../app/format';
import {
  Alert,
  Badge,
  Button,
  Dialog,
  EmptyState,
  ErrorState,
  Glyph,
  PixelProgress,
  Skeleton,
  StatusGlyph,
  SurfaceHeader,
} from '../../design/components';
import type { ProgressCell } from '../../design/components';
import { statusGlyph } from '../../design/status';
import { TaskAcceptanceCard } from './TaskAcceptanceCard';
import { TaskArtifactsCard } from './TaskArtifactsCard';
import { TaskCommentsCard } from './TaskCommentsCard';
import { TaskPlanCard } from './TaskPlanCard';
import { TaskPlanVersionCard } from './TaskPlanVersionCard';
import { TaskQuestionCard } from './TaskQuestionCard';
import { TaskRunCard } from './TaskRunCard';
import { TaskStepsCard } from './TaskStepsCard';
import { TASK_STATUS_VARIANTS, roleLabel } from './labels';
import type { SurfaceComponentProps } from '../registry';
import { useTaskArtifacts } from './use-task-artifacts';
import { useTaskCard } from './use-task-card';
import { useTaskStream } from './use-task-stream';
import { useTaskWorkflowPlan, useTaskWorkflowRun } from './use-task-workflow';
import { useSurfaceParams } from '../surface-params';
import './task.css';

/**
 * Поверхность задачи проекта (D14).
 *
 * Карточка показывает статус задачи и текущую роль, шаги с handoff, комментарии,
 * артефакты, ожидающие вопросы и приёмку. Действия участника доступны по
 * правам: комментарий и отмена — по `task.write`, ответ на вопрос — по
 * `question.answer`, решение по приёмке — по `approval.decide`.
 *
 * Состояние шага и карточек обновляется по потоку сессии активного шага:
 * страница не перезагружается.
 */
export function TaskSurface({ params: routeParams }: SurfaceComponentProps) {
  const params = useParams<{ workspaceId: string; projectId: string; taskId: string }>();
  const surfaceParams = useSurfaceParams();
  const workspaceId = params.workspaceId ?? '';
  const projectId = params.projectId ?? '';
  // Идентификатор задачи приходит из реестра поверхностей: под сплат-маршрутом
  // `useParams` отдаёт только workspace и проект. Значение берётся из свойства
  // компонента, а при его отсутствии — из контекста поверхности.
  const taskId = routeParams.taskId ?? surfaceParams.taskId ?? params.taskId ?? '';
  const role = useWorkspaceRole(workspaceId);

  const canRead = canReadTasks(role);
  const canWrite = canWriteTasks(role);
  const canAnswer = canAnswerQuestions(role);
  const canDecide = canDecideApprovals(role);
  const canReadArtifactList = canReadArtifacts(role);
  // Права движка workflow: чтение плана и прогона, запись в прогон (D12, D14).
  const canReadWorkflowPlan = canReadWorkflow(role);
  const canWriteWorkflowPlan = canWriteWorkflow(role);

  const card = useTaskCard(taskId);
  const data = card.card;

  // План и прогон читаются отдельными маршрутами: у задачи их может не быть.
  const plan = useTaskWorkflowPlan(taskId);
  const run = useTaskWorkflowRun(taskId);

  const [cancelError, setCancelError] = useState<string | null>(null);
  const [cancelling, setCancelling] = useState(false);
  const [confirmCancel, setConfirmCancel] = useState(false);

  // Активный шаг: у него своя сессия, по её потоку приходят вопросы и решения.
  const activeSessionId = useMemo(() => findActiveSessionId(data), [data]);

  // Карточка, план и прогон перечитываются вместе: события потока меняют и их.
  // Решение по подтверждению версии приходит событием `approval_resolved`.
  const reloadCard = card.reload;
  const reloadPlan = plan.reload;
  const reloadRun = run.reload;
  const refresh = useCallback(() => {
    void reloadCard();
    void reloadPlan();
    void reloadRun();
  }, [reloadCard, reloadPlan, reloadRun]);

  const stream = useTaskStream({
    workspaceId,
    projectId,
    sessionId: activeSessionId,
    onRefresh: refresh,
  });

  const cardArtifacts = useMemo(() => data?.artifacts ?? [], [data]);
  const artifacts = useTaskArtifacts(taskId, cardArtifacts);

  const handleComment = useCallback(
    async (content: string): Promise<void> => {
      await addTaskComment(taskId, content);
      await card.reload();
    },
    [taskId, card],
  );

  const handleAnswer = useCallback(
    async (questionId: string, answer: string): Promise<void> => {
      await answerQuestion(questionId, answer);
      await card.reload();
    },
    [card],
  );

  const handleDecide = useCallback(
    async (approvalId: string, decision: 'approve' | 'deny', comment: string): Promise<void> => {
      await decideApproval(approvalId, decision, comment);
      await card.reload();
    },
    [card],
  );

  const handleRestart = useCallback(async (): Promise<void> => {
    await restartTaskWorkflowRun(taskId);
    await run.reload();
  }, [taskId, run]);

  const handleBudget = useCallback(
    async (limits: WorkflowLimits): Promise<void> => {
      await updateTaskWorkflowBudget(taskId, limits);
      await run.reload();
    },
    [taskId, run],
  );

  const handleCancel = useCallback(async (): Promise<void> => {
    setCancelling(true);
    try {
      await cancelTask(taskId);
      setCancelError(null);
      await card.reload();
    } catch (cause) {
      setCancelError(errorMessage(cause));
    } finally {
      setCancelling(false);
    }
  }, [taskId, card]);

  if (!taskId) {
    return (
      <div className="page" data-testid="task-surface">
        <Alert variant="warning" title="Задача не указана" role="alert">
          В адресе поверхности нет идентификатора задачи.
        </Alert>
      </div>
    );
  }

  const boardPath = `/workspaces/${params.workspaceId ?? ''}/projects/${params.projectId ?? ''}/board`;

  if (card.notFound) {
    return (
      <div className="page" data-testid="task-surface">
        <SurfaceHeader
          eyebrow={
            <>
              <Glyph name="board" size="sm" />
              <span>Задача</span>
            </>
          }
          title="Задача"
        />
        <EmptyState
          glyph="search"
          title="Задача не найдена"
          description={
            <span data-testid="task-not-found">
              Задача не найдена или принадлежит другому проекту.
            </span>
          }
          action={
            <Link className="bd-button bd-button--secondary bd-button--sm" to={boardPath}>
              Открыть доску
            </Link>
          }
        />
      </div>
    );
  }

  if (card.loading && !data) {
    return (
      <div className="page" data-testid="task-surface">
        <div data-testid="task-loading">
          <Skeleton variant="lines" count={6} label="Загрузка карточки задачи…" />
        </div>
      </div>
    );
  }

  if (!data) {
    return (
      <div className="page" data-testid="task-surface">
        <ErrorState title="Карточка задачи недоступна" onRetry={() => void card.reload()}>
          {card.error ?? 'Не удалось загрузить карточку задачи.'}
        </ErrorState>
      </div>
    );
  }

  const task = data.task;
  const isFinal = TASK_FINAL_STATUSES.includes(task.status);
  const acceptances = data.approvals.filter((approval) => approval.kind === 'task_acceptance');
  const planVersions = data.approvals.filter((approval) => approval.kind === 'plan_change');
  const pendingQuestions = data.questions.filter(
    (question) => question.status === 'pending',
  ).length;
  const pendingApprovals = data.approvals.filter(
    (approval) => approval.status === 'pending',
  ).length;
  const waitingHuman = pendingQuestions + pendingApprovals > 0;
  const workflowPath = `/workspaces/${params.workspaceId ?? ''}/projects/${params.projectId ?? ''}/tasks/${task.id}/workflow`;

  return (
    <div className="page task-surface" data-testid="task-surface">
      <SurfaceHeader
        eyebrow={
          <>
            <Glyph name="board" size="sm" />
            <span>Задача</span>
            <span className="bd-surface-header__context">
              <Link to={boardPath}>Доска</Link> /{' '}
              <span className="bd-mono">#{task.id.slice(0, 8)}</span>
            </span>
          </>
        }
        title={task.title}
        badges={
          <>
            <span data-testid="task-status" data-status={task.status}>
              <Badge variant={TASK_STATUS_VARIANTS[task.status]} glyph={statusGlyph(task.status)}>
                {TASK_STATUS_LABELS[task.status]}
              </Badge>
            </span>
            {task.current_role ? (
              <span data-testid="task-current-role">
                <Badge variant="accent" glyph="agent">
                  {roleLabel(task.current_role)}
                </Badge>
              </span>
            ) : null}
          </>
        }
        meta={
          <>
            <span>создана {formatRelative(task.created_at)}</span>
            <span>обновлена {formatRelative(task.updated_at)}</span>
            {role ? <span>вы: {role}</span> : null}
          </>
        }
      />

      {task.description ? <p className="task-brief">{task.description}</p> : null}

      {!canRead ? (
        <Alert variant="warning" title="Нет доступа к задаче" role="alert">
          В этой роли задачи проекта недоступны.
        </Alert>
      ) : null}

      {card.error ? (
        <Alert variant="error" title="Карточка не обновилась" role="alert">
          {card.error}
        </Alert>
      ) : null}

      {stream.error ? (
        <Alert variant="warning" title="Поток шага недоступен" role="alert">
          {stream.error}
        </Alert>
      ) : null}

      <div className="task-layout">
        <div className="task-stack">
          {waitingHuman ? (
            <div className="task-attention" role="status">
              <Glyph name="waiting" size="sm" />
              <span>
                Задача ждёт вас:{' '}
                {[
                  pendingQuestions > 0
                    ? plural(pendingQuestions, 'вопрос', 'вопроса', 'вопросов')
                    : null,
                  pendingApprovals > 0
                    ? plural(pendingApprovals, 'подтверждение', 'подтверждения', 'подтверждений')
                    : null,
                ]
                  .filter(Boolean)
                  .join(' и ')}
              </span>
            </div>
          ) : null}

          {data.questions.length > 0 ? (
            <TaskQuestionCard
              questions={data.questions}
              canAnswer={canAnswer}
              onAnswer={handleAnswer}
            />
          ) : null}

          {acceptances.length > 0 ? (
            <TaskAcceptanceCard
              approvals={acceptances}
              canDecide={canDecide}
              onDecide={handleDecide}
            />
          ) : null}

          {planVersions.length > 0 ? (
            <TaskPlanVersionCard
              approvals={planVersions}
              canDecide={canDecide}
              onDecide={handleDecide}
            />
          ) : null}

          <TaskStepsCard steps={data.steps} handoffs={data.handoffs} />

          {canReadWorkflowPlan ? (
            <>
              <TaskPlanCard
                plan={plan.data}
                loading={plan.loading}
                error={plan.error}
                notFound={plan.notFound}
              />
              <TaskRunCard
                run={run.data?.run ?? null}
                attempts={run.data?.attempts ?? []}
                loading={run.loading}
                error={run.error}
                notFound={run.notFound}
                canWrite={canWriteWorkflowPlan}
                onRestart={handleRestart}
                onBudgetChange={handleBudget}
              />
            </>
          ) : (
            <Alert variant="warning" title="План недоступен" role="alert">
              В этой роли план и прогон задачи недоступны.
            </Alert>
          )}

          {canReadArtifactList ? (
            <TaskArtifactsCard artifacts={artifacts} />
          ) : (
            <Alert variant="warning" title="Артефакты недоступны" role="alert">
              В этой роли артефакты задачи недоступны.
            </Alert>
          )}

          <TaskCommentsCard
            comments={data.comments}
            canComment={canWrite}
            onSubmit={handleComment}
          />
        </div>

        <aside className="task-inspector" aria-label="Сводка задачи">
          <section className="task-inspector__block">
            <h2 className="task-inspector__label">Статус</h2>
            <StatusGlyph status={task.status} label={TASK_STATUS_LABELS[task.status]} size="md" />
            {data.steps.length > 0 ? (
              <PixelProgress cells={stepProgress(data.steps)} label="Шаги задачи" />
            ) : null}
          </section>

          <dl className="task-inspector__facts">
            <div>
              <dt>Роль</dt>
              <dd>{task.current_role ? roleLabel(task.current_role) : '—'}</dd>
            </div>
            <div>
              <dt>Шагов</dt>
              <dd className="bd-num">{data.steps.length}</dd>
            </div>
            <div>
              <dt>Вопросов</dt>
              <dd className="bd-num">{data.questions.length}</dd>
            </div>
            <div>
              <dt>Артефактов</dt>
              <dd className="bd-num">{data.artifacts.length}</dd>
            </div>
            <div>
              <dt>Комментариев</dt>
              <dd className="bd-num">{data.comments.length}</dd>
            </div>
          </dl>

          {canReadWorkflowPlan ? (
            <Link className="task-inspector__link" to={workflowPath}>
              <Glyph name="graph" size="sm" />
              Граф воркфлоу
              <Glyph name="arrow" size="sm" />
            </Link>
          ) : null}

          {canWrite && !isFinal ? (
            <section className="task-inspector__block task-inspector__danger">
              <h2 className="task-inspector__label">Действия</h2>
              <p className="task-inspector__hint">
                Отмена задачи переводит шаг и ожидания в отмену.
              </p>
              {cancelError ? (
                <Alert variant="error" title="Задача не отменена" role="alert">
                  {cancelError}
                </Alert>
              ) : null}
              <Button
                variant="danger"
                size="sm"
                fullWidth
                loading={cancelling}
                data-testid="task-cancel"
                onClick={() => setConfirmCancel(true)}
              >
                Отменить задачу
              </Button>
            </section>
          ) : null}

          {isFinal ? (
            <Alert variant="info" title="Задача в итоговом статусе">
              <span data-testid="task-final-notice">
                Новые действия недоступны: задача в статусе «{TASK_STATUS_LABELS[task.status]}».
              </span>
            </Alert>
          ) : null}
        </aside>
      </div>

      <Dialog
        open={confirmCancel}
        onClose={() => setConfirmCancel(false)}
        title="Отменить задачу?"
        description="Активный шаг остановится, вопросы и подтверждения перейдут в отмену. Действие необратимо."
        testId="task-cancel-dialog"
        footer={
          <>
            <Button variant="ghost" size="sm" onClick={() => setConfirmCancel(false)}>
              Оставить
            </Button>
            <Button
              variant="danger"
              size="sm"
              data-testid="task-cancel-confirm"
              loading={cancelling}
              onClick={() => {
                setConfirmCancel(false);
                void handleCancel();
              }}
            >
              Отменить задачу
            </Button>
          </>
        }
      />
    </div>
  );
}

/** Ячейки прогресса по шагам задачи. */
function stepProgress(steps: TaskCard['steps']): ProgressCell[] {
  return steps.slice(-16).map((step) => {
    switch (step.status) {
      case 'succeeded':
        return 'done';
      case 'running':
        return 'active';
      case 'waiting_human':
        return 'waiting';
      case 'failed':
        return 'failed';
      default:
        return 'pending';
    }
  });
}

/**
 * Сессия активного шага: у задачи он не больше одного (D3).
 *
 * null, если активного шага нет или у него ещё нет сессии.
 */
function findActiveSessionId(card: TaskCard | null): string | null {
  const active = (card?.steps ?? []).filter(
    (step) =>
      step.status === 'running' || step.status === 'waiting_human' || step.status === 'queued',
  );
  const last = active[active.length - 1];
  return last?.session_id ?? null;
}
