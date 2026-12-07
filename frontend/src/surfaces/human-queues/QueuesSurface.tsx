import { useCallback, useMemo, useState } from 'react';
import { useLocation, useNavigate, useParams } from 'react-router-dom';

import type { SurfaceStreamEvent } from '../../api/types';
import {
  canAnswerQuestions,
  canDecideApprovals,
  canReadApprovals,
  canReadQuestions,
} from '../../app/permissions';
import { useWorkspaceRole } from '../../app/use-workspace-role';
import { Badge, Button, CheckboxField, Tabs } from '../../design/components';
import type { TabItem } from '../../design/components';
import { SurfaceEmpty, SurfaceError, SurfaceForbidden, SurfaceLoading } from '../surface-state';
import { useSurfaceStream } from '../use-surface-stream';
import { ApprovalQueueCard } from './ApprovalQueueCard';
import { QuestionQueueCard } from './QuestionQueueCard';
import { answerQueueQuestion, decideQueueApproval } from './api';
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
  const role = useWorkspaceRole(workspaceId);

  const readQuestions = canReadQuestions(role);
  const readApprovals = canReadApprovals(role);
  const answerQuestions = canAnswerQuestions(role);
  const decideApprovals = canDecideApprovals(role);

  // Активная очередь задаётся маршрутом реестра поверхностей.
  const activeQueue = location.pathname.endsWith('/approvals') ? 'approvals' : 'questions';

  const [onlyProject, setOnlyProject] = useState(false);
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

  const questions = queues.queues?.questions ?? [];
  const approvals = queues.queues?.approvals ?? [];

  const questionsPanel =
    questions.length === 0 && !queues.loading ? (
      <SurfaceEmpty title="Ожидающих вопросов нет">
        Вопросы ролей появятся здесь сразу, как только их задаст роль.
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

  const approvalsPanel =
    approvals.length === 0 && !queues.loading ? (
      <SurfaceEmpty title="Ожидающих подтверждений нет">
        Запросы подтверждения появятся здесь сразу, как только их создаст роль.
      </SurfaceEmpty>
    ) : (
      <ul className="hq-list" data-testid="queue-approvals-list">
        {approvals.map((approval) => (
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
    );

  const activeReadable = activeQueue === 'approvals' ? readApprovals : readQuestions;

  const tabs: TabItem[] = [];
  if (readQuestions) {
    tabs.push({
      id: 'questions',
      label: counts ? `Вопросы (${counts.questions})` : 'Вопросы',
      panel: questionsPanel,
    });
  }
  if (readApprovals) {
    tabs.push({
      id: 'approvals',
      label: counts ? `Подтверждения (${counts.approvals})` : 'Подтверждения',
      panel: approvalsPanel,
    });
  }

  return (
    <div className="page" data-testid="queues-surface" data-queue={activeQueue}>
      <header className="page__header">
        <div className="page__title-row">
          <h1>Очереди человека</h1>
          <div className="bd-row bd-row--tight">
            {counts ? (
              <span data-testid="queue-questions-count">
                <Badge variant="accent">вопросов: {counts.questions}</Badge>
              </span>
            ) : null}
            {counts ? (
              <span data-testid="queue-approvals-count">
                <Badge variant="accent">подтверждений: {counts.approvals}</Badge>
              </span>
            ) : null}
            <Button
              variant="ghost"
              size="sm"
              loading={queues.loading}
              data-testid="queue-reload"
              onClick={() => void queues.reload()}
            >
              Обновить
            </Button>
          </div>
        </div>
        <p className="page__subtitle">
          Ожидания человека по всему workspace: вопросы ролей и запросы подтверждения.
        </p>
      </header>

      <div className="hq-controls">
        <CheckboxField
          id="queue-only-project"
          label="Только текущий проект"
          checked={onlyProject}
          onChange={setOnlyProject}
        />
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

      {queues.loading && !queues.queues ? <SurfaceLoading label="Загрузка очередей…" /> : null}

      {queues.forbidden ? (
        <SurfaceForbidden title="Нет доступа к очередям" permission="question.read">
          Чтение очередей в этой роли недоступно.
        </SurfaceForbidden>
      ) : activeReadable ? (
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
      )}
    </div>
  );
}
