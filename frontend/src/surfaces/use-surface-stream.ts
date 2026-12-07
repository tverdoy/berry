import { useEffect, useRef, useState } from 'react';

import type { SurfaceStreamEvent } from '../api/types';
import { createSurfaceStreamClient } from './stream-client';
import type { SurfaceStreamStatus } from './stream-client';

/**
 * Подписка поверхности на поток доменных событий журнала (D2).
 *
 * Подписка живёт, пока жив компонент: при смене проекта или workspace поток
 * переподключается с нуля, а при размонтировании закрывается.
 */

export interface UseSurfaceStreamOptions {
  workspaceId: string;
  /** Сужение потока до проекта: undefined — поток всего workspace. */
  projectId?: string | undefined;
  /** Доменное событие журнала. */
  onEvent: (event: SurfaceStreamEvent) => void;
  /** Разрыв последовательности: состояние нужно перечитать. */
  onGap?: () => void;
}

export interface SurfaceStreamState {
  status: SurfaceStreamStatus;
  error: string | null;
}

export function useSurfaceStream(options: UseSurfaceStreamOptions): SurfaceStreamState {
  const [status, setStatus] = useState<SurfaceStreamStatus>('idle');
  const [error, setError] = useState<string | null>(null);

  const onEventRef = useRef(options.onEvent);
  const onGapRef = useRef(options.onGap);
  useEffect(() => {
    onEventRef.current = options.onEvent;
    onGapRef.current = options.onGap;
  }, [options.onEvent, options.onGap]);

  const { workspaceId, projectId } = options;

  useEffect(() => {
    if (!workspaceId) {
      setStatus('idle');
      setError(null);
      return;
    }

    const client = createSurfaceStreamClient({
      path: '/events/stream',
      query: { workspace_id: workspaceId, project_id: projectId },
      onEvent: (event) => onEventRef.current(event),
      onStatus: setStatus,
      onGap: () => onGapRef.current?.(),
      onError: (message) => setError(message),
    });
    client.start(0);

    return () => {
      client.stop();
    };
  }, [workspaceId, projectId]);

  return { status, error };
}
