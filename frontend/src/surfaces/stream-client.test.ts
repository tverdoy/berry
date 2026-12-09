import { afterEach, describe, expect, it, vi } from 'vitest';

import {
  compareCursors,
  createSurfaceStreamClient,
  isDuplicateCursor,
  parseCompositeCursor,
  parseFrame,
} from './stream-client';

afterEach(() => {
  vi.restoreAllMocks();
});

describe('surfaces/stream-client v2', () => {
  it('parses composite <txid>:<seq> BigInt cursors and deduplicates strictly', () => {
    const c1 = parseCompositeCursor('9007199254740993:10');
    const c2 = parseCompositeCursor('9007199254740993:11');
    const c3 = parseCompositeCursor('9007199254740994:1');
    expect(c1).toEqual({ txid: 9007199254740993n, seq: 10n });
    expect(compareCursors(c1!, c2!)).toBeLessThan(0);
    expect(compareCursors(c2!, c3!)).toBeLessThan(0);
    expect(isDuplicateCursor(c1, c2)).toBe(true);
    expect(isDuplicateCursor(c2, c2)).toBe(true);
    expect(isDuplicateCursor(c3, c2)).toBe(false);
  });

  it('parses WHATWG CRLF frames and handles explicit gap without false gap on sparse seq', async () => {
    const encoder = new TextEncoder();
    const body = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(
          encoder.encode(
            'id: 100:5\r\nevent: task.status_changed\r\ndata: {"type":"task.status_changed","seq":5,"txid":"100","payload":{"task_id":"t1"}}\r\n\r\n' +
              // Разреженный seq=15 (события других проектов отфильтрованы): НЕ должен вызывать onGap!
              'id: 100:15\r\nevent: task.status_changed\r\ndata: {"type":"task.status_changed","seq":15,"txid":"100","payload":{"task_id":"t1"}}\r\n\r\n' +
              // Дубликат курсора 100:15: отбрасывается.
              'id: 100:15\r\nevent: task.status_changed\r\ndata: {"type":"task.status_changed","seq":15,"txid":"100","payload":{"task_id":"t1"}}\r\n\r\n' +
              // Явное событие gap от сервера: вызывает onGap ровно 1 раз.
              'id: 105:40\r\nevent: gap\r\ndata: {"cursor":"105:40"}\r\n\r\n',
          ),
        );
        controller.close();
      },
    });

    vi.stubGlobal(
      'fetch',
      vi
        .fn()
        .mockResolvedValue(
          new Response(body, { status: 200, headers: { 'Content-Type': 'text/event-stream' } }),
        ),
    );

    const events: unknown[] = [];
    const gaps: unknown[] = [];
    const errors: Array<string | null> = [];
    const client = createSurfaceStreamClient({
      path: '/events/stream',
      query: { workspace_id: 'ws-1' },
      onEvent: (ev) => events.push(ev),
      onStatus: () => {},
      onGap: (gap) => {
        gaps.push(gap);
        client.stop();
      },
      onError: (err) => errors.push(err),
      baseDelayMs: 10,
    });

    client.start('latest');
    await vi.waitFor(() => expect(gaps).toHaveLength(1));

    expect(events).toHaveLength(2);
    expect(errors).toContain(null);
    expect(client.lastCursor()).toBe('105:40');
  });

  it('stops immediately on terminal HTTP 401/403/404 without retrying', async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response('', { status: 401 }));
    vi.stubGlobal('fetch', fetchMock);

    const statuses: string[] = [];
    const onTerminalStatus = vi.fn();
    const client = createSurfaceStreamClient({
      path: '/events/stream',
      onEvent: () => {},
      onStatus: (s) => statuses.push(s),
      onGap: () => {},
      onError: () => {},
      onTerminalStatus,
      baseDelayMs: 10,
    });

    client.start('latest');
    await vi.waitFor(() => expect(onTerminalStatus).toHaveBeenCalledWith(401));
    expect(statuses[statuses.length - 1]).toBe('stopped');
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('parseFrame handles CRLF lines safely', () => {
    const frame = parseFrame(
      'id: 42:7\r\nevent: imp.created\r\ndata: {"type":"imp.created","seq":7,"txid":"42","payload":{"entity_id":"i1"}}',
    );
    expect(frame).not.toBeNull();
    expect(frame?.cursor).toBe('42:7');
    expect(frame?.type).toBe('imp.created');
  });
});
