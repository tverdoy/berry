import { useCallback, useMemo, useState } from 'react';
import { useParams } from 'react-router-dom';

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
import { Alert, Badge, Button, Card } from '../../design/components';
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

  if (card.notFound) {
    return (
      <div className="page" data-testid="task-surface">
        <header className="page__header">
          <div className="page__title-row">
            <h1>Задача</h1>
          </div>
        </header>
        <Alert variant="warning" title="Задача не найдена" role="alert">
          <span data-testid="task-not-found">
            Задача не найдена или принадлежит другому проекту.
          </span>
        </Alert>
      </div>
    );
  }

  if (card.loading && !data) {
    return (
      <div className="page" data-testid="task-surface">
        <p className="page__subtitle" data-testid="task-loading">
          Загрузка карточки задачи…
        </p>
      </div>
    );
  }

  if (!data) {
    return (
      <div className="page" data-testid="task-surface">
        <Alert variant="error" title="Карточка задачи недоступна" role="alert">
          {card.error ?? 'Не удалось загрузить карточку задачи.'}
        </Alert>
        <div className="bd-row">
          <Button variant="primary" onClick={() => void card.reload()}>
            Повторить
          </Button>
        </div>
      </div>
    );
  }

  const task = data.task;
  const isFinal = TASK_FINAL_STATUSES.includes(task.status);
  const acceptances = data.approvals.filter((approval) => approval.kind === 'task_acceptance');
  const planVersions = data.approvals.filter((approval) => approval.kind === 'plan_change');

  return (
    <div className="page" data-testid="task-surface">
      <header className="page__header">
        <div className="page__title-row">
          <h1>{task.title}</h1>
          <div className="bd-row">
            <span data-testid="task-status" data-status={task.status}>
              <Badge variant={TASK_STATUS_VARIANTS[task.status]}>
                {TASK_STATUS_LABELS[task.status]}
              </Badge>
            </span>
            {task.current_role ? (
              <span data-testid="task-current-role">
                <Badge variant="accent">{roleLabel(task.current_role)}</Badge>
              </span>
            ) : null}
            {role ? <Badge>{role}</Badge> : null}
          </div>
        </div>
        {task.description ? <p className="page__subtitle">{task.description}</p> : null}
      </header>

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

      <div className="task-stack">
        {canWrite && !isFinal ? (
          <Card title="Действия" description="Отмена задачи переводит шаг и ожидания в отмену.">
            {cancelError ? (
              <Alert variant="error" title="Задача не отменена" role="alert">
                {cancelError}
              </Alert>
            ) : null}
            <div className="bd-row">
              <Button
                variant="danger"
                loading={cancelling}
                data-testid="task-cancel"
                onClick={() => void handleCancel()}
              >
                Отменить задачу
              </Button>
            </div>
          </Card>
        ) : null}

        {isFinal ? (
          <Alert variant="info" title="Задача в итоговом статусе">
            <span data-testid="task-final-notice">
              Новые действия недоступны: задача в статусе «{TASK_STATUS_LABELS[task.status]}».
            </span>
          </Alert>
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

        <TaskQuestionCard
          questions={data.questions}
          canAnswer={canAnswer}
          onAnswer={handleAnswer}
        />

        <TaskAcceptanceCard approvals={acceptances} canDecide={canDecide} onDecide={handleDecide} />

        <TaskPlanVersionCard
          approvals={planVersions}
          canDecide={canDecide}
          onDecide={handleDecide}
        />

        {canReadArtifactList ? (
          <TaskArtifactsCard artifacts={artifacts} />
        ) : (
          <Alert variant="warning" title="Артефакты недоступны" role="alert">
            В этой роли артефакты задачи недоступны.
          </Alert>
        )}

        <TaskCommentsCard comments={data.comments} canComment={canWrite} onSubmit={handleComment} />
      </div>
    </div>
  );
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
