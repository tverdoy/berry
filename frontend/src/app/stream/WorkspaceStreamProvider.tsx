import { useEffect, useMemo, useRef, useState } from 'react';
import type { ReactNode } from 'react';
import { useQueryClient } from '@tanstack/react-query';

import { notifyUnauthorized } from '../../api/client';
import type { SurfaceStreamEvent } from '../../api/types';
import { createSurfaceStreamClient } from '../../surfaces/stream-client';
import type { SurfaceStreamStatus } from '../../surfaces/stream-client';
import {
  WorkspaceStreamContext,
  type WorkspaceEventListener,
  type WorkspaceGapListener,
  type WorkspaceStreamContextValue,
} from './workspace-stream-context';

/**
 * Единый поток событий workspace (1 SSE на вкладку, опциональный BroadcastChannel, D13).
 *
 * Все поверхности, счётчики очередей и уведомления подписываются на этот контекст
 * вместо открытия собственных SSE-соединений или 30-секундного поллинга.
 */

interface Subscription {
  projectId?: string;
  onEvent: WorkspaceEventListener;
  onGap?: WorkspaceGapListener;
}

export interface WorkspaceStreamProviderProps {
  workspaceId: string | null;
  children: ReactNode;
}

export function WorkspaceStreamProvider({ workspaceId, children }: WorkspaceStreamProviderProps) {
  const queryClient = useQueryClient();
  const [status, setStatus] = useState<SurfaceStreamStatus>('idle');
  const [error, setError] = useState<string | null>(null);
  const listenersRef = useRef<Set<Subscription>>(new Set());

  useEffect(() => {
    if (!workspaceId) {
      setStatus('idle');
      setError(null);
      return undefined;
    }

    const broadcast =
      typeof BroadcastChannel !== 'undefined'
        ? new BroadcastChannel(`berry-events-${workspaceId}`)
        : null;

    const seenKeys = new Set<string>();
    const eventKey = (event: SurfaceStreamEvent): string =>
      `${event.txid ?? ''}:${event.seq}:${event.type}`;

    const rememberEvent = (event: SurfaceStreamEvent): boolean => {
      const key = eventKey(event);
      if (seenKeys.has(key)) {
        return false;
      }
      seenKeys.add(key);
      if (seenKeys.size > 500) {
        const oldest = seenKeys.values().next().value;
        if (oldest !== undefined) {
          seenKeys.delete(oldest);
        }
      }
      return true;
    };

    const dispatch = (event: SurfaceStreamEvent) => {
      if (!rememberEvent(event)) {
        return;
      }
      invalidateForEvent(queryClient, workspaceId, event);
      for (const sub of listenersRef.current) {
        if (sub.projectId && event.project_id && event.project_id !== sub.projectId) {
          continue;
        }
        sub.onEvent(event);
      }
    };

    const dispatchGap = () => {
      void queryClient.invalidateQueries({ queryKey: ['workspace', workspaceId] });
      void queryClient.invalidateQueries({ queryKey: ['notifications'] });
      for (const sub of listenersRef.current) {
        sub.onGap?.();
      }
    };

    if (broadcast) {
      broadcast.onmessage = (message: MessageEvent<unknown>) => {
        const data = message.data as { kind?: string; event?: SurfaceStreamEvent } | null;
        if (data?.kind === 'event' && data.event) {
          dispatch(data.event);
        } else if (data?.kind === 'gap') {
          dispatchGap();
        }
      };
    }

    const client = createSurfaceStreamClient({
      path: '/events/stream',
      query: { workspace_id: workspaceId },
      onEvent: (event) => {
        dispatch(event);
        try {
          broadcast?.postMessage({ kind: 'event', event });
        } catch {
          // Игнорируем ошибку BroadcastChannel при закрытии вкладки.
        }
      },
      onStatus: (next) => {
        setStatus(next);
        if (next === 'live') {
          // Reconcile on open: мягкая синхронизация кэша после переподключения.
          void queryClient.invalidateQueries({ queryKey: ['notifications'] });
          void queryClient.invalidateQueries({ queryKey: ['queues', workspaceId] });
        }
      },
      onGap: () => {
        dispatchGap();
        try {
          broadcast?.postMessage({ kind: 'gap' });
        } catch {
          // ignore
        }
      },
      onError: setError,
      onTerminalStatus: (httpStatus) => {
        if (httpStatus === 401) {
          notifyUnauthorized();
        }
      },
    });

    client.start('latest');

    return () => {
      client.stop();
      broadcast?.close();
    };
  }, [workspaceId, queryClient]);

  const value = useMemo<WorkspaceStreamContextValue>(
    () => ({
      workspaceId,
      status,
      error,
      subscribe: (onEvent, opts) => {
        const sub: Subscription = {
          onEvent,
          projectId: opts?.projectId,
          onGap: opts?.onGap,
        };
        listenersRef.current.add(sub);
        return () => {
          listenersRef.current.delete(sub);
        };
      },
    }),
    [workspaceId, status, error],
  );

  return (
    <WorkspaceStreamContext.Provider value={value}>{children}</WorkspaceStreamContext.Provider>
  );
}

/** Адресная инвалидация кэша React Query по доменному типу события журнала. */
function invalidateForEvent(
  queryClient: ReturnType<typeof useQueryClient>,
  workspaceId: string,
  event: SurfaceStreamEvent,
): void {
  const type = event.type;
  if (type === 'notification.created') {
    void queryClient.invalidateQueries({ queryKey: ['notifications'] });
    return;
  }
  if (type.startsWith('question.') || type.startsWith('approval.')) {
    void queryClient.invalidateQueries({ queryKey: ['queues', workspaceId] });
    void queryClient.invalidateQueries({ queryKey: ['notifications'] });
    return;
  }
  if (type.startsWith('task.') || type.startsWith('workflow.') || type.startsWith('artifact.')) {
    void queryClient.invalidateQueries({ queryKey: ['workspace', workspaceId, 'tasks'] });
    return;
  }
  if (type.startsWith('coo.') || type.startsWith('imp.')) {
    void queryClient.invalidateQueries({ queryKey: ['workspace', workspaceId, 'coo'] });
    void queryClient.invalidateQueries({ queryKey: ['workspace', workspaceId, 'improvements'] });
  }
}
