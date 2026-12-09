import dagre from '@dagrejs/dagre';
import { MarkerType, Position, type Edge, type Node } from '@xyflow/react';

import type { WorkflowPlanDefinition } from '../../api/types';
import { WORKFLOW_EDGE_CONDITION_LABELS } from '../../api/types';
import type { WorkflowEdgeState, WorkflowNodeState } from './workflow-model';

/** Данные кастомной ноды для `@xyflow/react`. */
export interface FlowNodeData extends Record<string, unknown> {
  state: WorkflowNodeState;
  isCurrent: boolean;
  isSelected: boolean;
}

export interface FlowGraphLayout {
  nodes: Node<FlowNodeData>[];
  edges: Edge[];
}

const NODE_WIDTH = 216;
const NODE_HEIGHT = 88;

/**
 * Раскладка DAG воркфлоу через `@dagrejs/dagre` для холста `@xyflow/react`.
 *
 * Прямые переходы идут слева направо (`rankdir: 'LR'`), rework-петли и обратные
 * переходы помечаются пунктиром и отдельной подписью, а пройденные рёбра
 * выделяются акцентным цветом.
 */
export function buildDagreFlowGraph(
  definition: WorkflowPlanDefinition | null,
  nodeStates: readonly WorkflowNodeState[],
  edgeStates: readonly WorkflowEdgeState[],
  currentNodeKey: string | null,
  selectedKey: string | null,
): FlowGraphLayout {
  if (!definition || nodeStates.length === 0) {
    return { nodes: [], edges: [] };
  }

  const graph = new dagre.graphlib.Graph();
  graph.setDefaultEdgeLabel(() => ({}));
  graph.setGraph({
    rankdir: 'LR',
    nodesep: 48,
    ranksep: 84,
    marginx: 24,
    marginy: 24,
  });

  const orderIndex = new Map<string, number>();
  nodeStates.forEach((state, idx) => {
    orderIndex.set(state.key, idx);
    graph.setNode(state.key, { width: NODE_WIDTH, height: NODE_HEIGHT });
  });

  const edgeStateByKey = new Map<string, WorkflowEdgeState>();
  for (const st of edgeStates) {
    edgeStateByKey.set(`${st.fromKey}>${st.toKey}:${st.condition}`, st);
  }

  // Только прямые рёбра подаём в Dagre, чтобы rework-циклы не ломали топологию.
  for (const edge of definition.edges) {
    const fromIdx = orderIndex.get(edge.from_key) ?? 0;
    const toIdx = orderIndex.get(edge.to_key) ?? 0;
    const isLoop = edge.condition === 'rework' || toIdx <= fromIdx;
    if (!isLoop) {
      graph.setEdge(edge.from_key, edge.to_key);
    }
  }

  dagre.layout(graph);

  const nodes: Node<FlowNodeData>[] = nodeStates.map((state) => {
    const pos = graph.node(state.key);
    const x = pos ? pos.x - NODE_WIDTH / 2 : 0;
    const y = pos ? pos.y - NODE_HEIGHT / 2 : 0;
    return {
      id: state.key,
      type: 'berryNode',
      position: { x, y },
      sourcePosition: Position.Right,
      targetPosition: Position.Left,
      data: {
        state,
        isCurrent: currentNodeKey === state.key,
        isSelected: selectedKey === state.key,
      },
    };
  });

  const edges: Edge[] = definition.edges.map((edge, idx) => {
    const key = `${edge.from_key}>${edge.to_key}:${edge.condition}`;
    const state = edgeStateByKey.get(key);
    const taken = state?.taken ?? false;
    const fromIdx = orderIndex.get(edge.from_key) ?? 0;
    const toIdx = orderIndex.get(edge.to_key) ?? 0;
    const isRework = edge.condition === 'rework' || toIdx <= fromIdx;
    const label = WORKFLOW_EDGE_CONDITION_LABELS[edge.condition] ?? edge.condition;

    return {
      id: `${key}#${idx}`,
      source: edge.from_key,
      target: edge.to_key,
      type: isRework ? 'smoothstep' : 'default',
      label,
      labelBgBorderRadius: 999,
      labelBgPadding: [6, 3],
      animated: taken && isRework,
      className: [
        'wf-flow-edge',
        isRework ? 'wf-flow-edge--rework' : '',
        taken ? 'wf-flow-edge--taken' : '',
      ]
        .filter(Boolean)
        .join(' '),
      markerEnd: {
        type: MarkerType.ArrowClosed,
        width: 16,
        height: 16,
      },
      data: {
        condition: edge.condition,
        taken,
        isRework,
      },
    };
  });

  return { nodes, edges };
}
