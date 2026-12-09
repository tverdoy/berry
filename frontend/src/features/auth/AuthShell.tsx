import type { ReactNode } from 'react';

import { DitherArt, Glyph } from '../../design/components';

export interface AuthShellProps {
  eyebrow: string;
  title: ReactNode;
  subtitle?: ReactNode;
  children: ReactNode;
  footer?: ReactNode;
}

/**
 * Брендированный экран входа, установки и приглашения (спека `app-shell`):
 * слева форма на бумаге, справа дизер-иллюстрация.
 */
export function AuthShell({ eyebrow, title, subtitle, children, footer }: AuthShellProps) {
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

      <aside className="auth-art" aria-hidden="true">
        <DitherArt />
        <div className="auth-art__caption bd-glass">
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
        </div>
      </aside>
    </div>
  );
}
