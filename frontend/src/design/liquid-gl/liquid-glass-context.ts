import { createContext, useContext } from 'react';
import type { LiquidGLInstance } from 'liquid-gl';

import type { GraphicsBackend } from './loader';
import type { LiquidGlassPreset } from './presets';

export type LiquidGlassPreference = 'auto' | 'css';
export type LiquidGlassEffectiveMode = 'optical' | 'css' | 'matte';

/** Несекретный ключ пользовательского режима оптического стекла (ARCH-FE-002). */
export const LIQUID_GLASS_STORAGE_KEY = 'berry:ui:liquid-glass';

export const LIQUID_GLASS_LABELS: Record<LiquidGlassPreference, string> = {
  auto: 'Авто (WebGPU/WebGL)',
  css: 'Упрощённое (CSS)',
};

export interface RegisteredLiquidLens {
  id: string;
  preset: LiquidGlassPreset;
  snapshot: string;
  instance: LiquidGLInstance;
}

export interface LiquidGlassApi {
  /** Пользовательская настройка режима стекла (`berry:ui:liquid-glass`). */
  preference: LiquidGlassPreference;
  /** Итоговый режим с учётом GPU, `prefers-reduced-motion` и `prefers-reduced-transparency`. */
  effectiveMode: LiquidGlassEffectiveMode;
  /** Доступный графический бэкенд браузера. */
  backend: GraphicsBackend;
  /** Разрешено ли вязкое взаимодействие с курсором (`interaction: 'fluid'`). */
  canFluidInteract: boolean;
  /** Переключить пользовательский режим стекла. */
  setPreference: (next: LiquidGlassPreference) => void;
  /** Зарегистрировать активную линзу для синхронизации темы и переснимков. */
  registerLens: (lens: RegisteredLiquidLens) => () => void;
  /** Дебаунсенный запрос переснимка фона для указанного `snapshot` или всех линз. */
  requestRecapture: (snapshotSelector?: string) => void;
  /** Зафиксировать рантайм-отказ GPU-рендерера и перевести провайдер в CSS-режим. */
  reportBackendFailure: () => void;
}

export const LiquidGlassContext = createContext<LiquidGlassApi>({
  preference: 'auto',
  effectiveMode: 'css',
  backend: 'css',
  canFluidInteract: false,
  setPreference: () => undefined,
  registerLens: () => () => undefined,
  requestRecapture: () => undefined,
  reportBackendFailure: () => undefined,
});

export function useLiquidGlass(): LiquidGlassApi {
  return useContext(LiquidGlassContext);
}
