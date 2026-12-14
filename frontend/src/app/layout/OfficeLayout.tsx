import { useCallback, useMemo, useState } from 'react';
import { useLocation } from 'react-router-dom';

import { AssistantPage } from '../../assistant/AssistantPage';
import { Glyph, LiquidGlass, PanelErrorBoundary, SplitPane } from '../../design/components';
import { SurfaceRouter } from '../../surfaces/router';
import { MOD_LABEL, useRegisterCommands } from '../commands/commands-context';
import type { Command } from '../commands/commands-context';
import './office-layout.css';

/** Ключи раскладки оболочки: несекретные предпочтения (design.md, D7). */
const SPLIT_SIZE_KEY = 'berry.split.assistant';
const SPLIT_COLLAPSED_KEY = 'berry.split.collapsed';

function readCollapsed(): boolean {
  try {
    return window.localStorage.getItem(SPLIT_COLLAPSED_KEY) === '1';
  } catch {
    return false;
  }
}

/**
 * Оболочка проекта: слева панель ассистента, справа поверхность по маршруту (D14).
 *
 * Разделитель панелей перетаскивается мышью и клавиатурой, ассистент сворачивается
 * кнопкой или хоткеем `⌘\`; ширина и свёрнутость сохраняются (спека `office-shell`).
 */
export function OfficeLayout() {
  const location = useLocation();
  const [collapsed, setCollapsed] = useState(readCollapsed);

  const toggle = useCallback(() => {
    setCollapsed((value) => {
      const next = !value;
      try {
        window.localStorage.setItem(SPLIT_COLLAPSED_KEY, next ? '1' : '0');
      } catch {
        // Хранилище недоступно: свёрнутость действует до перезагрузки.
      }
      return next;
    });
  }, []);

  const commands = useMemo<Command[]>(
    () => [
      {
        id: 'office:toggle-assistant',
        title: collapsed ? 'Показать ассистента' : 'Скрыть ассистента',
        group: 'Действия',
        glyph: 'agent',
        hotkey: { key: '\\', mod: true },
        run: toggle,
      },
    ],
    [collapsed, toggle],
  );
  useRegisterCommands('office', commands);

  return (
    <div className="office-layout">
      <SplitPane
        storageKey={SPLIT_SIZE_KEY}
        startLabel="Ассистент проекта"
        collapsed={collapsed}
        startProps={{ className: 'office-layout__assistant', 'data-testid': 'office-assistant' }}
        endProps={{
          className: 'office-layout__surface',
          'data-testid': 'office-surface',
          'aria-label': 'Поверхность проекта',
        }}
        start={
          <PanelErrorBoundary label="Ассистент">
            <AssistantPage onCollapse={toggle} />
          </PanelErrorBoundary>
        }
        end={
          <>
            {collapsed ? (
              <LiquidGlass
                as="button"
                type="button"
                preset="pill"
                zIndex={10}
                fluid
                className="office-layout__expand"
                onClick={toggle}
                aria-label="Показать ассистента"
                data-testid="assistant-expand"
                data-tooltip={`Ассистент · ${MOD_LABEL}\\`}
              >
                <Glyph name="agent" size="sm" />
              </LiquidGlass>
            ) : null}
            <PanelErrorBoundary label="Поверхность" resetKey={location.pathname}>
              <SurfaceRouter />
            </PanelErrorBoundary>
          </>
        }
      />
    </div>
  );
}
