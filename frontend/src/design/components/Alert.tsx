import type { ReactNode } from 'react';

import type { GlyphName } from '../glyphs';
import { Glyph } from './Glyph';

export type AlertVariant = 'info' | 'success' | 'warning' | 'error';

export interface AlertProps {
  variant?: AlertVariant;
  title?: ReactNode;
  children?: ReactNode;
  role?: 'status' | 'alert';
  /** Действие алерта, например «Повторить». */
  action?: ReactNode;
}

const VARIANT_GLYPH: Record<AlertVariant, GlyphName> = {
  info: 'info',
  success: 'check',
  warning: 'warning',
  error: 'error',
};

/** Сообщение в контексте: глиф вида, заголовок, текст и необязательное действие. */
export function Alert({ variant = 'info', title, children, role = 'status', action }: AlertProps) {
  return (
    <div className={`bd-alert bd-alert--${variant}`} role={role}>
      <span className="bd-alert__marker" aria-hidden="true">
        <Glyph name={VARIANT_GLYPH[variant]} size="sm" />
      </span>
      <div className="bd-alert__content">
        {title ? <div className="bd-alert__title">{title}</div> : null}
        {children ? <div className="bd-alert__body">{children}</div> : null}
      </div>
      {action ? <div className="bd-alert__action">{action}</div> : null}
    </div>
  );
}
