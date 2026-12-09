import { formatDuration } from '../app/format';
import { Badge, Glyph } from '../design/components';
import type { BadgeVariant } from '../design/components';
import type { SubagentView } from './views';

const STATUS_VARIANTS: Record<SubagentView['status'], BadgeVariant> = {
  started: 'accent',
  completed: 'success',
  failed: 'danger',
  cancelled: 'neutral',
};

const STATUS_LABELS: Record<SubagentView['status'], string> = {
  started: 'запущен',
  completed: 'завершён',
  failed: 'ошибка',
  cancelled: 'отменён',
};

export interface SubagentBlockProps {
  subagent: SubagentView;
}

/**
 * Блок саб-агента в переписке: статус, число итераций и длина результата.
 *
 * Текст задания и ответа саб-агента в поток не попадает, поэтому блок показывает
 * только сводные значения.
 */
export function SubagentBlock({ subagent }: SubagentBlockProps) {
  const duration = formatDuration(subagent.duration_ms);
  const facts: string[] = [];

  if (subagent.iterations !== null) {
    facts.push('Итераций: ' + subagent.iterations);
  }
  if (subagent.result_length !== null) {
    facts.push('Длина результата: ' + subagent.result_length + ' байт');
  }
  if (duration) {
    facts.push('Длительность: ' + duration);
  }

  return (
    <article
      className="assistant-subagent"
      data-testid="subagent-block"
      data-subagent-id={subagent.id}
      data-status={subagent.status}
    >
      <header className="assistant-subagent__header">
        <span className="assistant-subagent__name">
          <Glyph name="agent" size="sm" />
          Саб-агент: {subagent.name}
        </span>
        <Badge variant={STATUS_VARIANTS[subagent.status]}>{STATUS_LABELS[subagent.status]}</Badge>
      </header>
      <p className="assistant-subagent__facts" data-testid="subagent-facts">
        {facts.length > 0 ? facts.join(' · ') : 'Ожидание результата саб-агента'}
      </p>
    </article>
  );
}
