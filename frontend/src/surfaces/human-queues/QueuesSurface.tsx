import { useCallback, useMemo, useState } from 'react';
import { useLocation, useNavigate, useParams } from 'react-router-dom';

import type { ApprovalKind, SurfaceStreamEvent } from '../../api/types';
import {
  canAnswerQuestions,
  canDecideApprovals,
  canReadApprovals,
  canReadQuestions,
} from '../../app/permissions';
import { useSession } from '../../app/session/session-context';
import { useProject } from '../../app/use-project';
import { useWorkspaceRole } from '../../app/use-workspace-role';
import {
  Badge,
  Button,
  CheckboxField,
  Glyph,
  StatusGlyph,
  SurfaceHeader,
  Tabs,
} from '../../design/components';
import type { TabItem } from '../../design/components';
import { SurfaceEmpty, SurfaceError, SurfaceForbidden, SurfaceLoading } from '../surface-state';
import { useSurfaceStream } from '../use-surface-stream';
import { ApprovalQueueCard } from './ApprovalQueueCard';
import { QuestionQueueCard } from './QuestionQueueCard';
import { answerQueueQuestion, decideQueueApproval } from './api';
import { APPROVAL_KIND_FILTERS, STREAM_STATUS_LABELS } from './labels';
import { QUEUE_EVENT_TYPES } from './queue-events';
import { useQueues } from './use-queues';
import './queues.css';

/**
 * Очереди человека: ожидающие вопросы и подтверждения workspace (D7).
 *
 * Обе очереди открываются в правой панели оболочки проекта и показывают ожидания
 * всего workspace. Действие человека уходит в API и подтверждается сервером, а
 * список и счётчики обновляются по потоку событий — без перезагрузки страницы.
 */
export function QueuesSurface() {
  const { workspaceId = '', projectId = '' } = useParams<{
    workspaceId: string;
    projectId: string;
  }>();
  const location = useLocation();
  const navigate = useNavigate();
  const { workspaces } = useSession();
  const role = useWorkspaceRole(workspaceId);
  const project = useProject(workspaceId, projectId);

  const readQuestions = canReadQuestions(role);
  const readApprovals = canReadApprovals(role);
  const answerQuestions = canAnswerQuestions(role);
  const decideApprovals = canDecideApprovals(role);

  // Активная очередь задаётся маршрутом реестра поверхностей.
  const activeQueue = location.pathname.endsWith('/approvals') ? 'approvals' : 'questions';

  const [onlyProject, setOnlyProject] = useState(false);
  const [approvalKind, setApprovalKind] = useState<ApprovalKind | 'all'>('all');
  const [reloading, setReloading] = useState(false);

  const query = useMemo(
    () => ({ project_id: onlyProject ? projectId : undefined }),
    [onlyProject, projectId],
  );

  const queues = useQueues(workspaceId, query, readQuestions || readApprovals);
  const counts = queues.queues?.counts ?? null;

  const handleEvent = useCallback(
    (event: SurfaceStreamEvent) => {
      if (QUEUE_EVENT_TYPES.has(event.type)) {
        queues.applyEvent(event);
      }
    },
    [queues],
  );

  const stream = useSurfaceStream({
    workspaceId,
    onEvent: handleEvent,
    onGap: () => void queues.reload(),
  });

  const handleAnswer = useCallback(
    async (questionId: string, answer: string): Promise<void> => {
      await answerQueueQuestion(questionId, answer);
      queues.removeQuestion(questionId);
      void queues.reload();
    },
    [queues],
  );

  const handleDecide = useCallback(
    async (approvalId: string, decision: 'approve' | 'deny', comment: string): Promise<void> => {
      await decideQueueApproval(approvalId, decision, comment);
      queues.removeApproval(approvalId);
      void queues.reload();
    },
    [queues],
  );

  const questionsPath = `/workspaces/${workspaceId}/projects/${projectId}/queues/questions`;
  const approvalsPath = `/workspaces/${workspaceId}/projects/${projectId}/queues/approvals`;

  const workspaceName = workspaces.find((item) => item.workspace_id === workspaceId)?.name ?? null;
  const headerContext = onlyProject
    ? (project?.name ?? workspaceName ?? 'Проект')
    : workspaceName && project?.name
      ? `${workspaceName} · ${project.name}`
      : (workspaceName ?? project?.name ?? 'Workspace');

  const questions = queues.queues?.questions ?? [];
  const approvals = useMemo(() => queues.queues?.approvals ?? [], [queues.queues]);
  const visibleApprovals = useMemo(
    () =>
      approvalKind === 'all'
        ? approvals
        : approvals.filter((approval) => approval.kind === approvalKind),
    [approvals, approvalKind],
  );

  const handleManualReload = useCallback(async (): Promise<void> => {
    setReloading(true);
    try {
      await queues.reload();
    } finally {
      setReloading(false);
    }
  }, [queues]);

  const totalPending = counts ? counts.questions + counts.approvals : 0;
  const firstLoad = queues.loading && !queues.queues && !queues.error && !queues.forbidden;

  const questionsPanel =
    questions.length === 0 ? (
      <SurfaceEmpty glyph="check" title="Ожидающих вопросов нет">
        Вопросы ролей появятся здесь сразу по потоку событий, как только агенту понадобится ответ.
      </SurfaceEmpty>
    ) : (
      <ul className="hq-list" data-testid="queue-questions-list">
        {questions.map((question) => (
          <QuestionQueueCard
            key={question.id}
            question={question}
            workspaceId={workspaceId}
            fallbackProjectId={projectId}
            canAnswer={answerQuestions}
            onAnswer={handleAnswer}
          />
        ))}
      </ul>
    );

  const approvalsPanel = (
    <div className="hq-approvals">
      <div className="hq-kind-filter" role="group" aria-label="Вид подтверждения">
        {APPROVAL_KIND_FILTERS.map((filter) => {
          const active = approvalKind === filter.value;
          const kindCount =
            filter.value === 'all'
              ? (counts?.approvals ?? approvals.length)
              : (counts?.approvals_by_kind[filter.value] ??
                approvals.filter((item) => item.kind === filter.value).length);
          return (
            <button
              key={filter.value}
              type="button"
              className={`hq-segment${active ? ' hq-segment--active' : ''}`}
              aria-pressed={active}
              data-testid={`queue-kind-${filter.value}`}
              onClick={() => setApprovalKind(filter.value)}
            >
              <span>{filter.label}</span>
              <span className="hq-segment__count bd-num">{kindCount}</span>
            </button>
          );
        })}
      </div>

      {visibleApprovals.length === 0 ? (
        approvalKind === 'all' ? (
          <SurfaceEmpty glyph="check" title="Ожидающих подтверждений нет">
            Запросы подтверждения появятся здесь сразу по потоку событий, как только их создаст
            роль.
          </SurfaceEmpty>
        ) : (
          <SurfaceEmpty
            glyph="check"
            title="Подтверждений этого вида нет"
            action={
              <Button variant="secondary" size="sm" onClick={() => setApprovalKind('all')}>
                Показать все виды
              </Button>
            }
          >
            В очереди нет ожидающих запросов выбранного вида.
          </SurfaceEmpty>
        )
      ) : (
        <ul className="hq-list" data-testid="queue-approvals-list">
          {visibleApprovals.map((approval) => (
            <ApprovalQueueCard
              key={approval.id}
              approval={approval}
              workspaceId={workspaceId}
              fallbackProjectId={projectId}
              canDecide={decideApprovals}
              onDecide={handleDecide}
            />
          ))}
        </ul>
      )}
    </div>
  );

  const activeReadable = activeQueue === 'approvals' ? readApprovals : readQuestions;

  const tabs: TabItem[] = [];
  if (readQuestions) {
    tabs.push({
      id: 'questions',
      label: (
        <span className="hq-tab-label">
          <Glyph name="question" size="sm" />
          <span>Вопросы</span>
          {counts ? (
            <span
              className={`hq-tab-count bd-num${
                counts.questions > 0 ? ' hq-tab-count--waiting' : ''
              }`}
            >
              {counts.questions}
            </span>
          ) : null}
        </span>
      ),
      panel: questionsPanel,
    });
  }
  if (readApprovals) {
    tabs.push({
      id: 'approvals',
      label: (
        <span className="hq-tab-label">
          <Glyph name="approval" size="sm" />
          <span>Подтверждения</span>
          {counts ? (
            <span
              className={`hq-tab-count bd-num${
                counts.approvals > 0 ? ' hq-tab-count--waiting' : ''
              }`}
            >
              {counts.approvals}
            </span>
          ) : null}
        </span>
      ),
      panel: approvalsPanel,
    });
  }

  return (
    <div className="page hq-page" data-testid="queues-surface" data-queue={activeQueue}>
      <SurfaceHeader
        eyebrow={
          <>
            <Glyph name="queue" size="sm" />
            <span>Очереди</span>
            <span className="bd-surface-header__context">{headerContext}</span>
          </>
        }
        title="Очереди человека"
        meta={
          <>
            {counts ? (
              <span className="hq-meta-item" data-testid="queue-questions-count">
                <Badge
                  variant={counts.questions > 0 ? 'warning' : 'neutral'}
                  glyph={counts.questions > 0 ? 'waiting' : 'question'}
                >
                  вопросов: <span className="bd-num">{counts.questions}</span>
                </Badge>
              </span>
            ) : null}
            {counts ? (
              <span className="hq-meta-item" data-testid="queue-approvals-count">
                <Badge
                  variant={counts.approvals > 0 ? 'warning' : 'neutral'}
                  glyph={counts.approvals > 0 ? 'waiting' : 'approval'}
                >
                  подтверждений: <span className="bd-num">{counts.approvals}</span>
                </Badge>
              </span>
            ) : null}
            <StatusGlyph status={stream.status} label={STREAM_STATUS_LABELS[stream.status]} />
            {counts && totalPending === 0 ? (
              <span className="hq-meta-clear">всё разобрано</span>
            ) : null}
          </>
        }
        actions={
          <Button
            variant="secondary"
            size="sm"
            loading={reloading}
            data-testid="queue-reload"
            onClick={() => void handleManualReload()}
          >
            Обновить
          </Button>
        }
      />

      <div className="hq-controls bd-glass-subtle">
        <CheckboxField
          id="queue-only-project"
          label="Только текущий проект"
          checked={onlyProject}
          onChange={setOnlyProject}
        />
        <span className="hq-controls__scope">
          {onlyProject
            ? `Показаны ожидания проекта «${project?.name ?? 'текущего'}».`
            : 'Показаны ожидания по всему workspace.'}
        </span>
      </div>

      {stream.error ? (
        <div data-testid="queue-stream-error">
          <SurfaceError
            title="Поток событий недоступен"
            message={stream.error}
            onRetry={() => void queues.reload()}
          />
        </div>
      ) : null}

      {queues.error ? (
        <div data-testid="queues-error">
          <SurfaceError
            title="Не удалось загрузить очереди"
            message={queues.error}
            onRetry={() => void queues.reload()}
          />
        </div>
      ) : null}

      {firstLoad ? <SurfaceLoading label="Загрузка очередей…" variant="cards" /> : null}

      {queues.forbidden ? (
        <SurfaceForbidden title="Нет доступа к очередям" permission="question.read">
          Чтение очередей в этой роли недоступно.
        </SurfaceForbidden>
      ) : !firstLoad && !queues.error ? (
        activeReadable ? (
          <Tabs
            items={tabs}
            activeId={activeQueue}
            onChange={(id) => navigate(id === 'approvals' ? approvalsPath : questionsPath)}
            label="Очереди человека"
          />
        ) : (
          <SurfaceForbidden
            title={
              activeQueue === 'approvals'
                ? 'Нет доступа к очереди подтверждений'
                : 'Нет доступа к очереди вопросов'
            }
            permission={activeQueue === 'approvals' ? 'approval.read' : 'question.read'}
          >
            Чтение очереди в этой роли недоступно.
          </SurfaceForbidden>
        )
      ) : null}
    </div>
  );
}
