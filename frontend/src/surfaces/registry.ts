import { lazy, type ComponentType } from 'react';

import type { SurfaceKey, SurfaceScope } from '../api/types';

const ArtifactSurface = lazy(() =>
  import('./artifacts/ArtifactSurface').then((m) => ({ default: m.ArtifactSurface })),
);
const BoardSurface = lazy(() =>
  import('./board/BoardSurface').then((m) => ({ default: m.BoardSurface })),
);
const CooSurface = lazy(() => import('./coo/CooSurface').then((m) => ({ default: m.CooSurface })));
const QueuesSurface = lazy(() =>
  import('./human-queues/QueuesSurface').then((m) => ({ default: m.QueuesSurface })),
);
const ImprovementSurface = lazy(() =>
  import('./improvements/ImprovementSurface').then((m) => ({ default: m.ImprovementSurface })),
);
const ImprovementsSurface = lazy(() =>
  import('./improvements/ImprovementsSurface').then((m) => ({ default: m.ImprovementsSurface })),
);
const ProjectSettingsSurface = lazy(() =>
  import('./project-settings/ProjectSettingsSurface').then((m) => ({
    default: m.ProjectSettingsSurface,
  })),
);
const TaskSurface = lazy(() =>
  import('./task/TaskSurface').then((m) => ({ default: m.TaskSurface })),
);
const WorkflowGraphSurface = lazy(() =>
  import('./workflow-graph/WorkflowGraphSurface').then((m) => ({
    default: m.WorkflowGraphSurface,
  })),
);

/**
 * Клиентский реестр поверхностей (D11).
 *
 * Реестр повторяет список backend (`GET /projects/{project_id}/surfaces`) по ключам
 * и маршрутам: роутер поверхностей и построение deep-link идут отсюда, поэтому
 * ключ, маршрут и область нельзя разводить с backend-реестром.
 *
 * Область поверхности — это область данных, а не адреса: очереди показывают
 * ожидания всего workspace, но открываются в правой панели оболочки проекта,
 * поэтому их маршрут лежит внутри проекта и левая панель не меняется.
 */

/** Право на чтение поверхности: те же действия, что в policy-слое backend (D14). */
export type SurfacePermission =
  | 'task.read'
  | 'workflow.read'
  | 'artifact.read'
  | 'question.read'
  | 'approval.read'
  | 'tool.read'
  // Phase 7: метрики и находки COO, предложения улучшения (D14).
  | 'coo.read'
  | 'imp.read';

/** Свойства компонента поверхности: значения параметров из адреса (D11). */
export interface SurfaceComponentProps {
  /** Значения плейсхолдеров маршрута: taskId, artifactId, impId. */
  params: Readonly<Record<string, string>>;
}

export interface SurfaceDefinition {
  /** Ключ поверхности: тот же, что в реестре backend. */
  key: SurfaceKey;
  /** Название поверхности для интерфейса. */
  title: string;
  /** Область данных поверхности: проект или workspace. */
  scope: SurfaceScope;
  /** Канонический маршрут: абсолютный путь с плейсхолдерами. */
  route: string;
  /** Маршрут внутри оболочки проекта: путь без префикса проекта. */
  shellPath: string;
  /** Право на чтение поверхности. */
  readPermission: SurfacePermission;
  /** Параметры, нужные для открытия поверхности. */
  params: readonly string[];
  /**
   * Компонент поверхности.
   *
   * null — поверхность описана в реестре, но её экран ещё не реализован
   * в интерфейсе: роутер показывает честное состояние вместо падения.
   */
  component: ComponentType<SurfaceComponentProps> | null;
}

/** Значения плейсхолдеров маршрута: имена совпадают с параметрами реестра. */
export type SurfacePathValues = Record<string, string | undefined>;

export const SURFACE_DEFINITIONS: readonly SurfaceDefinition[] = [
  {
    key: 'board',
    title: 'Доска задач',
    scope: 'project',
    route: '/workspaces/{workspaceId}/projects/{projectId}/board',
    shellPath: 'board',
    readPermission: 'task.read',
    params: [],
    component: BoardSurface,
  },
  {
    key: 'task',
    title: 'Задача',
    scope: 'project',
    route: '/workspaces/{workspaceId}/projects/{projectId}/tasks/{taskId}',
    shellPath: 'tasks/{taskId}',
    readPermission: 'task.read',
    params: ['task_id'],
    component: TaskSurface,
  },
  {
    key: 'workflow',
    title: 'Граф воркфлоу',
    scope: 'project',
    route: '/workspaces/{workspaceId}/projects/{projectId}/tasks/{taskId}/workflow',
    shellPath: 'tasks/{taskId}/workflow',
    readPermission: 'workflow.read',
    params: ['task_id'],
    component: WorkflowGraphSurface,
  },
  {
    key: 'artifact',
    title: 'Артефакт',
    scope: 'project',
    route: '/workspaces/{workspaceId}/projects/{projectId}/tasks/{taskId}/artifacts/{artifactId}',
    shellPath: 'tasks/{taskId}/artifacts/{artifactId}',
    readPermission: 'artifact.read',
    params: ['task_id', 'artifact_id'],
    component: ArtifactSurface,
  },
  {
    key: 'questions',
    title: 'Очередь вопросов',
    scope: 'workspace',
    route: '/workspaces/{workspaceId}/projects/{projectId}/queues/questions',
    shellPath: 'queues/questions',
    readPermission: 'question.read',
    params: [],
    component: QueuesSurface,
  },
  {
    key: 'approvals',
    title: 'Очередь подтверждений',
    scope: 'workspace',
    route: '/workspaces/{workspaceId}/projects/{projectId}/queues/approvals',
    shellPath: 'queues/approvals',
    readPermission: 'approval.read',
    params: [],
    component: QueuesSurface,
  },
  {
    key: 'settings',
    title: 'Настройки проекта',
    scope: 'project',
    route: '/workspaces/{workspaceId}/projects/{projectId}/settings',
    shellPath: 'settings',
    readPermission: 'tool.read',
    params: [],
    component: ProjectSettingsSurface,
  },
  {
    key: 'coo',
    title: 'Метрики и находки',
    scope: 'project',
    route: '/workspaces/{workspaceId}/projects/{projectId}/coo',
    shellPath: 'coo',
    readPermission: 'coo.read',
    params: [],
    component: CooSurface,
  },
  {
    key: 'improvements',
    title: 'Предложения улучшения',
    scope: 'project',
    route: '/workspaces/{workspaceId}/projects/{projectId}/improvements',
    shellPath: 'improvements',
    readPermission: 'imp.read',
    params: [],
    component: ImprovementsSurface,
  },
  {
    key: 'improvement',
    title: 'Предложение улучшения',
    scope: 'project',
    route: '/workspaces/{workspaceId}/projects/{projectId}/improvements/{impId}',
    shellPath: 'improvements/{impId}',
    readPermission: 'imp.read',
    params: ['imp_id'],
    component: ImprovementSurface,
  },
];

const DEFINITIONS_BY_KEY = new Map<SurfaceKey, SurfaceDefinition>(
  SURFACE_DEFINITIONS.map((definition) => [definition.key, definition]),
);

/** Описание поверхности по ключу. */
export function surfaceDefinition(key: SurfaceKey): SurfaceDefinition | null {
  return DEFINITIONS_BY_KEY.get(key) ?? null;
}

/** Совпадает ли значение с ключом реестра поверхностей. */
export function isSurfaceKey(value: string): value is SurfaceKey {
  return DEFINITIONS_BY_KEY.has(value as SurfaceKey);
}

/**
 * Подставляет значения в шаблон маршрута.
 *
 * Незаполненный плейсхолдер даёт пустой сегмент: такой адрес не открывается,
 * поэтому вызывающий код проверяет результат до перехода.
 */
export function fillSurfaceRoute(template: string, values: SurfacePathValues): string {
  return template.replace(/\{(\w+)\}/g, (_match, name: string) => values[name] ?? '');
}

/** Адрес поверхности по ключу и параметрам: основа deep-link из ответа ассистента. */
export function surfacePath(key: SurfaceKey, values: SurfacePathValues): string {
  const definition = surfaceDefinition(key);
  if (!definition) {
    return '';
  }
  return fillSurfaceRoute(definition.route, values);
}

export interface SurfaceMatch {
  definition: SurfaceDefinition;
  /** Значения параметров из адреса: taskId, artifactId. */
  params: Record<string, string>;
}

/**
 * Ищет поверхность по пути внутри оболочки проекта.
 *
 * Путь сравнивается с шаблонами реестра: `tasks/{taskId}` и
 * `tasks/{taskId}/workflow` различаются числом сегментов, поэтому порядок
 * определений не влияет на результат.
 */
export function matchSurfacePath(shellPath: string): SurfaceMatch | null {
  const normalized = normalizePath(shellPath);
  for (const definition of SURFACE_DEFINITIONS) {
    const match = matchTemplate(definition.shellPath, normalized);
    if (match) {
      return { definition, params: match };
    }
  }
  return null;
}

/** Путь без ведущих и завершающих слэшей. */
function normalizePath(value: string): string {
  return value.replace(/^\/+|\/+$/g, '');
}

/** Совпадение пути с шаблоном: плейсхолдеры заменяются группами захвата. */
function matchTemplate(template: string, path: string): Record<string, string> | null {
  const names: string[] = [];
  const pattern = template
    .split('/')
    .map((segment) => {
      const placeholder = /^\{(\w+)\}$/.exec(segment);
      if (placeholder) {
        names.push(placeholder[1] ?? '');
        return '([^/]+)';
      }
      return segment.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    })
    .join('/');

  const result = new RegExp('^' + pattern + '$').exec(path);
  if (!result) {
    return null;
  }

  const params: Record<string, string> = {};
  names.forEach((name, index) => {
    const value = result[index + 1];
    if (name && value) {
      params[name] = decodeURIComponent(value);
    }
  });
  return params;
}
