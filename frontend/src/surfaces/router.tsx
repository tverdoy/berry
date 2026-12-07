import { Link, Navigate, useLocation, useParams } from 'react-router-dom';

import { Alert } from '../design/components';
import { BoardSurface } from './board/BoardSurface';
import { ProjectToolsPage } from './project-tools/ProjectToolsPage';
import { matchSurfacePath } from './registry';
import { SurfaceParamsContext } from './surface-params';
import { SurfaceEmpty } from './surface-state';

/**
 * Роутер поверхностей проекта (D11, D14).
 *
 * Поверхность выбирается по реестру: путь внутри оболочки сравнивается с шаблонами
 * реестра, а неизвестная поверхность открывает доску. Поверхности уровня workspace
 * (очереди) рендерятся здесь же, в правой панели: левая панель ассистента не меняется.
 */
export function SurfaceRouter() {
  const { workspaceId = '', projectId = '' } = useParams<{
    workspaceId: string;
    projectId: string;
  }>();
  const location = useLocation();

  const basePath = `/workspaces/${workspaceId}/projects/${projectId}`;
  const shellPath = location.pathname.startsWith(basePath)
    ? location.pathname.slice(basePath.length)
    : location.pathname;

  // Корень проекта и маршрут ассистента открывают доску.
  if (shellPath === '' || shellPath === '/assistant') {
    return <Navigate to={`${basePath}/board`} replace />;
  }

  // Старый адрес настроек тулзов: экран Phase 3 остаётся доступным по своим маршрутам,
  // а разделы тулзов, репозитория и MCP живут в общей поверхности настроек.
  if (shellPath === '/tools') {
    return <ProjectToolsPage />;
  }

  const match = matchSurfacePath(shellPath);
  if (!match) {
    return <UnknownSurface basePath={basePath} />;
  }

  const Component = match.definition.component;
  if (!Component) {
    return <UnavailableSurface title={match.definition.title} />;
  }

  // Параметры адреса (taskId, artifactId) разбирает реестр: маршрут оболочки — сплат,
  // поэтому React Router вложенные параметры не наполняет.
  return (
    <SurfaceParamsContext.Provider value={match.params}>
      <Component key={shellPath} />
    </SurfaceParamsContext.Provider>
  );
}

/**
 * Неизвестная поверхность: сообщение вместо падения, рядом открыта доска.
 *
 * Спека `office-shell` требует для неизвестной поверхности доску, поэтому
 * состояние сообщает о ненайденной поверхности и показывает доску.
 */
function UnknownSurface({ basePath }: { basePath: string }) {
  return (
    <>
      <div className="page" data-testid="unknown-surface">
        <Alert variant="warning" title="Поверхность не найдена" role="alert">
          Такой поверхности у проекта нет. Открыта доска.
        </Alert>
        <div className="bd-row">
          <Link className="bd-button bd-button--primary" to={`${basePath}/board`}>
            Открыть доску
          </Link>
        </div>
      </div>
      <BoardSurface />
    </>
  );
}

/** Поверхность описана в реестре, но её экран ещё не реализован. */
function UnavailableSurface({ title }: { title: string }) {
  return (
    <div className="page" data-testid="surface-unavailable">
      <SurfaceEmpty title={title + ' пока недоступна'}>
        Поверхность описана в реестре, но её экран ещё не реализован.
      </SurfaceEmpty>
    </div>
  );
}
