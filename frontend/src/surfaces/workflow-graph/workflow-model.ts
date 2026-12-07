/**
 * Модель графа воркфлоу: статус ноды, переходы и раскладка (D5, D6).
 *
 * Модуль чистый: ни React, ни сети, ни хранилища. Поэтому правила графа
 * проверяются обычным запуском Node (`frontend/e2e/surface-logic-check.mjs`),
 * а поверхность графа берёт из него и статусы нод, и раскладку.
 *
 * Статус ноды выводится по её попыткам (D5): попыток нет — `pending`, попытка
 * в работе — `running`, в ожидании человека — `waiting_human`, последняя
 * успешна — `succeeded`, отказала — `failed` с кодом отказа, отменена —
 * `cancelled`. Попытка в очереди отдельного статуса ноды не имеет: такая нода
 * остаётся `pending`.
 */

import type {
  WorkflowAttempt,
  WorkflowEdgeCondition,
  WorkflowNodeType,
  WorkflowPlanDefinition,
  WorkflowPlanNode,
} from '../../api/types';

/** Статус ноды графа: выводится по попыткам ноды (D5). */
export type WorkflowNodeStatus =
  'pending' | 'running' | 'waiting_human' | 'succeeded' | 'failed' | 'cancelled';

/** Человекочитаемые названия статусов ноды. */
export const WORKFLOW_NODE_STATUS_LABELS: Record<WorkflowNodeStatus, string> = {
  pending: 'ожидает',
  running: 'выполняется',
  waiting_human: 'ждёт человека',
  succeeded: 'успешно',
  failed: 'ошибка',
  cancelled: 'отменён',
};

/**
 * Условия рёбер, которые обходятся сбоку: цикл не пересекает основной поток (D6).
 */
export const WORKFLOW_BYPASS_CONDITIONS: readonly WorkflowEdgeCondition[] = [
  'rework',
  'human_reject',
];

/** Состояние ноды графа: статус, код отказа и последняя попытка. */
export interface WorkflowNodeState {
  key: string;
  type: WorkflowNodeType;
  title: string;
  /** Роль ноды типа `agent`: видна в статусе и в переходе к попытке. */
  role: string | null;
  status: WorkflowNodeStatus;
  /** Код отказа последней попытки: только для статуса `failed`. */
  errorCode: string | null;
  /** Число попыток ноды: ноль — попыток ещё не было. */
  attemptCount: number;
  /** Номер последней попытки. */
  attemptNumber: number | null;
  /** Последняя попытка ноды: по ней открывается попытка. */
  attempt: WorkflowAttempt | null;
}

/** Состояние ребра графа: условие перехода и признак обходного маршрута. */
export interface WorkflowEdgeState {
  fromKey: string;
  toKey: string;
  condition: WorkflowEdgeCondition;
  /** Обходное ребро: рисуется сбоку, а не через основной поток (D6). */
  bypass: boolean;
  /** Ребро пройдено: исход последней попытки совпал с его условием. */
  taken: boolean;
}

/**
 * Статус ноды по её последней попытке (D5).
 *
 * Попытка в очереди отдельного статуса ноды не имеет: нода остаётся `pending`.
 */
export function nodeStatus(attempt: WorkflowAttempt | null): WorkflowNodeStatus {
  if (!attempt) {
    return 'pending';
  }
  switch (attempt.status) {
    case 'running':
      return 'running';
    case 'waiting_human':
      return 'waiting_human';
    case 'succeeded':
      return 'succeeded';
    case 'failed':
      return 'failed';
    case 'cancelled':
      return 'cancelled';
    case 'queued':
      return 'pending';
    default:
      return 'pending';
  }
}

/**
 * Состояния нод плана по попыткам прогона.
 *
 * Последней попыткой ноды считается попытка с наибольшим номером: повторная
 * попытка перекрывает исход предыдущей, поэтому нода с двумя попытками
 * показывает статус последней из них.
 */
export function deriveNodeStates(
  definition: WorkflowPlanDefinition | null,
  attempts: readonly WorkflowAttempt[],
): WorkflowNodeState[] {
  if (!definition) {
    return [];
  }
  const grouped = groupAttempts(attempts);
  return definition.nodes.map((node) => buildNodeState(node, grouped.get(node.key) ?? []));
}

/**
 * Состояния рёбер плана по попыткам прогона.
 *
 * Ребро считается пройденным, когда исход последней попытки его ноды совпал
 * с условием ребра: так видно, каким переходом прогон прошёл ноду.
 */
export function deriveEdgeStates(
  definition: WorkflowPlanDefinition | null,
  attempts: readonly WorkflowAttempt[],
): WorkflowEdgeState[] {
  if (!definition) {
    return [];
  }
  const grouped = groupAttempts(attempts);
  return definition.edges.map((edge) => {
    const last = lastAttempt(grouped.get(edge.from_key) ?? []);
    return {
      fromKey: edge.from_key,
      toKey: edge.to_key,
      condition: edge.condition,
      bypass: WORKFLOW_BYPASS_CONDITIONS.includes(edge.condition),
      taken: last !== null && last.outcome === edge.condition,
    };
  });
}

/** Состояние ноды: статус по последней попытке и её код отказа. */
function buildNodeState(
  node: WorkflowPlanNode,
  attempts: readonly WorkflowAttempt[],
): WorkflowNodeState {
  const last = lastAttempt(attempts);
  const status = nodeStatus(last);
  return {
    key: node.key,
    type: node.type,
    title: node.title,
    role: node.role ?? null,
    status,
    errorCode: status === 'failed' ? (last?.error_code ?? null) : null,
    attemptCount: attempts.length,
    attemptNumber: last?.attempt_number ?? null,
    attempt: last,
  };
}

/** Попытки по нодам: внутри ноды порядок по номеру попытки. */
function groupAttempts(attempts: readonly WorkflowAttempt[]): Map<string, WorkflowAttempt[]> {
  const grouped = new Map<string, WorkflowAttempt[]>();
  for (const attempt of attempts) {
    const list = grouped.get(attempt.node_key) ?? [];
    list.push(attempt);
    grouped.set(attempt.node_key, list);
  }
  for (const list of grouped.values()) {
    list.sort((left, right) => left.attempt_number - right.attempt_number);
  }
  return grouped;
}

/** Последняя попытка ноды: наибольший номер попытки. */
function lastAttempt(attempts: readonly WorkflowAttempt[]): WorkflowAttempt | null {
  return attempts.length > 0 ? (attempts[attempts.length - 1] ?? null) : null;
}

/**
 * Геометрия чертежа в пользовательских единицах SVG.
 *
 * Чертёж масштабируется стилями, поэтому размеры заданы здесь числами: это
 * координаты рисунка, а не размеры элементов интерфейса. Цвета, шрифты и
 * отступы берутся из токенов дизайн-системы.
 */
const NODE_WIDTH = 184;
const NODE_HEIGHT = 76;
const COLUMN_GAP = 104;
const ROW_GAP = 32;
const MARGIN = 24;
/** Отступ коридора обходных рёбер от последней колонки нод. */
const BYPASS_GAP = 56;
/** Шаг между коридорами разных обходных рёбер. */
const BYPASS_STEP = 36;
/** Отступ рельса обходных рёбер от низа сетки нод. */
const RAIL_GAP = 40;
/** Шаг между рельсами разных обходных рёбер. */
const RAIL_STEP = 28;
/** Отступ подхода обходного ребра от края ноды: внутри промежутка между колонками. */
const RAIL_APPROACH = 14;
/** Подъём петли обходного ребра над нодой. */
const LOOP_RISE = 52;
/** Запас сверху под подпись петли. */
const LOOP_PAD = 16;

/** Точка маршрута ребра в единицах SVG. */
type Point = readonly [number, number];

/** Нода на чертеже: положение и размер в единицах SVG. */
export interface WorkflowGraphNode {
  key: string;
  /** Слой ноды: длина наибольшего пути от стартовой ноды (D6). */
  layer: number;
  x: number;
  y: number;
  width: number;
  height: number;
}

/** Ребро на чертеже: ломаная маршрута и точка подписи условия. */
export interface WorkflowGraphEdge {
  fromKey: string;
  toKey: string;
  condition: WorkflowEdgeCondition;
  /** Обходное ребро: маршрут идёт сбоку, а не через основной поток (D6). */
  bypass: boolean;
  /** Точки ломаной: пары `x,y` через пробел. */
  points: string;
  /** Точка подписи условия ребра. */
  labelX: number;
  labelY: number;
}

/** Раскладка графа: ноды, рёбра и размер чертежа. */
export interface WorkflowGraphLayout {
  nodes: WorkflowGraphNode[];
  edges: WorkflowGraphEdge[];
  width: number;
  height: number;
}

/**
 * Слоистая раскладка графа (D6).
 *
 * Слой ноды — длина наибольшего пути от стартовой ноды, внутри слоя порядок
 * по ключу ноды. План может содержать цикл (ребро `rework`), поэтому длина
 * пути считается по графу без обратных рёбер: обратное ребро замыкает цикл и
 * в длине пути не участвует.
 */
export function layoutWorkflowGraph(
  definition: WorkflowPlanDefinition | null,
): WorkflowGraphLayout {
  const nodes = definition?.nodes ?? [];
  if (nodes.length === 0) {
    return { nodes: [], edges: [], width: 0, height: 0 };
  }

  const known = new Set(nodes.map((node) => node.key));
  const planEdges = (definition?.edges ?? []).filter(
    (edge) => known.has(edge.from_key) && known.has(edge.to_key),
  );
  const layers = computeLayers(nodes, planEdges, definition?.start ?? '');
  const groups = groupByLayer(nodes, layers);
  // Петля обходного ребра поднимается над нодой: чертёж резервирует место сверху.
  const hasLoop = planEdges.some((edge) => edge.from_key === edge.to_key);
  const topPad = hasLoop ? LOOP_RISE + LOOP_PAD : 0;
  const placements = placeNodes(groups, topPad);

  const routed = routeEdges(planEdges, placements, layers);
  const lastLayer = maxLayer(layers);
  const gridWidth = MARGIN * 2 + (lastLayer + 1) * NODE_WIDTH + lastLayer * COLUMN_GAP;
  const gridHeight = MARGIN * 2 + topPad + tallestLayer(groups);
  const corridorWidth = routed.corridors > 0 ? BYPASS_GAP + routed.corridors * BYPASS_STEP : 0;
  const railHeight = routed.rails > 0 ? RAIL_GAP + routed.rails * RAIL_STEP : 0;

  return {
    nodes: nodes.map((node) => {
      const place = placements.get(node.key);
      return {
        key: node.key,
        layer: layers.get(node.key) ?? 0,
        x: place?.x ?? MARGIN,
        y: place?.y ?? MARGIN + topPad,
        width: NODE_WIDTH,
        height: NODE_HEIGHT,
      };
    }),
    edges: routed.edges,
    width: gridWidth + corridorWidth,
    height: gridHeight + railHeight,
  };
}

/**
 * Слой каждой ноды: длина наибольшего пути от стартовой ноды.
 *
 * Обход в глубину отмечает обратные рёбра (замыкающие цикл), а по остальным
 * рёбрам длина пути считается в топологическом порядке.
 */
function computeLayers(
  nodes: readonly WorkflowPlanNode[],
  edges: readonly { from_key: string; to_key: string }[],
  start: string,
): Map<string, number> {
  const layers = new Map<string, number>();
  for (const node of nodes) {
    layers.set(node.key, 0);
  }
  if (!layers.has(start)) {
    return layers;
  }

  const adjacency = new Map<string, string[]>();
  for (const node of nodes) {
    adjacency.set(node.key, []);
  }
  for (const edge of edges) {
    adjacency.get(edge.from_key)?.push(edge.to_key);
  }

  const back = findBackEdges(start, adjacency);
  for (const key of topologicalOrder(start, adjacency, back)) {
    const layer = layers.get(key) ?? 0;
    for (const child of adjacency.get(key) ?? []) {
      if (back.has(edgeKey(key, child))) {
        continue;
      }
      layers.set(child, Math.max(layers.get(child) ?? 0, layer + 1));
    }
  }
  return layers;
}

/**
 * Обратные рёбра обхода: они замыкают цикл и в длине пути не участвуют.
 *
 * Обратным считается ребро в ноду, которая сейчас в стеке обхода: иначе
 * цикл раздувал бы слои до бесконечности.
 */
function findBackEdges(start: string, adjacency: Map<string, string[]>): Set<string> {
  const back = new Set<string>();
  const path: string[] = [start];
  const stack: { key: string; index: number }[] = [{ key: start, index: 0 }];
  const done = new Set<string>();

  while (stack.length > 0) {
    const frame = stack[stack.length - 1];
    if (!frame) {
      break;
    }
    const children = adjacency.get(frame.key) ?? [];
    if (frame.index >= children.length) {
      done.add(frame.key);
      path.pop();
      stack.pop();
      continue;
    }
    const child = children[frame.index];
    frame.index += 1;
    if (!child) {
      continue;
    }
    if (path.includes(child)) {
      back.add(edgeKey(frame.key, child));
      continue;
    }
    if (done.has(child)) {
      continue;
    }
    path.push(child);
    stack.push({ key: child, index: 0 });
  }
  return back;
}

/**
 * Топологический порядок нод без обратных рёбер.
 *
 * Порядок нужен, чтобы посчитать длину наибольшего пути: слой ноды растёт
 * по рёбрам от стартовой ноды.
 */
function topologicalOrder(
  start: string,
  adjacency: Map<string, string[]>,
  back: Set<string>,
): string[] {
  const reachable = new Set<string>();
  const queue = [start];
  while (queue.length > 0) {
    const key = queue.shift();
    if (key === undefined || reachable.has(key)) {
      continue;
    }
    reachable.add(key);
    for (const child of adjacency.get(key) ?? []) {
      if (!back.has(edgeKey(key, child))) {
        queue.push(child);
      }
    }
  }

  const indegree = new Map<string, number>();
  for (const key of reachable) {
    indegree.set(key, 0);
  }
  for (const key of reachable) {
    for (const child of adjacency.get(key) ?? []) {
      if (!reachable.has(child) || back.has(edgeKey(key, child))) {
        continue;
      }
      indegree.set(child, (indegree.get(child) ?? 0) + 1);
    }
  }

  const order: string[] = [];
  const ready = [...reachable].filter((key) => (indegree.get(key) ?? 0) === 0).sort();
  while (ready.length > 0) {
    const key = ready.shift();
    if (key === undefined) {
      break;
    }
    order.push(key);
    for (const child of adjacency.get(key) ?? []) {
      if (!reachable.has(child) || back.has(edgeKey(key, child))) {
        continue;
      }
      const rest = (indegree.get(child) ?? 0) - 1;
      indegree.set(child, rest);
      if (rest === 0) {
        ready.push(child);
      }
    }
  }
  return order;
}

/** Ключ ребра: пара нод в направлении перехода. */
function edgeKey(fromKey: string, toKey: string): string {
  return fromKey + '>' + toKey;
}

/** Ноды по слоям: внутри слоя порядок по ключу ноды (D6). */
function groupByLayer(
  nodes: readonly WorkflowPlanNode[],
  layers: Map<string, number>,
): Map<number, string[]> {
  const groups = new Map<number, string[]>();
  for (const node of nodes) {
    const layer = layers.get(node.key) ?? 0;
    const group = groups.get(layer) ?? [];
    group.push(node.key);
    groups.set(layer, group);
  }
  for (const group of groups.values()) {
    group.sort();
  }
  return groups;
}

/**
 * Положение нод на чертеже.
 *
 * Колонка соответствует слою, а слой выравнивается по середине: так ноды
 * соседних слоёв стоят на одной высоте, когда в слое одна нода.
 */
function placeNodes(
  groups: Map<number, string[]>,
  topPad: number,
): Map<string, { x: number; y: number }> {
  const placements = new Map<string, { x: number; y: number }>();
  const height = tallestLayer(groups);
  for (const [layer, group] of groups) {
    const layerHeight = group.length * NODE_HEIGHT + Math.max(0, group.length - 1) * ROW_GAP;
    const offset = MARGIN + topPad + (height - layerHeight) / 2;
    group.forEach((key, index) => {
      placements.set(key, {
        x: MARGIN + layer * (NODE_WIDTH + COLUMN_GAP),
        y: offset + index * (NODE_HEIGHT + ROW_GAP),
      });
    });
  }
  return placements;
}

/** Высота сетки нод: самая длинная колонка. */
function tallestLayer(groups: Map<number, string[]>): number {
  let tallest = 0;
  for (const group of groups.values()) {
    tallest = Math.max(
      tallest,
      group.length * NODE_HEIGHT + Math.max(0, group.length - 1) * ROW_GAP,
    );
  }
  return tallest;
}

/** Наибольший слой графа: последняя колонка чертежа. */
function maxLayer(layers: Map<string, number>): number {
  let max = 0;
  for (const layer of layers.values()) {
    max = Math.max(max, layer);
  }
  return max;
}

/** Нижняя граница сетки нод по положениям нод. */
function gridBottom(placements: Map<string, { x: number; y: number }>): number {
  let bottom = 0;
  for (const place of placements.values()) {
    bottom = Math.max(bottom, place.y + NODE_HEIGHT);
  }
  return bottom;
}

/** Маршруты рёбер чертежа. */
interface RoutedEdges {
  edges: WorkflowGraphEdge[];
  /** Число коридоров обходных рёбер: каждый обходит свою колонку сбоку. */
  corridors: number;
  /** Число рельсов обходных рёбер: каждый идёт под сеткой нод. */
  rails: number;
}

/**
 * Маршруты рёбер: обычные идут слева направо, обходные — сбоку (D6).
 *
 * Обычное ребро — ломаная через промежуток между колонками. Ребро `rework` и
 * ребро `human_reject` обходят сетку нод сбоку: коридором справа от
 * последней колонки и рельсом под сеткой, поэтому цикл не пересекает
 * основной поток.
 */
function routeEdges(
  edges: readonly { from_key: string; to_key: string; condition: WorkflowEdgeCondition }[],
  placements: Map<string, { x: number; y: number }>,
  layers: Map<string, number>,
): RoutedEdges {
  const routed: WorkflowGraphEdge[] = [];
  let corridors = 0;
  let rails = 0;

  const lastLayer = maxLayer(layers);
  const gridRight = MARGIN + lastLayer * (NODE_WIDTH + COLUMN_GAP) + NODE_WIDTH;
  const bottom = gridBottom(placements);

  for (const edge of edges) {
    const from = placements.get(edge.from_key);
    const to = placements.get(edge.to_key);
    if (!from || !to) {
      continue;
    }
    const fromCenterY = from.y + NODE_HEIGHT / 2;
    const toCenterY = to.y + NODE_HEIGHT / 2;
    const bypass = WORKFLOW_BYPASS_CONDITIONS.includes(edge.condition);
    const forward = to.x > from.x + NODE_WIDTH;

    if (!bypass && forward) {
      // Обычное ребро: ломаная через промежуток между колонками.
      const middleX = (from.x + NODE_WIDTH + to.x) / 2;
      routed.push({
        fromKey: edge.from_key,
        toKey: edge.to_key,
        condition: edge.condition,
        bypass: false,
        points: pointsOf([
          [from.x + NODE_WIDTH, fromCenterY],
          [middleX, fromCenterY],
          [middleX, toCenterY],
          [to.x, toCenterY],
        ]),
        labelX: middleX,
        labelY: fromCenterY - 10,
      });
      continue;
    }

    // Обходной маршрут: коридор справа от сетки нод.
    const corridorX = gridRight + BYPASS_GAP + corridors * BYPASS_STEP;
    corridors += 1;

    if (edge.from_key === edge.to_key) {
      // Петля ноды на самой себе: выходит в коридор и возвращается в тот же край.
      routed.push({
        fromKey: edge.from_key,
        toKey: edge.to_key,
        condition: edge.condition,
        bypass: true,
        points: pointsOf([
          [from.x + NODE_WIDTH, fromCenterY],
          [corridorX, fromCenterY],
          [corridorX, from.y - LOOP_RISE],
          [from.x + NODE_WIDTH, from.y - LOOP_RISE],
        ]),
        labelX: (from.x + NODE_WIDTH + corridorX) / 2,
        labelY: from.y - LOOP_RISE - 8,
      });
      continue;
    }

    // Обратное ребро: рельс под сеткой нод и подход к цели между колонками.
    const railY = bottom + RAIL_GAP + rails * RAIL_STEP;
    rails += 1;
    const approachX = to.x + NODE_WIDTH + RAIL_APPROACH;
    routed.push({
      fromKey: edge.from_key,
      toKey: edge.to_key,
      condition: edge.condition,
      bypass: true,
      points: pointsOf([
        [from.x + NODE_WIDTH, fromCenterY],
        [corridorX, fromCenterY],
        [corridorX, railY],
        [approachX, railY],
        [approachX, toCenterY],
        [to.x + NODE_WIDTH, toCenterY],
      ]),
      labelX: (corridorX + approachX) / 2,
      labelY: railY - 8,
    });
  }

  return { edges: routed, corridors, rails };
}

/** Ломаная маршрута: точки через пробел. */
function pointsOf(points: readonly Point[]): string {
  return points.map(([x, y]) => x + ',' + y).join(' ');
}
