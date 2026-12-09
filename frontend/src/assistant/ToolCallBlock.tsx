import { useState } from 'react';

import { TOOL_CALL_STATUS_LABELS } from '../api/types';
import { formatDuration } from '../app/format';
import { Glyph, StatusGlyph } from '../design/components';
import type { ToolCallView } from './views';

const KIND_LABELS: Record<ToolCallView['kind'], string> = {
  builtin: 'встроенный',
  mcp: 'MCP',
  subagent: 'саб-агент',
};

export interface ToolCallBlockProps {
  call: ToolCallView;
  /** Раскрытие блока: аргументы и результат запрашиваются у API. */
  onExpand: (id: string) => void;
}

/**
 * Блок вызова тулза в переписке: имя, статус, длительность и ошибка.
 *
 * Аргументы и результат показываются только по запросу пользователя: события потока
 * их не содержат, а значения читаются из API вызовов тулзов.
 */
export function ToolCallBlock({ call, onExpand }: ToolCallBlockProps) {
  const [expanded, setExpanded] = useState(false);
  const duration = formatDuration(call.duration_ms);
  const hasDetails = call.arguments !== null || call.result !== null;

  const handleToggle = (): void => {
    const next = !expanded;
    setExpanded(next);
    if (next) {
      onExpand(call.id);
    }
  };

  return (
    <article
      className={`assistant-tool-call${expanded ? ' assistant-tool-call--open' : ''}`}
      data-testid="tool-call"
      data-tool-name={call.name}
      data-status={call.status}
      data-error-code={call.error_code ?? undefined}
    >
      <button
        type="button"
        className="assistant-tool-call__header"
        aria-expanded={expanded}
        aria-label={expanded ? 'Скрыть аргументы и результат' : 'Аргументы и результат'}
        onClick={handleToggle}
      >
        <StatusGlyph status={call.status} srLabel={TOOL_CALL_STATUS_LABELS[call.status]} />
        <span className="assistant-tool-call__name">{call.name}</span>
        <span className="assistant-tool-call__status">{TOOL_CALL_STATUS_LABELS[call.status]}</span>
        <span className="assistant-tool-call__kind">{KIND_LABELS[call.kind]}</span>
        {duration ? <span className="assistant-tool-call__duration">{duration}</span> : null}
        <Glyph name="chevron" size="sm" className="assistant-tool-call__chevron" />
      </button>

      {call.error_code ? (
        <p className="assistant-tool-call__error" data-testid="tool-call-error">
          Причина: <span className="bd-mono">{call.error_code}</span>
        </p>
      ) : null}

      {expanded ? (
        <div className="assistant-tool-call__details" data-testid="tool-call-details">
          <div>
            <span className="assistant-tool-call__label">Аргументы</span>
            <pre className="assistant-tool-call__code bd-mono" data-testid="tool-call-arguments">
              {formatValue(call.arguments)}
            </pre>
          </div>
          <div>
            <span className="assistant-tool-call__label">Результат</span>
            <pre className="assistant-tool-call__code bd-mono" data-testid="tool-call-result">
              {hasDetails ? (call.result ?? '—') : 'Аргументы и результат загружаются…'}
            </pre>
          </div>
        </div>
      ) : null}
    </article>
  );
}

/** Значение блока: JSON для объектов, строка как есть. */
function formatValue(value: Record<string, unknown> | string | null): string {
  if (value === null) {
    return '—';
  }
  if (typeof value === 'string') {
    return value;
  }
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}
