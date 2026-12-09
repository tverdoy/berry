/**
 * Генератор пиксельного шрифта Berry Pixel (TrueType) из битовых матриц.
 *
 * Шрифт — акцент дизайн-языка Dither/Bitmap: бренд, метки разделов, счётчики и
 * крупные цифры. Сетка глифа: 2 строки над прописной (диакритика Ё, Й), 7 строк
 * прописной и 1 строка выносного элемента (Д, Ц, Щ, запятая). Строчные буквы
 * отображаются капителью — тем же глифом, что и прописные.
 *
 * Скрипт детерминирован и не имеет зависимостей: повторный запуск даёт тот же файл.
 *
 * Запуск: node scripts/build-pixel-font.mjs
 * Результат: src/design/fonts/berry-pixel.ttf
 */
import { writeFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const OUTPUT = path.join(ROOT, 'src/design/fonts/berry-pixel.ttf');

/** Размер пикселя в единицах шрифта: 8 пикселей на em. */
const PX = 128;
const UNITS_PER_EM = 1024;
/** Строки над прописной, строки прописной и выносной строки. */
const ABOVE = 2;
const CAP = 7;
const BELOW = 1;
const ASCENT = (ABOVE + CAP) * PX;
const DESCENT = 2 * PX;

/**
 * Глиф: 7 строк прописной через `/`; `^` в начале — строки над прописной,
 * `|` в конце — выносная строка. Ширина глифа — длина строки.
 */
const G = {
    A: '.###./#...#/#...#/#####/#...#/#...#/#...#',
    B: '####./#...#/#...#/####./#...#/#...#/####.',
    C: '.###./#...#/#..../#..../#..../#...#/.###.',
    D: '####./#...#/#...#/#...#/#...#/#...#/####.',
    E: '#####/#..../#..../####./#..../#..../#####',
    F: '#####/#..../#..../####./#..../#..../#....',
    G: '.###./#...#/#..../#.###/#...#/#...#/.####',
    H: '#...#/#...#/#...#/#####/#...#/#...#/#...#',
    I: '###/.#./.#./.#./.#./.#./###',
    J: '..###/...#./...#./...#./#..#./#..#./.##..',
    K: '#...#/#..#./#.#../##.../#.#../#..#./#...#',
    L: '#..../#..../#..../#..../#..../#..../#####',
    M: '#...#/##.##/#.#.#/#.#.#/#...#/#...#/#...#',
    N: '#...#/#...#/##..#/#.#.#/#..##/#...#/#...#',
    O: '.###./#...#/#...#/#...#/#...#/#...#/.###.',
    P: '####./#...#/#...#/####./#..../#..../#....',
    Q: '.###./#...#/#...#/#...#/#.#.#/#..#./.##.#',
    R: '####./#...#/#...#/####./#.#../#..#./#...#',
    S: '.####/#..../#..../.###./....#/....#/####.',
    T: '#####/..#../..#../..#../..#../..#../..#..',
    U: '#...#/#...#/#...#/#...#/#...#/#...#/.###.',
    V: '#...#/#...#/#...#/#...#/#...#/.#.#./..#..',
    W: '#...#/#...#/#...#/#.#.#/#.#.#/#.#.#/.#.#.',
    X: '#...#/#...#/.#.#./..#../.#.#./#...#/#...#',
    Y: '#...#/#...#/.#.#./..#../..#../..#../..#..',
    Z: '#####/....#/...#./..#../.#.../#..../#####',
    0: '.###./#...#/#..##/#.#.#/##..#/#...#/.###.',
    1: '..#../.##../..#../..#../..#../..#../.###.',
    2: '.###./#...#/....#/...#./..#../.#.../#####',
    3: '####./....#/....#/.###./....#/....#/####.',
    4: '...#./..##./.#.#./#..#./#####/...#./...#.',
    5: '#####/#..../####./....#/....#/#...#/.###.',
    6: '..##./.#.../#..../####./#...#/#...#/.###.',
    7: '#####/....#/...#./..#../.#.../.#.../.#...',
    8: '.###./#...#/#...#/.###./#...#/#...#/.###.',
    9: '.###./#...#/#...#/.####/....#/...#./.##..',
    Б: '#####/#..../#..../####./#...#/#...#/####.',
    Г: '#####/#..../#..../#..../#..../#..../#....',
    Д: '.###./.#.#./.#.#./.#.#./.#.#./.#.#./#####|#...#',
    Ё: '^.#.#./...../#####/#..../#..../####./#..../#..../#####',
    Ж: '#.#.#/#.#.#/.###./..#../.###./#.#.#/#.#.#',
    З: '.###./#...#/....#/..##./....#/#...#/.###.',
    И: '#...#/#...#/#..##/#.#.#/##..#/#...#/#...#',
    Й: '^.#.#./..#../#...#/#...#/#..##/#.#.#/##..#/#...#/#...#',
    Л: '..###/.#..#/.#..#/.#..#/.#..#/.#..#/#...#',
    П: '#####/#...#/#...#/#...#/#...#/#...#/#...#',
    У: '#...#/#...#/#...#/.####/....#/#...#/.###.',
    Ф: '..#../.###./#.#.#/#.#.#/#.#.#/.###./..#..',
    Ц: '#..#./#..#./#..#./#..#./#..#./#..#./#####|....#',
    Ч: '#...#/#...#/#...#/.####/....#/....#/....#',
    Ш: '#.#.#/#.#.#/#.#.#/#.#.#/#.#.#/#.#.#/#####',
    Щ: '#.#.#/#.#.#/#.#.#/#.#.#/#.#.#/#.#.#/#####|....#',
    Ъ: '##.../.#.../.#.../.###./.#..#/.#..#/.###.',
    Ы: '#...#/#...#/#...#/##..#/#.#.#/#.#.#/##..#',
    Ь: '#..../#..../#..../####./#...#/#...#/####.',
    Э: '.###./#...#/....#/..###/....#/#...#/.###.',
    Ю: '#..#./#.#.#/#.#.#/###.#/#.#.#/#.#.#/#..#.',
    Я: '.####/#...#/#...#/.####/..#.#/.#..#/#...#',
    ' ': '.../.../.../.../.../.../...',
    '.': '././././././#',
    ',': '../../../../../.#/.#|#.',
    ':': '././#/././#/.',
    ';': '../../.#/../../.#/.#|#.',
    '!': '#/#/#/#/#/./#',
    '?': '.###./#...#/....#/...#./..#../...../..#..',
    '-': '..../..../..../####/..../..../....',
    '–': '...../...../...../#####/...../...../.....',
    '—': '....../....../....../######/....../....../......',
    _: '...../...../...../...../...../...../#####',
    '/': '....#/...#./...#./..#../.#.../.#.../#....',
    '\\': '#..../.#.../.#.../..#../...#./...#./....#',
    '(': '..#/.#./#../#../#../.#./..#',
    ')': '#../.#./..#/..#/..#/.#./#..',
    '[': '###/#../#../#../#../#../###',
    ']': '###/..#/..#/..#/..#/..#/###',
    '+': '...../..#../..#../#####/..#../..#../.....',
    '=': '...../...../#####/...../#####/...../.....',
    '*': '...../#.#.#/.###./#####/.###./#.#.#/.....',
    '#': '.#.#./.#.#./#####/.#.#./#####/.#.#./.#.#.',
    '%': '##..#/##..#/...#./..#../.#.../#..##/#..##',
    '&': '.##../#..#./#.#../.#.../#.#.#/#..#./.##.#',
    '@': '.###./#...#/#.###/#.#.#/#.###/#..../.####',
    $: '..#../.####/#.#../.###./..#.#/####./..#..',
    '·': './././#/././.',
    '•': '.../.../###/###/###/.../...',
    '"': '#.#/#.#/.../.../.../.../...',
    "'": '#/#/././././.',
    '<': '...#/..#./.#../#.../.#../..#./...#',
    '>': '#.../.#../..#./...#/..#./.#../#...',
    '|': '#/#/#/#/#/#/#',
    '«': '...../..#.#/.#.#./#.#../.#.#./..#.#/.....',
    '»': '...../#.#../.#.#./..#.#/.#.#./#.#../.....',
    '→': '...../..#../...#./#####/...#./..#../.....',
    '←': '...../..#../.#.../#####/.#.../..#../.....',
    '↑': '..#../.###./#.#.#/..#../..#../..#../..#..',
    '↓': '..#../..#../..#../..#../#.#.#/.###./..#..',
    '×': '...../#...#/.#.#./..#../.#.#./#...#/.....',
    '…': '...../...../...../...../...../...../#.#.#',
    '~': '...../...../.##.#/#.##./...../...../.....',
    '^': '..#../.#.#./#...#/...../...../...../.....',
    '`': '#./.#/../../../../..',
    '°': '.#./#.#/.#./.../.../.../...',
    '№': '#..#../##.#../#.##.#/#..#.#/#..#.#/#..#../#..###',
    '▌': '###/###/###/###/###/###/###|###',
    '█': '#####/#####/#####/#####/#####/#####/#####|#####',
};

/** Пары «строчная → прописная»: строчные отображаются капителью. */
const LOWER_TO_UPPER = (code) => {
    const char = String.fromCodePoint(code);
    const upper = char.toUpperCase();
    return upper.length === 1 && upper !== char ? upper : null;
};

/** Кириллица: А В Е К М Н О Р С Т Х совпадают с латиницей по начертанию. */
const ALIASES = {
    А: 'A',
    В: 'B',
    Е: 'E',
    К: 'K',
    М: 'M',
    Н: 'H',
    О: 'O',
    Р: 'P',
    С: 'C',
    Т: 'T',
    Х: 'X',
};

/** Разбирает описание глифа в сетку строк ABOVE + CAP + BELOW. */
function parseGlyph(spec) {
    let body = spec;
    let above = [];
    let below = [];
    if (body.startsWith('^')) {
        const parts = body.slice(1).split('/');
        above = parts.slice(0, ABOVE);
        body = parts.slice(ABOVE).join('/');
    }
    if (body.includes('|')) {
        const [main, tail] = body.split('|');
        body = main;
        below = tail.split('/');
    }
    const cap = body.split('/');
    if (cap.length !== CAP) {
        throw new Error(`Глиф "${spec}": ожидалось ${CAP} строк прописной, получено ${cap.length}`);
    }
    const width = cap[0].length;
    const blank = '.'.repeat(width);
    const rows = [
        ...Array.from({ length: ABOVE - above.length }, () => blank),
        ...above,
        ...cap,
        ...below,
        ...Array.from({ length: BELOW - below.length }, () => blank),
    ];
    for (const row of rows) {
        if (row.length !== width) {
            throw new Error(`Глиф "${spec}": строки разной ширины`);
        }
    }
    return { width, rows };
}

/**
 * Контуры глифа: обход границы закрашенных пикселей по часовой стрелке
 * (система координат y вверх), коллинеарные точки удаляются.
 */
function traceContours({ width, rows }) {
    const height = rows.length;
    const filled = (c, r) => c >= 0 && c < width && r >= 0 && r < height && rows[r][c] === '#';
    // Ось y шрифта: низ строки r — (ABOVE + CAP - 1 - r) пикселей над базовой линией.
    const yOf = (r) => (ABOVE + CAP - r) * PX;
    const edges = new Map();
    const key = (x, y) => `${x},${y}`;
    const addEdge = (x0, y0, x1, y1) => {
        const k = key(x0, y0);
        if (!edges.has(k)) {
            edges.set(k, []);
        }
        edges.get(k).push([x1, y1]);
    };
    for (let r = 0; r < height; r += 1) {
        for (let c = 0; c < width; c += 1) {
            if (!filled(c, r)) continue;
            const x0 = c * PX;
            const x1 = (c + 1) * PX;
            const yTop = yOf(r);
            const yBottom = yOf(r + 1);
            if (!filled(c - 1, r)) addEdge(x0, yBottom, x0, yTop);
            if (!filled(c, r - 1)) addEdge(x0, yTop, x1, yTop);
            if (!filled(c + 1, r)) addEdge(x1, yTop, x1, yBottom);
            if (!filled(c, r + 1)) addEdge(x1, yBottom, x0, yBottom);
        }
    }
    const contours = [];
    const starts = [...edges.keys()].sort();
    for (const start of starts) {
        while (edges.get(start)?.length) {
            const points = [];
            let [x, y] = start.split(',').map(Number);
            let prev = null;
            for (;;) {
                const k = key(x, y);
                const outs = edges.get(k);
                if (!outs || outs.length === 0) break;
                // На вершине с двумя выходами (пиксели касаются углом) берём поворот направо,
                // чтобы контуры не пересекались.
                let index = 0;
                if (outs.length > 1 && prev) {
                    const [dx, dy] = [x - prev[0], y - prev[1]];
                    const right = [dy, -dx];
                    const found = outs.findIndex(
                        ([nx, ny]) =>
                            Math.sign(nx - x) === Math.sign(right[0]) &&
                            Math.sign(ny - y) === Math.sign(right[1]),
                    );
                    index = found >= 0 ? found : 0;
                }
                const [nx, ny] = outs.splice(index, 1)[0];
                points.push([x, y]);
                prev = [x, y];
                x = nx;
                y = ny;
            }
            contours.push(simplify(points));
        }
    }
    return contours;
}

/** Удаляет точки, лежащие на прямой между соседями. */
function simplify(points) {
    const result = [];
    const n = points.length;
    for (let i = 0; i < n; i += 1) {
        const a = points[(i - 1 + n) % n];
        const b = points[i];
        const c = points[(i + 1) % n];
        const collinear = (b[0] - a[0]) * (c[1] - b[1]) - (b[1] - a[1]) * (c[0] - b[0]) === 0;
        if (!collinear) result.push(b);
    }
    return result;
}

/* ---------- Сборка таблиц TrueType ---------- */

class Writer {
    constructor() {
        this.bytes = [];
    }
    u8(v) {
        this.bytes.push(v & 0xff);
    }
    u16(v) {
        this.u8(v >> 8);
        this.u8(v);
    }
    i16(v) {
        this.u16(v < 0 ? v + 0x10000 : v);
    }
    u32(v) {
        this.u16((v >>> 16) & 0xffff);
        this.u16(v & 0xffff);
    }
    tag(s) {
        for (const ch of s) this.u8(ch.charCodeAt(0));
    }
    raw(arr) {
        for (const b of arr) this.u8(b);
    }
    pad4() {
        while (this.bytes.length % 4) this.u8(0);
    }
    get length() {
        return this.bytes.length;
    }
    buffer() {
        return Buffer.from(this.bytes);
    }
}

function checksum(buf) {
    let sum = 0;
    const padded = Buffer.concat([buf, Buffer.alloc((4 - (buf.length % 4)) % 4)]);
    for (let i = 0; i < padded.length; i += 4) {
        sum = (sum + padded.readUInt32BE(i)) >>> 0;
    }
    return sum;
}

function buildGlyphs() {
    // Глиф 0 — .notdef (рамка), дальше — уникальные описания в стабильном порядке.
    const glyphs = [
        { name: '.notdef', grid: parseGlyph('#####/#...#/#...#/#...#/#...#/#...#/#####') },
    ];
    const indexBySpec = new Map();
    const cmap = new Map();
    const add = (char, spec) => {
        if (!indexBySpec.has(spec)) {
            indexBySpec.set(spec, glyphs.length);
            glyphs.push({ name: `g${glyphs.length}`, grid: parseGlyph(spec) });
        }
        cmap.set(char.codePointAt(0), indexBySpec.get(spec));
    };
    for (const [char, spec] of Object.entries(G)) add(char, spec);
    for (const [char, target] of Object.entries(ALIASES)) add(char, G[target]);
    // Строчные латиница и кириллица (включая ё и й) — капителью.
    const lowerRanges = [
        [0x61, 0x7a],
        [0x430, 0x44f],
        [0x451, 0x451],
    ];
    for (const [from, to] of lowerRanges) {
        for (let code = from; code <= to; code += 1) {
            const upper = LOWER_TO_UPPER(code);
            const upperCode = upper?.codePointAt(0);
            if (upperCode !== undefined && cmap.has(upperCode)) {
                cmap.set(code, cmap.get(upperCode));
            }
        }
    }
    // Неразрывные пробелы (в том числе узкий \u202f из Intl.NumberFormat) — как обычный.
    cmap.set(0xa0, cmap.get(0x20));
    cmap.set(0x202f, cmap.get(0x20));
    return { glyphs, cmap };
}

function buildFont() {
    const { glyphs, cmap } = buildGlyphs();

    const glyf = new Writer();
    const offsets = [];
    const metrics = [];
    let maxPoints = 0;
    let maxContours = 0;
    const bbox = { xMin: 0, yMin: 0, xMax: 0, yMax: 0 };

    for (const glyph of glyphs) {
        offsets.push(glyf.length);
        const advance = (glyph.grid.width + 1) * PX;
        const contours = traceContours(glyph.grid);
        if (contours.length === 0) {
            metrics.push({ advance, lsb: 0 });
            continue;
        }
        const all = contours.flat();
        const xMin = Math.min(...all.map((p) => p[0]));
        const yMin = Math.min(...all.map((p) => p[1]));
        const xMax = Math.max(...all.map((p) => p[0]));
        const yMax = Math.max(...all.map((p) => p[1]));
        bbox.xMin = Math.min(bbox.xMin, xMin);
        bbox.yMin = Math.min(bbox.yMin, yMin);
        bbox.xMax = Math.max(bbox.xMax, xMax);
        bbox.yMax = Math.max(bbox.yMax, yMax);
        maxPoints = Math.max(maxPoints, all.length);
        maxContours = Math.max(maxContours, contours.length);
        metrics.push({ advance, lsb: xMin });

        glyf.i16(contours.length);
        glyf.i16(xMin);
        glyf.i16(yMin);
        glyf.i16(xMax);
        glyf.i16(yMax);
        let end = -1;
        for (const contour of contours) {
            end += contour.length;
            glyf.u16(end);
        }
        glyf.u16(0); // без инструкций хинтинга
        for (let i = 0; i < all.length; i += 1) glyf.u8(0x01); // точки на кривой, 16-битные смещения
        let px = 0;
        for (const [x] of all) {
            glyf.i16(x - px);
            px = x;
        }
        let py = 0;
        for (const [, y] of all) {
            glyf.i16(y - py);
            py = y;
        }
        glyf.pad4();
    }
    offsets.push(glyf.length);

    const loca = new Writer();
    for (const offset of offsets) loca.u32(offset);

    const numGlyphs = glyphs.length;
    const advanceMax = Math.max(...metrics.map((m) => m.advance));

    const head = new Writer();
    head.u32(0x00010000);
    head.u32(0x00010000);
    head.u32(0); // checkSumAdjustment — заполняется после сборки
    head.u32(0x5f0f3cf5);
    head.u16(0x000b);
    head.u16(UNITS_PER_EM);
    // Даты создания и изменения фиксированы ради детерминированной сборки.
    const fixedDate = 3_900_000_000;
    head.u32(0);
    head.u32(fixedDate);
    head.u32(0);
    head.u32(fixedDate);
    head.i16(bbox.xMin);
    head.i16(bbox.yMin);
    head.i16(bbox.xMax);
    head.i16(bbox.yMax);
    head.u16(0);
    head.u16(8);
    head.i16(2);
    head.i16(1); // длинные смещения loca
    head.i16(0);

    const hhea = new Writer();
    hhea.u32(0x00010000);
    hhea.i16(ASCENT);
    hhea.i16(-DESCENT);
    hhea.i16(0);
    hhea.u16(advanceMax);
    hhea.i16(0);
    hhea.i16(PX);
    hhea.i16(bbox.xMax);
    hhea.i16(1);
    hhea.i16(0);
    hhea.i16(0);
    for (let i = 0; i < 4; i += 1) hhea.i16(0);
    hhea.i16(0);
    hhea.u16(numGlyphs);

    const hmtx = new Writer();
    for (const m of metrics) {
        hmtx.u16(m.advance);
        hmtx.i16(m.lsb);
    }

    const maxp = new Writer();
    maxp.u32(0x00010000);
    maxp.u16(numGlyphs);
    maxp.u16(maxPoints);
    maxp.u16(maxContours);
    maxp.u16(0);
    maxp.u16(0);
    maxp.u16(2);
    for (let i = 0; i < 8; i += 1) maxp.u16(0);

    const codes = [...cmap.keys()].sort((a, b) => a - b);
    const cmapTable = new Writer();
    {
        const segments = codes.map((code) => ({
            start: code,
            end: code,
            delta: cmap.get(code) - code,
        }));
        segments.push({ start: 0xffff, end: 0xffff, delta: 1 });
        const segCount = segments.length;
        const searchRange = 2 * 2 ** Math.floor(Math.log2(segCount));
        const sub = new Writer();
        sub.u16(4);
        sub.u16(16 + segCount * 8);
        sub.u16(0);
        sub.u16(segCount * 2);
        sub.u16(searchRange);
        sub.u16(Math.floor(Math.log2(segCount)));
        sub.u16(segCount * 2 - searchRange);
        for (const s of segments) sub.u16(s.end);
        sub.u16(0);
        for (const s of segments) sub.u16(s.start);
        for (const s of segments) sub.u16((s.delta + 0x10000) % 0x10000);
        for (let i = 0; i < segCount; i += 1) sub.u16(0);
        cmapTable.u16(0);
        cmapTable.u16(2);
        cmapTable.u16(0);
        cmapTable.u16(3);
        cmapTable.u32(20);
        cmapTable.u16(3);
        cmapTable.u16(1);
        cmapTable.u32(20);
        cmapTable.raw(sub.bytes);
    }

    const names = [
        [0, 'Copyright 2026 The berry Authors'],
        [1, 'Berry Pixel'],
        [2, 'Regular'],
        [3, 'Berry Pixel Regular 1.000'],
        [4, 'Berry Pixel Regular'],
        [5, 'Version 1.000'],
        [6, 'BerryPixel-Regular'],
        [13, 'This Font Software is licensed under the SIL Open Font License, Version 1.1.'],
        [14, 'https://openfontlicense.org'],
    ];
    const name = new Writer();
    {
        const encoded = names.map(([id, text]) => {
            const bytes = [];
            for (const ch of text) {
                const code = ch.charCodeAt(0);
                bytes.push(code >> 8, code & 0xff);
            }
            return { id, bytes };
        });
        name.u16(0);
        name.u16(encoded.length);
        name.u16(6 + encoded.length * 12);
        let offset = 0;
        for (const { id, bytes } of encoded) {
            name.u16(3);
            name.u16(1);
            name.u16(0x409);
            name.u16(id);
            name.u16(bytes.length);
            name.u16(offset);
            offset += bytes.length;
        }
        for (const { bytes } of encoded) name.raw(bytes);
    }

    const os2 = new Writer();
    {
        const avg = Math.round(metrics.reduce((sum, m) => sum + m.advance, 0) / metrics.length);
        os2.u16(4);
        os2.i16(avg);
        os2.u16(400);
        os2.u16(5);
        os2.u16(0);
        os2.i16(5 * PX);
        os2.i16(5 * PX);
        os2.i16(0);
        os2.i16(PX);
        os2.i16(5 * PX);
        os2.i16(5 * PX);
        os2.i16(0);
        os2.i16(4 * PX);
        os2.i16(PX);
        os2.i16(3 * PX);
        os2.i16(0);
        os2.raw([2, 0, 5, 9, 0, 0, 0, 0, 0, 0]);
        os2.u32((1 << 0) | (1 << 1) | (1 << 9));
        os2.u32(0);
        os2.u32(0);
        os2.u32(0);
        os2.tag('BRRY');
        os2.u16(0x0040);
        os2.u16(Math.min(codes[0], 0xffff));
        os2.u16(Math.min(codes[codes.length - 1], 0xffff));
        os2.i16(ASCENT);
        os2.i16(-DESCENT);
        os2.i16(0);
        os2.u16(ASCENT);
        os2.u16(DESCENT);
        os2.u32((1 << 0) | (1 << 2));
        os2.u32(0);
        os2.i16(CAP * PX);
        os2.i16(CAP * PX);
        os2.u16(0);
        os2.u16(32);
        os2.u16(0);
    }

    const post = new Writer();
    post.u32(0x00030000);
    post.u32(0);
    post.i16(-PX);
    post.i16(PX);
    for (let i = 0; i < 5; i += 1) post.u32(0);

    const tables = [
        ['OS/2', os2],
        ['cmap', cmapTable],
        ['glyf', glyf],
        ['head', head],
        ['hhea', hhea],
        ['hmtx', hmtx],
        ['loca', loca],
        ['maxp', maxp],
        ['name', name],
        ['post', post],
    ];

    const numTables = tables.length;
    const entrySelector = Math.floor(Math.log2(numTables));
    const searchRange = 2 ** entrySelector * 16;
    const font = new Writer();
    font.u32(0x00010000);
    font.u16(numTables);
    font.u16(searchRange);
    font.u16(entrySelector);
    font.u16(numTables * 16 - searchRange);
    let offset = 12 + numTables * 16;
    const bodies = [];
    let headOffset = 0;
    for (const [tag, writer] of tables) {
        const buf = writer.buffer();
        font.tag(tag);
        font.u32(checksum(buf));
        font.u32(offset);
        font.u32(buf.length);
        if (tag === 'head') headOffset = offset;
        const padded = Buffer.concat([buf, Buffer.alloc((4 - (buf.length % 4)) % 4)]);
        bodies.push(padded);
        offset += padded.length;
    }
    const result = Buffer.concat([font.buffer(), ...bodies]);
    const adjustment = (0xb1b0afba - checksum(result)) >>> 0;
    result.writeUInt32BE(adjustment, headOffset + 8);
    return { result, numGlyphs, mapped: codes.length };
}

const { result, numGlyphs, mapped } = buildFont();
writeFileSync(OUTPUT, result);
console.log(`berry-pixel.ttf: ${result.length} байт, глифов ${numGlyphs}, символов ${mapped}`);
