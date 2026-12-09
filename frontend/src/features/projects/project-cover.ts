/**
 * Детерминированная битмап-обложка 8×8 для карточки проекта.
 *
 * Строка имени хэшируется FNV-1a и раскладывается в симметричный пиксельный
 * знак 8×8 (`#` — чернила, `.` — фон), который затем превращается в SVG-путь
 * функцией `framePath` из `design/glyphs.ts`.
 */

function hashFnv1a(input: string, seed: number): number {
  let hash = seed >>> 0;
  for (let index = 0; index < input.length; index += 1) {
    hash ^= input.charCodeAt(index);
    hash = Math.imul(hash, 16777619) >>> 0;
  }
  return hash >>> 0;
}

/** Создаёт 8×8 матрицу проекта по имени с горизонтальной или 4-лучевой симметрией. */
export function projectCoverFrame(name: string): readonly string[] {
  const normalized = name.trim().toLowerCase() || 'project';
  const h1 = hashFnv1a(normalized, 2166136261);
  const h2 = hashFnv1a(`${normalized}:berry`, 374761393);
  const mode = h2 % 3;

  const grid: boolean[][] = Array.from({ length: 8 }, () => Array.from({ length: 8 }, () => false));

  const setMirror = (row: number, col: number, value: boolean) => {
    const r = grid[row];
    if (!r) return;
    r[col] = value;
    r[7 - col] = value;
  };

  if (mode === 0) {
    // 4-лучевой симметричный герб: плотный графичный узор в рамке 6×6.
    for (let y = 0; y < 4; y += 1) {
      for (let x = 0; x < 4; x += 1) {
        const bit = ((h1 >>> (y * 4 + x)) & 1) === 1;
        setMirror(y, x, bit);
        setMirror(7 - y, x, bit);
      }
    }
  } else if (mode === 1) {
    // Симметричный знак-тотем: все 8 строк по 4 левых столбца.
    for (let y = 0; y < 8; y += 1) {
      for (let x = 0; x < 4; x += 1) {
        const bit = ((h1 >>> ((y * 4 + x) % 32)) & 1) === 1;
        setMirror(y, x, bit);
      }
    }
  } else {
    // Картриджная рамка с симметричной сердцевиной.
    const framed = (h2 & 4) !== 0;
    for (let y = 1; y < 7; y += 1) {
      for (let x = 1; x < 4; x += 1) {
        const bit = (((h1 ^ (h2 >>> 3)) >>> ((y * 3 + x) % 32)) & 1) === 1;
        setMirror(y, x, bit);
      }
    }
    if (framed) {
      setMirror(0, 0, true);
      setMirror(0, 1, true);
      setMirror(1, 0, true);
      setMirror(7, 0, true);
      setMirror(7, 1, true);
      setMirror(6, 0, true);
    } else {
      setMirror(0, 2, true);
      setMirror(0, 3, true);
      setMirror(7, 2, true);
      setMirror(7, 3, true);
    }
  }

  // Контроль плотности: избегаем пустых или сплошных квадратов.
  let filled = 0;
  for (let y = 0; y < 8; y += 1) {
    for (let x = 0; x < 8; x += 1) {
      if (grid[y]?.[x]) filled += 1;
    }
  }
  if (filled < 16) {
    setMirror(2, 2, true);
    setMirror(3, 3, true);
    setMirror(4, 3, true);
    setMirror(5, 2, true);
  } else if (filled > 48) {
    setMirror(3, 3, false);
    setMirror(4, 3, false);
    setMirror(2, 2, false);
    setMirror(5, 2, false);
  }

  return grid.map((row) => row.map((cell) => (cell ? '#' : '.')).join(''));
}
