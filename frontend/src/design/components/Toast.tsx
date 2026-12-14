import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type { ReactNode } from 'react';
import { createPortal } from 'react-dom';

import type { GlyphName } from '../glyphs';
import { LiquidGlass } from '../liquid-gl/LiquidGlass';
import { Glyph } from './Glyph';
import { ToastContext } from './toast-context';
import type { ToastInput, ToastTone } from './toast-context';

/** Лимит одновременно видимых тостов (спека `app-shell`). */
const MAX_TOASTS = 3;
const TOAST_DURATION_MS = 4000;

interface ToastItem extends ToastInput {
  id: number;
}

const TONE_GLYPH: Record<ToastTone, GlyphName> = {
  neutral: 'info',
  success: 'check',
  error: 'error',
  waiting: 'waiting',
};

/** Провайдер тостов: стек справа снизу, не больше трёх, автоскрытие и пауза при наведении. */
export function ToastProvider({ children }: { children: ReactNode }) {
  const [items, setItems] = useState<ToastItem[]>([]);
  const nextId = useRef(1);

  const dismiss = useCallback((id: number) => {
    setItems((current) => current.filter((item) => item.id !== id));
  }, []);

  const show = useCallback((toast: ToastInput) => {
    const id = nextId.current;
    nextId.current += 1;
    setItems((current) => [...current, { ...toast, id }].slice(-MAX_TOASTS));
  }, []);

  const api = useMemo(() => ({ show }), [show]);

  return (
    <ToastContext.Provider value={api}>
      {children}
      {createPortal(
        <div
          className="bd-toaster"
          data-liquid-ignore=""
          role="region"
          aria-label="Уведомления о действиях"
        >
          <ol className="bd-toaster__list" aria-live="polite" aria-relevant="additions">
            {items.map((item) => (
              <ToastView key={item.id} item={item} onDismiss={dismiss} />
            ))}
          </ol>
        </div>,
        document.body,
      )}
    </ToastContext.Provider>
  );
}

function ToastView({ item, onDismiss }: { item: ToastItem; onDismiss: (id: number) => void }) {
  const [paused, setPaused] = useState(false);
  const remaining = useRef(TOAST_DURATION_MS);
  const startedAt = useRef(Date.now());

  useEffect(() => {
    if (paused) {
      return undefined;
    }
    startedAt.current = Date.now();
    const timer = window.setTimeout(() => onDismiss(item.id), remaining.current);
    return () => {
      window.clearTimeout(timer);
      remaining.current -= Date.now() - startedAt.current;
    };
  }, [paused, item.id, onDismiss]);

  const tone = item.tone ?? 'neutral';
  return (
    <LiquidGlass
      as="li"
      preset="pill"
      zIndex={60}
      className={`bd-toast bd-toast--${tone}`}
      data-testid="toast"
      onMouseEnter={() => setPaused(true)}
      onMouseLeave={() => setPaused(false)}
      onFocus={() => setPaused(true)}
      onBlur={() => setPaused(false)}
    >
      <span className="bd-toast__glyph" aria-hidden="true">
        <Glyph name={TONE_GLYPH[tone]} size="sm" />
      </span>
      <div className="bd-toast__content">
        <p className="bd-toast__title">{item.title}</p>
        {item.description ? <p className="bd-toast__description">{item.description}</p> : null}
      </div>
      <button
        type="button"
        className="bd-toast__close"
        aria-label="Скрыть уведомление"
        onClick={() => onDismiss(item.id)}
      >
        <Glyph name="close" size="sm" />
      </button>
    </LiquidGlass>
  );
}
