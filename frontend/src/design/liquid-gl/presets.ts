export type LiquidGlassPreset = 'hero' | 'overlay' | 'popover' | 'pill' | 'dock' | 'accent';
export type LiquidGlassFallback = 'subtle' | 'elevated' | 'accent';

export interface LiquidGlassPresetConfig {
  fallback: LiquidGlassFallback;
  tintToken: string;
  defaultZIndex: number;
  defaultFluid: boolean;
  refraction: number;
  bevelDepth: number;
  bevelWidth: number;
  frost: number;
  aberration: number;
  specular: boolean;
  magnify: number;
  resolution: number;
}

export const FALLBACK_CLASS_MAP: Record<LiquidGlassFallback, string> = {
  subtle: 'bd-glass-subtle',
  elevated: 'bd-glass',
  accent: 'bd-glass-accent',
};

/** Сдержанная калибровка вязкой реакции на курсор для `interaction: 'fluid'`. */
export const FLUID_INTERACTION_PARAMS = {
  interactionStrength: 0.35,
  interactionRadius: 0.32,
  interactionViscosity: 0.65,
} as const;

/**
 * Токенизированные оптические пресеты `liquidGL` для `berry` (design.md, D4).
 *
 * Прямых цветов здесь нет: `tint` читается из `--liquid-tint-*` в `tokens.css`,
 * поэтому светлая, тёмная и системная темы синхронизируются автоматически.
 */
export const LIQUID_GLASS_PRESETS: Record<LiquidGlassPreset, LiquidGlassPresetConfig> = {
  hero: {
    fallback: 'elevated',
    tintToken: '--liquid-tint-hero',
    defaultZIndex: 3,
    defaultFluid: true,
    refraction: 0.018,
    bevelDepth: 0.095,
    bevelWidth: 0.16,
    frost: 3.2,
    aberration: 0.14,
    specular: true,
    magnify: 1.02,
    resolution: 1.5,
  },
  overlay: {
    fallback: 'elevated',
    tintToken: '--liquid-tint-overlay',
    defaultZIndex: 50,
    defaultFluid: false,
    refraction: 0.008,
    bevelDepth: 0.075,
    bevelWidth: 0.11,
    frost: 5.0,
    aberration: 0.05,
    specular: true,
    magnify: 1.0,
    resolution: 1.25,
  },
  popover: {
    fallback: 'elevated',
    tintToken: '--liquid-tint-popover',
    defaultZIndex: 40,
    defaultFluid: false,
    refraction: 0.01,
    bevelDepth: 0.08,
    bevelWidth: 0.13,
    frost: 4.2,
    aberration: 0.06,
    specular: true,
    magnify: 1.0,
    resolution: 1.25,
  },
  pill: {
    fallback: 'elevated',
    tintToken: '--liquid-tint-pill',
    defaultZIndex: 60,
    defaultFluid: false,
    refraction: 0.014,
    bevelDepth: 0.09,
    bevelWidth: 0.18,
    frost: 3.0,
    aberration: 0.1,
    specular: true,
    magnify: 1.03,
    resolution: 1.5,
  },
  dock: {
    fallback: 'elevated',
    tintToken: '--liquid-tint-dock',
    defaultZIndex: 10,
    defaultFluid: false,
    refraction: 0.012,
    bevelDepth: 0.085,
    bevelWidth: 0.15,
    frost: 3.6,
    aberration: 0.08,
    specular: true,
    magnify: 1.02,
    resolution: 1.5,
  },
  accent: {
    fallback: 'accent',
    tintToken: '--liquid-tint-accent',
    defaultZIndex: 3,
    defaultFluid: true,
    refraction: 0.012,
    bevelDepth: 0.085,
    bevelWidth: 0.14,
    frost: 3.8,
    aberration: 0.08,
    specular: true,
    magnify: 1.01,
    resolution: 1.5,
  },
};

/** Читает актуальное значение CSS-токена `--liquid-tint-*` из `:root`. */
export function resolvePresetTint(preset: LiquidGlassPreset): string | null {
  if (typeof window === 'undefined' || typeof document === 'undefined') {
    return null;
  }
  const token = LIQUID_GLASS_PRESETS[preset].tintToken;
  const value = window.getComputedStyle(document.documentElement).getPropertyValue(token).trim();
  return value || null;
}
