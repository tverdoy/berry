import { useEffect, useRef } from 'react';
import type { ReactNode } from 'react';

import { DitherArt, Glyph, LiquidGlass, useLiquidGlass } from '../../design/components';

/** Частота мягкой синхронизации оптического снимка поверх анимированного `DitherArt` (~2 Гц). */
const AUTH_ART_RECAPTURE_MS = 500;

export interface AuthShellProps {
  eyebrow: string;
  title: ReactNode;
  subtitle?: ReactNode;
  children: ReactNode;
  footer?: ReactNode;
}

/**
 * Брендированный экран входа, установки и приглашения (спека `app-shell`):
 * слева высококонтрастная форма, справа дизер-иллюстрация с оптически преломляющей подписью.
 */
export function AuthShell({ eyebrow, title, subtitle, children, footer }: AuthShellProps) {
  const artRef = useRef<HTMLElement>(null);
  const { effectiveMode, requestRecapture } = useLiquidGlass();

  useEffect(() => {
    const node = artRef.current;
    if (effectiveMode !== 'optical' || !node) {
      return undefined;
    }
    let visible = true;
    const observer =
      typeof IntersectionObserver !== 'undefined'
        ? new IntersectionObserver((entries) => {
            visible = entries.some((entry) => entry.isIntersecting);
          })
        : null;
    observer?.observe(node);

    const timer = window.setInterval(() => {
      if (visible && !document.hidden) {
        requestRecapture('.auth-art');
      }
    }, AUTH_ART_RECAPTURE_MS);

    return () => {
      window.clearInterval(timer);
      observer?.disconnect();
    };
  }, [effectiveMode, requestRecapture]);

  return (
    <div className="auth-page">
      <section className="auth-panel">
        <div className="auth-brand">
          <Glyph name="berry" size="lg" />
          <span className="auth-brand__word">berry</span>
        </div>

        <div className="auth-card">
          <div className="auth-card__header">
            <p className="auth-card__eyebrow">{eyebrow}</p>
            <h1 className="auth-card__title">{title}</h1>
            {subtitle ? <p className="auth-card__subtitle">{subtitle}</p> : null}
          </div>
          {children}
          {footer ? <div className="auth-card__footer">{footer}</div> : null}
        </div>

        <p className="auth-legal">
          <span>berry · командный оркестратор ИИ-агентов</span>
          <span className="bd-mono">v0.1</span>
        </p>
      </section>

      <aside ref={artRef} className="auth-art" aria-hidden="true">
        <DitherArt />
        <LiquidGlass preset="hero" snapshot=".auth-art" fluid className="auth-art__caption">
          <p className="auth-art__title">Агенты работают. Решения — за вами.</p>
          <ul className="auth-art__log">
            <li>
              <span className="auth-art__tag">RUN</span> developer · tests passed · 4.2s
            </li>
            <li>
              <span className="auth-art__tag auth-art__tag--wait">ASK</span> tester ждёт приёмки
            </li>
            <li>
              <span className="auth-art__tag">PR</span> feat/board → review
            </li>
          </ul>
        </LiquidGlass>
      </aside>
    </div>
  );
}
