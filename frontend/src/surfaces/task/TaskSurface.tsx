import { useCallback, useEffect, useMemo, useState } from 'react';
import { Link, useParams } from 'react-router-dom';

import { errorMessage } from '../../api/client';
import {
  addTaskComment,
  answerQuestion,
  cancelTask,
  decideApproval,
  restartTaskWorkflowRun,
  sendTaskSteering,
  updateTaskWorkflowBudget,
} from '../../api/office';
import type { Artifact, TaskCard, WorkflowLimits } from '../../api/types';
import { TASK_FINAL_STATUSES, TASK_STATUS_LABELS } from '../../api/types';
import { formatRelative, plural } from '../../app/format';
import {
  canAnswerQuestions,
  canDecideApprovals,
  canReadArtifacts,
  canReadTasks,
  canReadWorkflow,
  canWriteTasks,
  canWriteWorkflow,
} from '../../app/permissions';
import { useWorkspaceStream } from '../../app/stream/workspace-stream-context';
import { useWorkspaceRole } from '../../app/use-workspace-role';
import {
  Alert,
  Badge,
  Button,
  Card,
  ConfirmDialog,
  EmptyState,
  ErrorState,
  Glyph,
  PixelProgress,
  Skeleton,
  StatusGlyph,
  SurfaceHeader,
  Tabs,
} from '../../design/components';
import type { ProgressCell } from '../../design/components';
import { statusGlyph } from '../../design/status';
import { safeExternalUrl } from '../../domain/url';
import type { SurfaceComponentProps } from '../registry';
import { useSurfaceParams } from '../surface-params';
import { TaskAcceptanceCard } from './TaskAcceptanceCard';
import { TaskArtifactsCard } from './TaskArtifactsCard';
import { TaskCommentsCard } from './TaskCommentsCard';
import { TaskPlanCard } from './TaskPlanCard';
import { TaskPlanVersionCard } from './TaskPlanVersionCard';
import { TaskQuestionCard } from './TaskQuestionCard';
import { TaskRunCard } from './TaskRunCard';
import { TaskStepsCard } from './TaskStepsCard';
import { TASK_STATUS_VARIANTS, roleLabel } from './labels';
import { useTaskArtifacts } from './use-task-artifacts';
import { useTaskCard } from './use-task-card';
import { useTaskStream } from './use-task-stream';
import { useTaskWorkflowPlan, useTaskWorkflowRun } from './use-task-workflow';
import './task.css';

type TaskTab = 'all' | 'workflow' | 'artifacts' | 'comments';

/**
 * Action-first поверхность задачи проекта (D14, 9.6):
 * верхний баннер ожиданий, статус PR/CI, живой поток активного узла (`thinking` + `shell_exec`),
 * отправка `steering`-заметок, вкладки и отмена задачи за `ConfirmDialog`.
 */
export function TaskSurface({ params: routeParams }: SurfaceComponentProps) {
  const params = useParams<{ workspaceId: string; projectId: string; taskId: string }>();
  const surfaceParams = useSurfaceParams();
  const workspaceId = params.workspaceId ?? '';
  const projectId = params.projectId ?? '';
  const taskId = routeParams.taskId ?? surfaceParams.taskId ?? params.taskId ?? '';
  const role = useWorkspaceRole(workspaceId);

  const canRead = canReadTasks(role);
  const canWrite = canWriteTasks(role);
  const canAnswer = canAnswerQuestions(role);
  const canDecide = canDecideApprovals(role);
  const canReadArtifactList = canReadArtifacts(role);
  const canReadWorkflowPlan = canReadWorkflow(role);
  const canWriteWorkflowPlan = canWriteWorkflow(role);

  const card = useTaskCard(taskId);
  const data = card.card;
  const plan = useTaskWorkflowPlan(taskId);
  const run = useTaskWorkflowRun(taskId);

  const [activeTab, setActiveTab] = useState<TaskTab>('all');
  const [cancelError, setCancelError] = useState<string | null>(null);
  const [cancelling, setCancelling] = useState(false);
  const [confirmCancel, setConfirmCancel] = useState(false);

  const [steeringNote, setSteeringNote] = useState('');
  const [steeringBusy, setSteeringBusy] = useState(false);
  const [steeringFeedback, setSteeringFeedback] = useState<string | null>(null);
  const [steeringError, setSteeringError] = useState<string | null>(null);

  const activeSessionId = useMemo(() => findActiveSessionId(data), [data]);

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

  // Общие доменные события workspace (безмодельные узлы human_approval/question,
  // смена статуса задачи, переходы DAG) обновляют карточку даже при отсутствии активной сессии.
  const workspaceStream = useWorkspaceStream();
  useEffect(() => {
    if (!workspaceStream || !taskId) {
      return;
    }
    return workspaceStream.subscribe(
      (event) => {
        const payload = event.payload;
        const matchesTask =
          payload.task_id === taskId ||
          (payload.entity_type === 'task' && payload.entity_id === taskId);
        if (matchesTask) {
          refresh();
        }
      },
      { projectId: projectId || undefined, onGap: refresh },
    );
  }, [workspaceStream, taskId, projectId, refresh]);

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
      setConfirmCancel(false);
      await card.reload();
    } catch (cause) {
      setCancelError(errorMessage(cause));
    } finally {
      setCancelling(false);
    }
  }, [taskId, card]);

  const handleSteeringSubmit = async (event: React.FormEvent) => {
    event.preventDefault();
    const text = steeringNote.trim();
    if (!text || steeringBusy) return;
    setSteeringBusy(true);
    setSteeringError(null);
    setSteeringFeedback(null);
    try {
      await sendTaskSteering(taskId, text);
      setSteeringNote('');
      setSteeringFeedback('Указание передано активному узлу.');
    } catch (cause) {
      setSteeringError(errorMessage(cause));
    } finally {
      setSteeringBusy(false);
    }
  };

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

  const prInfo = extractPrSummary(artifacts);
  const safePrUrl = safeExternalUrl(prInfo?.url);
  const showLiveStream =
    Boolean(activeSessionId) || stream.liveThinking.length > 0 || stream.liveShellOutput.length > 0;
  const canSendSteering =
    canWrite && !isFinal && (Boolean(activeSessionId) || run.data?.run.status === 'running');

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
            {prInfo ? (
              <span data-testid="task-pr-status">
                <Badge
                  variant={
                    prInfo.ciStatus === 'passed' || prInfo.ciStatus === 'success'
                      ? 'success'
                      : prInfo.ciStatus === 'failed' || prInfo.ciStatus === 'failure'
                        ? 'danger'
                        : 'accent'
                  }
                  glyph="branch"
                >
                  PR {prInfo.number ? `#${prInfo.number}` : ''}
                  {prInfo.ciStatus ? ` · CI: ${prInfo.ciStatus}` : ''}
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
            {safePrUrl ? (
              <a href={safePrUrl} target="_blank" rel="noreferrer">
                Открыть PR
              </a>
            ) : null}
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
            <div className="task-attention" role="status" data-testid="task-waitings-banner">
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

          {showLiveStream ? (
            <Card
              title="Поток активного узла"
              description="Живые рассуждения агента (thinking) и консольный вывод shell_exec."
              data-testid="task-live-stream"
            >
              {stream.liveThinking ? (
                <div className="task-live__block">
                  <div className="task-live__label">Рассуждение</div>
                  <pre className="task-live__pre" data-testid="task-live-thinking">
                    {stream.liveThinking}
                  </pre>
                </div>
              ) : null}
              {stream.liveShellOutput ? (
                <div className="task-live__block">
                  <div className="task-live__label">Вывод shell_exec</div>
                  <pre className="task-live__pre" data-testid="task-live-shell">
                    {stream.liveShellOutput}
                  </pre>
                </div>
              ) : null}
              {!stream.liveThinking && !stream.liveShellOutput ? (
                <p className="task-inspector__hint">Ожидание вывода от активного узла…</p>
              ) : null}
            </Card>
          ) : null}

          {canSendSteering ? (
            <Card
              title="Направить активный узел (Steering)"
              description="Короткая подсказка доставляется агенту на ближайшей итерации без остановки прогона."
            >
              <form
                className="task-steering"
                data-testid="task-steering-form"
                onSubmit={(event) => void handleSteeringSubmit(event)}
              >
                <input
                  type="text"
                  className="bd-field__control"
                  data-testid="task-steering-input"
                  placeholder="Например: проверь миграцию на пустой таблице"
                  value={steeringNote}
                  onChange={(event) => setSteeringNote(event.target.value)}
                />
                <Button
                  type="submit"
                  variant="secondary"
                  size="sm"
                  loading={steeringBusy}
                  disabled={!steeringNote.trim()}
                  data-testid="task-steering-submit"
                >
                  Отправить
                </Button>
              </form>
              {steeringFeedback ? (
                <p className="task-steering__ok" data-testid="task-steering-ok">
                  {steeringFeedback}
                </p>
              ) : null}
              {steeringError ? (
                <Alert variant="error" title="Указание не отправлено" role="alert">
                  {steeringError}
                </Alert>
              ) : null}
            </Card>
          ) : null}

          <Tabs
            label="Разделы задачи"
            activeId={activeTab}
            onChange={(id) => setActiveTab(id as TaskTab)}
            items={[
              { id: 'all', label: 'Все' },
              { id: 'workflow', label: `Шаги и план (${data.steps.length})` },
              { id: 'artifacts', label: `Артефакты (${artifacts.length})` },
              { id: 'comments', label: `Комментарии (${data.comments.length})` },
            ]}
          />

          {activeTab === 'all' || activeTab === 'workflow' ? (
            <>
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
            </>
          ) : null}

          {activeTab === 'all' || activeTab === 'artifacts' ? (
            canReadArtifactList ? (
              <TaskArtifactsCard artifacts={artifacts} />
            ) : (
              <Alert variant="warning" title="Артефакты недоступны" role="alert">
                В этой роли артефакты задачи недоступны.
              </Alert>
            )
          ) : null}

          {activeTab === 'all' || activeTab === 'comments' ? (
            <TaskCommentsCard
              comments={data.comments}
              canComment={canWrite}
              onSubmit={handleComment}
            />
          ) : null}
        </div>

        <aside className="task-inspector bd-glass-subtle" aria-label="Сводка задачи">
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
            {prInfo ? (
              <div>
                <dt>CI</dt>
                <dd>{prInfo.ciStatus ?? '—'}</dd>
              </div>
            ) : null}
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

      <ConfirmDialog
        open={confirmCancel}
        onClose={() => setConfirmCancel(false)}
        onConfirm={() => void handleCancel()}
        title="Отменить задачу?"
        description="Активный шаг остановится, вопросы и подтверждения перейдут в отмену. Действие необратимо."
        confirmLabel="Отменить задачу"
        cancelLabel="Оставить"
        variant="danger"
        busy={cancelling}
        testId="task-cancel-dialog"
        confirmTestId="task-cancel-confirm"
      />
    </div>
  );
}

interface PrSummary {
  url: string | null;
  number: number | null;
  ciStatus: string | null;
}

function extractPrSummary(artifacts: readonly Artifact[]): PrSummary | null {
  for (let index = artifacts.length - 1; index >= 0; index -= 1) {
    const item = artifacts[index];
    if (item && item.kind === 'pull_request') {
      const meta = item.metadata ?? {};
      const num = typeof meta['number'] === 'number' ? meta['number'] : null;
      const ci =
        typeof meta['ci_status'] === 'string' && meta['ci_status'].trim()
          ? meta['ci_status'].trim()
          : null;
      const url = (typeof meta['url'] === 'string' ? meta['url'] : null) ?? item.url ?? null;
      return { url, number: num, ciStatus: ci };
    }
  }
  return null;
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

/** Сессия активного шага: null, если активного шага нет или у него ещё нет сессии. */
function findActiveSessionId(card: TaskCard | null): string | null {
  const active = (card?.steps ?? []).filter(
    (step) =>
      step.status === 'running' || step.status === 'waiting_human' || step.status === 'queued',
  );
  const last = active[active.length - 1];
  return last?.session_id ?? null;
}
