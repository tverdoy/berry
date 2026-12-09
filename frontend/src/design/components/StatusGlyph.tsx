import type { ReactNode } from 'react';

import { statusGlyph, statusTone } from '../status';
import { Glyph } from './Glyph';

export interface StatusGlyphProps {
  /** Статус сущности из API: задача, шаг, нода, прогон, ход, вызов тулза. */
  status: string | null | undefined;
  /** Подпись статуса; без неё показывается только глиф с подписью для дикторов. */
  label?: ReactNode;
  /** Подпись для дикторов, когда видимой подписи нет. */
  srLabel?: string;
  size?: 'sm' | 'md' | 'lg';
  className?: string;
}

/**
 * Статус битмап-глифом и подписью: форма глифа и текст несут смысл, тон — усиление.
 */
export function StatusGlyph({ status, label, srLabel, size = 'sm', className }: StatusGlyphProps) {
  const tone = statusTone(status);
  const classes = ['bd-status-glyph', `bd-status-glyph--${tone}`, className ?? '']
    .filter(Boolean)
    .join(' ');
  return (
    <span className={classes} data-status={status ?? undefined} data-tone={tone}>
      <Glyph name={statusGlyph(status)} size={size} label={label ? undefined : srLabel} />
      {label ? <span className="bd-status-glyph__label">{label}</span> : null}
    </span>
  );
}
