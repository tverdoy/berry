import type { AgentStreamEventType } from '../api/types';

/** Состояние подключения к потоку сессии. */
export type StreamStatus = 'idle' | 'connecting' | 'live' | 'recovering' | 'stopped';

/** Кадр потока: порядковый номер, ход, тип и payload события. */
export interface AgentStreamFrame {
  seq: number;
  /** Ход, к которому относится событие. */
  turnId: string;
  type: AgentStreamEventType;
  data: Record<string, unknown>;
}

export interface StreamClientOptions {
  /** Путь потока без префикса /api. */
  path: string;
  onFrame: (frame: AgentStreamFrame) => void;
  onStatus: (status: StreamStatus) => void;
  /** Курсор истёк: клиент перечитывает историю и начинает поток заново. */
  onCursorExpired: () => void;
  onError: (message: string) => void;
  /** Вызывается при терминальном статусе 401/403/404. */
  onTerminalStatus?: (status: number) => void;
  /** Задержка первой попытки переподключения. */
  baseDelayMs?: number;
  /** Верхняя граница задержки переподключения. */
  maxDelayMs?: number;
}

export interface StreamClient {
  /** Читает поток с указанного курсора. */
  start(afterSeq: number): void;
  /** Останавливает чтение потока. */
  stop(): void;
  /** Последний полученный seq: с него клиент продолжает после обрыва. */
  lastSeq(): number;
}

const DEFAULT_BASE_DELAY_MS = 500;
const DEFAULT_MAX_DELAY_MS = 8000;
const TERMINAL_HTTP_STATUSES = new Set([401, 403, 404]);
const FRAME_SPLIT_RE = /\r?\n\r?\n/;
const LINE_SPLIT_RE = /\r?\n/;

/**
 * Клиент потока сессии поверх fetch.
 *
 * EventSource не используется: он не отдаёт HTTP-статус и не позволяет управлять
 * курсором. Здесь курсор явный, обрыв приводит к переподключению с последнего
 * полученного seq, а истёкший курсор (409) разбирается отдельно (D13).
 */
export function createStreamClient(options: StreamClientOptions): StreamClient {
  const baseDelay = options.baseDelayMs ?? DEFAULT_BASE_DELAY_MS;
  const maxDelay = options.maxDelayMs ?? DEFAULT_MAX_DELAY_MS;

  let controller: AbortController | null = null;
  let stopped = true;
  let cursor = 0;
  let attempt = 0;
  let generation = 0;

  const stop = (): void => {
    stopped = true;
    generation += 1;
    controller?.abort();
    controller = null;
    options.onStatus('stopped');
  };

  const start = (afterSeq: number): void => {
    generation += 1;
    stopped = false;
    cursor = afterSeq;
    attempt = 0;
    controller?.abort();
    void loop(generation);
  };

  const loop = async (current: number): Promise<void> => {
    while (!stopped && current === generation) {
      controller = new AbortController();
      options.onStatus(attempt === 0 ? 'connecting' : 'recovering');
      try {
        const response = await fetch(streamUrl(options.path, cursor), {
          credentials: 'include',
          headers: {
            Accept: 'text/event-stream',
            'Last-Event-ID': String(cursor),
          },
          signal: controller.signal,
        });

        if (TERMINAL_HTTP_STATUSES.has(response.status)) {
          stopped = true;
          options.onStatus('stopped');
          options.onError(`Поток недоступен: HTTP ${response.status}`);
          options.onTerminalStatus?.(response.status);
          return;
        }
        if (response.status === 409) {
          const code = await readErrorCode(response);
          if (code === 'stream_cursor_expired') {
            options.onCursorExpired();
            return;
          }
          throw new Error(`Поток отклонён: ${code ?? response.status}`);
        }
        if (!response.ok || !response.body) {
          throw new Error(`Поток недоступен: ${response.status}`);
        }

        attempt = 0;
        options.onStatus('live');
        await readFrames(response.body, (frame) => {
          // Скалярная дедупликация для per-session потока `/agent-sessions/{id}/stream` (D13).
          if (frame.seq <= cursor) {
            return;
          }
          cursor = frame.seq;
          options.onFrame(frame);
        });
        if (stopped || current !== generation) {
          return;
        }
        // Сервер закрыл соединение: подключаемся снова с того же курсора.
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
    lastSeq: () => cursor,
  };
}

function streamUrl(path: string, cursor: number): string {
  return `/api${path}?after_seq=${cursor}`;
}

/** Экспоненциальная задержка переподключения с верхней границей и jitter. */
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
  return 'Соединение с потоком прервано';
}

/** Код ошибки из тела ответа: конверт API или пустое тело. */
async function readErrorCode(response: Response): Promise<string | null> {
  try {
    const body = (await response.json()) as { error?: { code?: string } } | null;
    return body?.error?.code ?? null;
  } catch {
    return null;
  }
}

/** Читает кадры потока: id, event и data разбираются вручную. */
async function readFrames(
  body: ReadableStream<Uint8Array>,
  onFrame: (frame: AgentStreamFrame) => void,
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

/** Кадр SSE: строка-комментарий и пустой кадр события не формируют. */
function parseFrame(raw: string): AgentStreamFrame | null {
  let seq = 0;
  let event: string | null = null;
  const data: string[] = [];

  for (const line of raw.split(LINE_SPLIT_RE)) {
    if (!line || line.startsWith(':')) {
      continue;
    }
    const separator = line.indexOf(':');
    const name = separator === -1 ? line : line.slice(0, separator);
    const value = separator === -1 ? '' : line.slice(separator + 1).replace(/^ /, '');
    if (name === 'id') {
      seq = Number.parseInt(value, 10) || 0;
    } else if (name === 'event') {
      event = value;
    } else if (name === 'data') {
      data.push(value);
    }
  }

  if (!event && data.length === 0) {
    return null;
  }

  let payload: unknown;
  try {
    payload = JSON.parse(data.join('\n'));
  } catch {
    return null;
  }
  if (typeof payload !== 'object' || payload === null) {
    return null;
  }

  const record = payload as Record<string, unknown>;
  const type = typeof record['type'] === 'string' ? record['type'] : event;
  if (!type) {
    return null;
  }
  const body = record['data'];
  return {
    seq: typeof record['seq'] === 'number' ? record['seq'] : seq,
    turnId: typeof record['turn_id'] === 'string' ? record['turn_id'] : '',
    type: type as AgentStreamEventType,
    data: typeof body === 'object' && body !== null ? (body as Record<string, unknown>) : {},
  };
}
