import type { SurfaceStreamEvent } from '../api/types';

/**
 * Клиент единого SSE-потока workspace/поверхностей v2 (D10, D13).
 *
 * Особенности реализации v2:
 * - WHATWG-совместимый парсер границ кадров `/\r?\n\r?\n/` и строк `/\r?\n/`;
 * - композитная BigInt-дедупликация `(txid, seq) <= (cursorTxid, cursorSeq)` для
 *   `/api/events/stream` и скалярная `seq <= cursorSeq` для legacy/сессионных кадров;
 * - старт от `after_cursor` (`<txid>:<seq>` или `'latest'`) вместо ложного `onGap`-шторма
 *   на несмежных отфильтрованных `seq`: разрыв сигнализируется ТОЛЬКО явным событием `gap`;
 * - немедленный стоп без бесконечного переподключения при `401`/`403`/`404`;
 * - очистка текста ошибки при переходе в `live`.
 */

export type SurfaceStreamStatus = 'idle' | 'connecting' | 'live' | 'recovering' | 'stopped';

export interface SurfaceStreamGap {
  fromCursor: string;
  toCursor: string;
}

export interface CompositeCursor {
  txid: bigint;
  seq: bigint;
}

export interface SurfaceStreamOptions {
  /** Путь потока без префикса /api: например `/events/stream`. */
  path: string;
  /** Параметры запроса: `workspace_id` и необязательное сужение `project_id`. */
  query?: Record<string, string | number | undefined>;
  /** Доменное событие журнала. */
  onEvent: (event: SurfaceStreamEvent) => void;
  onStatus: (status: SurfaceStreamStatus) => void;
  /** Явное событие `gap` от сервера: состояние нужно перечитать. */
  onGap: (gap: SurfaceStreamGap) => void;
  /** Ошибка соединения; при переходе в `live` вызывается `onError(null)`. */
  onError: (message: string | null) => void;
  /** Вызывается при получении HTTP 401/403/404 для остановки потока и реакции auth-слоя. */
  onTerminalStatus?: (status: number) => void;
  /** Задержка первой попытки переподключения. */
  baseDelayMs?: number;
  /** Верхняя граница задержки переподключения. */
  maxDelayMs?: number;
}

export interface SurfaceStreamClient {
  /** Запускает поток от курсора (`<txid>:<seq>`, `'latest'`, или числа `seq`). */
  start(afterCursor?: string | number): void;
  /** Останавливает чтение потока. */
  stop(): void;
  /** Последний полученный курсор `<txid>:<seq>` (или строковый `seq`). */
  lastCursor(): string;
  /** Последний полученный числовой `seq`. */
  lastSeq(): number;
}

const DEFAULT_BASE_DELAY_MS = 500;
const DEFAULT_MAX_DELAY_MS = 8000;
const TERMINAL_HTTP_STATUSES = new Set([401, 403, 404]);
const FRAME_SPLIT_RE = /\r?\n\r?\n/;
const LINE_SPLIT_RE = /\r?\n/;
const COMPOSITE_RE = /^(\d+):(\d+)$/;
const SCALAR_RE = /^\d+$/;

/** Разбирает композитный `<txid>:<seq>` или скалярный `<seq>` курсор в BigInt-пару. */
export function parseCompositeCursor(raw: string | null | undefined): CompositeCursor | null {
  if (!raw) {
    return null;
  }
  const trimmed = raw.trim();
  const comp = COMPOSITE_RE.exec(trimmed);
  if (comp && comp[1] !== undefined && comp[2] !== undefined) {
    return { txid: BigInt(comp[1]), seq: BigInt(comp[2]) };
  }
  if (SCALAR_RE.test(trimmed)) {
    return { txid: 0n, seq: BigInt(trimmed) };
  }
  return null;
}

/** Сравнение двух композитных курсоров: `< 0`, `0`, `> 0`. */
export function compareCursors(left: CompositeCursor, right: CompositeCursor): number {
  if (left.txid !== right.txid) {
    return left.txid < right.txid ? -1 : 1;
  }
  if (left.seq !== right.seq) {
    return left.seq < right.seq ? -1 : 1;
  }
  return 0;
}

/** Проверяет, было ли событие уже доставлено (`event <= cursor`). */
export function isDuplicateCursor(
  incoming: CompositeCursor | null,
  current: CompositeCursor | null,
): boolean {
  if (!incoming || !current) {
    return false;
  }
  return compareCursors(incoming, current) <= 0;
}

/** Форматирует композитный курсор в каноническую строку `<txid>:<seq>` или `<seq>`. */
export function formatCursor(cursor: CompositeCursor): string {
  return cursor.txid > 0n
    ? `${cursor.txid.toString()}:${cursor.seq.toString()}`
    : cursor.seq.toString();
}

export function createSurfaceStreamClient(options: SurfaceStreamOptions): SurfaceStreamClient {
  const baseDelay = options.baseDelayMs ?? DEFAULT_BASE_DELAY_MS;
  const maxDelay = options.maxDelayMs ?? DEFAULT_MAX_DELAY_MS;

  let controller: AbortController | null = null;
  let stopped = true;
  let cursor: CompositeCursor | null = null;
  let startCursorParam = 'latest';
  let attempt = 0;
  let generation = 0;

  const stop = (): void => {
    stopped = true;
    generation += 1;
    controller?.abort();
    controller = null;
    options.onStatus('stopped');
  };

  const start = (afterCursor: string | number = 'latest'): void => {
    generation += 1;
    stopped = false;
    attempt = 0;
    if (typeof afterCursor === 'number') {
      startCursorParam = afterCursor <= 0 ? 'latest' : String(afterCursor);
      cursor = afterCursor > 0 ? { txid: 0n, seq: BigInt(afterCursor) } : null;
    } else if (afterCursor === 'latest' || afterCursor === '') {
      startCursorParam = 'latest';
      cursor = null;
    } else {
      startCursorParam = afterCursor;
      cursor = parseCompositeCursor(afterCursor);
    }
    controller?.abort();
    void loop(generation);
  };

  const loop = async (current: number): Promise<void> => {
    while (!stopped && current === generation) {
      controller = new AbortController();
      options.onStatus(attempt === 0 ? 'connecting' : 'recovering');
      const resumeCursor = cursor ? formatCursor(cursor) : startCursorParam;
      try {
        const headers: Record<string, string> = { Accept: 'text/event-stream' };
        if (resumeCursor && resumeCursor !== 'latest') {
          headers['Last-Event-ID'] = resumeCursor;
        }
        const response = await fetch(streamUrl(options.path, options.query ?? {}, resumeCursor), {
          credentials: 'include',
          headers,
          signal: controller.signal,
        });

        if (TERMINAL_HTTP_STATUSES.has(response.status)) {
          stopped = true;
          options.onStatus('stopped');
          options.onError(`Поток событий недоступен: HTTP ${response.status}`);
          options.onTerminalStatus?.(response.status);
          return;
        }

        if (!response.ok || !response.body) {
          throw new Error('Поток поверхностей недоступен: ' + response.status);
        }

        attempt = 0;
        // Очистка ошибки при переходе в live (D13).
        options.onError(null);
        options.onStatus('live');
        await readFrames(response.body, (event) => {
          if (event.type === 'gap') {
            const toCursor = event.cursor ?? String(event.seq);
            const fromCursor = cursor ? formatCursor(cursor) : startCursorParam;
            const parsed = parseCompositeCursor(toCursor);
            if (parsed) {
              cursor = parsed;
            }
            options.onGap({ fromCursor, toCursor });
            return;
          }
          const incoming = parseCompositeCursor(
            event.cursor ?? (event.txid ? `${event.txid}:${event.seq}` : String(event.seq)),
          );
          if (isDuplicateCursor(incoming, cursor)) {
            return;
          }
          if (incoming) {
            cursor = incoming;
          }
          options.onEvent(event);
        });
        if (stopped || current !== generation) {
          return;
        }
        options.onStatus('recovering');
        await delay(baseDelay, controller.signal);
        attempt += 1;
      } catch (cause) {
        if (stopped || current !== generation) {
          return;
        }
        options.onStatus('recovering');
        options.onError(errorText(cause));
        await delay(backoff(attempt, baseDelay, maxDelay), controller.signal);
        attempt += 1;
      }
    }
  };

  return {
    start,
    stop,
    lastCursor: () => (cursor ? formatCursor(cursor) : startCursorParam),
    lastSeq: () => (cursor ? Number(cursor.seq) : 0),
  };
}

function streamUrl(
  path: string,
  query: Record<string, string | number | undefined>,
  afterCursor: string,
): string {
  const params = new URLSearchParams();
  params.set('after_cursor', afterCursor || 'latest');
  for (const [name, value] of Object.entries(query)) {
    if (value === undefined || value === '') {
      continue;
    }
    params.set(name, String(value));
  }
  return '/api' + path + '?' + params.toString();
}

function backoff(attempt: number, baseDelay: number, maxDelay: number): number {
  const exp = Math.min(baseDelay * 2 ** attempt, maxDelay);
  const jitter = Math.floor(Math.random() * Math.max(1, exp * 0.25));
  return Math.min(exp + jitter, maxDelay);
}

function delay(ms: number, signal?: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    if (signal?.aborted) {
      resolve();
      return;
    }
    const timer = setTimeout(() => {
      signal?.removeEventListener('abort', onAbort);
      resolve();
    }, ms);
    const onAbort = () => {
      clearTimeout(timer);
      resolve();
    };
    signal?.addEventListener('abort', onAbort, { once: true });
  });
}

function errorText(cause: unknown): string {
  if (cause instanceof Error) {
    return cause.message;
  }
  return 'Соединение с потоком поверхностей прервано';
}

/** Читает WHATWG SSE-кадры, разделённые `\n\n` или `\r\n\r\n`. */
async function readFrames(
  body: ReadableStream<Uint8Array>,
  onFrame: (event: SurfaceStreamEvent) => void,
): Promise<void> {
  const reader = body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) {
        break;
      }
      buffer += decoder.decode(value, { stream: true });
      let match = FRAME_SPLIT_RE.exec(buffer);
      while (match !== null) {
        const raw = buffer.slice(0, match.index);
        buffer = buffer.slice(match.index + match[0].length);
        const frame = parseFrame(raw);
        if (frame) {
          onFrame(frame);
        }
        match = FRAME_SPLIT_RE.exec(buffer);
      }
    }
    buffer += decoder.decode();
    const tail = parseFrame(buffer);
    if (tail) {
      onFrame(tail);
    }
  } finally {
    reader.releaseLock();
  }
}

/** Разбирает один WHATWG SSE-кадр (`id`, `event`, `data`) с поддержкой `\r\n` и `<txid>:<seq>`. */
export function parseFrame(raw: string): SurfaceStreamEvent | null {
  let frameId = '';
  let frameType: string | null = null;
  const data: string[] = [];

  for (const line of raw.split(LINE_SPLIT_RE)) {
    if (!line || line.startsWith(':')) {
      continue;
    }
    const separator = line.indexOf(':');
    const name = separator === -1 ? line : line.slice(0, separator);
    const value = separator === -1 ? '' : line.slice(separator + 1).replace(/^ /, '');
    if (name === 'id') {
      frameId = value.trim();
    } else if (name === 'event') {
      frameType = value.trim();
    } else if (name === 'data') {
      data.push(value);
    }
  }

  if (!frameType && data.length === 0) {
    return null;
  }

  let payload: unknown = {};
  if (data.length > 0) {
    try {
      payload = JSON.parse(data.join('\n')) as unknown;
    } catch {
      return null;
    }
  }
  if (typeof payload !== 'object' || payload === null) {
    return null;
  }

  const record = payload as Record<string, unknown>;
  const type =
    frameType === 'gap' ? 'gap' : typeof record['type'] === 'string' ? record['type'] : frameType;
  if (!type) {
    return null;
  }

  const parsedId = parseCompositeCursor(frameId);
  const recordSeq =
    typeof record['seq'] === 'number' ? record['seq'] : parsedId ? Number(parsedId.seq) : 0;
  const recordTxid =
    typeof record['txid'] === 'string' || typeof record['txid'] === 'number'
      ? String(record['txid'])
      : parsedId && parsedId.txid > 0n
        ? parsedId.txid.toString()
        : undefined;
  const cursor =
    typeof record['cursor'] === 'string'
      ? record['cursor']
      : frameId || (recordTxid ? `${recordTxid}:${recordSeq}` : String(recordSeq));
  const body = record['payload'];

  return {
    seq: recordSeq,
    txid: recordTxid,
    cursor,
    type,
    occurred_at: typeof record['occurred_at'] === 'string' ? record['occurred_at'] : null,
    project_id: typeof record['project_id'] === 'string' ? record['project_id'] : null,
    payload:
      typeof body === 'object' && body !== null
        ? (body as Record<string, unknown>)
        : (record as Record<string, unknown>),
  };
}
