function parseZIndex(style: CSSStyleDeclaration): number | null {
  if (style.position === 'static' || style.zIndex === 'auto' || style.zIndex === '') {
    return null;
  }
  const parsed = Number.parseInt(style.zIndex, 10);
  return Number.isNaN(parsed) ? null : parsed;
}

function createsIsolatedStackingContext(style: CSSStyleDeclaration): boolean {
  if (style.isolation === 'isolate') {
    return true;
  }
  if (style.transform && style.transform !== 'none') {
    return true;
  }
  if (style.filter && style.filter !== 'none') {
    return true;
  }
  if (style.opacity && Number.parseFloat(style.opacity) < 1) {
    return true;
  }
  return false;
}

/**
 * Вычисляет безопасный `zIndex` для `<canvas>` библиотеки `liquidGL`.
 *
 * `liquidGL` монтирует `<canvas>` в ближайшего `fixed`/`sticky` предка (включая сам хост,
 * если он `fixed`/`sticky`) либо в `document.body`, и выставляет ему локальный слой
 * `canvas.style.zIndex = (zIndex - anchorZ) - 1`. Расчёт относительно якоря гарантирует,
 * что `<canvas>` всегда окажется ровно на 1 ниже хоста (выше подложки-скрима `-1`, но
 * строго позади интерактивного контента и текста хоста).
 *
 * Если предок между хостом и якорем зажимает хост в stacking context уровня `<= 0`
 * (например, `z-index: 0` или `isolation: isolate`), возвращает `null` — в этом случае
 * хост безопасно остаётся на базовом CSS-стекле, а `<canvas>` никогда не перекрывает текст.
 */
export function resolveSafeLensZIndex(lensEl: HTMLElement, requestedZIndex: number): number | null {
  if (typeof window === 'undefined') {
    return requestedZIndex;
  }
  const host = lensEl.parentElement;
  if (!host) {
    return requestedZIndex;
  }

  const hostStyle = window.getComputedStyle(host);
  if (hostStyle.position === 'fixed' || hostStyle.position === 'sticky') {
    const anchorZ = parseZIndex(hostStyle) ?? 0;
    return anchorZ + 2;
  }

  let node: HTMLElement | null = host;
  let outermostLocalZ: number | null = null;
  let trappedAtZero = false;
  let fixedAnchor: HTMLElement | null = null;

  while (node && node !== document.body) {
    const style = window.getComputedStyle(node);
    if (style.position === 'fixed' || style.position === 'sticky') {
      fixedAnchor = node;
      break;
    }
    const z = parseZIndex(style);
    if (z !== null) {
      outermostLocalZ = z;
      trappedAtZero = z <= 0;
    } else if (node !== host && createsIsolatedStackingContext(style)) {
      trappedAtZero = true;
    }
    node = node.parentElement;
  }

  if (trappedAtZero) {
    return null;
  }

  if (fixedAnchor) {
    const anchorZ = parseZIndex(window.getComputedStyle(fixedAnchor)) ?? 0;
    const localZ = outermostLocalZ !== null && outermostLocalZ > 0 ? outermostLocalZ : 3;
    return anchorZ + localZ;
  }

  if (outermostLocalZ !== null && outermostLocalZ > 0 && outermostLocalZ < requestedZIndex) {
    return outermostLocalZ;
  }
  return requestedZIndex;
}
