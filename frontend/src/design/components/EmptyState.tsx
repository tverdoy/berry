import type { ReactNode } from 'react';

import type { GlyphName } from '../glyphs';
import { Glyph } from './Glyph';

export interface EmptyStateProps {
  title: ReactNode;
  description?: ReactNode;
  action?: ReactNode;
  /** Битмап-глиф пустого состояния. */
  glyph?: GlyphName;
  /** Компактный вариант для разделов внутри карточек. */
  compact?: boolean;
  className?: string;
}

/**
 * Пустое состояние: глиф на дизер-поле, одна фраза и не больше одного действия
 * (спека `surface-presentation`).
 */
export function EmptyState({
  title,
  description,
  action,
  glyph = 'dot',
  compact = false,
  className,
}: EmptyStateProps) {
  const classes = [
    'bd-empty',
    compact ? 'bd-empty--compact' : '',
    'bd-pattern',
    'bd-pattern--dots',
    className ?? '',
  ]
    .filter(Boolean)
    .join(' ');

  return (
    <div className={classes}>
      <span className="bd-empty__glyph" aria-hidden="true">
        <Glyph name={glyph} size={compact ? 'lg' : 'xl'} />
      </span>
      <p className="bd-empty__title">{title}</p>
      {description ? <p className="bd-empty__description">{description}</p> : null}
      {action ? <div className="bd-empty__action">{action}</div> : null}
    </div>
  );
}
