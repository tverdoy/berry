import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type { ReactNode } from 'react';
import type { LiquidGLRenderer } from 'liquid-gl';

import { LiquidGlassContext } from './liquid-glass-context';
import type {
  LiquidGlassApi,
  LiquidGlassEffectiveMode,
  LiquidGlassPreference,
  RegisteredLiquidLens,
} from './liquid-glass-context';
import { detectGraphicsBackend, hasWebGPUApi, resolveGraphicsBackend } from './loader';
import type { GraphicsBackend } from './loader';
import { resolvePresetTint } from './presets';

const RECAPTURE_DEBOUNCE_MS = 120;

function readStoredPreference(): LiquidGlassPreference {
  try {
    const value = window.localStorage.getItem('berry:ui:liquid-glass');
    return value === 'css' ? 'css' : 'auto';
  } catch {
    return 'auto';
  }
}

function matchesMedia(query: string): boolean {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
    return false;
  }
  return window.matchMedia(query).matches;
}

function subscribeMedia(query: string, onChange: (matches: boolean) => void): () => void {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
    return () => undefined;
  }
  const mql = window.matchMedia(query);
  const handler = (event: MediaQueryListEvent) => onChange(event.matches);
  mql.addEventListener('change', handler);
  return () => mql.removeEventListener('change', handler);
}

/** Определяет текущую активную тему прямо по `data-theme` на `:root` и системной схеме. */
function readResolvedTheme(): 'light' | 'dark' {
  if (typeof document !== 'undefined') {
    const attr = document.documentElement.getAttribute('data-theme');
    if (attr === 'dark' || attr === 'light') {
      return attr;
    }
  }
  return matchesMedia('(prefers-color-scheme: dark)') ? 'dark' : 'light';
}

export interface LiquidGlassProviderProps {
  children: ReactNode;
}

/**
 * Провайдер оптического слоя «Жидкое стекло» (design.md, D3).
 *
 * Отслеживает `prefers-reduced-transparency`, `prefers-reduced-motion`, подтверждённый
 * графический бэкенд (`WebGPU` с реальным адаптером → `WebGL2` → `WebGL` → `CSS`),
 * смену `data-theme` на `:root` (без обратной зависимости `design/` → `app/`) и несекретное
 * UI-предпочтение `berry:ui:liquid-glass`.
 */
export function LiquidGlassProvider({ children }: LiquidGlassProviderProps) {
  const [resolvedTheme, setResolvedTheme] = useState<'light' | 'dark'>(readResolvedTheme);
  const [preference, setPreferenceState] = useState<LiquidGlassPreference>(readStoredPreference);
  const [backend, setBackend] = useState<GraphicsBackend>(detectGraphicsBackend);
  const [backendChecked, setBackendChecked] = useState<boolean>(() => !hasWebGPUApi());
  const [backendFailed, setBackendFailed] = useState(false);
  const [reducedTransparency, setReducedTransparency] = useState(() =>
    matchesMedia('(prefers-reduced-transparency: reduce)'),
  );
  const [reducedMotion, setReducedMotion] = useState(() =>
    matchesMedia('(prefers-reduced-motion: reduce)'),
  );
  const [finePointer, setFinePointer] = useState(() =>
    matchesMedia('(hover: hover) and (pointer: fine)'),
  );

  const lensesRef = useRef<Map<string, RegisteredLiquidLens>>(new Map());
  const recaptureTimersRef = useRef<Map<string, number>>(new Map());

  // Асинхронная проверка WebGPU-адаптера до первой загрузки `liquid-gl`, чтобы в браузерах
  // с `navigator.gpu` без адаптера и без WebGL чанк не загружался впустую.
  useEffect(() => {
    if (backendChecked) {
      return undefined;
    }
    let cancelled = false;
    void resolveGraphicsBackend().then((resolved) => {
      if (!cancelled) {
        setBackend(resolved);
        setBackendChecked(true);
      }
    });
    return () => {
      cancelled = true;
    };
  }, [backendChecked]);

  // Подписка на смену темы через `data-theme` на `:root` и системную схему `prefers-color-scheme`.
  useEffect(() => {
    const syncTheme = () => setResolvedTheme(readResolvedTheme());
    const cleanups: Array<() => void> = [
      subscribeMedia('(prefers-reduced-transparency: reduce)', setReducedTransparency),
      subscribeMedia('(prefers-reduced-motion: reduce)', setReducedMotion),
      subscribeMedia('(hover: hover) and (pointer: fine)', setFinePointer),
      subscribeMedia('(prefers-color-scheme: dark)', syncTheme),
    ];

    if (typeof document !== 'undefined' && typeof MutationObserver !== 'undefined') {
      const observer = new MutationObserver(syncTheme);
      observer.observe(document.documentElement, {
        attributes: true,
        attributeFilter: ['data-theme'],
      });
      cleanups.push(() => observer.disconnect());
    }

    return () => {
      for (const cleanup of cleanups) {
        cleanup();
      }
    };
  }, []);

  useEffect(() => {
    const timers = recaptureTimersRef.current;
    return () => {
      for (const timer of timers.values()) {
        window.clearTimeout(timer);
      }
      timers.clear();
    };
  }, []);

  const setPreference = useCallback((next: LiquidGlassPreference) => {
    try {
      if (next === 'auto') {
        window.localStorage.removeItem('berry:ui:liquid-glass');
      } else {
        window.localStorage.setItem('berry:ui:liquid-glass', next);
      }
    } catch {
      // Хранилище недоступно: выбор действует до перезагрузки страницы.
    }
    setPreferenceState(next);
  }, []);

  const reportBackendFailure = useCallback(() => {
    setBackendFailed(true);
    setBackend('css');
  }, []);

  const runRecaptureNow = useCallback((snapshotSelector?: string) => {
    const renderers = new Set<LiquidGLRenderer>();
    for (const lens of lensesRef.current.values()) {
      if (snapshotSelector && lens.snapshot !== snapshotSelector) {
        continue;
      }
      if (lens.instance.renderer && typeof lens.instance.renderer.captureSnapshot === 'function') {
        renderers.add(lens.instance.renderer);
      }
    }
    for (const renderer of renderers) {
      try {
        void renderer.captureSnapshot?.();
      } catch {
        // Неудачный переснимок не должен ронять UI.
      }
    }
  }, []);

  const requestRecapture = useCallback(
    (snapshotSelector?: string) => {
      if (typeof window === 'undefined') {
        return;
      }
      const key = snapshotSelector ?? '*';
      const existing = recaptureTimersRef.current.get(key);
      if (existing !== undefined) {
        window.clearTimeout(existing);
      }
      const timer = window.setTimeout(() => {
        recaptureTimersRef.current.delete(key);
        runRecaptureNow(snapshotSelector);
      }, RECAPTURE_DEBOUNCE_MS);
      recaptureTimersRef.current.set(key, timer);
    },
    [runRecaptureNow],
  );

  const registerLens = useCallback((lens: RegisteredLiquidLens) => {
    lensesRef.current.set(lens.id, lens);
    return () => {
      const current = lensesRef.current.get(lens.id);
      if (current === lens) {
        lensesRef.current.delete(lens.id);
      }
    };
  }, []);

  const effectiveMode: LiquidGlassEffectiveMode = useMemo(() => {
    if (reducedTransparency) {
      return 'matte';
    }
    if (
      preference === 'css' ||
      reducedMotion ||
      backendFailed ||
      !backendChecked ||
      backend === 'css'
    ) {
      return 'css';
    }
    return 'optical';
  }, [backend, backendChecked, backendFailed, preference, reducedMotion, reducedTransparency]);

  // Синхронизация tint-токенов и снимка фона всех активных линз при смене темы.
  useEffect(() => {
    if (effectiveMode !== 'optical' || lensesRef.current.size === 0) {
      return undefined;
    }
    const rafId = window.requestAnimationFrame(() => {
      for (const lens of lensesRef.current.values()) {
        const nextTint = resolvePresetTint(lens.preset);
        try {
          lens.instance.setTint(nextTint);
        } catch {
          // Игнорируем ошибку, если линза успела размонтироваться.
        }
      }
      requestRecapture();
    });
    return () => window.cancelAnimationFrame(rafId);
  }, [effectiveMode, requestRecapture, resolvedTheme]);

  const value = useMemo<LiquidGlassApi>(
    () => ({
      preference,
      effectiveMode,
      backend: backendFailed ? 'css' : backend,
      canFluidInteract: effectiveMode === 'optical' && finePointer,
      setPreference,
      requestRecapture,
      registerLens,
      reportBackendFailure,
    }),
    [
      backend,
      backendFailed,
      effectiveMode,
      finePointer,
      preference,
      registerLens,
      reportBackendFailure,
      requestRecapture,
      setPreference,
    ],
  );

  return <LiquidGlassContext.Provider value={value}>{children}</LiquidGlassContext.Provider>;
}
