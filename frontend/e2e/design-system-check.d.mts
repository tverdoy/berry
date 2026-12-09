/**
 * Типы модуля проверки дизайн-языка (design-system-check.mjs).
 * Модуль написан на JavaScript, чтобы его можно было запускать обычным
 * `node e2e/design-system-check.mjs` без сборки.
 */

export interface Violation {
    file: string;
    line: number;
    kind: string;
    snippet: string;
    message: string;
}

export interface Rgb {
    r: number;
    g: number;
    b: number;
}

export interface PaletteReport {
    errors: Violation[];
    warnings: Violation[];
    themes: {
        light: Map<string, string>;
        dark: Map<string, string>;
    };
}

export interface DesignCheckReport {
    errors: Violation[];
    warnings: Violation[];
    palette: PaletteReport;
}

export const FRONTEND_DIR: string;
export const SRC_DIR: string;
export const DESIGN_DIR: string;
export const SURFACES_DIR: string;
export const TOKENS_REL: string;
export const FONTS_REL: string;
export const PATTERNS_REL: string;
export const DITHER_REL: string;
export const GLASS_REL: string;

export function findColorViolations(file: string, text: string): Violation[];
export function findSizeViolations(file: string, text: string): Violation[];
export function findGradientViolations(file: string, text: string): Violation[];
export function findBlurViolations(file: string, text: string): Violation[];
export function parseHexColor(value: string): Rgb | null;
export function relativeLuminance(color: Rgb): number;
export function contrastRatio(first: Rgb, second: Rgb): number;
export function checkPalette(tokensText: string): PaletteReport;
export function runDesignChecks(): DesignCheckReport;
