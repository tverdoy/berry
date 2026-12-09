import { createContext, useContext } from 'react';

import type { SurfaceStreamEvent } from '../../api/types';
import type { SurfaceStreamStatus } from '../../surfaces/stream-client';

export type WorkspaceEventListener = (event: SurfaceStreamEvent) => void;
export type WorkspaceGapListener = () => void;

export interface WorkspaceStreamContextValue {
  workspaceId: string | null;
  status: SurfaceStreamStatus;
  error: string | null;
  subscribe: (
    onEvent: WorkspaceEventListener,
    options?: { projectId?: string; onGap?: WorkspaceGapListener },
  ) => () => void;
}

export const WorkspaceStreamContext = createContext<WorkspaceStreamContextValue | null>(null);

export function useWorkspaceStream(): WorkspaceStreamContextValue | null {
  return useContext(WorkspaceStreamContext);
}
