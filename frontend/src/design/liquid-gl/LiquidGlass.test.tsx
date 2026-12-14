import { StrictMode, useState } from 'react';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { LiquidGLInstance, LiquidGLOptions } from 'liquid-gl';

import { ThemeProvider } from '../../app/theme/ThemeProvider';
import { useTheme } from '../../app/theme/theme-context';

import { LiquidGlass } from './LiquidGlass';
import { LiquidGlassProvider } from './LiquidGlassProvider';
import { LIQUID_GLASS_STORAGE_KEY, useLiquidGlass } from './liquid-glass-context';
import { __resetLiquidGLLoaderForTests } from './loader';
import { resolveSafeLensZIndex } from './z-index';

const TEST_TINT_OVERLAY = 'token-tint-overlay-light';
const TEST_TINT_HERO_LIGHT = 'token-tint-hero-light';
const TEST_TINT_HERO_DARK = 'token-tint-hero-dark';

const createdInstances: Array<{
  options: LiquidGLOptions;
  destroy: ReturnType<typeof vi.fn>;
  setTint: ReturnType<typeof vi.fn>;
  captureSnapshot: ReturnType<typeof vi.fn>;
}> = [];

let simulateBackendFailure = false;

const liquidGLMock = vi.fn((options: LiquidGLOptions): LiquidGLInstance => {
  const destroy = vi.fn();
  const setTint = vi.fn();
  const captureSnapshot = vi.fn();
  const renderer = {
    captureSnapshot,
    _backendFailed: simulateBackendFailure,
    _backendReady: Promise.resolve(!simulateBackendFailure),
  };
  const instance: LiquidGLInstance = {
    options: options as unknown as Record<string, unknown>,
    renderer,
    destroy,
    setTint,
  };
  createdInstances.push({ options, destroy, setTint, captureSnapshot });
  if (!simulateBackendFailure) {
    options.on?.init?.(instance);
  }
  return instance;
});

vi.mock('liquid-gl', () => ({
  default: (options: LiquidGLOptions) => liquidGLMock(options),
}));

interface MediaState {
  reducedMotion: boolean;
  reducedTransparency: boolean;
  finePointer: boolean;
}

interface MediaController {
  emit: (queryPart: keyof MediaState, matches: boolean) => void;
}

function installEnvironment(
  media: Partial<MediaState> = {},
  gpuMode: 'webgpu' | 'adapter-null' | 'none' = 'webgpu',
): MediaController {
  const state: MediaState = {
    reducedMotion: false,
    reducedTransparency: false,
    finePointer: true,
    ...media,
  };

  const listeners = new Map<string, Set<(event: MediaQueryListEvent) => void>>();

  const getMatches = (query: string) =>
    query.includes('prefers-reduced-motion')
      ? state.reducedMotion
      : query.includes('prefers-reduced-transparency')
        ? state.reducedTransparency
        : query.includes('pointer: fine')
          ? state.finePointer
          : false;

  Object.defineProperty(window, 'matchMedia', {
    writable: true,
    configurable: true,
    value: vi.fn((query: string) => {
      const mql = {
        get matches() {
          return getMatches(query);
        },
        media: query,
        onchange: null,
        addEventListener: vi.fn((_type: string, cb: (event: MediaQueryListEvent) => void) => {
          const set = listeners.get(query) ?? new Set();
          set.add(cb);
          listeners.set(query, set);
        }),
        removeEventListener: vi.fn((_type: string, cb: (event: MediaQueryListEvent) => void) => {
          listeners.get(query)?.delete(cb);
        }),
        addListener: vi.fn(),
        removeListener: vi.fn(),
        dispatchEvent: vi.fn(),
      };
      return mql;
    }),
  });

  Object.defineProperty(navigator, 'gpu', {
    configurable: true,
    value:
      gpuMode === 'webgpu'
        ? { requestAdapter: vi.fn().mockResolvedValue({}) }
        : gpuMode === 'adapter-null'
          ? { requestAdapter: vi.fn().mockResolvedValue(null) }
          : undefined,
  });

  window.__liquidGLNoWebGL__ = gpuMode === 'none';

  return {
    emit(queryPart, matches) {
      state[queryPart] = matches;
      const needle =
        queryPart === 'reducedMotion'
          ? 'prefers-reduced-motion'
          : queryPart === 'reducedTransparency'
            ? 'prefers-reduced-transparency'
            : 'pointer: fine';
      for (const [query, set] of listeners.entries()) {
        if (query.includes(needle)) {
          for (const cb of set) {
            cb({ matches, media: query } as MediaQueryListEvent);
          }
        }
      }
    },
  };
}

describe('LiquidGlass & LiquidGlassProvider', () => {
  beforeEach(() => {
    createdInstances.length = 0;
    simulateBackendFailure = false;
    liquidGLMock.mockClear();
    __resetLiquidGLLoaderForTests();
    window.localStorage.clear();
    document.documentElement.removeAttribute('data-theme');
    document.documentElement.style.setProperty('--liquid-tint-overlay', TEST_TINT_OVERLAY);
    document.documentElement.style.setProperty('--liquid-tint-hero', TEST_TINT_HERO_LIGHT);
    installEnvironment({}, 'webgpu');
  });

  afterEach(() => {
    window.__liquidGLNoWebGL__ = undefined;
    document.documentElement.style.removeProperty('--liquid-tint-overlay');
    document.documentElement.style.removeProperty('--liquid-tint-hero');
  });

  it('лениво активирует линзу с content:false, сохраняет клики/фокус и вызывает destroy при unmount в StrictMode', async () => {
    const onAction = vi.fn();

    function Demo() {
      const [open, setOpen] = useState(true);
      return (
        <StrictMode>
          <ThemeProvider>
            <LiquidGlassProvider>
              <button type="button" onClick={() => setOpen(false)}>
                Закрыть
              </button>
              {open ? (
                <LiquidGlass preset="overlay" snapshot="body" data-testid="glass-host">
                  <button type="button" onClick={onAction} data-testid="inner-action">
                    Действие
                  </button>
                </LiquidGlass>
              ) : null}
            </LiquidGlassProvider>
          </ThemeProvider>
        </StrictMode>
      );
    }

    render(<Demo />);

    const host = screen.getByTestId('glass-host');
    await waitFor(() => {
      expect(host).toHaveAttribute('data-liquid-state', 'active');
    });

    expect(liquidGLMock).toHaveBeenCalled();
    const lastCall = createdInstances[createdInstances.length - 1]!;
    expect(lastCall.options.content).toBe(false);
    expect(lastCall.options.shadow).toBe(false);
    expect(lastCall.options.zIndex).toBe(50);
    expect(lastCall.options.snapshot).toBe('body');
    expect(lastCall.options.tint).toBe(TEST_TINT_OVERLAY);

    const lensEl = host.querySelector('.bd-liquid-lens');
    expect(lensEl).not.toBeNull();
    expect(lensEl).toHaveAttribute('aria-hidden', 'true');
    expect(host).toHaveAttribute('data-liquid-ignore', '');

    const innerBtn = screen.getByTestId('inner-action');
    innerBtn.focus();
    expect(document.activeElement).toBe(innerBtn);
    fireEvent.click(innerBtn);
    expect(onAction).toHaveBeenCalledTimes(1);

    // Размонтирование освобождает все созданные линзы (включая StrictMode).
    fireEvent.click(screen.getByText('Закрыть'));
    await waitFor(() => {
      expect(screen.queryByTestId('glass-host')).toBeNull();
    });
    for (const item of createdInstances) {
      expect(item.destroy).toHaveBeenCalledTimes(1);
    }
  });

  it('не загружает liquid-gl при prefers-reduced-motion, prefers-reduced-transparency, отсутствии адаптера WebGPU и WebGL', async () => {
    function Inspector() {
      const { effectiveMode, backend } = useLiquidGlass();
      return (
        <LiquidGlass preset="hero" data-testid="host">
          <span data-testid="mode">{effectiveMode}</span>
          <span data-testid="backend">{backend}</span>
        </LiquidGlass>
      );
    }

    // 1. prefers-reduced-motion → css
    installEnvironment({ reducedMotion: true }, 'webgpu');
    const r1 = render(
      <ThemeProvider>
        <LiquidGlassProvider>
          <Inspector />
        </LiquidGlassProvider>
      </ThemeProvider>,
    );
    expect(screen.getByTestId('mode')).toHaveTextContent('css');
    expect(screen.getByTestId('host')).toHaveAttribute('data-liquid-state', 'css');
    expect(liquidGLMock).not.toHaveBeenCalled();
    r1.unmount();

    // 2. prefers-reduced-transparency → matte
    __resetLiquidGLLoaderForTests();
    installEnvironment({ reducedTransparency: true }, 'webgpu');
    const r2 = render(
      <ThemeProvider>
        <LiquidGlassProvider>
          <Inspector />
        </LiquidGlassProvider>
      </ThemeProvider>,
    );
    expect(screen.getByTestId('mode')).toHaveTextContent('matte');
    expect(screen.getByTestId('host')).toHaveAttribute('data-liquid-state', 'css');
    expect(liquidGLMock).not.toHaveBeenCalled();
    r2.unmount();

    // 3. navigator.gpu есть, но requestAdapter() вернул null и WebGL недоступен → css без импорта liquid-gl
    __resetLiquidGLLoaderForTests();
    installEnvironment({}, 'adapter-null');
    const r3 = render(
      <ThemeProvider>
        <LiquidGlassProvider>
          <Inspector />
        </LiquidGlassProvider>
      </ThemeProvider>,
    );
    await waitFor(() => {
      expect(screen.getByTestId('backend')).toHaveTextContent('css');
    });
    expect(screen.getByTestId('mode')).toHaveTextContent('css');
    expect(screen.getByTestId('host')).toHaveAttribute('data-liquid-state', 'css');
    expect(liquidGLMock).not.toHaveBeenCalled();
    r3.unmount();

    // 4. Явный флаг __liquidGLNoWebGL__ → css
    __resetLiquidGLLoaderForTests();
    installEnvironment({}, 'none');
    render(
      <ThemeProvider>
        <LiquidGlassProvider>
          <Inspector />
        </LiquidGlassProvider>
      </ThemeProvider>,
    );
    expect(screen.getByTestId('mode')).toHaveTextContent('css');
    expect(liquidGLMock).not.toHaveBeenCalled();
  });

  it('переключает режим berry:ui:liquid-glass, обновляет tint при смене темы и реагирует на change в matchMedia', async () => {
    const media = installEnvironment({}, 'webgpu');

    function Controls() {
      const { preference, effectiveMode, setPreference } = useLiquidGlass();
      const { setMode } = useTheme();
      return (
        <>
          <span data-testid="pref">{preference}</span>
          <span data-testid="eff">{effectiveMode}</span>
          <button
            type="button"
            onClick={() => {
              document.documentElement.style.setProperty('--liquid-tint-hero', TEST_TINT_HERO_DARK);
              setMode('dark');
            }}
          >
            Тёмная тема
          </button>
          <button type="button" onClick={() => setPreference('css')}>
            Упрощённое CSS
          </button>
          <LiquidGlass preset="hero" snapshot=".stage" data-testid="hero-glass">
            Контент
          </LiquidGlass>
        </>
      );
    }

    render(
      <ThemeProvider>
        <LiquidGlassProvider>
          <Controls />
        </LiquidGlassProvider>
      </ThemeProvider>,
    );

    await waitFor(() => {
      expect(screen.getByTestId('hero-glass')).toHaveAttribute('data-liquid-state', 'active');
    });

    const active = createdInstances[createdInstances.length - 1]!;
    expect(active.options.interaction).toBe('fluid');

    // Смена темы обновляет tint через setTint и запускает captureSnapshot (без импорта ThemeContext в LiquidGlassProvider).
    fireEvent.click(screen.getByText('Тёмная тема'));
    await waitFor(() => {
      expect(active.setTint).toHaveBeenCalledWith(TEST_TINT_HERO_DARK);
    });
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 160));
    });
    expect(active.captureSnapshot).toHaveBeenCalled();

    // Динамическое включение prefers-reduced-motion отключает линзу и освобождает ресурсы.
    act(() => {
      media.emit('reducedMotion', true);
    });
    await waitFor(() => {
      expect(screen.getByTestId('eff')).toHaveTextContent('css');
      expect(screen.getByTestId('hero-glass')).toHaveAttribute('data-liquid-state', 'css');
    });
    expect(active.destroy).toHaveBeenCalledTimes(1);

    act(() => {
      media.emit('reducedMotion', false);
    });
    await waitFor(() => {
      expect(screen.getByTestId('hero-glass')).toHaveAttribute('data-liquid-state', 'active');
    });

    // Переключение в CSS-режим сохраняет предпочтение в localStorage и уничтожает линзу.
    const restarted = createdInstances[createdInstances.length - 1]!;
    fireEvent.click(screen.getByText('Упрощённое CSS'));
    expect(window.localStorage.getItem(LIQUID_GLASS_STORAGE_KEY)).toBe('css');
    expect(screen.getByTestId('pref')).toHaveTextContent('css');
    expect(screen.getByTestId('eff')).toHaveTextContent('css');
    await waitFor(() => {
      expect(screen.getByTestId('hero-glass')).toHaveAttribute('data-liquid-state', 'css');
    });
    expect(restarted.destroy).toHaveBeenCalledTimes(1);
  });

  it('откатывается в CSS и вызывает destroy при рантайм-отказе GPU-бэкенда (_backendFailed)', async () => {
    simulateBackendFailure = true;

    function Status() {
      const { backend, effectiveMode } = useLiquidGlass();
      return (
        <LiquidGlass preset="overlay" data-testid="failing-host">
          <span data-testid="failing-backend">{backend}</span>
          <span data-testid="failing-mode">{effectiveMode}</span>
        </LiquidGlass>
      );
    }

    render(
      <LiquidGlassProvider>
        <Status />
      </LiquidGlassProvider>,
    );

    await waitFor(() => {
      expect(createdInstances.length).toBeGreaterThan(0);
      expect(screen.getByTestId('failing-backend')).toHaveTextContent('css');
      expect(screen.getByTestId('failing-mode')).toHaveTextContent('css');
      expect(screen.getByTestId('failing-host')).toHaveAttribute('data-liquid-state', 'css');
    });

    for (const item of createdInstances) {
      expect(item.destroy).toHaveBeenCalled();
    }
  });

  it('resolveSafeLensZIndex корректно считает zIndex для fixed/sticky якорей, sidebar и блокирует z-index:0 / isolation', () => {
    // 1. Внутри fixed overlay (z-index: 50) + host (z-index: 3) → 53 (canvas = 2 < 3).
    const overlay = document.createElement('div');
    overlay.style.position = 'fixed';
    overlay.style.zIndex = '50';
    const dialogHost = document.createElement('div');
    dialogHost.style.position = 'relative';
    dialogHost.style.zIndex = '3';
    const dialogLens = document.createElement('span');
    dialogHost.appendChild(dialogLens);
    overlay.appendChild(dialogHost);
    document.body.appendChild(overlay);
    expect(resolveSafeLensZIndex(dialogLens, 50)).toBe(53);
    overlay.remove();

    // 2. Сам хост fixed (z-index: 40) → 42 (canvas локально z-index: 1 < 3).
    const fixedHost = document.createElement('div');
    fixedHost.style.position = 'fixed';
    fixedHost.style.zIndex = '40';
    const fixedLens = document.createElement('span');
    fixedHost.appendChild(fixedLens);
    document.body.appendChild(fixedHost);
    expect(resolveSafeLensZIndex(fixedLens, 40)).toBe(42);
    fixedHost.remove();

    // 3. Внутри .sidebar (z-index: 20) для popover (requested 40) → зажат к 20.
    const sidebar = document.createElement('aside');
    sidebar.style.position = 'relative';
    sidebar.style.zIndex = '20';
    const popHost = document.createElement('div');
    popHost.style.position = 'absolute';
    popHost.style.zIndex = '40';
    const popLens = document.createElement('span');
    popHost.appendChild(popLens);
    sidebar.appendChild(popHost);
    document.body.appendChild(sidebar);
    expect(resolveSafeLensZIndex(popLens, 40)).toBe(20);
    sidebar.remove();

    // 4. Зажат предком с z-index: 0 (например, непереопределённый .react-flow) → null (безопасный CSS fallback).
    const trapped = document.createElement('div');
    trapped.style.position = 'relative';
    trapped.style.zIndex = '0';
    const panel = document.createElement('div');
    panel.style.position = 'absolute';
    panel.style.zIndex = '5';
    const dockHost = document.createElement('div');
    dockHost.style.position = 'relative';
    dockHost.style.zIndex = '3';
    const dockLens = document.createElement('span');
    dockHost.appendChild(dockLens);
    panel.appendChild(dockHost);
    trapped.appendChild(panel);
    document.body.appendChild(trapped);
    expect(resolveSafeLensZIndex(dockLens, 10)).toBeNull();
    trapped.remove();

    // 5. Зажат предком с isolation: isolate без z-index → null.
    const isolated = document.createElement('div');
    isolated.style.position = 'relative';
    isolated.style.isolation = 'isolate';
    const isoHost = document.createElement('div');
    isoHost.style.position = 'relative';
    isoHost.style.zIndex = '3';
    const isoLens = document.createElement('span');
    isoHost.appendChild(isoLens);
    isolated.appendChild(isoHost);
    document.body.appendChild(isolated);
    expect(resolveSafeLensZIndex(isoLens, 3)).toBeNull();
    isolated.remove();
  });
});
