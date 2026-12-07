/**
 * Разбор unified diff (D6).
 *
 * Разбор построчный и без зависимостей: строка с `+` — добавленная, с `-` —
 * удалённая, остальные — контекст. Заголовки файла (`---` и `+++`) и заголовок
 * диапазона (`@@`) помечены отдельно: это служебные строки, а не правки.
 *
 * Содержимое артефакта показывается как текст: разметка не выполняется.
 */

export type DiffLineKind = 'added' | 'removed' | 'context' | 'hunk' | 'header';

export interface DiffLine {
  kind: DiffLineKind;
  /** Строка diff без служебного префикса: содержимое строки файла. */
  text: string;
  /** Префикс строки diff: +, -, пробел или служебный маркер. */
  prefix: string;
}

export interface ParsedDiff {
  lines: DiffLine[];
  /** Число добавленных строк. */
  added: number;
  /** Число удалённых строк. */
  removed: number;
}

export function parseDiff(content: string): ParsedDiff {
  const lines: DiffLine[] = [];
  let added = 0;
  let removed = 0;

  for (const raw of content.split('\n')) {
    const kind = lineKind(raw);
    if (kind === 'added') {
      added += 1;
    } else if (kind === 'removed') {
      removed += 1;
    }
    lines.push({ kind, text: stripPrefix(raw, kind), prefix: prefixOf(raw, kind) });
  }

  return { lines, added, removed };
}

/** Вид строки diff по её началу. */
function lineKind(raw: string): DiffLineKind {
  if (raw.startsWith('diff --git') || raw.startsWith('index ') || raw.startsWith('--- ')) {
    return 'header';
  }
  if (raw.startsWith('+++ ')) {
    return 'header';
  }
  if (raw.startsWith('@@')) {
    return 'hunk';
  }
  if (raw.startsWith('+')) {
    return 'added';
  }
  if (raw.startsWith('-')) {
    return 'removed';
  }
  return 'context';
}

/** Префикс строки diff: служебный маркер или знак правки. */
function prefixOf(raw: string, kind: DiffLineKind): string {
  if (kind === 'added') {
    return '+';
  }
  if (kind === 'removed') {
    return '-';
  }
  if (kind === 'context') {
    return raw.startsWith(' ') ? ' ' : '';
  }
  return '';
}

/** Содержимое строки без префикса diff. */
function stripPrefix(raw: string, kind: DiffLineKind): string {
  if (kind === 'added' || kind === 'removed') {
    return raw.slice(1);
  }
  if (kind === 'context' && raw.startsWith(' ')) {
    return raw.slice(1);
  }
  return raw;
}
