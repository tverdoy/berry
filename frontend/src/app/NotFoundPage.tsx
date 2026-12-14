import { Link, useLocation } from 'react-router-dom';

import { Button, Glyph, LiquidGlass } from '../design/components';
import './not-found.css';

/** Страница неизвестного маршрута в языке «Liquid Glass + Dither DNA». */
export function NotFoundPage() {
  const { pathname } = useLocation();

  return (
    <main className="nf-screen">
      <div className="nf-screen__bg bd-dither bd-dither--6" aria-hidden="true" />
      <LiquidGlass
        as="section"
        preset="hero"
        snapshot=".nf-screen"
        className="nf-panel"
        aria-labelledby="not-found-title"
      >
        <header className="nf-bar">
          <span className="nf-bar__brand">
            <Glyph name="berry" size="sm" />
            <span>BERRY · КОНСОЛЬ</span>
          </span>
          <span className="nf-bar__status">HTTP 404 · NOT_FOUND</span>
        </header>

        <div className="nf-body">
          <div className="nf-hero">
            <div className="nf-glyph-frame bd-pattern bd-pattern--dots" aria-hidden="true">
              <Glyph name="search" size="hero" />
            </div>

            <div className="nf-copy">
              <div className="nf-code" aria-hidden="true">
                404
              </div>
              <h1 id="not-found-title" className="nf-title">
                Страница не найдена
              </h1>
              <p className="nf-description">
                Такого маршрута в berry нет. Проверьте адрес или вернитесь к списку пространств.
              </p>
            </div>
          </div>

          <div className="nf-path" title={pathname}>
            <span>PATH</span>
            <code className="nf-path__value">{pathname}</code>
          </div>

          <span className="bd-dither-rule" aria-hidden="true" />

          <div className="nf-actions">
            <Link to="/workspaces" className="bd-button bd-button--primary">
              <Glyph name="workspace" size="sm" />
              На главную
            </Link>
            <Button variant="secondary" onClick={() => window.history.back()}>
              Назад
            </Button>
          </div>
        </div>
      </LiquidGlass>
    </main>
  );
}
