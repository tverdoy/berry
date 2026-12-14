declare module 'liquid-gl' {
  export type LiquidGLEngine = 'auto' | 'webgpu' | 'webgl2' | 'webgl';
  export type LiquidGLInteraction = 'none' | 'fluid';
  export type LiquidGLReveal = 'none' | 'fade';

  export interface LiquidGLRenderer {
    captureSnapshot?: () => Promise<void> | void;
    render?: () => void;
    canvas?: HTMLCanvasElement;
    snapshotTarget?: Element;
    _backendFailed?: boolean;
    _backendReady?: Promise<boolean>;
  }

  export interface LiquidGLInstance {
    el?: HTMLElement;
    renderer: LiquidGLRenderer | null;
    options: Record<string, unknown>;
    destroy: () => void;
    setTint: (value: string | null) => unknown;
    setDraggable?: (enabled: boolean) => void;
    setTilt?: (enabled: boolean) => void;
    updateMetrics?: () => void;
    clearDrag?: () => void;
  }

  export interface LiquidGLCallbacks {
    init?: (instance: LiquidGLInstance) => void;
  }

  export interface LiquidGLOptions {
    engine?: LiquidGLEngine;
    snapshot?: string;
    target: string;
    resolution?: number;
    zIndex?: number;
    content?: string | boolean;
    refraction?: number;
    aberration?: number;
    bevelDepth?: number;
    bevelWidth?: number;
    frost?: number;
    shadow?: boolean;
    specular?: boolean;
    reveal?: LiquidGLReveal;
    tilt?: boolean;
    tiltFactor?: number;
    tiltEase?: number;
    draggable?: boolean;
    interaction?: LiquidGLInteraction;
    interactionStrength?: number;
    interactionRadius?: number;
    interactionViscosity?: number;
    magnify?: number;
    tint?: string | null;
    helper?: boolean;
    on?: LiquidGLCallbacks;
  }

  export interface LiquidGLFactory {
    (options: LiquidGLOptions): LiquidGLInstance | LiquidGLInstance[] | undefined;
    registerDynamic?: (elements: string | Element | Element[] | NodeList) => void;
    syncWith?: (config?: Record<string, unknown>) => unknown;
  }

  const liquidGL: LiquidGLFactory;
  export default liquidGL;
}
