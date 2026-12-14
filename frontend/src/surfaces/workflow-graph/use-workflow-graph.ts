/**
 * Данные поверхности графа: план, прогон и живое обновление по потоку (D5).
 *
 * План и прогон читаются отдельными маршрутами движка: у задачи их может не
 * быть, и это обычное состояние поверхности, а не ошибка. События потока
 * меняют прогон поверх ответа API, поэтому страница не перезагружается.
 *
 * Ответ API остаётся источником истины: после перечитывания живое состояние
 * сбрасывается, а граф показывает то, что ответил сервер.
 */

import { useCallback, useEffect, useRef, useState } from 'react';

import type {
  SurfaceStreamEvent,
  WorkflowPlanResponse,
  WorkflowRunResponse,
} from '../../api/types';
import { useSurfaceStream } from '../use-surface-stream';
import type { SurfaceStreamStatus } from '../stream-client';
import { useTaskWorkflowPlan, useTaskWorkflowRun } from '../task/use-task-workflow';
import { applyWorkflowEvent, needsGraphReload } from './workflow-events';

export interface WorkflowGraphData {
  /** План задачи с активной версией: null — плана нет. */
  plan: WorkflowPlanResponse | null;
  /** Прогон с попытками: null — прогона нет. */
  run: WorkflowRunResponse | null;
  loading: boolean;
  error: string | null;
  /** У задачи нет плана: обычное состояние, а не ошибка. */
  planMissing: boolean;
  /** У задачи нет прогона: план есть, ноды показываются как `pending`. */
  runMissing: boolean;
  /** Перечитывает план и прогон. */
  reload: () => Promise<void>;
  /** Состояние потока поверхностей. */
  streamStatus: SurfaceStreamStatus;
  streamError: string | null;
}

export interface UseWorkflowGraphOptions {
  taskId: string;
  workspaceId: string;
  projectId: string;
}

export function useWorkflowGraph(options: UseWorkflowGraphOptions): WorkflowGraphData {
  const { taskId, workspaceId, projectId } = options;

  const plan = useTaskWorkflowPlan(taskId);
  const runResource = useTaskWorkflowRun(taskId);

  // Живое состояние прогона: ответ API перекрывает его после перечитывания.
  const [live, setLive] = useState<WorkflowRunResponse | null>(null);
  const runData = runResource.data;

  // События, пришедшие до загрузки прогона, ждут его и применяются после.
  const runDataRef = useRef<WorkflowRunResponse | null>(null);
  runDataRef.current = runData;
  const pendingRef = useRef<SurfaceStreamEvent[]>([]);

  useEffect(() => {
    setLive(null);
  }, [runData]);

  useEffect(() => {
    const pending = pendingRef.current;
    if (!runData || pending.length === 0) {
      return;
    }
    pendingRef.current = [];
    setLive((current) => {
      let next = current ?? runData;
      for (const event of pending) {
        next = applyWorkflowEvent(next, event, taskId) ?? next;
      }
      return next;
    });
  }, [runData, taskId]);

  const reloadPlan = plan.reload;
  const reloadRun = runResource.reload;

  const applyEvent = useCallback(
    (event: SurfaceStreamEvent): void => {
      if (!taskId) {
        return;
      }
      if (needsGraphReload(event, taskId, runDataRef.current?.run.id ?? null)) {
        void reloadPlan();
        void reloadRun();
        return;
      }
      if (!runDataRef.current) {
        pendingRef.current = [...pendingRef.current, event];
        return;
      }
      setLive((current) => {
        const base = current ?? runDataRef.current;
        if (!base) {
          return current;
        }
        const next = applyWorkflowEvent(base, event, taskId);
        return next ?? current;
      });
    },
    [taskId, reloadPlan, reloadRun],
  );

  const stream = useSurfaceStream({
    workspaceId,
    projectId,
    onEvent: applyEvent,
    // Разрыв потока: состояние перечитывается, пропущенные события не теряются.
    onGap: () => {
      void reloadRun();
    },
  });

  const reload = useCallback(async (): Promise<void> => {
    await Promise.all([reloadPlan(), reloadRun()]);
  }, [reloadPlan, reloadRun]);

  return {
    plan: plan.data,
    run: live ?? runData,
    loading: plan.loading || runResource.loading,
    error: plan.error ?? runResource.error,
    planMissing: plan.notFound,
    runMissing: runResource.notFound,
    reload,
    streamStatus: stream.status,
    streamError: stream.error,
  };
}
