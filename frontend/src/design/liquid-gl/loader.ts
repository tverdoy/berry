import type { LiquidGLFactory } from 'liquid-gl';

export type GraphicsBackend = 'webgpu' | 'webgl2' | 'webgl' | 'css';

declare global {
  interface Window {
    __liquidGLNoWebGL__?: boolean;
  }
}

interface NavigatorGpuLike {
  requestAdapter?: () => Promise<unknown>;
}

let cachedPromise: Promise<LiquidGLFactory | null> | null = null;
let cachedBackend: GraphicsBackend | null = null;
let cachedBackendPromise: Promise<GraphicsBackend> | null = null;

/** Проверяет наличие WebGPU API (наличие объекта ещё не гарантирует доступный адаптер). */
export function hasWebGPUApi(): boolean {
  if (typeof window === 'undefined' || window.__liquidGLNoWebGL__ === true) {
    return false;
  }
  if (typeof navigator === 'undefined' || !('gpu' in navigator)) {
    return false;
  }
  const gpu = (navigator as Navigator & { gpu?: NavigatorGpuLike }).gpu;
  return Boolean(gpu && typeof gpu.requestAdapter === 'function');
}

/** Синхронная проверка WebGL2/WebGL без ложного срабатывания по наличию `navigator.gpu`. */
export function detectWebGLBackend(): 'webgl2' | 'webgl' | 'css' {
  if (typeof window === 'undefined' || typeof document === 'undefined') {
    return 'css';
  }
  if (window.__liquidGLNoWebGL__ === true) {
    return 'css';
  }
  try {
    const probe = document.createElement('canvas');
    if (probe.getContext('webgl2')) {
      return 'webgl2';
    }
    if (probe.getContext('webgl')) {
      return 'webgl';
    }
  } catch {
    // В тестовых средах вроде jsdom `getContext` может бросать или возвращать null.
  }
  return 'css';
}

/**
 * Возвращает лучший подтверждённый синхронно графический бэкенд.
 *
 * После завершения `resolveGraphicsBackend()` возвращает закэшированный итог
 * (включая `'webgpu'`, если адаптер реально доступен); до этого опирается на
 * синхронный WebGL-зонд, чтобы не обещать `webgpu` без адаптера.
 */
export function detectGraphicsBackend(): GraphicsBackend {
  if (typeof window !== 'undefined' && window.__liquidGLNoWebGL__ === true) {
    cachedBackend = 'css';
    return 'css';
  }
  if (cachedBackend !== null) {
    return cachedBackend;
  }
  return detectWebGLBackend();
}

/**
 * Асинхронно подтверждает лучший доступный графический бэкенд:
 * сначала запрашивает реальный WebGPU-адаптер (`navigator.gpu.requestAdapter()`),
 * и только при его отсутствии опускается к `webgl2` → `webgl` → `css`.
 */
export function resolveGraphicsBackend(): Promise<GraphicsBackend> {
  if (typeof window !== 'undefined' && window.__liquidGLNoWebGL__ === true) {
    cachedBackend = 'css';
    return Promise.resolve('css');
  }
  if (cachedBackend !== null) {
    return Promise.resolve(cachedBackend);
  }
  if (cachedBackendPromise) {
    return cachedBackendPromise;
  }
  cachedBackendPromise = (async (): Promise<GraphicsBackend> => {
    if (hasWebGPUApi()) {
      try {
        const gpu = (navigator as Navigator & { gpu?: NavigatorGpuLike }).gpu;
        const adapter = await gpu?.requestAdapter?.();
        if (adapter) {
          cachedBackend = 'webgpu';
          return 'webgpu';
        }
      } catch {
        // Отказ WebGPU-адаптера — переходим к проверке WebGL2/WebGL.
      }
    }
    const fallback = detectWebGLBackend();
    cachedBackend = fallback;
    return fallback;
  })();
  return cachedBackendPromise;
}

/**
 * Ленивый загрузчик `liquid-gl`: Vite выносит пакет в отдельный чанк `liquid-gl`
 * и подгружает его только при активном оптическом режиме и смонтированной линзе.
 */
export function loadLiquidGL(): Promise<LiquidGLFactory | null> {
  if (cachedPromise) {
    return cachedPromise;
  }
  cachedPromise = import('liquid-gl')
    .then((mod) => {
      const fn = mod?.default;
      return typeof fn === 'function' ? fn : null;
    })
    .catch(() => null);
  return cachedPromise;
}

/** Сброс кэша загрузчика и детектора для изолированных unit-тестов. */
export function __resetLiquidGLLoaderForTests(): void {
  cachedPromise = null;
  cachedBackend = null;
  cachedBackendPromise = null;
}
