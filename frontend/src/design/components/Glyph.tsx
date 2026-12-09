import type { CSSProperties } from 'react';

import { GLYPHS, framePath } from '../glyphs';
import type { GlyphName } from '../glyphs';

export type GlyphSize = 'sm' | 'md' | 'lg' | 'xl' | 'hero';

export interface GlyphProps {
  name: GlyphName;
  size?: GlyphSize;
  /** Подпись для экранных дикторов; без неё глиф декоративный. */
  label?: string;
  className?: string;
}

/**
 * Битмап-глиф 8×8 (design.md, D5).
 *
 * Пиксели рисуются цветом текста (`currentColor`), края — без сглаживания.
 * Многокадровые глифы анимируются шагами, при `prefers-reduced-motion`
 * виден только первый кадр.
 */
export function Glyph({ name, size = 'md', label, className }: GlyphProps) {
  const frames = GLYPHS[name];
  const animated = frames.length > 1;
  const classes = [
    'bd-glyph',
    `bd-glyph--${size}`,
    animated ? `bd-glyph--frames-${frames.length}` : '',
    className ?? '',
  ]
    .filter(Boolean)
    .join(' ');

  return (
    <svg
      className={classes}
      viewBox="0 0 8 8"
      shapeRendering="crispEdges"
      role={label ? 'img' : undefined}
      aria-label={label}
      aria-hidden={label ? undefined : true}
      focusable="false"
      data-glyph={name}
    >
      {frames.map((frame, index) => (
        <path
          key={index}
          className={animated ? 'bd-glyph__frame' : undefined}
          style={animated ? ({ '--frame': index } as CSSProperties) : undefined}
          d={framePath(frame)}
        />
      ))}
    </svg>
  );
}
