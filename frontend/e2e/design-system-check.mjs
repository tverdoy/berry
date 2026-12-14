/**
 * Проверка дизайн-языка berry: «Liquid Glass + Dither DNA» (change liquid-glass-emerald-design).
 *
 * Модуль решает четыре задачи:
 *  - находит прямые цвета, прямые размеры, неразрешённые градиенты, нетокенизированное
 *    размытие (сырой `backdrop-filter: blur(...)`, `filter: blur(...)`, сырой `box-shadow`);
 *  - проверяет инварианты палитры и геометрии: нейтральная чёрно-белая шкала (spread <= 20),
 *    чистый изумрудный primary (135°..175°), обсидиановый тёмный фон (не #000000),
 *    концентрическая монотонная шкала скруглений, 3 уровня токенов «Жидкого стекла», тайлы Bayer 4×4;
 *  - считает контраст текста (≥ 4.5:1) и границ контролов (≥ 3.0:1) в светлой и тёмной темах,
 *    включая альфа-композитный контраст текста поверх полупрозрачных стеклянных слоёв;
 *  - проверяет отсутствие растровых изображений в дизайн-системе (разрешены локальные шрифты
 *    woff2/ttf и SVG data-URI в tokens.css).
 *
 * Запуск отдельно: node e2e/design-system-check.mjs
 * Из e2e-сценария проверка вызывается теми же функциями.
 */

import { existsSync, readFileSync, readdirSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const MODULE_DIR = path.dirname(fileURLToPath(import.meta.url));

/** Корень пакета frontend. */
export const FRONTEND_DIR = path.resolve(MODULE_DIR, '..');
/** Каталог исходников фронтенда. */
export const SRC_DIR = path.join(FRONTEND_DIR, 'src');
/** Каталог дизайн-системы. */
export const DESIGN_DIR = path.join(SRC_DIR, 'design');
/** Каталог поверхностей. */
export const SURFACES_DIR = path.join(SRC_DIR, 'surfaces');
/** Файл токенов — единственное место, где цвет, размер, стекло и тени задаются явно. */
export const TOKENS_REL = 'src/design/tokens.css';
/** Файл шрифтов — единственное место с локальными url() на woff2/ttf. */
export const FONTS_REL = 'src/design/fonts.css';
/** Файлы структурных примитивов: паттерны, дизер и жидкое стекло. */
export const PATTERNS_REL = 'src/design/patterns.css';
export const DITHER_REL = 'src/design/dither.css';
export const GLASS_REL = 'src/design/glass.css';

const GRADIENT_ALLOWED = new Set([PATTERNS_REL, DITHER_REL, GLASS_REL, TOKENS_REL]);
const TOKEN_GRADIENT_ALLOWED = new Set(['canvas-ambient', 'glass-sheen', 'glass-sheen-accent']);
const SOURCE_EXTENSIONS = new Set(['.css', '.ts', '.tsx']);
const RASTER_EXTENSIONS = new Set([
    '.png',
    '.jpg',
    '.jpeg',
    '.gif',
    '.webp',
    '.avif',
    '.bmp',
    '.ico',
]);

/** Имена цветов CSS: прямой цвет в значении — нарушение. */
const NAMED_COLORS = new Set(
    (
        'aliceblue antiquewhite aqua aquamarine azure beige bisque black blanchedalmond blue blueviolet brown ' +
        'burlywood cadetblue chartreuse chocolate coral cornflowerblue cornsilk crimson cyan darkblue darkcyan ' +
        'darkgoldenrod darkgray darkgreen darkgrey darkkhaki darkmagenta darkolivegreen darkorange darkorchid ' +
        'darkred darksalmon darkseagreen darkslateblue darkslategray darkslategrey darkturquoise darkviolet ' +
        'deeppink deepskyblue dimgray dimgrey dodgerblue firebrick floralwhite forestgreen fuchsia gainsboro ' +
        'ghostwhite gold goldenrod gray green greenyellow grey honeydew hotpink indianred indigo ivory khaki ' +
        'lavender lavenderblush lawngreen lemonchiffon lightblue lightcoral lightcyan lightgoldenrodyellow ' +
        'lightgray lightgreen lightgrey lightpink lightsalmon lightseagreen lightskyblue lightslategray ' +
        'lightslategrey lightsteelblue lightyellow lime limegreen linen magenta maroon mediumaquamarine ' +
        'mediumblue mediumorchid mediumpurple mediumseagreen mediumslateblue mediumspringgreen mediumturquoise ' +
        'mediumvioletred midnightblue mintcream mistyrose moccasin navajowhite navy oldlace olive olivedrab ' +
        'orange orangered orchid palegoldenrod palegreen paleturquoise palevioletred papayawhip peachpuff peru ' +
        'pink plum powderblue purple rebeccapurple red rosybrown royalblue saddlebrown salmon sandybrown ' +
        'seagreen seashell sienna silver skyblue slateblue slategray slategrey snow springgreen steelblue tan ' +
        'teal thistle tomato turquoise violet wheat white whitesmoke yellow yellowgreen'
    ).split(' '),
);

/** Ключевые слова, которые цветом не считаются. */
const COLOR_KEYWORDS = new Set([
    'transparent',
    'currentcolor',
    'inherit',
    'initial',
    'unset',
    'none',
]);

const HEX_PATTERN = /#[0-9a-fA-F]{3,8}\b/g;
const FUNCTIONAL_COLOR_PATTERN = /\b(?:rgba?|hsla?|hwb|lab|lch|oklab|oklch|color-mix|color)\(/g;
const LENGTH_PATTERN = /(\d*\.?\d+)(px|rem|em|pt|pc|in|cm|mm|q|vh|vw|vmin|vmax|ch|ex)\b/g;
const GRADIENT_PATTERN = /\b(?:repeating-)?(?:linear|radial|conic)-gradient\(/g;
const URL_PATTERN = /url\(\s*(['"]?)([^)'"]+)\1\s*\)/g;
const DECLARATION_PATTERN = /^\s*([-a-zA-Z][-a-zA-Z0-9]*)\s*:\s*(.+?);?\s*$/;

/**
 * Нарушение правила дизайн-системы.
 *
 * @typedef {{ file: string, line: number, kind: string, snippet: string, message: string }} Violation
 */

/** Относительный путь файла от каталога frontend. */
function relative(file) {
    return path.relative(FRONTEND_DIR, file).split(path.sep).join('/');
}

/** Рекурсивно собирает исходники. */
function listSourceFiles(dir) {
    if (!existsSync(dir)) {
        return [];
    }
    const files = [];
    for (const entry of readdirSync(dir, { withFileTypes: true })) {
        const full = path.join(dir, entry.name);
        if (entry.isDirectory()) {
            files.push(...listSourceFiles(full));
        } else if (
            SOURCE_EXTENSIONS.has(path.extname(entry.name)) &&
            !entry.name.endsWith('.d.ts')
        ) {
            files.push(full);
        }
    }
    return files;
}

/** Имя и значение строки объявления CSS или null. */
function parseDeclaration(line) {
    const match = DECLARATION_PATTERN.exec(line);
    return match ? { prop: match[1].toLowerCase(), value: match[2] } : null;
}

/**
 * Ищет прямые цвета: hex, цветовые функции и именованные цвета в CSS.
 *
 * @param {string} file
 * @param {string} text
 * @returns {Violation[]}
 */
export function findColorViolations(file, text) {
    const violations = [];
    const lines = text.split(/\r?\n/);
    const isCss = file.endsWith('.css');

    lines.forEach((line, index) => {
        const lineNumber = index + 1;
        const trimmed = line.trim();
        if (trimmed.startsWith('/*') || trimmed.startsWith('*') || trimmed.startsWith('//')) {
            return;
        }
        const withoutUrls = line.replace(/url\([^)]*\)/g, 'url()');

        for (const match of withoutUrls.matchAll(HEX_PATTERN)) {
            violations.push({
                file,
                line: lineNumber,
                kind: 'color',
                snippet: match[0],
                message: 'прямой цвет ' + match[0] + ' вместо токена',
            });
        }

        for (const match of withoutUrls.matchAll(FUNCTIONAL_COLOR_PATTERN)) {
            violations.push({
                file,
                line: lineNumber,
                kind: 'color',
                snippet: match[0],
                message: 'прямой цвет ' + match[0] + ' вместо токена',
            });
        }

        const styleMatch = /style=\{\{([\s\S]*?)\}\}/.exec(line);
        const decl = isCss ? parseDeclaration(line) : null;
        const value = isCss ? (decl?.value ?? null) : styleMatch ? styleMatch[1] : null;
        if (value === null) {
            return;
        }
        const cleaned =
            isCss && decl?.prop === 'content' ? value.replace(/'[^']*'|"[^"]*"/g, '') : value;
        for (const word of cleaned.split(/[^a-zA-Z-]+/)) {
            const name = word.toLowerCase();
            if (!name || COLOR_KEYWORDS.has(name) || !NAMED_COLORS.has(name)) {
                continue;
            }
            violations.push({
                file,
                line: lineNumber,
                kind: 'color',
                snippet: name,
                message: 'прямой цвет ' + name + ' вместо токена',
            });
        }
    });

    return violations;
}

/**
 * Ищет прямые размеры: длины в CSS и в инлайн-стилях.
 *
 * @param {string} file
 * @param {string} text
 * @returns {Violation[]}
 */
export function findSizeViolations(file, text) {
    const violations = [];
    const lines = text.split(/\r?\n/);

    lines.forEach((line, index) => {
        const lineNumber = index + 1;
        const trimmed = line.trim();
        if (trimmed.startsWith('/*') || trimmed.startsWith('*') || trimmed.startsWith('//')) {
            return;
        }

        if (file.endsWith('.css')) {
            const decl = parseDeclaration(line);
            if (!decl) {
                return;
            }
            for (const match of decl.value.matchAll(LENGTH_PATTERN)) {
                violations.push({
                    file,
                    line: lineNumber,
                    kind: 'size',
                    snippet: match[0],
                    message: 'прямой размер ' + match[0] + ' вместо токена',
                });
            }
            return;
        }

        const styleMatch = /style=\{\{([\s\S]*?)\}\}/.exec(line);
        if (!styleMatch) {
            return;
        }
        if (/['"]--[a-z0-9-]+['"]\s*:/.test(styleMatch[1])) {
            return;
        }
        for (const match of styleMatch[1].matchAll(LENGTH_PATTERN)) {
            violations.push({
                file,
                line: lineNumber,
                kind: 'size',
                snippet: match[0],
                message: 'прямой размер ' + match[0] + ' вместо токена',
            });
        }
        for (const match of styleMatch[1].matchAll(
            /(?:width|height|top|left|right|bottom|fontSize|padding|margin|gap|minWidth|maxWidth|minHeight|maxHeight)\s*:\s*(\d+)(?!\.\d)/g,
        )) {
            violations.push({
                file,
                line: lineNumber,
                kind: 'size',
                snippet: match[0],
                message: 'прямой размер ' + match[1] + 'px вместо токена',
            });
        }
    });

    return violations;
}

/**
 * Ищет декоративные градиентные функции: допустимы только в файлах примитивов и токенов.
 *
 * @param {string} file
 * @param {string} text
 * @returns {Violation[]}
 */
export function findGradientViolations(file, text) {
    if (GRADIENT_ALLOWED.has(file) || GRADIENT_ALLOWED.has(relative(file))) {
        return [];
    }
    const violations = [];
    text.split(/\r?\n/).forEach((line, index) => {
        for (const match of line.matchAll(GRADIENT_PATTERN)) {
            violations.push({
                file,
                line: index + 1,
                kind: 'gradient',
                snippet: match[0],
                message:
                    'градиент ' + match[0] + ' запрещён вне ' + PATTERNS_REL + ' / ' + GLASS_REL,
            });
        }
    });
    return violations;
}

/**
 * Ищет нетокенизированное размытие и сырые размытые тени в CSS (спека `design-language`).
 *
 * Разрешены только ссылки на токены (`backdrop-filter: var(--glass-blur-*)`,
 * `box-shadow: var(--shadow-*)`) или плоские inset-рамки с blur = 0.
 *
 * @param {string} file
 * @param {string} text
 * @returns {Violation[]}
 */
export function findBlurViolations(file, text) {
    if (!file.endsWith('.css') || file === TOKENS_REL || relative(file) === TOKENS_REL) {
        return [];
    }
    const violations = [];
    text.split(/\r?\n/).forEach((line, index) => {
        const decl = parseDeclaration(line);
        if (!decl) {
            return;
        }
        if (decl.prop === 'backdrop-filter' || decl.prop === '-webkit-backdrop-filter') {
            if (decl.value !== 'none' && !/^var\(--glass-blur-[a-z0-9-]+\)$/.test(decl.value)) {
                violations.push({
                    file,
                    line: index + 1,
                    kind: 'blur',
                    snippet: decl.prop + ': ' + decl.value,
                    message: 'размытие фона должно задаваться только токеном var(--glass-blur-*)',
                });
            }
            return;
        }
        if (decl.prop === 'filter' && /\bblur\(/i.test(decl.value)) {
            violations.push({
                file,
                line: index + 1,
                kind: 'blur',
                snippet: decl.value,
                message: 'фильтр blur() запрещён дизайн-языком',
            });
            return;
        }
        if (decl.prop === 'box-shadow' && decl.value !== 'none') {
            if (/^var\(--shadow-[a-z0-9-]+\)$/.test(decl.value)) {
                return;
            }
            const tokens = decl.value
                .replace(/\binset\b/g, '')
                .trim()
                .split(/\s+/);
            if (tokens.length >= 3 && tokens[2] !== '0') {
                violations.push({
                    file,
                    line: index + 1,
                    kind: 'blur',
                    snippet: decl.value,
                    message:
                        'размытая тень box-shadow должна задаваться токеном var(--shadow-*), а не ' +
                        decl.value,
                });
            }
        }
    });
    return violations;
}

/** Разбирает hex-цвет `#rgb` или `#rrggbb` в RGB. */
export function parseHexColor(value) {
    const trimmed = value.trim();
    const short = /^#([0-9a-fA-F]{3})$/.exec(trimmed);
    if (short) {
        const [r, g, b] = short[1].split('').map((digit) => Number.parseInt(digit + digit, 16));
        return { r, g, b };
    }
    const full = /^#([0-9a-fA-F]{6})$/.exec(trimmed);
    if (!full) {
        return null;
    }
    return {
        r: Number.parseInt(full[1].slice(0, 2), 16),
        g: Number.parseInt(full[1].slice(2, 4), 16),
        b: Number.parseInt(full[1].slice(4, 6), 16),
    };
}

/** Разбирает `rgba(r, g, b, a)` или `rgb(r, g, b)`. */
function parseRgbaColor(value) {
    const match = /^rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)(?:\s*,\s*([0-9.]+))?\s*\)$/.exec(
        value.trim(),
    );
    if (!match) {
        return null;
    }
    return {
        r: Number(match[1]),
        g: Number(match[2]),
        b: Number(match[3]),
        a: match[4] === undefined ? 1 : Number(match[4]),
    };
}

/** Альфа-композитинг полупрозрачного слоя `fg` поверх непрозрачного `bg`. */
function compositeOver(fg, bg) {
    return {
        r: Math.round(fg.r * fg.a + bg.r * (1 - fg.a)),
        g: Math.round(fg.g * fg.a + bg.g * (1 - fg.a)),
        b: Math.round(fg.b * fg.a + bg.b * (1 - fg.a)),
    };
}

/** Относительная яркость по WCAG 2.1. */
export function relativeLuminance(color) {
    const channel = (value) => {
        const normalized = value / 255;
        return normalized <= 0.03928
            ? normalized / 12.92
            : Math.pow((normalized + 0.055) / 1.055, 2.4);
    };
    return 0.2126 * channel(color.r) + 0.7152 * channel(color.g) + 0.0722 * channel(color.b);
}

/** Контраст пары цветов по WCAG 2.1. */
export function contrastRatio(first, second) {
    const l1 = relativeLuminance(first);
    const l2 = relativeLuminance(second);
    const lighter = Math.max(l1, l2);
    const darker = Math.min(l1, l2);
    return (lighter + 0.05) / (darker + 0.05);
}

/** Тон цвета в градусах [0..360). */
function hue(color) {
    const max = Math.max(color.r, color.g, color.b);
    const min = Math.min(color.r, color.g, color.b);
    const delta = max - min;
    if (delta === 0) {
        return 0;
    }
    let result;
    if (max === color.r) {
        result = 60 * (((color.g - color.b) / delta) % 6);
    } else if (max === color.g) {
        result = 60 * ((color.b - color.r) / delta + 2);
    } else {
        result = 60 * ((color.r - color.g) / delta + 4);
    }
    return (result + 360) % 360;
}

/** Блок CSS по фигурным скобкам. */
function cssBlock(text, startIndex) {
    const open = text.indexOf('{', startIndex);
    if (open === -1) {
        return null;
    }
    let depth = 0;
    for (let index = open; index < text.length; index += 1) {
        if (text[index] === '{') {
            depth += 1;
        } else if (text[index] === '}') {
            depth -= 1;
            if (depth === 0) {
                return {
                    selector: text.slice(startIndex, open).trim(),
                    body: text.slice(open + 1, index),
                };
            }
        }
    }
    return null;
}

/** Карта `--token -> значение` внутри блока CSS. */
function tokenMap(body) {
    const tokens = new Map();
    const pattern = /--([a-z0-9-]+)\s*:\s*([^;]+);/g;
    for (const match of body.matchAll(pattern)) {
        tokens.set(match[1], match[2].replace(/\s+/g, ' ').trim());
    }
    return tokens;
}

/** Разрешает ссылки `var(--primitive)` в значениях токенов. */
function resolveToken(name, themeMap, fallbackMap, seen = new Set()) {
    if (seen.has(name)) {
        return null;
    }
    seen.add(name);
    const raw = themeMap.get(name) ?? fallbackMap.get(name);
    if (!raw) {
        return null;
    }
    const ref = /^var\(--([a-z0-9-]+)\)$/.exec(raw);
    if (ref) {
        return resolveToken(ref[1], themeMap, fallbackMap, seen);
    }
    return raw;
}

/** Пиксельное значение токена радиуса. */
function parsePx(value) {
    const match = /^(\d+(?:\.\d+)?)px$/.exec((value ?? '').trim());
    return match ? Number(match[1]) : null;
}

/**
 * Инварианты дизайн-языка «Liquid Glass + Dither DNA»:
 * нейтральная чёрно-белая шкала, чистый изумрудный primary (135°..175°),
 * обсидиановая тёмная тема, концентрические скругления, 3 уровня стекла,
 * тайлы Bayer 4×4, контраст текста ≥ 4.5:1 (в т.ч. на стекле) и контролов ≥ 3:1.
 *
 * @param {string} tokensText содержимое tokens.css
 * @returns {{ errors: Violation[], warnings: Violation[], themes: { light: Map<string, string>, dark: Map<string, string> } }}
 */
export function checkPalette(tokensText) {
    const errors = [];
    const warnings = [];
    const file = TOKENS_REL;

    const push = (list, line, kind, snippet, message) => {
        list.push({ file, line, kind, snippet, message });
    };

    const rootIndex = tokensText.indexOf(':root');
    const rootBlock = rootIndex === -1 ? null : cssBlock(tokensText, rootIndex);
    const darkAttrIndex = tokensText.indexOf(":root[data-theme='dark']");
    const darkAttrBlock = darkAttrIndex === -1 ? null : cssBlock(tokensText, darkAttrIndex);
    const darkMediaIndex = tokensText.indexOf('prefers-color-scheme: dark');
    const darkMediaBlock = darkMediaIndex === -1 ? null : cssBlock(tokensText, darkMediaIndex);

    if (!rootBlock) {
        push(errors, 1, 'palette', ':root', 'в tokens.css нет блока :root');
        return { errors, warnings, themes: { light: new Map(), dark: new Map() } };
    }
    if (!darkAttrBlock) {
        push(errors, 1, 'palette', 'dark', "в tokens.css нет блока :root[data-theme='dark']");
        return { errors, warnings, themes: { light: new Map(), dark: new Map() } };
    }
    if (!darkMediaBlock) {
        push(errors, 1, 'palette', 'dark', 'в tokens.css нет системной тёмной темы');
        return { errors, warnings, themes: { light: new Map(), dark: new Map() } };
    }

    const lightRaw = tokenMap(rootBlock.body);
    const darkAttrRaw = tokenMap(darkAttrBlock.body);
    const darkMediaRaw = tokenMap(darkMediaBlock.body);

    const resolveAll = (rawMap) => {
        const resolved = new Map();
        for (const name of rawMap.keys()) {
            const value = resolveToken(name, rawMap, lightRaw);
            if (value !== null) {
                resolved.set(name, value);
            }
        }
        return resolved;
    };

    const light = resolveAll(lightRaw);
    const dark = resolveAll(darkAttrRaw);
    const darkMedia = resolveAll(darkMediaRaw);

    // Все цветовые, стеклянные (кроме blur), оптические (`liquid-*`) и теневые токены светлой темы переопределены в обеих тёмных ветках.
    const themedTokens = (tokens) =>
        [...tokens.keys()]
            .filter(
                (name) =>
                    name.startsWith('color-') ||
                    name.startsWith('shadow-') ||
                    name.startsWith('liquid-') ||
                    name === 'canvas-ambient' ||
                    (name.startsWith('glass-') && !name.startsWith('glass-blur-')),
            )
            .sort();

    const lightNames = themedTokens(light);
    for (const [label, darkMap] of [
        ['data-theme=dark', dark],
        ['prefers-color-scheme: dark', darkMedia],
    ]) {
        const darkNames = themedTokens(darkMap);
        for (const name of lightNames.filter((item) => !darkMap.has(item))) {
            push(errors, 1, 'palette', name, `токен темы не переопределён в ${label}`);
        }
        for (const name of darkNames.filter((item) => !light.has(item))) {
            push(errors, 1, 'palette', name, `токен темы есть только в ${label}`);
        }
    }

    // Тёмная тема — нейтральный обсидиан, не чистый чёрный #000000.
    const darkBg = parseHexColor(dark.get('color-bg') ?? '');
    if (!darkBg || (darkBg.r === 0 && darkBg.g === 0 && darkBg.b === 0)) {
        push(
            errors,
            1,
            'palette',
            'color-bg',
            'фон тёмной темы должен быть глубоким нейтральным, а не #000000',
        );
    }

    // Градиенты в токенах разрешены только для структурного стекла и деликатного холста.
    for (const [name, value] of light) {
        if (/gradient/i.test(value) && !TOKEN_GRADIENT_ALLOWED.has(name)) {
            push(errors, 1, 'gradient', name, 'декоративный градиент в токенах запрещён');
        }
    }

    // Базовая граница — 1px; акцентная граница — 1px или 2px.
    if (light.get('border-width') !== '1px') {
        push(errors, 1, 'border', 'border-width', 'базовая граница должна быть 1px');
    }
    const accentBorder = light.get('border-width-accent');
    if (accentBorder !== '1px' && accentBorder !== '2px') {
        push(
            errors,
            1,
            'border',
            'border-width-accent',
            'акцентная граница должна быть 1px или 2px',
        );
    }

    // Концентрическая шкала скруглений: выраженные монотонные радиусы без квадратных 1–2px коробок.
    const rXs = parsePx(light.get('radius-xs'));
    const rSm = parsePx(light.get('radius-sm'));
    const rMd = parsePx(light.get('radius-md'));
    const rLg = parsePx(light.get('radius-lg'));
    const rXl = parsePx(light.get('radius-xl'));
    const rPill = parsePx(light.get('radius-pill'));
    if (
        rXs === null ||
        rSm === null ||
        rMd === null ||
        rLg === null ||
        rXl === null ||
        rPill === null
    ) {
        push(errors, 1, 'radius', 'radius-*', 'шкала радиусов radius-xs..radius-pill неполна');
    } else {
        if (!(rXs < rSm && rSm < rMd && rMd < rLg && rLg < rXl)) {
            push(
                errors,
                1,
                'radius',
                'radius-*',
                `шкала радиусов должна быть строго возрастающей (${rXs}, ${rSm}, ${rMd}, ${rLg}, ${rXl})`,
            );
        }
        if (rMd < 10 || rLg < 14) {
            push(
                errors,
                1,
                'radius',
                'radius-md/lg',
                `скругления слишком угловатые (md=${rMd}px, lg=${rLg}px; нужно md>=10px, lg>=14px)`,
            );
        }
    }

    // Токены размытия стекла определены.
    for (const name of ['glass-blur-sm', 'glass-blur-md', 'glass-blur-scrim']) {
        const value = light.get(name) ?? '';
        if (!value.includes('blur(')) {
            push(errors, 1, 'glass', name, 'токен размытия стекла не задан');
        }
    }

    // Дизер-тайлы Bayer 4×4 заданы SVG data-URI.
    for (const level of ['6', '12', '25', '50', '75']) {
        const token = light.get(`dither-${level}`) ?? '';
        if (!token.startsWith('url("data:image/svg+xml,')) {
            push(errors, 1, 'dither', `dither-${level}`, 'тайл Bayer должен быть SVG data-URI');
        }
    }

    // Хром — чистая нейтральная чёрно-белая шкала; один изумрудный primary; семантика danger/success.
    const accentFamily = new Set([
        'color-accent',
        'color-accent-hover',
        'color-accent-soft',
        'color-accent-text',
        'color-on-accent',
        'color-focus',
        'color-warning',
        'color-warning-soft',
        'color-selection',
    ]);
    const semanticFamily = new Set([
        'color-danger',
        'color-danger-hover',
        'color-danger-soft',
        'color-on-danger',
        'color-success',
        'color-success-soft',
        'color-diff-add',
        'color-diff-add-bg',
        'color-diff-remove',
        'color-diff-remove-bg',
    ]);

    for (const [themeName, tokens] of [
        ['светлая', light],
        ['тёмная', dark],
    ]) {
        for (const [name, value] of tokens) {
            if (!name.startsWith('color-') || accentFamily.has(name) || semanticFamily.has(name)) {
                continue;
            }
            const rgb = parseHexColor(value);
            if (!rgb) {
                push(
                    errors,
                    1,
                    'palette',
                    name,
                    `${themeName}: цвет не в формате #rrggbb: ${value}`,
                );
                continue;
            }
            const spread = Math.max(rgb.r, rgb.g, rgb.b) - Math.min(rgb.r, rgb.g, rgb.b);
            if (spread > 20) {
                push(
                    errors,
                    1,
                    'palette',
                    name,
                    `${themeName}: цвет хрома ${value} слишком хроматичен (разброс каналов ${spread} > 20)`,
                );
            }
        }

        // Primary-акцент обязан быть чистым изумрудно-зелёным (135°..175°), без жёлтого и оранжевого.
        const accentColor = parseHexColor(tokens.get('color-accent') ?? '');
        if (!accentColor) {
            push(errors, 1, 'palette', 'color-accent', `${themeName}: некорректный color-accent`);
        } else {
            const accentHue = hue(accentColor);
            if (accentHue < 135 || accentHue > 175) {
                push(
                    errors,
                    1,
                    'palette',
                    'color-accent',
                    `${themeName}: primary должен быть изумрудно-зелёным (135°..175°), а не ${Math.round(accentHue)}°`,
                );
            }
            for (const name of [
                'color-accent-hover',
                'color-accent-soft',
                'color-accent-text',
                'color-warning',
            ]) {
                const color = parseHexColor(tokens.get(name) ?? '');
                if (!color) {
                    push(errors, 1, 'palette', name, `${themeName}: некорректный цвет акцента`);
                    continue;
                }
                const diff = Math.abs(accentHue - hue(color));
                const delta = Math.min(diff, 360 - diff);
                if (delta > 30) {
                    push(
                        errors,
                        1,
                        'palette',
                        name,
                        `${themeName}: производный цвет акцента уходит в другой тон (разница ${Math.round(delta)}°)`,
                    );
                }
            }
        }
    }

    // Контраст текста ≥ 4.5:1 и границ контролов ≥ 3.0:1 в обеих темах (WCAG AA).
    const textPairs = [
        ['color-text', 'color-bg'],
        ['color-text', 'color-surface'],
        ['color-text', 'color-surface-raised'],
        ['color-text', 'color-surface-sunken'],
        ['color-text', 'color-accent-soft'],
        ['color-text', 'color-danger-soft'],
        ['color-text', 'color-success-soft'],
        ['color-text-muted', 'color-bg'],
        ['color-text-muted', 'color-surface'],
        ['color-text-muted', 'color-surface-raised'],
        ['color-text-muted', 'color-surface-sunken'],
        ['color-text-subtle', 'color-bg'],
        ['color-text-subtle', 'color-surface'],
        ['color-text-subtle', 'color-surface-raised'],
        ['color-text-subtle', 'color-surface-sunken'],
        ['color-accent-text', 'color-bg'],
        ['color-accent-text', 'color-surface'],
        ['color-accent-text', 'color-surface-raised'],
        ['color-accent-text', 'color-accent-soft'],
        ['color-on-accent', 'color-accent'],
        ['color-on-accent', 'color-accent-hover'],
        ['color-danger', 'color-bg'],
        ['color-danger', 'color-surface'],
        ['color-danger', 'color-surface-raised'],
        ['color-danger', 'color-danger-soft'],
        ['color-on-danger', 'color-danger'],
        ['color-success', 'color-bg'],
        ['color-success', 'color-surface'],
        ['color-success', 'color-surface-raised'],
        ['color-success', 'color-success-soft'],
        ['color-diff-add', 'color-diff-add-bg'],
        ['color-diff-remove', 'color-diff-remove-bg'],
        ['color-inverse-text', 'color-inverse-bg'],
    ];

    const uiPairs = [
        ['color-control-border', 'color-bg'],
        ['color-control-border', 'color-surface'],
        ['color-control-border', 'color-surface-raised'],
        ['color-border-strong', 'color-bg'],
        ['color-border-strong', 'color-surface'],
        ['color-border-strong', 'color-surface-raised'],
        ['color-focus', 'color-bg'],
        ['color-focus', 'color-surface'],
        ['color-focus', 'color-surface-raised'],
    ];

    for (const [themeName, tokens] of [
        ['светлая', light],
        ['тёмная', dark],
    ]) {
        for (const [fgName, bgName] of textPairs) {
            const fg = parseHexColor(tokens.get(fgName) ?? '');
            const bg = parseHexColor(tokens.get(bgName) ?? '');
            if (!fg || !bg) continue;
            const ratio = contrastRatio(fg, bg);
            if (ratio < 4.5) {
                push(
                    errors,
                    1,
                    'contrast',
                    fgName + '/' + bgName,
                    `${themeName}: контраст текста ${fgName} на ${bgName} равен ${ratio.toFixed(2)}:1 (нужно ≥ 4.5:1)`,
                );
            }
        }
        for (const [fgName, bgName] of uiPairs) {
            const fg = parseHexColor(tokens.get(fgName) ?? '');
            const bg = parseHexColor(tokens.get(bgName) ?? '');
            if (!fg || !bg) continue;
            const ratio = contrastRatio(fg, bg);
            if (ratio < 3.0) {
                push(
                    errors,
                    1,
                    'contrast',
                    fgName + '/' + bgName,
                    `${themeName}: контраст контрола ${fgName} на ${bgName} равен ${ratio.toFixed(2)}:1 (нужно ≥ 3.0:1)`,
                );
            }
        }

        // Композитный контраст текста на всех трёх уровнях CSS-стекла и всех оптических токенах `--liquid-*` поверх color-bg.
        const baseBg = parseHexColor(tokens.get('color-bg') ?? '');
        if (baseBg) {
            const glassLayers = [
                'glass-bg-subtle',
                'glass-bg',
                'glass-bg-accent',
                'liquid-tint-hero',
                'liquid-tint-overlay',
                'liquid-tint-popover',
                'liquid-tint-pill',
                'liquid-tint-dock',
                'liquid-tint-accent',
                'liquid-veil',
                'liquid-veil-accent',
            ];
            for (const glassName of glassLayers) {
                const glassRgba = parseRgbaColor(tokens.get(glassName) ?? '');
                if (!glassRgba) {
                    push(
                        errors,
                        1,
                        'glass',
                        glassName,
                        `${themeName}: токен ${glassName} должен быть задан в rgba()`,
                    );
                    continue;
                }
                const blended = compositeOver(glassRgba, baseBg);
                for (const fgName of [
                    'color-text',
                    'color-text-muted',
                    'color-text-subtle',
                    'color-accent-text',
                ]) {
                    const fg = parseHexColor(tokens.get(fgName) ?? '');
                    if (!fg) continue;
                    const ratio = contrastRatio(fg, blended);
                    if (ratio < 4.5) {
                        push(
                            errors,
                            1,
                            'contrast',
                            fgName + '/' + glassName,
                            `${themeName}: композитный контраст ${fgName} на стекле ${glassName} равен ${ratio.toFixed(2)}:1 (нужно ≥ 4.5:1)`,
                        );
                    }
                }
            }
        }
    }

    return { errors, warnings, themes: { light, dark } };
}

/**
 * Самопроверка детекторов: подставленные нарушения должны находиться,
 * а чистый образец на токенах (включая токенизированное стекло) — проходить без ложных срабатываний.
 *
 * @returns {Violation[]}
 */
export function selfTestDetectors() {
    const problems = [];
    const sample = 'src/surfaces/sample/self-test.css';
    const problem = (snippet, message) => ({
        file: sample,
        line: 1,
        kind: 'self-test',
        snippet,
        message,
    });

    const plantedColor = '.card {\n  color: #ff0000;\n  background: rgb(1, 2, 3);\n}\n';
    if (findColorViolations(sample, plantedColor).length === 0) {
        problems.push(problem('#ff0000', 'self-test: проверка не нашла подставленный цвет'));
    }
    const plantedSize = '.card {\n  width: 12rem;\n}\n';
    if (findSizeViolations(sample, plantedSize).length === 0) {
        problems.push(problem('12rem', 'self-test: проверка не нашла подставленный размер'));
    }
    const plantedGradient = '.card {\n  background: linear-gradient(#000, #fff);\n}\n';
    if (findGradientViolations(sample, plantedGradient).length === 0) {
        problems.push(problem('linear-gradient', 'self-test: проверка не нашла градиент'));
    }
    const plantedBlur =
        '.card {\n  box-shadow: 0 4px 12px var(--color-shadow);\n  backdrop-filter: blur(8px);\n}\n';
    if (findBlurViolations(sample, plantedBlur).length < 2) {
        problems.push(problem('blur', 'self-test: проверка не нашла нетокенизированное размытие'));
    }

    const clean =
        '.card {\n  color: var(--color-text);\n  width: var(--size-card);\n  box-shadow: var(--shadow-glass-md);\n  backdrop-filter: var(--glass-blur-md);\n}\n';
    const cleanFound =
        findColorViolations(sample, clean).length +
        findSizeViolations(sample, clean).length +
        findGradientViolations(sample, clean).length +
        findBlurViolations(sample, clean).length;
    if (cleanFound > 0) {
        problems.push(
            problem('var(--color-text)', 'self-test: проверка нашла нарушения в чистом образце'),
        );
    }
    return problems;
}

/**
 * Полная проверка исходников: цвета, размеры, градиенты, размытие, палитра, растровые файлы.
 *
 * @returns {{ errors: Violation[], warnings: Violation[], palette: object }}
 */
export function runDesignChecks() {
    const errors = [...selfTestDetectors()];
    const warnings = [];

    const files = listSourceFiles(SRC_DIR);

    for (const file of files) {
        const rel = relative(file);
        const text = readFileSync(file, 'utf8');

        const isTokens = rel === TOKENS_REL;

        if (!isTokens) {
            for (const violation of findColorViolations(rel, text)) {
                errors.push(violation);
            }
            for (const violation of findSizeViolations(rel, text)) {
                errors.push(violation);
            }
        }

        for (const violation of findGradientViolations(rel, text)) {
            errors.push(violation);
        }

        for (const violation of findBlurViolations(rel, text)) {
            errors.push(violation);
        }
    }

    const tokensText = readFileSync(path.join(DESIGN_DIR, 'tokens.css'), 'utf8');
    const palette = checkPalette(tokensText);
    errors.push(...palette.errors);
    warnings.push(...palette.warnings);

    errors.push(...findRasterAssets());

    return { errors, warnings, palette };
}

/**
 * Растровые изображения в дизайн-системе запрещены; допустимы только локальные
 * файлы шрифтов в `src/design/fonts.css` и векторные SVG data-URI в `tokens.css`.
 */
function findRasterAssets() {
    const violations = [];

    const walk = (dir) => {
        if (!existsSync(dir)) {
            return;
        }
        for (const entry of readdirSync(dir, { withFileTypes: true })) {
            const full = path.join(dir, entry.name);
            if (entry.isDirectory()) {
                walk(full);
                continue;
            }
            if (RASTER_EXTENSIONS.has(path.extname(entry.name).toLowerCase())) {
                violations.push({
                    file: relative(full),
                    line: 1,
                    kind: 'raster',
                    snippet: entry.name,
                    message: 'растровый файл в дизайн-системе запрещён',
                });
            }
            if (entry.name.endsWith('.css')) {
                const rel = relative(full);
                const text = readFileSync(full, 'utf8');
                text.split(/\r?\n/).forEach((line, index) => {
                    for (const match of line.matchAll(URL_PATTERN)) {
                        const target = match[2];
                        if (rel === FONTS_REL && /^\.\/fonts\/[^/]+\.(?:woff2|ttf)$/.test(target)) {
                            continue;
                        }
                        if (rel === TOKENS_REL && target.startsWith('data:image/svg+xml,')) {
                            continue;
                        }
                        violations.push({
                            file: rel,
                            line: index + 1,
                            kind: 'raster',
                            snippet: match[0],
                            message: 'запрещённая ссылка url() в дизайн-системе: ' + target,
                        });
                    }
                });
            }
        }
    };

    walk(DESIGN_DIR);
    return violations;
}

/** Печать отчёта при запуске модуля как скрипта. */
function main() {
    const report = runDesignChecks();
    const lines = [];

    if (report.warnings.length > 0) {
        lines.push('Предупреждения:');
        for (const warning of report.warnings) {
            lines.push('  ' + warning.file + ':' + warning.line + ' — ' + warning.message);
        }
    }

    if (report.errors.length > 0) {
        lines.push('Ошибки:');
        for (const error of report.errors) {
            lines.push('  ' + error.file + ':' + error.line + ' — ' + error.message);
        }
        process.exitCode = 1;
    } else {
        lines.push('Проверка дизайн-системы пройдена: ошибок нет.');
    }

    process.stdout.write(lines.join('\n') + '\n');
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
    main();
}
