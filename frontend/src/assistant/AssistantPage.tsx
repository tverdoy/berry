import { useCallback, useEffect, useMemo, useState } from 'react';
import { useParams } from 'react-router-dom';

import { errorMessage } from '../api/client';
import type { AgentSession, AgentSessionTotals, SandboxRun } from '../api/types';
import { formatCost, formatDateTime, formatTokens } from '../app/format';
import {
  canAnswerQuestions,
  canDecideApprovals,
  canReadAgentSessions,
  canWriteAgentSessions,
} from '../app/permissions';
import { useWorkspaceRole } from '../app/use-workspace-role';
import { Alert, Badge, Button } from '../design/components';
import { Composer } from './Composer';
import { MessageThread } from './MessageThread';
import { createSession, fetchSessions } from './api';
import { useAgentChat } from './use-agent-chat';
import type { StreamStatus } from './stream-client';

const CONNECTION_LABELS: Record<StreamStatus, string> = {
  idle: 'Поток не запущен',
  connecting: 'Подключение к потоку…',
  live: 'Поток активен',
  recovering: 'Восстановление соединения…',
  stopped: 'Поток остановлен',
};

/** Чат агента в проекте: список сессий, переписка, поток ответа и расход. */
export function AssistantPage() {
  const params = useParams<{ workspaceId: string; projectId: string }>();
  const workspaceId = params.workspaceId ?? '';
  const projectId = params.projectId ?? '';
  const role = useWorkspaceRole(workspaceId);
  const canRead = canReadAgentSessions(role);
  const canWrite = canWriteAgentSessions(role);
  // Решение по подтверждению доступно owner и admin (D13).
  const canDecide = canDecideApprovals(role);
  // Ответ на вопрос роли: owner, admin и member (D12).
  const canAnswer = canAnswerQuestions(role);

  const [sessions, setSessions] = useState<AgentSession[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [sessionsError, setSessionsError] = useState<string | null>(null);
  const [creating, setCreating] = useState(false);

  const chat = useAgentChat({ workspaceId, projectId, sessionId: selectedId });

  const loadSessions = useCallback(async (): Promise<void> => {
    if (!workspaceId || !projectId) {
      return;
    }
    try {
      let items = await fetchSessions(workspaceId, projectId);
      if (items.length === 0 && canWrite) {
        // Основной сессии проекта ещё нет: панель создаёт её сама (D14).
        items = [await createSession(workspaceId, projectId)];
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
      setSessionsError(errorMessage(cause));
    }
  }, [workspaceId, projectId, canWrite]);

  useEffect(() => {
    void loadSessions();
  }, [loadSessions]);

  const handleCreate = async (): Promise<void> => {
    setCreating(true);
    try {
      const session = await createSession(workspaceId, projectId);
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
  const isTurnActive = chat.activeTurn !== null;
  const ready = selected !== null && chat.loaded;
  const showStream =
    chat.streaming !== null &&
    chat.activeTurn !== null &&
    chat.streaming.turnId === chat.activeTurn.id;

  return (
    <div className="page assistant-page">
      <header className="page__header">
        <div className="page__title-row">
          <h1>Ассистент проекта</h1>
          {role ? <Badge variant="accent">{role}</Badge> : null}
        </div>
        <p className="page__subtitle">
          Основная сессия проекта: переписка, вопросы, приёмка и ссылки на поверхности.
        </p>
      </header>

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

      <div className="assistant">
        <aside className="assistant-sessions" aria-label="Сессии агента">
          <div className="assistant-sessions__header">
            <h2 className="assistant-sessions__title">Сессии</h2>
            {canWrite ? (
              <Button
                variant="secondary"
                size="sm"
                loading={creating}
                data-testid="create-session"
                onClick={() => void handleCreate()}
              >
                Новая сессия
              </Button>
            ) : null}
          </div>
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
                    onClick={() => setSelectedId(session.id)}
                  >
                    <span className="assistant-sessions__name">{session.title}</span>
                    <span className="assistant-sessions__date">
                      {formatDateTime(session.created_at)}
                    </span>
                  </button>
                </li>
              ))}
            </ul>
          )}
        </aside>

        <section className="assistant-chat" aria-label="Переписка с агентом">
          <header className="assistant-chat__header">
            <div className="assistant-chat__heading">
              <h2 className="assistant-chat__title">{selected?.title ?? 'Сессия не выбрана'}</h2>
              <span className="assistant-chat__status" data-testid="connection-status">
                {CONNECTION_LABELS[chat.connection]}
              </span>
            </div>
            {chat.totals ? <SessionTotals totals={chat.totals} /> : null}
            {chat.sandbox ? <SandboxSummary sandbox={chat.sandbox} /> : null}
          </header>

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
              Режим только чтения: отправка сообщений и отмена хода недоступны.
            </p>
          )}
        </section>
      </div>
    </div>
  );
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
      <span>Вход {formatTokens(totals.input_tokens)} ток.</span>
      <span>Выход {formatTokens(totals.output_tokens)} ток.</span>
      {costs.map(([currency]) => (
        <span key={currency}>{formatCostEntry([currency, totals.costs[currency] ?? 0])}</span>
      ))}
    </div>
  );
}

/** Песочница последнего хода: статус, ветка и рабочая копия. */
function SandboxSummary({ sandbox }: { sandbox: SandboxRun }) {
  return (
    <div className="assistant-totals" data-testid="sandbox-summary" data-status={sandbox.status}>
      <span className="assistant-totals__label">Песочница</span>
      <span>статус: {sandbox.status}</span>
      {sandbox.branch ? <span>ветка: {sandbox.branch}</span> : null}
      {sandbox.workspace_path ? <span>рабочая копия: {sandbox.workspace_path}</span> : null}
    </div>
  );
}

/** Стоимость по валюте: формат или исходная сумма, если цена не задана. */
function formatCostEntry(entry: [string, number]): string {
  const [currency, amount] = entry;
  return formatCost(amount, currency) ?? `${amount} ${currency}`;
}
