import { useEffect, useMemo, useState } from 'react';
import { Link, useParams } from 'react-router-dom';

import { errorMessage } from '../api/client';
import type { AgentSession, AgentSessionTotals, AssistantMode, SandboxRun } from '../api/types';
import { formatCost, formatDateTime, formatRelative, formatTokens } from '../app/format';
import {
  canAnswerQuestions,
  canDecideApprovals,
  canReadAgentSessions,
  canWriteAgentSessions,
} from '../app/permissions';
import { useWorkspaceRole } from '../app/use-workspace-role';
import { Alert, Badge, Button, Glyph } from '../design/components';
import { Composer } from './Composer';
import { MessageThread } from './MessageThread';
import { createSession, fetchSessions, updateSessionMode } from './api';
import { useAgentChat } from './use-agent-chat';
import type { StreamStatus } from './stream-client';

const CONNECTION_LABELS: Record<StreamStatus, string> = {
  idle: 'Поток не запущен',
  connecting: 'Подключение…',
  live: 'В сети',
  recovering: 'Восстановление…',
  stopped: 'Остановлен',
};

const MODE_LABELS: Record<AssistantMode, string> = {
  coordinator: 'Координатор',
  pair: 'Pair',
};

/**
 * Дедупликация автосоздания стартовой сессии при React StrictMode:
 * двойной mount-unmount-remount разделяет один промис создания вместо двух POST.
 */
const inFlightAutoCreate = new Map<string, Promise<AgentSession>>();

function getOrCreateInitialSession(workspaceId: string, projectId: string): Promise<AgentSession> {
  const key = `${workspaceId}:${projectId}`;
  const existing = inFlightAutoCreate.get(key);
  if (existing) {
    return existing;
  }
  const promise = createSession(workspaceId, projectId).finally(() => {
    inFlightAutoCreate.delete(key);
  });
  inFlightAutoCreate.set(key, promise);
  return promise;
}

/** Чат агента в проекте: компактная шапка, режим Coordinator/Pair, закреплённые ожидания и поток. */
export function AssistantPage({ onCollapse }: { onCollapse?: () => void } = {}) {
  const params = useParams<{ workspaceId: string; projectId: string }>();
  const workspaceId = params.workspaceId ?? '';
  const projectId = params.projectId ?? '';
  const role = useWorkspaceRole(workspaceId);
  const canRead = canReadAgentSessions(role);
  const canWrite = canWriteAgentSessions(role);
  const canDecide = canDecideApprovals(role);
  const canAnswer = canAnswerQuestions(role);

  const [sessions, setSessions] = useState<AgentSession[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [sessionsError, setSessionsError] = useState<string | null>(null);
  const [creating, setCreating] = useState(false);
  const [switchingMode, setSwitchingMode] = useState(false);

  const chat = useAgentChat({ workspaceId, projectId, sessionId: selectedId });

  useEffect(() => {
    if (!workspaceId || !projectId) {
      return undefined;
    }
    const controller = new AbortController();
    let active = true;

    async function load(): Promise<void> {
      try {
        let items = await fetchSessions(workspaceId, projectId, { signal: controller.signal });
        if (!active || controller.signal.aborted) {
          return;
        }
        if (items.length === 0 && canWrite) {
          const created = await getOrCreateInitialSession(workspaceId, projectId);
          if (!active) {
            return;
          }
          items = [created];
        }
        setSessions(items);
        setSessionsError(null);
        setSelectedId((current) => {
          if (current && items.some((item) => item.id === current)) {
            return current;
          }
          return items[0]?.id ?? null;
        });
      } catch (cause) {
        if (!active || controller.signal.aborted || isAbortError(cause)) {
          return;
        }
        setSessionsError(errorMessage(cause));
      }
    }

    void load();
    return () => {
      active = false;
      controller.abort();
    };
  }, [workspaceId, projectId, canWrite]);

  const handleCreate = async (): Promise<void> => {
    setCreating(true);
    try {
      const currentMode: AssistantMode = selected?.assistant_mode ?? 'coordinator';
      const session = await createSession(workspaceId, projectId, undefined, currentMode);
      setSessions((current) => [session, ...current]);
      setSelectedId(session.id);
      setSessionsError(null);
    } catch (cause) {
      setSessionsError(errorMessage(cause));
    } finally {
      setCreating(false);
    }
  };

  const selected = useMemo(
    () => sessions.find((session) => session.id === selectedId) ?? null,
    [sessions, selectedId],
  );
  const currentMode: AssistantMode = selected?.assistant_mode ?? 'coordinator';

  const handleToggleMode = async (nextMode: AssistantMode): Promise<void> => {
    if (!selected || !canWrite || nextMode === currentMode || switchingMode) {
      return;
    }
    setSwitchingMode(true);
    try {
      const updated = await updateSessionMode(workspaceId, projectId, selected.id, nextMode);
      setSessions((current) => current.map((item) => (item.id === updated.id ? updated : item)));
      setSessionsError(null);
    } catch (cause) {
      setSessionsError(errorMessage(cause));
    } finally {
      setSwitchingMode(false);
    }
  };

  const pendingQuestionsCount = chat.questions.filter((item) => item.status === 'pending').length;
  const pendingApprovalsCount =
    chat.acceptances.filter((item) => item.status === 'pending').length +
    chat.planVersions.filter((item) => item.status === 'pending').length;
  const totalWaitings = pendingQuestionsCount + pendingApprovalsCount;
  const queuesPath =
    workspaceId && projectId
      ? `/workspaces/${workspaceId}/projects/${projectId}/queues/${
          pendingQuestionsCount > 0 ? 'questions' : 'approvals'
        }`
      : null;

  const isTurnActive = chat.activeTurn !== null;
  const ready = selected !== null && chat.loaded;
  const showStream =
    chat.streaming !== null &&
    chat.activeTurn !== null &&
    chat.streaming.turnId === chat.activeTurn.id;

  return (
    <div className="assistant-page">
      <header className="assistant-head assistant-head--compact bd-glass-subtle">
        <div className="assistant-head__row">
          <span className="assistant-head__mark" aria-hidden="true">
            <Glyph name="agent" size="sm" />
          </span>
          <div className="assistant-head__titles">
            <h2 className="assistant-chat__title" title={selected?.title}>
              {selected?.title ?? 'Ассистент проекта'}
            </h2>
          </div>

          {selected && canWrite ? (
            <div
              className="assistant-mode"
              role="group"
              aria-label="Режим ассистента"
              data-testid="assistant-mode-toggle"
              data-mode={currentMode}
            >
              {(['coordinator', 'pair'] as const).map((mode) => (
                <button
                  key={mode}
                  type="button"
                  className={`assistant-mode__btn${
                    currentMode === mode ? ' assistant-mode__btn--active' : ''
                  }`}
                  aria-pressed={currentMode === mode}
                  disabled={switchingMode}
                  data-testid={`assistant-mode-${mode}`}
                  onClick={() => void handleToggleMode(mode)}
                >
                  {MODE_LABELS[mode]}
                </button>
              ))}
            </div>
          ) : null}

          <span
            className={`assistant-head__status assistant-head__status--${chat.connection}`}
            data-testid="connection-status"
          >
            <span className="assistant-head__dot" aria-hidden="true" />
            {CONNECTION_LABELS[chat.connection]}
          </span>
          {onCollapse ? (
            <button
              type="button"
              className="assistant-head__icon"
              onClick={onCollapse}
              aria-label="Скрыть ассистента"
              title="Скрыть ассистента"
            >
              <Glyph name="panel" size="sm" />
            </button>
          ) : null}
        </div>

        <div className="assistant-sessions" role="group" aria-label="Сессии агента">
          {sessions.length === 0 ? (
            <p className="assistant-sessions__empty" data-testid="sessions-empty">
              Сессий пока нет
            </p>
          ) : (
            <ul className="assistant-sessions__list">
              {sessions.map((session) => (
                <li key={session.id}>
                  <button
                    type="button"
                    className={`assistant-sessions__item${
                      session.id === selectedId ? ' assistant-sessions__item--active' : ''
                    }`}
                    data-testid="session-item"
                    aria-current={session.id === selectedId ? 'true' : undefined}
                    title={`${session.title} · ${formatDateTime(session.created_at)}`}
                    onClick={() => setSelectedId(session.id)}
                  >
                    <span className="assistant-sessions__name">{session.title}</span>
                    <span className="assistant-sessions__date">
                      {formatRelative(session.created_at)}
                    </span>
                  </button>
                </li>
              ))}
            </ul>
          )}
          {canWrite ? (
            <Button
              variant="secondary"
              size="sm"
              className="assistant-sessions__new"
              loading={creating}
              data-testid="create-session"
              aria-label="Новая сессия"
              title="Новая сессия"
              onClick={() => void handleCreate()}
            >
              <Glyph name="plus" size="sm" />
            </Button>
          ) : null}
        </div>

        {chat.totals || chat.sandbox ? (
          <div className="assistant-metrics">
            {chat.totals ? <SessionTotals totals={chat.totals} /> : null}
            {chat.sandbox ? <SandboxSummary sandbox={chat.sandbox} /> : null}
          </div>
        ) : null}
      </header>

      {totalWaitings > 0 ? (
        <div
          className="assistant-waitings bd-glass-accent"
          role="region"
          aria-label="Проектные ожидания"
          data-testid="assistant-waitings-banner"
        >
          <Badge variant="warning" glyph="waiting">
            Ждут решения: {totalWaitings}
          </Badge>
          <span className="assistant-waitings__detail">
            {pendingQuestionsCount > 0 ? `вопросы: ${pendingQuestionsCount}` : null}
            {pendingQuestionsCount > 0 && pendingApprovalsCount > 0 ? ' · ' : null}
            {pendingApprovalsCount > 0 ? `подтверждения: ${pendingApprovalsCount}` : null}
          </span>
          {queuesPath ? (
            <Link className="assistant-waitings__link" to={queuesPath}>
              Открыть очереди
            </Link>
          ) : null}
        </div>
      ) : null}

      <div className="assistant-alerts">
        {sessionsError ? (
          <Alert variant="error" title="Сессии недоступны" role="alert">
            {sessionsError}
          </Alert>
        ) : null}
        {chat.error ? (
          <Alert variant="error" title="Действие не выполнено" role="alert">
            {chat.error}
          </Alert>
        ) : null}
        {chat.toolsError ? (
          <Alert variant="warning" title="Вызовы тулзов недоступны" role="alert">
            {chat.toolsError}
          </Alert>
        ) : null}
        {!canRead ? (
          <Alert variant="warning" title="Нет доступа к сессиям" role="alert">
            В этой роли сессии агента недоступны.
          </Alert>
        ) : null}
      </div>

      <section className="assistant-chat" aria-label="Переписка с агентом">
        <MessageThread
          ready={ready}
          messages={chat.messages}
          streaming={showStream ? chat.streaming : null}
          usageByTurn={chat.usageByTurn}
          outcomes={chat.outcomes}
          toolCalls={chat.toolCalls}
          approvals={chat.approvals}
          subagents={chat.subagents}
          questions={chat.questions}
          acceptances={chat.acceptances}
          planVersions={chat.planVersions}
          surfaceLinks={chat.surfaceLinks}
          canDecide={canDecide}
          canAnswerQuestions={canAnswer}
          submittedDecisions={chat.submittedDecisions}
          busyDecisionId={chat.busyDecisionId}
          submittedAnswers={chat.submittedAnswers}
          busyQuestionId={chat.busyQuestionId}
          submittedAcceptances={chat.submittedAcceptances}
          busyAcceptanceId={chat.busyAcceptanceId}
          submittedPlanVersions={chat.submittedPlanVersions}
          busyPlanVersionId={chat.busyPlanVersionId}
          hasMoreHistory={chat.hasMoreHistory}
          loadingHistory={chat.loadingHistory}
          onLoadOlder={() => void chat.loadOlder()}
          onDecide={chat.decide}
          onAnswer={chat.answer}
          onDecideAcceptance={chat.decideAcceptance}
          onDecidePlanVersion={chat.decidePlanVersion}
          onExpandToolCall={chat.expandToolCall}
        />

        {canWrite ? (
          <Composer
            disabled={isTurnActive || !ready}
            canCancel={isTurnActive}
            onSend={chat.send}
            onCancel={chat.cancel}
          />
        ) : (
          <p className="assistant-chat__readonly" data-testid="read-only-notice">
            <Glyph name="lock" size="sm" />
            Режим только чтения: отправка сообщений и отмена хода недоступны.
          </p>
        )}
      </section>
    </div>
  );
}

/** Проверка отмены запроса. */
function isAbortError(cause: unknown): boolean {
  return cause instanceof DOMException && cause.name === 'AbortError';
}

/** Итоги сессии: суммарные токены и стоимость по валютам. */
function SessionTotals({ totals }: { totals: AgentSessionTotals }) {
  const costs = Object.entries(totals.costs);
  return (
    <div
      className="assistant-totals"
      data-testid="session-totals"
      data-input-tokens={totals.input_tokens}
      data-output-tokens={totals.output_tokens}
      data-cost={costs.length > 0 ? costs.map(formatCostEntry).join(', ') : undefined}
    >
      <span className="assistant-totals__label">Итоги сессии</span>
      <span className="assistant-totals__value">↓ {formatTokens(totals.input_tokens)}</span>
      <span className="assistant-totals__value">↑ {formatTokens(totals.output_tokens)}</span>
      {costs.map(([currency]) => (
        <span key={currency} className="assistant-totals__value">
          {formatCostEntry([currency, totals.costs[currency] ?? 0])}
        </span>
      ))}
    </div>
  );
}

/** Песочница последнего хода: статус, ветка и рабочая копия. */
function SandboxSummary({ sandbox }: { sandbox: SandboxRun }) {
  return (
    <div className="assistant-totals" data-testid="sandbox-summary" data-status={sandbox.status}>
      <span className="assistant-totals__label">Песочница</span>
      <span className="assistant-totals__value">статус: {sandbox.status}</span>
      {sandbox.branch ? (
        <span className="assistant-totals__value" title={sandbox.branch}>
          ветка: {sandbox.branch}
        </span>
      ) : null}
    </div>
  );
}

/** Стоимость по валюте: формат или исходная сумма, если цена не задана. */
function formatCostEntry(entry: [string, number]): string {
  const [currency, amount] = entry;
  return formatCost(amount, currency) ?? `${amount} ${currency}`;
}
