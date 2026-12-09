import { Fragment, useLayoutEffect, useRef } from 'react';

import type { AgentMessage, AgentUsage } from '../api/types';
import { formatCost, formatDateTime, formatTokens } from '../app/format';
import { Glyph, MarkdownView } from '../design/components';
import { AcceptanceCard } from './AcceptanceCard';
import { ApprovalCard } from './ApprovalCard';
import { PlanVersionCard } from './PlanVersionCard';
import { QuestionCard } from './QuestionCard';
import { SubagentBlock } from './SubagentBlock';
import { SurfaceLinkCard } from './SurfaceLinkCard';
import { ToolCallBlock } from './ToolCallBlock';
import type {
  AcceptanceView,
  PlanVersionView,
  QuestionView,
  SurfaceLinkView,
} from './office-views';
import type { TurnOutcome } from './use-agent-chat';
import type { ApprovalView, SubagentView, ToolCallView } from './views';

export interface MessageThreadProps {
  /** Сессия загружена: до этого пустое состояние не показывается. */
  ready: boolean;
  messages: AgentMessage[];
  streaming: { turnId: string; text: string } | null;
  usageByTurn: Map<string, AgentUsage>;
  outcomes: Map<string, TurnOutcome>;
  /** Вызовы тулзов: блоки между сообщениями. */
  toolCalls: ToolCallView[];
  /** Запросы подтверждения: карточки с решением. */
  approvals: ApprovalView[];
  /** Саб-агенты: блоки порождения и итога. */
  subagents: SubagentView[];
  /** Ожидающие вопросы проекта: карточки с ответом (D5). */
  questions: QuestionView[];
  /** Ожидающие приёмки задач проекта: карточки с решением (D6). */
  acceptances: AcceptanceView[];
  /** Ожидающие подтверждения версий плана: карточки с решением (D7). */
  planVersions: PlanVersionView[];
  /** Ссылки на поверхности из событий потока `surface_open` (D14). */
  surfaceLinks: SurfaceLinkView[];
  /** Право решения по подтверждению: owner и admin. */
  canDecide: boolean;
  /** Право ответа на вопрос роли (D12). */
  canAnswerQuestions: boolean;
  /** Ответы, отправленные вручную: ждём события потока. */
  submittedAnswers: Set<string>;
  /** Вопрос, на который сейчас отправляется ответ. */
  busyQuestionId: string | null;
  /** Решения по приёмке, отправленные вручную. */
  submittedAcceptances: Map<string, 'approve' | 'deny'>;
  /** Приёмка, по которой сейчас отправляется решение. */
  busyAcceptanceId: string | null;
  /** Решения по версии плана, отправленные вручную. */
  submittedPlanVersions: Map<string, 'approve' | 'deny'>;
  /** Версия плана, по которой сейчас отправляется решение. */
  busyPlanVersionId: string | null;
  /** Решения, отправленные вручную: ждём события потока. */
  submittedDecisions: Map<string, 'approve' | 'deny'>;
  /** Решение, которое сейчас отправляется. */
  busyDecisionId: string | null;
  hasMoreHistory: boolean;
  loadingHistory: boolean;
  onLoadOlder: () => void;
  onDecide: (approvalId: string, decision: 'approve' | 'deny', comment: string) => Promise<void>;
  /** Ответ на вопрос роли. */
  onAnswer: (questionId: string, answer: string) => Promise<void>;
  /** Решение по приёмке задачи. */
  onDecideAcceptance: (
    approvalId: string,
    decision: 'approve' | 'deny',
    comment: string,
  ) => Promise<void>;
  /** Решение по подтверждению версии плана. */
  onDecidePlanVersion: (
    approvalId: string,
    decision: 'approve' | 'deny',
    comment: string,
  ) => Promise<void>;
  onExpandToolCall: (id: string) => void;
}

const ROLE_LABELS: Record<AgentMessage['role'], string> = {
  user: 'Вы',
  assistant: 'Ассистент',
  summary: 'Сводка истории',
  tool: 'Результат тулза',
};

/**
 * Элемент ленты переписки: сообщение, вызов тулза, подтверждение или саб-агент.
 * Порядок задаётся общим номером сессии: сообщения и вызовы нумеруются вместе.
 */
type ThreadItem =
  | { kind: 'message'; key: string; seq: number; message: AgentMessage }
  | { kind: 'tool'; key: string; seq: number; call: ToolCallView }
  | { kind: 'approval'; key: string; seq: number; approval: ApprovalView }
  | { kind: 'subagent'; key: string; seq: number; subagent: SubagentView }
  | { kind: 'question'; key: string; seq: number; question: QuestionView }
  | { kind: 'acceptance'; key: string; seq: number; acceptance: AcceptanceView }
  | { kind: 'plan-version'; key: string; seq: number; planVersion: PlanVersionView }
  | { kind: 'surface'; key: string; seq: number; link: SurfaceLinkView };

/** Переписка сессии: сообщения по порядку добавления, отметки сжатия и живой вывод. */
export function MessageThread({
  ready,
  messages,
  streaming,
  usageByTurn,
  outcomes,
  toolCalls,
  approvals,
  subagents,
  questions,
  acceptances,
  planVersions,
  surfaceLinks,
  canDecide,
  canAnswerQuestions,
  submittedDecisions,
  busyDecisionId,
  submittedAnswers,
  busyQuestionId,
  submittedAcceptances,
  busyAcceptanceId,
  submittedPlanVersions,
  busyPlanVersionId,
  hasMoreHistory,
  loadingHistory,
  onLoadOlder,
  onDecide,
  onAnswer,
  onDecideAcceptance,
  onDecidePlanVersion,
  onExpandToolCall,
}: MessageThreadProps) {
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const heightRef = useRef(0);
  const restoreRef = useRef(false);
  const atBottomRef = useRef(true);

  // Прокрутка остаётся на месте, когда в начало подгружаются более старые сообщения.
  useLayoutEffect(() => {
    const element = scrollRef.current;
    if (!element) {
      return;
    }
    const previous = heightRef.current;
    heightRef.current = element.scrollHeight;
    if (restoreRef.current) {
      restoreRef.current = false;
      element.scrollTop += element.scrollHeight - previous;
      return;
    }
    if (atBottomRef.current) {
      element.scrollTop = element.scrollHeight;
    }
  }, [
    messages,
    streaming,
    toolCalls,
    approvals,
    subagents,
    questions,
    acceptances,
    planVersions,
    surfaceLinks,
  ]);

  const handleScroll = () => {
    const element = scrollRef.current;
    if (!element) {
      return;
    }
    const distance = element.scrollHeight - element.scrollTop - element.clientHeight;
    atBottomRef.current = distance < 48;
    if (element.scrollTop <= 32 && hasMoreHistory && !loadingHistory) {
      restoreRef.current = true;
      onLoadOlder();
    }
  };

  const isEmpty = ready && messages.length === 0 && !streaming && toolCalls.length === 0;
  const timeline = buildTimeline(
    messages,
    toolCalls,
    approvals,
    subagents,
    questions,
    acceptances,
    planVersions,
    surfaceLinks,
  );

  return (
    <div
      className="assistant-thread"
      ref={scrollRef}
      onScroll={handleScroll}
      role="log"
      aria-label="Сообщения сессии"
      aria-live="polite"
    >
      {loadingHistory ? (
        <p className="assistant-thread__notice" data-testid="history-loading">
          Загружаются более ранние сообщения…
        </p>
      ) : null}
      {hasMoreHistory && !loadingHistory ? (
        <p className="assistant-thread__notice" data-testid="history-hint">
          Прокрутите вверх, чтобы загрузить более ранние сообщения
        </p>
      ) : null}

      {isEmpty ? (
        <div className="assistant-thread__empty" data-testid="empty-thread">
          <span className="assistant-thread__empty-glyph" aria-hidden="true">
            <Glyph name="agent" size="xl" />
          </span>
          <p className="assistant-thread__empty-title">Сессия пуста</p>
          <p className="assistant-thread__empty-text">
            Отправьте первое сообщение — агент ответит в этой сессии.
          </p>
        </div>
      ) : null}

      {timeline.map((item) => {
        if (item.kind === 'tool') {
          return <ToolCallBlock key={item.key} call={item.call} onExpand={onExpandToolCall} />;
        }
        if (item.kind === 'approval') {
          return (
            <ApprovalCard
              key={item.key}
              approval={item.approval}
              canDecide={canDecide}
              submitted={
                item.approval.status === 'pending' && submittedDecisions.has(item.approval.id)
              }
              busy={busyDecisionId === item.approval.id}
              onDecide={(decision, comment) => onDecide(item.approval.id, decision, comment)}
            />
          );
        }
        if (item.kind === 'subagent') {
          return <SubagentBlock key={item.key} subagent={item.subagent} />;
        }
        if (item.kind === 'question') {
          return (
            <QuestionCard
              key={item.key}
              question={item.question}
              canAnswer={canAnswerQuestions}
              submitted={
                item.question.status === 'pending' && submittedAnswers.has(item.question.id)
              }
              busy={busyQuestionId === item.question.id}
              onAnswer={onAnswer}
            />
          );
        }
        if (item.kind === 'acceptance') {
          return (
            <AcceptanceCard
              key={item.key}
              acceptance={item.acceptance}
              canDecide={canDecide}
              submitted={
                item.acceptance.status === 'pending' && submittedAcceptances.has(item.acceptance.id)
              }
              busy={busyAcceptanceId === item.acceptance.id}
              onDecide={onDecideAcceptance}
            />
          );
        }
        if (item.kind === 'plan-version') {
          return (
            <PlanVersionCard
              key={item.key}
              approval={item.planVersion}
              canDecide={canDecide}
              submitted={
                item.planVersion.status === 'pending' &&
                submittedPlanVersions.has(item.planVersion.id)
              }
              busy={busyPlanVersionId === item.planVersion.id}
              onDecide={onDecidePlanVersion}
            />
          );
        }
        if (item.kind === 'surface') {
          return <SurfaceLinkCard key={item.key} link={item.link} />;
        }

        const message = item.message;
        const usage = message.turn_id ? usageByTurn.get(message.turn_id) : undefined;
        const outcome = message.turn_id ? outcomes.get(message.turn_id) : undefined;
        return (
          <Fragment key={item.key}>
            {message.role === 'summary' ? (
              <p className="assistant-thread__compaction" data-testid="compaction-marker">
                История сжата: сообщения до №{message.covers_through_seq ?? 0} заменены сводкой
              </p>
            ) : null}
            <article
              className={'assistant-message assistant-message--' + message.role}
              data-testid="chat-message"
              data-role={message.role}
              data-message-id={message.id}
            >
              <header className="assistant-message__meta">
                <Glyph
                  name={message.role === 'user' ? 'human' : 'agent'}
                  size="sm"
                  className="assistant-message__glyph"
                />
                <span className="assistant-message__role">{ROLE_LABELS[message.role]}</span>
                <span className="assistant-message__time">
                  {formatDateTime(message.created_at)}
                </span>
              </header>
              {message.role === 'assistant' || message.role === 'summary' ? (
                <div className="assistant-message__text" data-testid="message-text">
                  <MarkdownView content={message.content} />
                </div>
              ) : (
                <p className="assistant-message__text" data-testid="message-text">
                  {message.content}
                </p>
              )}
              {usage ? <MessageUsage usage={usage} /> : null}
              {outcome && message.role === 'assistant' ? (
                <p
                  className={'assistant-message__status assistant-message__status--' + outcome.kind}
                  data-testid="message-status"
                >
                  {outcome.kind === 'cancelled'
                    ? 'Отменён участником'
                    : outcome.kind === 'failed'
                      ? 'Отказ хода: ' + (outcome.code ?? 'причина неизвестна')
                      : outcomeSummary(outcome)}
                </p>
              ) : null}
            </article>
          </Fragment>
        );
      })}

      {streaming ? (
        <article
          className="assistant-message assistant-message--assistant assistant-message--streaming"
          data-testid="chat-message-streaming"
        >
          <header className="assistant-message__meta">
            <Glyph name="running" size="sm" className="assistant-message__glyph" />
            <span className="assistant-message__role">{ROLE_LABELS.assistant}</span>
            <span className="assistant-message__time">ответ формируется…</span>
          </header>
          <div className="assistant-message__stream">
            <div className="assistant-message__text" data-testid="stream-text">
              <MarkdownView content={streaming.text} />
            </div>
            <Glyph name="caret" size="sm" className="assistant-message__caret" />
          </div>
        </article>
      ) : null}
    </div>
  );
}

/**
 * Строит ленту переписки: сообщения, вызовы тулзов и связанные с ними карточки.
 *
 * Сообщения и вызовы нумеруются общей последовательностью сессии, поэтому блоки
 * встают между сообщениями на своё место. Карточка подтверждения и блок
 * саб-агента показываются рядом со своим вызовом.
 */
function buildTimeline(
  messages: AgentMessage[],
  toolCalls: ToolCallView[],
  approvals: ApprovalView[],
  subagents: SubagentView[],
  questions: QuestionView[],
  acceptances: AcceptanceView[],
  planVersions: PlanVersionView[],
  surfaceLinks: SurfaceLinkView[],
): ThreadItem[] {
  const items: ThreadItem[] = [];
  const linkedApprovals = new Set<string>();
  const linkedSubagents = new Set<string>();

  for (const message of messages) {
    items.push({
      kind: 'message',
      key: 'message-' + message.id,
      seq: message.seq,
      message,
    });
  }

  for (const call of toolCalls) {
    const seq = call.seq ?? Number.MAX_SAFE_INTEGER;
    items.push({ kind: 'tool', key: 'tool-' + call.id, seq, call });

    for (const approval of approvals) {
      if (approval.tool_call_id === call.id) {
        items.push({
          kind: 'approval',
          key: 'approval-' + approval.id,
          seq,
          approval,
        });
        linkedApprovals.add(approval.id);
      }
    }

    for (const subagent of subagents) {
      if (subagent.tool_call_id === call.id || subagent.id === call.subagent_session_id) {
        items.push({
          kind: 'subagent',
          key: 'subagent-' + subagent.id,
          seq,
          subagent,
        });
        linkedSubagents.add(subagent.id);
      }
    }
  }

  // Подтверждение без известного вызова: карточка остаётся видимой в конце ленты.
  for (const approval of approvals) {
    if (!linkedApprovals.has(approval.id)) {
      items.push({
        kind: 'approval',
        key: 'approval-' + approval.id,
        seq: Number.MAX_SAFE_INTEGER,
        approval,
      });
    }
  }

  for (const subagent of subagents) {
    if (!linkedSubagents.has(subagent.id)) {
      items.push({
        kind: 'subagent',
        key: 'subagent-' + subagent.id,
        seq: Number.MAX_SAFE_INTEGER,
        subagent,
      });
    }
  }

  // Ожидающие вопросы и приёмки проекта ждут человека: они идут после переписки.
  for (const question of questions) {
    items.push({
      kind: 'question',
      key: 'question-' + question.id,
      seq: Number.MAX_SAFE_INTEGER,
      question,
    });
  }

  for (const acceptance of acceptances) {
    items.push({
      kind: 'acceptance',
      key: 'acceptance-' + acceptance.id,
      seq: Number.MAX_SAFE_INTEGER,
      acceptance,
    });
  }

  // Ожидающие подтверждения версий плана ждут человека: они идут после переписки.
  for (const planVersion of planVersions) {
    items.push({
      kind: 'plan-version',
      key: 'plan-version-' + planVersion.id,
      seq: Number.MAX_SAFE_INTEGER,
      planVersion,
    });
  }

  // Ссылки на поверхности привязываются к seq своего хода (turn_id), если ход найден.
  const turnSeq = new Map<string, number>();
  for (const message of messages) {
    if (message.turn_id) {
      const prev = turnSeq.get(message.turn_id);
      if (prev === undefined || message.seq > prev) {
        turnSeq.set(message.turn_id, message.seq);
      }
    }
  }
  for (const call of toolCalls) {
    if (call.turn_id && call.seq !== null) {
      const prev = turnSeq.get(call.turn_id);
      if (prev === undefined || call.seq > prev) {
        turnSeq.set(call.turn_id, call.seq);
      }
    }
  }
  for (const link of surfaceLinks) {
    const seq = (link.turn_id ? turnSeq.get(link.turn_id) : undefined) ?? Number.MAX_SAFE_INTEGER;
    items.push({
      kind: 'surface',
      key: 'surface-' + link.key,
      seq,
      link,
    });
  }

  // Стабильный порядок карточек без номера: вопросы, приёмки, версии плана, ссылки.
  return items
    .map((item, index) => ({ item, index }))
    .sort((left, right) => {
      if (left.item.seq !== right.item.seq) {
        return left.item.seq - right.item.seq;
      }
      return left.index - right.index;
    })
    .map(({ item }) => item);
}

/** Итог успешного хода: число вызовов тулзов и итераций из события потока. */
function outcomeSummary(outcome: TurnOutcome): string {
  const parts: string[] = [];
  if (outcome.toolCalls !== undefined) {
    parts.push('Вызовов тулзов: ' + outcome.toolCalls);
  }
  if (outcome.iterations !== undefined) {
    parts.push('Итераций: ' + outcome.iterations);
  }
  return parts.length > 0 ? parts.join(' · ') : 'Ход завершён';
}

/** Модель, токены и стоимость ответа: без цен показываются только токены. */
function MessageUsage({ usage }: { usage: AgentUsage }) {
  const cost = formatCost(usage.cost, usage.currency);
  return (
    <p
      className="assistant-message__usage"
      data-testid="message-usage"
      data-model={usage.model_identifier}
      data-served-model={usage.served_model_identifier ?? undefined}
      data-input-tokens={usage.input_tokens}
      data-output-tokens={usage.output_tokens}
      data-cost={cost ?? undefined}
    >
      Модель: {modelLabel(usage)} · вход {formatTokens(usage.input_tokens)} ток. · выход{' '}
      {formatTokens(usage.output_tokens)} ток.
      {cost ? ' · стоимость ' + cost : ''}
    </p>
  );
}

/**
 * Модель, которая ответила: шлюз может обслужить не ту модель, что запрошена, поэтому
 * рядом с ней показывается настроенная. Без ответа провайдера — настроенная.
 */
function modelLabel(usage: AgentUsage): string {
  const served = usage.served_model_identifier;
  if (!served || served === usage.model_identifier) {
    return usage.model_identifier;
  }
  return served + ' (настроена: ' + usage.model_identifier + ')';
}
