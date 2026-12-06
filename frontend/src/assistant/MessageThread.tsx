import { Fragment, useLayoutEffect, useRef } from 'react';

import type { AgentMessage, AgentUsage } from '../api/types';
import { formatCost, formatDateTime, formatTokens } from '../app/format';
import { ApprovalCard } from './ApprovalCard';
import { SubagentBlock } from './SubagentBlock';
import { ToolCallBlock } from './ToolCallBlock';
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
  /** Право решения по подтверждению: owner и admin. */
  canDecide: boolean;
  /** Решения, отправленные вручную: ждём события потока. */
  submittedDecisions: Map<string, 'approve' | 'deny'>;
  /** Решение, которое сейчас отправляется. */
  busyDecisionId: string | null;
  hasMoreHistory: boolean;
  loadingHistory: boolean;
  onLoadOlder: () => void;
  onDecide: (approvalId: string, decision: 'approve' | 'deny', comment: string) => Promise<void>;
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
  | { kind: 'subagent'; key: string; seq: number; subagent: SubagentView };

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
  canDecide,
  submittedDecisions,
  busyDecisionId,
  hasMoreHistory,
  loadingHistory,
  onLoadOlder,
  onDecide,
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
  }, [messages, toolCalls, approvals, subagents]);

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
  const timeline = buildTimeline(messages, toolCalls, approvals, subagents);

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
        <p className="assistant-thread__empty" data-testid="empty-thread">
          Отправьте первое сообщение — агент ответит в этой сессии.
        </p>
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
                <span className="assistant-message__role">{ROLE_LABELS[message.role]}</span>
                <span className="assistant-message__time">
                  {formatDateTime(message.created_at)}
                </span>
              </header>
              <p className="assistant-message__text" data-testid="message-text">
                {message.content}
              </p>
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
            <span className="assistant-message__role">{ROLE_LABELS.assistant}</span>
            <span className="assistant-message__time">ответ формируется…</span>
          </header>
          <p className="assistant-message__text" data-testid="stream-text">
            {streaming.text}
          </p>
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

  return items.sort((left, right) => left.seq - right.seq);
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
