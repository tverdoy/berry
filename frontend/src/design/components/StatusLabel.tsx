import type { ReactNode } from 'react';

import type { GlyphName } from '../glyphs';
import { Glyph } from './Glyph';

export type StatusTone = 'neutral' | 'accent' | 'success' | 'running' | 'warning' | 'danger';

export interface StatusLabelProps {
  tone?: StatusTone;
  label: ReactNode;
  title?: string;
  className?: string;
}

/** Глиф тона: форма отличает статус в монохроме. */
const TONE_GLYPH: Record<StatusTone, GlyphName> = {
  neutral: 'idle',
  accent: 'queued',
  success: 'done',
  running: 'running',
  warning: 'waiting',
  danger: 'error',
};

/**
 * Метка статуса: битмап-глиф и подпись. Смысл передают форма глифа и текст,
 * цвет — только усиление (спека `design-language`).
 */
export function StatusLabel({ tone = 'neutral', label, title, className }: StatusLabelProps) {
  const classes = ['bd-status', `bd-status--${tone}`, className ?? ''].filter(Boolean).join(' ');
  return (
    <span className={classes} title={title} data-tone={tone}>
      <Glyph name={TONE_GLYPH[tone]} size="sm" className="bd-status__mark" />
      <span className="bd-status__label">{label}</span>
    </span>
  );
}
