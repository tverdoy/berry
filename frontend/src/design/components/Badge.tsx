import type { ReactNode } from 'react';

import type { GlyphName } from '../glyphs';
import { Glyph } from './Glyph';

export type BadgeVariant = 'neutral' | 'accent' | 'success' | 'warning' | 'danger';

export interface BadgeProps {
  variant?: BadgeVariant;
  /** Глиф перед подписью; по умолчанию — глиф вида для статусных вариантов. */
  glyph?: GlyphName | null;
  title?: string;
  className?: string;
  children: ReactNode;
}

/**
 * Глиф статусных вариантов: смысл несут форма и подпись, а не только цвет.
 * `warning` — ожидание человека (сигнальный акцент), `accent` — метка-тег
 * (роль, вид, счётчик) без глифа.
 */
const VARIANT_GLYPH: Partial<Record<BadgeVariant, GlyphName>> = {
  success: 'done',
  warning: 'waiting',
  danger: 'error',
};

/** Метка: короткий тег, роль, счётчик или статус. */
export function Badge({ variant = 'neutral', glyph, title, className, children }: BadgeProps) {
  const name = glyph === undefined ? VARIANT_GLYPH[variant] : glyph;
  const classes = ['bd-badge', `bd-badge--${variant}`, className ?? ''].filter(Boolean).join(' ');
  return (
    <span className={classes} title={title}>
      {name ? <Glyph name={name} size="sm" className="bd-badge__glyph" /> : null}
      <span className="bd-badge__label">{children}</span>
    </span>
  );
}
