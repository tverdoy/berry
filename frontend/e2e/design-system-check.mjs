/**
 * Проверка дизайн-системы berry.
 *
 * Модуль решает три задачи (D12, D13):
 *  - находит прямые цвета и размеры в исходниках компонентов и поверхностей;
 *  - проверяет инварианты палитры 1-bit: монохромная база, один акцент,
 *    сплошные границы 1px, плоские тени, тёмная тема как инверсия;
 *  - считает контраст текста в светлой и тёмной темах.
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
/** Файл токенов — единственное место, где цвет и размер задаются явно. */
export const TOKENS_REL = 'src/design/tokens.css';
/** Файл растровых примитивов — единственное место, где допустимы градиентные функции. */
export const PATTERNS_REL = 'src/design/patterns.css';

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
const URL_PATTERN = /url\(/g;
const DECLARATION_PATTERN = /^\s*[-a-zA-Z][-a-zA-Z0-9]*\s*:\s*(.+?);?\s*$/;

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

/** Значение строки объявления CSS или null. */
function declarationValue(line) {
    const match = DECLARATION_PATTERN.exec(line);
    return match ? match[1] : null;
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

        // Именованный цвет ищется и в значениях CSS, и в инлайн-стилях.
        const styleMatch = /style=\{\{([\s\S]*?)\}\}/.exec(line);
        const value = isCss ? declarationValue(line) : styleMatch ? styleMatch[1] : null;
        if (value === null) {
            return;
        }
        for (const word of value.split(/[^a-zA-Z-]+/)) {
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
            const value = declarationValue(line);
            if (value === null) {
                return;
            }
            for (const match of value.matchAll(LENGTH_PATTERN)) {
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
 * Ищет градиентные функции: допустимы только в файле растровых примитивов.
 *
 * @param {string} file
 * @param {string} text
 * @returns {Violation[]}
 */
export function findGradientViolations(file, text) {
    if (relative(file) === PATTERNS_REL) {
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
                message: 'градиент ' + match[0] + ' запрещён вне ' + PATTERNS_REL,
            });
        }
    });
    return violations;
}

/** Разбирает hex-цвет в каналы RGB. */
export function parseHexColor(value) {
    const hex = value.trim().replace('#', '').toLowerCase();
    if (!/^[0-9a-f]{3,8}$/.test(hex)) {
        return null;
    }
    const expanded =
        hex.length === 3 || hex.length === 4
            ? hex
                  .split('')
                  .map((char) => char + char)
                  .join('')
            : hex;
    return {
        r: parseInt(expanded.slice(0, 2), 16),
        g: parseInt(expanded.slice(2, 4), 16),
        b: parseInt(expanded.slice(4, 6), 16),
    };
}

/** Относительная яркость по WCAG. */
export function relativeLuminance(color) {
    const channel = (value) => {
        const ratio = value / 255;
        return ratio <= 0.03928 ? ratio / 12.92 : Math.pow((ratio + 0.055) / 1.055, 2.4);
    };
    return 0.2126 * channel(color.r) + 0.7152 * channel(color.g) + 0.0722 * channel(color.b);
}

/** Контраст двух цветов по WCAG. */
export function contrastRatio(first, second) {
    const a = relativeLuminance(first);
    const b = relativeLuminance(second);
    const light = Math.max(a, b);
    const dark = Math.min(a, b);
    return (light + 0.05) / (dark + 0.05);
}

/** Оттенок цвета в градусах. */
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

/** Карта токенов блока. */
function tokenMap(body) {
    const tokens = new Map();
    const pattern = /--([a-z0-9-]+)\s*:\s*([^;]+);/g;
    for (const match of body.matchAll(pattern)) {
        tokens.set(match[1], match[2].trim());
    }
    return tokens;
}

/**
 * Инварианты палитры 1-bit и контраст текста.
 *
 * @param {string} tokensText содержимое tokens.css
 * @returns {{ errors: Violation[], warnings: Violation[], themes: object }}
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
    const darkIndex = tokensText.indexOf('prefers-color-scheme: dark');
    const darkBlock = darkIndex === -1 ? null : cssBlock(tokensText, darkIndex);

    if (!rootBlock) {
        push(errors, 1, 'palette', ':root', 'в tokens.css нет блока :root');
        return { errors, warnings, themes: {} };
    }
    if (!darkBlock) {
        push(errors, 1, 'palette', 'dark', 'в tokens.css нет тёмной темы');
        return { errors, warnings, themes: {} };
    }

    const light = tokenMap(rootBlock.body);
    const dark = tokenMap(darkBlock.body);

    /*
     * Тёмная тема — инверсия той же палитры: набор цветовых токенов тот же.
     * Остальные токены (типографика, отступы, радиусы) от темы не зависят
     * и переопределяться не обязаны.
     */
    const colorTokens = (tokens) =>
        [...tokens.keys()].filter((name) => name.startsWith('color-')).sort();

    const lightNames = colorTokens(light);
    const darkNames = colorTokens(dark);
    const missingInDark = lightNames.filter((name) => !dark.has(name));
    const extraInDark = darkNames.filter((name) => !light.has(name));
    for (const name of missingInDark) {
        push(errors, 1, 'palette', name, 'цветовой токен не переопределён в тёмной теме');
    }
    for (const name of extraInDark) {
        push(errors, 1, 'palette', name, 'цветовой токен есть только в тёмной теме');
    }

    for (const [name, value] of light) {
        if (/gradient/i.test(value)) {
            push(errors, 1, 'gradient', name, 'градиент в токенах запрещён');
        }
    }

    for (const name of ['border-width', 'border-width-accent']) {
        const value = light.get(name);
        if (value !== '1px') {
            push(errors, 1, 'border', name, 'граница должна быть сплошной 1px, а не ' + value);
        }
    }

    for (const [name, value] of light) {
        if (!name.startsWith('shadow-')) {
            continue;
        }
        const lengths = [...value.matchAll(/(\d*\.?\d+)(px|rem|em)/g)].map((match) => match[1]);
        if (lengths.length >= 3 && lengths[2] !== '0') {
            push(errors, 1, 'shadow', name, 'тень должна быть плоской (без размытия)');
        }
    }

    const accentFamily = new Set([
        'color-accent',
        'color-accent-hover',
        'color-accent-soft',
        'color-focus',
    ]);
    for (const [name, value] of light) {
        if (!name.startsWith('color-') || accentFamily.has(name)) {
            continue;
        }
        const color = parseHexColor(value);
        if (!color) {
            continue;
        }
        if (color.r !== color.g || color.g !== color.b) {
            push(errors, 1, 'palette', name, 'монохромная база: цвет должен быть серым');
        }
    }

    const accentColor = parseHexColor(light.get('color-accent') ?? '');
    for (const name of ['color-accent-hover', 'color-accent-soft']) {
        const color = parseHexColor(light.get(name) ?? '');
        if (!accentColor || !color) {
            continue;
        }
        const delta = Math.abs(hue(accentColor) - hue(color));
        if (delta > 20) {
            push(errors, 1, 'palette', name, 'акцент должен оставаться одним цветом');
        }
    }

    const contrastPairs = [
        ['color-text', 'color-bg'],
        ['color-text', 'color-surface'],
        ['color-text', 'color-surface-sunken'],
        ['color-text-muted', 'color-bg'],
        ['color-text-muted', 'color-surface'],
        ['color-text-subtle', 'color-bg'],
        ['color-text-subtle', 'color-surface'],
        ['color-accent', 'color-surface'],
        ['color-accent', 'color-surface-sunken'],
        ['color-on-accent', 'color-accent'],
        ['color-focus', 'color-bg'],
        ['color-border-strong', 'color-surface'],
    ];

    const themes = { light: light, dark: dark };
    for (const [themeName, tokens] of Object.entries(themes)) {
        for (const [foreground, background] of contrastPairs) {
            const front = parseHexColor(tokens.get(foreground) ?? '');
            const back = parseHexColor(tokens.get(background) ?? '');
            if (!front || !back) {
                continue;
            }
            const ratio = contrastRatio(front, back);
            if (ratio < 4.5) {
                push(
                    errors,
                    1,
                    'contrast',
                    foreground + ' на ' + background,
                    'контраст ' + ratio.toFixed(2) + ':1 ниже 4.5:1 (' + themeName + ')',
                );
            }
        }
    }

    return { errors, warnings, themes };
}

/**
 * Самопроверка детекторов: подставленный цвет, размер и градиент обязаны находиться,
 * а чистый образец на токенах — нет. Без неё проверка могла бы молчать вечно (D13).
 *
 * @returns {Violation[]} замечания к самой проверке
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

    const clean = '.card {\n  color: var(--color-text);\n  width: var(--size-card);\n}\n';
    const cleanFound =
        findColorViolations(sample, clean).length +
        findSizeViolations(sample, clean).length +
        findGradientViolations(sample, clean).length;
    if (cleanFound > 0) {
        problems.push(
            problem('var(--color-text)', 'self-test: проверка нашла нарушения в чистом образце'),
        );
    }
    return problems;
}

/**
 * Полная проверка исходников: цвета, размеры, градиенты, палитра, растровые файлы.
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
        const isDesign = rel.startsWith('src/design/');
        const isSurface = rel.startsWith('src/surfaces/');

        if (!isTokens) {
            for (const violation of findColorViolations(rel, text)) {
                errors.push(violation);
            }
        }

        // Размеры задаются только токенами: дизайн-система и поверхности — ошибка,
        // остальные слои (оболочка, ассистент, вход) — пока предупреждение.
        for (const violation of findSizeViolations(rel, text)) {
            if (isTokens) {
                continue;
            }
            if (isDesign || isSurface) {
                errors.push(violation);
                continue;
            }
            warnings.push(violation);
        }

        for (const violation of findGradientViolations(rel, text)) {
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

/** Растровые файлы и url() в дизайн-системе запрещены. */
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
                const text = readFileSync(full, 'utf8');
                text.split(/\r?\n/).forEach((line, index) => {
                    for (const match of line.matchAll(URL_PATTERN)) {
                        violations.push({
                            file: relative(full),
                            line: index + 1,
                            kind: 'raster',
                            snippet: match[0],
                            message: 'ссылка на изображение в дизайн-системе запрещена',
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
        lines.push('Предупреждения (прямые размеры вне дизайн-системы):');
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
