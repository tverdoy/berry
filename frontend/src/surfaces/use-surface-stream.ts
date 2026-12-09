import { useEffect, useRef, useState } from 'react';

import type { SurfaceStreamEvent } from '../api/types';
import { useWorkspaceStream } from '../app/stream/workspace-stream-context';
import { createSurfaceStreamClient } from './stream-client';
import type { SurfaceStreamStatus } from './stream-client';

/**
 * Подписка поверхности на единый поток доменных событий workspace (D13).
 *
 * Когда поверхность находится внутри `WorkspaceStreamProvider`, переиспользуется
 * единственное SSE-соединение вкладки без открытия дублей. Вне провайдера
 * (например, в изолированном unit-тесте) запускается прямой клиент.
 */

export interface UseSurfaceStreamOptions {
  workspaceId: string;
  /** Сужение потока до проекта: undefined — поток всего workspace. */
  projectId?: string | undefined;
  /** Доменное событие журнала. */
  onEvent: (event: SurfaceStreamEvent) => void;
  /** Разрыв последовательности (явное событие `gap`): состояние нужно перечитать. */
  onGap?: () => void;
}

export interface SurfaceStreamState {
  status: SurfaceStreamStatus;
  error: string | null;
}

export function useSurfaceStream(options: UseSurfaceStreamOptions): SurfaceStreamState {
  const shared = useWorkspaceStream();
  const useShared = Boolean(
    shared && options.workspaceId && shared.workspaceId === options.workspaceId,
  );

  const [fallbackStatus, setFallbackStatus] = useState<SurfaceStreamStatus>('idle');
  const [fallbackError, setFallbackError] = useState<string | null>(null);

  const onEventRef = useRef(options.onEvent);
  const onGapRef = useRef(options.onGap);
  useEffect(() => {
    onEventRef.current = options.onEvent;
    onGapRef.current = options.onGap;
  }, [options.onEvent, options.onGap]);

  const { workspaceId, projectId } = options;

  useEffect(() => {
    if (useShared && shared) {
      return shared.subscribe((event) => onEventRef.current(event), {
        projectId,
        onGap: () => onGapRef.current?.(),
      });
    }

    if (!workspaceId) {
      setFallbackStatus('idle');
      setFallbackError(null);
      return undefined;
    }

    const client = createSurfaceStreamClient({
      path: '/events/stream',
      query: { workspace_id: workspaceId, project_id: projectId },
      onEvent: (event) => onEventRef.current(event),
      onStatus: setFallbackStatus,
      onGap: () => onGapRef.current?.(),
      onError: (message) => setFallbackError(message),
    });
    client.start('latest');

    return () => {
      client.stop();
    };
  }, [useShared, shared, workspaceId, projectId]);

  if (useShared && shared) {
    return { status: shared.status, error: shared.error };
  }
  return { status: fallbackStatus, error: fallbackError };
}
