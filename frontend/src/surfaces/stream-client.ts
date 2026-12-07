import type { SurfaceStreamEvent } from '../api/types';

/**
 * Клиент потока поверхностей (D2, D3).
 *
 * Транспорт тот же, что у потока сессии агента: параметр `after_seq` и заголовок
 * `Last-Event-ID`, возобновление с последнего полученного курсора. Отличается кадр:
 * здесь это доменное событие журнала (`seq`, `type`, `payload`), а не кадр хода агента.
 *
 * Клиент намеренно отдельный от `assistant/stream-client.ts`: тот разбирает кадры
 * хода (`turnId`, тип хода), этот — события журнала, и смешивать их нельзя.
 */

/** Состояние подключения к потоку поверхностей. */
export type SurfaceStreamStatus = 'idle' | 'connecting' | 'live' | 'recovering' | 'stopped';

/** Разрыв в последовательности событий журнала. */
export interface SurfaceStreamGap {
  /** Курсор, после которого ожидались события. */
  fromSeq: number;
  /** Номер первого события после разрыва. */
  toSeq: number;
}

export interface SurfaceStreamOptions {
  /** Путь потока без префикса /api: например `/events/stream`. */
  path: string;
  /** Параметры запроса: `workspace_id` и необязательное сужение `project_id`. */
  query?: Record<string, string | number | undefined>;
  /** Доменное событие журнала. */
  onEvent: (event: SurfaceStreamEvent) => void;
  onStatus: (status: SurfaceStreamStatus) => void;
  /** Разрыв последовательности: пропущенные события, состояние нужно перечитать. */
  onGap: (gap: SurfaceStreamGap) => void;
  onError: (message: string) => void;
  /** Задержка первой попытки переподключения. */
  baseDelayMs?: number;
  /** Верхняя граница задержки переподключения. */
  maxDelayMs?: number;
}

export interface SurfaceStreamClient {
  /** Читает поток с указанного курсора: 0 — с начала журнала. */
  start(afterSeq?: number): void;
  /** Останавливает чтение потока. */
  stop(): void;
  /** Последний полученный seq: с него клиент продолжает после обрыва. */
  lastSeq(): number;
}

const DEFAULT_BASE_DELAY_MS = 500;
const DEFAULT_MAX_DELAY_MS = 8000;
const FRAME_SEPARATOR = '\n\n';

/**
 * Клиент потока поверхностей поверх fetch.
 *
 * EventSource не используется: он не отдаёт HTTP-статус и не позволяет сузить поток
 * параметром проекта. Курсор здесь явный, обрыв приводит к переподключению с последнего
 * полученного seq, а разрыв последовательности сообщается подписчику отдельно.
 */
export function createSurfaceStreamClient(options: SurfaceStreamOptions): SurfaceStreamClient {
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

  const start = (afterSeq = 0): void => {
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
        const response = await fetch(streamUrl(options.path, options.query ?? {}, cursor), {
          credentials: 'include',
          headers: {
            Accept: 'text/event-stream',
            'Last-Event-ID': String(cursor),
          },
          signal: controller.signal,
        });

        if (!response.ok || !response.body) {
          throw new Error('Поток поверхностей недоступен: ' + response.status);
        }

        attempt = 0;
        options.onStatus('live');
        await readFrames(response.body, (event) => {
          if (event.seq > cursor + 1 && cursor > 0) {
            // Разрыв последовательности: события пропущены, состояние перечитывается.
            options.onGap({ fromSeq: cursor, toSeq: event.seq });
          }
          cursor = Math.max(cursor, event.seq);
          options.onEvent(event);
        });
        if (stopped || current !== generation) {
          return;
        }
        // Сервер закрыл соединение: подключаемся снова с того же курсора.
        options.onStatus('recovering');
        await delay(baseDelay);
        attempt += 1;
      } catch (cause) {
        if (stopped || current !== generation) {
          return;
        }
        options.onStatus('recovering');
        options.onError(errorText(cause));
        await delay(backoff(attempt, baseDelay, maxDelay));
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

/** Адрес потока с курсором и параметрами сужения. */
function streamUrl(
  path: string,
  query: Record<string, string | number | undefined>,
  cursor: number,
): string {
  const params = new URLSearchParams();
  params.set('after_seq', String(cursor));
  for (const [name, value] of Object.entries(query)) {
    if (value === undefined || value === '') {
      continue;
    }
    params.set(name, String(value));
  }
  return '/api' + path + '?' + params.toString();
}

/** Экспоненциальная задержка переподключения с верхней границей. */
function backoff(attempt: number, baseDelay: number, maxDelay: number): number {
  return Math.min(baseDelay * 2 ** attempt, maxDelay);
}

function delay(ms: number): Promise<void> {
  return new Promise((resolve) => {
    setTimeout(resolve, ms);
  });
}

function errorText(cause: unknown): string {
  if (cause instanceof Error) {
    return cause.message;
  }
  return 'Соединение с потоком поверхностей прервано';
}

/** Читает кадры потока: id, event и data разбираются вручную. */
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
      let boundary = buffer.indexOf(FRAME_SEPARATOR);
      while (boundary !== -1) {
        const raw = buffer.slice(0, boundary);
        buffer = buffer.slice(boundary + FRAME_SEPARATOR.length);
        const frame = parseFrame(raw);
        if (frame) {
          onFrame(frame);
        }
        boundary = buffer.indexOf(FRAME_SEPARATOR);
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

/**
 * Кадр потока поверхностей: доменное событие журнала.
 *
 * Сервер отдаёт поля события в `data`, а `id` и `event` дублируют номер и тип.
 * Строка-комментарий (heartbeat) и пустой кадр событие не формируют.
 */
function parseFrame(raw: string): SurfaceStreamEvent | null {
  let frameSeq = 0;
  let frameType: string | null = null;
  const data: string[] = [];

  for (const line of raw.split('\n')) {
    if (!line || line.startsWith(':')) {
      continue;
    }
    const separator = line.indexOf(':');
    const name = separator === -1 ? line : line.slice(0, separator);
    const value = separator === -1 ? '' : line.slice(separator + 1).replace(/^ /, '');
    if (name === 'id') {
      frameSeq = Number.parseInt(value, 10) || 0;
    } else if (name === 'event') {
      frameType = value;
    } else if (name === 'data') {
      data.push(value);
    }
  }

  if (!frameType && data.length === 0) {
    return null;
  }

  let payload: unknown;
  try {
    payload = JSON.parse(data.join('\n')) as unknown;
  } catch {
    return null;
  }
  if (typeof payload !== 'object' || payload === null) {
    return null;
  }

  const record = payload as Record<string, unknown>;
  const type = typeof record['type'] === 'string' ? record['type'] : frameType;
  if (!type) {
    return null;
  }
  const body = record['payload'];
  const seq = typeof record['seq'] === 'number' ? record['seq'] : frameSeq;

  return {
    seq,
    type,
    occurred_at: typeof record['occurred_at'] === 'string' ? record['occurred_at'] : null,
    payload:
      typeof body === 'object' && body !== null
        ? (body as Record<string, unknown>)
        : (record as Record<string, unknown>),
  };
}
