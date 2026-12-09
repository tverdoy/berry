/**
 * Разбор unified diff (D6, 9.6).
 *
 * Поддерживает многофайловые git-диффы, CRLF, заголовки `diff --git`, `index`,
 * `new/deleted file mode`, `rename from/to`, `Binary files`, `\ No newline at end of file`
 * и диапазоны `@@`.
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

  const normalized = content.replace(/\r\n/g, '\n');
  for (const raw of normalized.split('\n')) {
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
  if (
    raw.startsWith('diff --git') ||
    raw.startsWith('index ') ||
    raw.startsWith('--- ') ||
    raw.startsWith('+++ ') ||
    raw.startsWith('new file mode ') ||
    raw.startsWith('deleted file mode ') ||
    raw.startsWith('old mode ') ||
    raw.startsWith('new mode ') ||
    raw.startsWith('similarity index ') ||
    raw.startsWith('rename from ') ||
    raw.startsWith('rename to ') ||
    raw.startsWith('Binary files ') ||
    raw.startsWith('\\ No newline at end of file')
  ) {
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
