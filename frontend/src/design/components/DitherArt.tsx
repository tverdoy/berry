import { useEffect, useRef } from 'react';

/** Матрица Bayer 8×8: пороги упорядоченного дизеринга (design.md, D4, D11). */
const BAYER_8 = [
  0, 32, 8, 40, 2, 34, 10, 42, 48, 16, 56, 24, 50, 18, 58, 26, 12, 44, 4, 36, 14, 46, 6, 38, 60, 28,
  52, 20, 62, 30, 54, 22, 3, 35, 11, 43, 1, 33, 9, 41, 51, 19, 59, 27, 49, 17, 57, 25, 15, 47, 7,
  39, 13, 45, 5, 37, 63, 31, 55, 23, 61, 29, 53, 21,
].map((value) => (value + 0.5) / 64);

/** Размер пикселя иллюстрации в CSS-пикселях. */
const PIXEL = 3;
const FRAME_MS = 1000 / 24;

type Rgb = [number, number, number];

/** Цвет CSS-переменной темы в RGB: значения читаются из вычисленного стиля. */
function readColor(element: Element, name: string, fallback: Rgb): Rgb {
  const probe = document.createElement('span');
  probe.style.color = `var(${name})`;
  probe.style.display = 'none';
  element.appendChild(probe);
  const value = getComputedStyle(probe).color;
  probe.remove();
  const match = /rgba?\((\d+),\s*(\d+),\s*(\d+)/.exec(value);
  return match ? [Number(match[1]), Number(match[2]), Number(match[3])] : fallback;
}

export interface DitherArtProps {
  className?: string;
}

/**
 * Дизер-иллюстрация экрана входа: шар-«ягода» с вращающимся светом на поле
 * волн, проквантованный Bayer 8×8 в 1/3 разрешения (спека `app-shell`).
 *
 * 24 кадра в секунду, пауза при скрытой вкладке и вне вьюпорта, статичный кадр
 * при `prefers-reduced-motion`. Цвета — чернила, бумага и сигнал текущей темы.
 */
export function DitherArt({ className }: DitherArtProps) {
  const canvasRef = useRef<HTMLCanvasElement>(null);

  useEffect(() => {
    const canvas = canvasRef.current;
    const context = canvas?.getContext('2d');
    if (!canvas || !context) {
      return undefined;
    }
    const reduced = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches ?? false;
    let ink: Rgb = [14, 16, 18];
    let paper: Rgb = [235, 237, 239];
    let signal: Rgb = [16, 185, 129];
    let width = 0;
    let height = 0;
    let image: ImageData | null = null;
    let frame = 0;
    let visible = true;
    let last = 0;
    let time = reduced ? 2.4 : 0;

    const readPalette = () => {
      ink = readColor(canvas, '--color-text', ink);
      paper = readColor(canvas, '--color-surface-sunken', paper);
      signal = readColor(canvas, '--color-accent', signal);
    };

    const resize = () => {
      const rect = canvas.getBoundingClientRect();
      width = Math.max(1, Math.floor(rect.width / PIXEL));
      height = Math.max(1, Math.floor(rect.height / PIXEL));
      canvas.width = width;
      canvas.height = height;
      image = context.createImageData(width, height);
    };

    const render = (t: number) => {
      if (!image) return;
      const data = image.data;
      const cx = width * 0.56;
      const cy = height * 0.42;
      const radius = Math.min(width, height) * 0.3;
      // Свет обходит шар по кругу: тень ползёт по поверхности.
      const lx = Math.cos(t * 0.35) * 0.8;
      const ly = -0.55 + Math.sin(t * 0.35) * 0.25;
      const lz = 0.6;
      const llen = Math.hypot(lx, ly, lz);
      // В тёмной теме фон — уголь, светлые блики — мел; в светлой — бумага и чернила.
      const paperLuma = paper[0] * 0.299 + paper[1] * 0.587 + paper[2] * 0.114;
      const inkLuma = ink[0] * 0.299 + ink[1] * 0.587 + ink[2] * 0.114;
      const isDark = paperLuma < inkLuma;
      const bright = isDark ? ink : paper;
      const dark = isDark ? paper : ink;

      for (let y = 0; y < height; y += 1) {
        for (let x = 0; x < width; x += 1) {
          const index = (y * width + x) * 4;
          const threshold = BAYER_8[(y & 7) * 8 + (x & 7)] ?? 0.5;
          const dx = (x - cx) / radius;
          const dy = (y - cy) / radius;
          const d2 = dx * dx + dy * dy;
          let value: number;
          let accent = false;
          if (d2 <= 1) {
            const dz = Math.sqrt(1 - d2);
            const lambert = Math.max(0, (dx * lx + dy * ly + dz * lz) / llen);
            const bands = 0.06 * Math.sin((dy + t * 0.05) * 18 + dx * 4);
            value = 0.08 + lambert * 0.92 + bands;
            // Контровой свет: тонкий сигнальный ободок на теневой стороне.
            const rim = 1 - dz;
            accent = rim > 0.78 && lambert < 0.12 && threshold < 0.55;
          } else {
            // Поле: медленные волны; в тёмной теме фон спокойный угольный с мягким свечением.
            const wave =
              Math.sin(x * 0.045 + t * 0.6) * Math.cos(y * 0.05 - t * 0.4) * 0.5 +
              Math.sin((x + y) * 0.02 - t * 0.3) * 0.5;
            const fall = y / height;
            const shadow = Math.max(0, 1 - Math.hypot(dx - 0.25, dy - 1.25) * 0.9);
            value = isDark
              ? 0.06 + (1 - fall) * 0.22 + (wave + 1) * 0.06 - shadow * 0.14
              : 0.98 - fall * 0.32 - (wave + 1) * 0.08 - shadow * 0.5;
          }
          const lit = value > threshold;
          const color = accent ? signal : lit ? bright : dark;
          data[index] = color[0];
          data[index + 1] = color[1];
          data[index + 2] = color[2];
          data[index + 3] = 255;
        }
      }
      context.putImageData(image, 0, 0);
    };

    const loop = (now: number) => {
      frame = window.requestAnimationFrame(loop);
      if (!visible || document.hidden || now - last < FRAME_MS) {
        return;
      }
      time += (now - (last || now)) / 1000;
      last = now;
      render(time);
    };

    readPalette();
    resize();
    render(time);

    const resizeObserver = new ResizeObserver(() => {
      resize();
      render(time);
    });
    resizeObserver.observe(canvas);
    const intersection = new IntersectionObserver((entries) => {
      visible = entries.some((entry) => entry.isIntersecting);
    });
    intersection.observe(canvas);
    // Смена темы: палитра перечитывается, кадр перерисовывается.
    const themeObserver = new MutationObserver(() => {
      readPalette();
      render(time);
    });
    themeObserver.observe(document.documentElement, {
      attributes: true,
      attributeFilter: ['data-theme'],
    });
    const scheme = window.matchMedia?.('(prefers-color-scheme: dark)');
    const handleScheme = () => {
      readPalette();
      render(time);
    };
    scheme?.addEventListener('change', handleScheme);

    if (!reduced) {
      frame = window.requestAnimationFrame(loop);
    }

    return () => {
      window.cancelAnimationFrame(frame);
      resizeObserver.disconnect();
      intersection.disconnect();
      themeObserver.disconnect();
      scheme?.removeEventListener('change', handleScheme);
    };
  }, []);

  return (
    <canvas
      ref={canvasRef}
      className={['bd-dither-art', className ?? ''].filter(Boolean).join(' ')}
      aria-hidden="true"
      data-testid="dither-art"
    />
  );
}
