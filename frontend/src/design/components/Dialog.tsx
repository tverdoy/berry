import { useEffect, useId, useRef } from 'react';
import type { ReactNode } from 'react';
import { createPortal } from 'react-dom';

import { LiquidGlass } from '../liquid-gl/LiquidGlass';
import { Glyph } from './Glyph';

export interface DialogProps {
  open: boolean;
  onClose: () => void;
  title: ReactNode;
  description?: ReactNode;
  children?: ReactNode;
  footer?: ReactNode;
  size?: 'md' | 'wide';
  /** Элемент, который получает фокус при открытии; по умолчанию — первый фокусируемый. */
  initialFocus?: string;
  className?: string;
  testId?: string;
}

const FOCUSABLE =
  'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), ' +
  'textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

/**
 * Модальный диалог: focus-trap, закрытие по `Escape` и по фону, возврат фокуса
 * на вызвавший элемент (спека `design-language`, `app-shell`).
 */
export function Dialog({
  open,
  onClose,
  title,
  description,
  children,
  footer,
  size = 'md',
  initialFocus,
  className,
  testId,
}: DialogProps) {
  const panelRef = useRef<HTMLDivElement>(null);
  const titleId = useId();
  const descriptionId = useId();
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;

  useEffect(() => {
    if (!open) {
      return undefined;
    }
    const previous = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const panel = panelRef.current;
    const target =
      (initialFocus ? panel?.querySelector<HTMLElement>(initialFocus) : null) ??
      panel?.querySelector<HTMLElement>(FOCUSABLE) ??
      panel;
    target?.focus();

    const handleKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.stopPropagation();
        onCloseRef.current();
        return;
      }
      if (event.key !== 'Tab' || !panel) {
        return;
      }
      const items = Array.from(panel.querySelectorAll<HTMLElement>(FOCUSABLE));
      if (items.length === 0) {
        event.preventDefault();
        return;
      }
      const first = items[0];
      const last = items[items.length - 1];
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last?.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first?.focus();
      }
    };
    document.addEventListener('keydown', handleKey, true);
    return () => {
      document.removeEventListener('keydown', handleKey, true);
      previous?.focus();
    };
  }, [open, initialFocus]);

  if (!open) {
    return null;
  }

  const classes = ['bd-dialog', `bd-dialog--${size}`, className ?? ''].filter(Boolean).join(' ');

  return createPortal(
    <div
      className="bd-overlay"
      data-liquid-ignore=""
      onMouseDown={(event) => event.target === event.currentTarget && onClose()}
    >
      <LiquidGlass
        ref={panelRef}
        preset="overlay"
        zIndex={50}
        className={classes}
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        aria-describedby={description ? descriptionId : undefined}
        tabIndex={-1}
        data-testid={testId}
      >
        <header className="bd-dialog__header">
          <h2 id={titleId} className="bd-dialog__title">
            {title}
          </h2>
          <button type="button" className="bd-dialog__close" aria-label="Закрыть" onClick={onClose}>
            <Glyph name="close" size="sm" />
          </button>
        </header>
        {description ? (
          <p id={descriptionId} className="bd-dialog__description">
            {description}
          </p>
        ) : null}
        {children ? <div className="bd-dialog__body">{children}</div> : null}
        {footer ? <footer className="bd-dialog__footer">{footer}</footer> : null}
      </LiquidGlass>
    </div>,
    document.body,
  );
}
