import { Fragment, useLayoutEffect, useRef } from 'react';

import type { AgentMessage, AgentUsage } from '../api/types';
import { formatCost, formatDateTime, formatTokens } from '../app/format';
import type { TurnOutcome } from './use-agent-chat';

export interface MessageThreadProps {
  /** Сессия загружена: до этого пустое состояние не показывается. */
  ready: boolean;
  messages: AgentMessage[];
  streaming: { turnId: string; text: string } | null;
  usageByTurn: Map<string, AgentUsage>;
  outcomes: Map<string, TurnOutcome>;
  hasMoreHistory: boolean;
  loadingHistory: boolean;
  onLoadOlder: () => void;
}

const ROLE_LABELS: Record<AgentMessage['role'], string> = {
  user: 'Вы',
  assistant: 'Ассистент',
  summary: 'Сводка истории',
};

/** Переписка сессии: сообщения по порядку добавления, отметки сжатия и живой вывод. */
export function MessageThread({
  ready,
  messages,
  streaming,
  usageByTurn,
  outcomes,
  hasMoreHistory,
  loadingHistory,
  onLoadOlder,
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
  }, [messages]);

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

  const isEmpty = ready && messages.length === 0 && !streaming;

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

      {messages.map((message) => {
        const usage = message.turn_id ? usageByTurn.get(message.turn_id) : undefined;
        const outcome = message.turn_id ? outcomes.get(message.turn_id) : undefined;
        return (
          <Fragment key={message.id}>
            {message.role === 'summary' ? (
              <p className="assistant-thread__compaction" data-testid="compaction-marker">
                История сжата: сообщения до №{message.covers_through_seq ?? 0} заменены сводкой
              </p>
            ) : null}
            <article
              className={`assistant-message assistant-message--${message.role}`}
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
                  className={`assistant-message__status assistant-message__status--${outcome.kind}`}
                  data-testid="message-status"
                >
                  {outcome.kind === 'cancelled'
                    ? 'Отменён участником'
                    : `Отказ хода: ${outcome.code ?? 'причина неизвестна'}`}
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
      {cost ? ` · стоимость ${cost}` : ''}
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
  return `${served} (настроена: ${usage.model_identifier})`;
}
