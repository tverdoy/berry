import { forwardRef, useEffect, useId, useRef, useState } from 'react';
import type { HTMLAttributes, ReactNode, Ref } from 'react';
import type { LiquidGLInstance } from 'liquid-gl';

import { useLiquidGlass } from './liquid-glass-context';
import { loadLiquidGL } from './loader';
import {
  FALLBACK_CLASS_MAP,
  FLUID_INTERACTION_PARAMS,
  LIQUID_GLASS_PRESETS,
  resolvePresetTint,
} from './presets';
import type { LiquidGlassFallback, LiquidGlassPreset } from './presets';
import { resolveSafeLensZIndex } from './z-index';
import './liquid-glass.css';

export type LiquidGlassState = 'css' | 'loading' | 'active';

export type LiquidGlassElement = 'div' | 'section' | 'aside' | 'header' | 'button' | 'li';

export interface LiquidGlassProps extends HTMLAttributes<HTMLElement> {
  /** Оптический пресет (`hero`, `overlay`, `popover`, `pill`, `dock`, `accent`). */
  preset: LiquidGlassPreset;
  /** CSS-класс базового стекла на первый кадр и при деградации. */
  fallback?: LiquidGlassFallback;
  /** CSS-селектор контейнера-подложки для оптического снимка. */
  snapshot?: string;
  /** Явный `zIndex` линзы (синхронизирован с токенами слоёв `tokens.css`). */
  zIndex?: number;
  /** Включает вязкую реакцию на курсор (`interaction: 'fluid'` на точном указателе). */
  fluid?: boolean;
  /** Полиморфный HTML-тег хоста (по умолчанию `div`). */
  as?: LiquidGlassElement;
  /** Атрибут `type` для `as="button"`. */
  type?: 'button' | 'submit' | 'reset';
  /** Атрибут `disabled` для `as="button"`. */
  disabled?: boolean;
  /** Отключает активацию оптической линзы (оставляя CSS-стекло). */
  opticalDisabled?: boolean;
  children?: ReactNode;
}

function normalizeInstance(
  raw: LiquidGLInstance | LiquidGLInstance[] | null | undefined,
): LiquidGLInstance | null {
  if (!raw) {
    return null;
  }
  if (Array.isArray(raw)) {
    return raw[0] ?? null;
  }
  return raw;
}

/**
 * Единый неразрушающий примитив оптического стекла `liquidGL` поверх CSS `.bd-glass*` (D2).
 *
 * Первый кадр всегда рисуется базовым CSS-стеклом без FOUC. Когда доступны WebGPU/WebGL
 * и не активны режимы `prefers-reduced-motion` / `prefers-reduced-transparency` / CSS-режим,
 * компонент лениво подгружает `liquid-gl` и привязывает линзу к внутреннему неинтерактивному
 * узлу `.bd-liquid-lens` (`content: false`, `pointer-events: none`), сохраняя клики, фокус,
 * выделение текста и `data-testid` на дочернем контенте React.
 */
export const LiquidGlass = forwardRef<HTMLElement, LiquidGlassProps>(function LiquidGlass(
  {
    preset,
    fallback,
    snapshot = 'body',
    zIndex,
    fluid,
    as = 'div',
    type,
    disabled,
    opticalDisabled = false,
    className,
    children,
    ...rest
  },
  forwardedRef,
) {
  const { effectiveMode, canFluidInteract, registerLens, reportBackendFailure } = useLiquidGlass();
  const rawId = useId();
  const lensId = `lg-${rawId.replace(/[^a-zA-Z0-9_-]/g, '')}`;
  const lensRef = useRef<HTMLSpanElement>(null);
  const [state, setState] = useState<LiquidGlassState>('css');

  const config = LIQUID_GLASS_PRESETS[preset];
  const effectiveFallback = fallback ?? config.fallback;
  const requestedZIndex = zIndex ?? config.defaultZIndex;
  const useFluid = (fluid ?? config.defaultFluid) && canFluidInteract;
  const shouldActivate = effectiveMode === 'optical' && !opticalDisabled;

  useEffect(() => {
    if (!shouldActivate) {
      setState('css');
      return undefined;
    }

    let cancelled = false;
    let rafId = 0;
    let instance: LiquidGLInstance | null = null;
    let unregister: (() => void) | null = null;

    setState('loading');

    const initLens = async () => {
      const factory = await loadLiquidGL();
      if (cancelled || !factory || !lensRef.current) {
        if (!cancelled) {
          setState('css');
        }
        return;
      }

      const tint = resolvePresetTint(preset);
      const safeZIndex = resolveSafeLensZIndex(lensRef.current, requestedZIndex);
      if (safeZIndex === null) {
        if (!cancelled) {
          setState('css');
        }
        return;
      }
      try {
        const created = normalizeInstance(
          factory({
            target: `[data-liquid-lens-id="${lensId}"]`,
            snapshot,
            content: false,
            shadow: false,
            reveal: 'fade',
            tilt: false,
            draggable: false,
            zIndex: safeZIndex,
            refraction: config.refraction,
            bevelDepth: config.bevelDepth,
            bevelWidth: config.bevelWidth,
            frost: config.frost,
            aberration: config.aberration,
            specular: config.specular,
            magnify: config.magnify,
            resolution: config.resolution,
            interaction: useFluid ? 'fluid' : 'none',
            ...(useFluid ? FLUID_INTERACTION_PARAMS : {}),
            tint,
            on: {
              init(readyInstance) {
                if (cancelled) {
                  try {
                    readyInstance.destroy();
                  } catch {
                    // Игнорируем сбой повторного destroy.
                  }
                  return;
                }
                instance = readyInstance;
                unregister?.();
                unregister = registerLens({
                  id: lensId,
                  preset,
                  snapshot,
                  instance: readyInstance,
                });
                setState('active');
              },
            },
          }),
        );

        if (cancelled) {
          if (created) {
            try {
              created.destroy();
            } catch {
              // Игнорируем ошибку очистки отменённого инстанса.
            }
          }
          return;
        }

        if (!created) {
          setState('css');
          return;
        }

        const handleBackendFailure = () => {
          if (cancelled) {
            return;
          }
          unregister?.();
          unregister = null;
          try {
            created.destroy();
          } catch {
            // Игнорируем сбой очистки отказавшего рендерера.
          }
          if (instance === created) {
            instance = null;
          }
          reportBackendFailure();
          setState('css');
        };

        if (created.renderer?._backendFailed) {
          handleBackendFailure();
          return;
        }

        instance = created;
        if (!unregister) {
          unregister = registerLens({
            id: lensId,
            preset,
            snapshot,
            instance: created,
          });
        }

        if (created.renderer?._backendReady) {
          void created.renderer._backendReady.then(
            (ok) => {
              if (!ok || created.renderer?._backendFailed) {
                handleBackendFailure();
              }
            },
            () => {
              handleBackendFailure();
            },
          );
        }
      } catch {
        if (!cancelled) {
          setState('css');
        }
      }
    };

    rafId = window.requestAnimationFrame(() => {
      void initLens();
    });

    return () => {
      cancelled = true;
      window.cancelAnimationFrame(rafId);
      unregister?.();
      unregister = null;
      if (instance) {
        try {
          instance.destroy();
        } catch {
          // Ошибка очистки WebGL-линзы не должна ронять размонтирование.
        }
        instance = null;
      }
    };
  }, [
    config.aberration,
    config.bevelDepth,
    config.bevelWidth,
    config.frost,
    config.magnify,
    config.refraction,
    config.resolution,
    config.specular,
    lensId,
    preset,
    registerLens,
    reportBackendFailure,
    requestedZIndex,
    shouldActivate,
    snapshot,
    useFluid,
  ]);

  const fallbackClass = FALLBACK_CLASS_MAP[effectiveFallback];
  const combinedClassName = [fallbackClass, 'bd-liquid-host', className].filter(Boolean).join(' ');

  const commonProps = {
    ...rest,
    className: combinedClassName,
    'data-liquid-ignore': '',
    'data-liquid-preset': preset,
    'data-liquid-state': state,
  };

  const lensNode = (
    <span
      ref={lensRef}
      className="bd-liquid-lens"
      data-liquid-lens-id={lensId}
      aria-hidden="true"
    />
  );

  if (as === 'button') {
    return (
      <button
        ref={forwardedRef as Ref<HTMLButtonElement>}
        type={type ?? 'button'}
        disabled={disabled}
        {...commonProps}
      >
        {lensNode}
        {children}
      </button>
    );
  }
  if (as === 'section') {
    return (
      <section ref={forwardedRef as Ref<HTMLElement>} {...commonProps}>
        {lensNode}
        {children}
      </section>
    );
  }
  if (as === 'aside') {
    return (
      <aside ref={forwardedRef as Ref<HTMLElement>} {...commonProps}>
        {lensNode}
        {children}
      </aside>
    );
  }
  if (as === 'header') {
    return (
      <header ref={forwardedRef as Ref<HTMLElement>} {...commonProps}>
        {lensNode}
        {children}
      </header>
    );
  }
  if (as === 'li') {
    return (
      <li ref={forwardedRef as Ref<HTMLLIElement>} {...commonProps}>
        {lensNode}
        {children}
      </li>
    );
  }

  return (
    <div ref={forwardedRef as Ref<HTMLDivElement>} {...commonProps}>
      {lensNode}
      {children}
    </div>
  );
});
