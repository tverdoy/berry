import { Suspense, lazy } from 'react';
import { Link, Navigate, useLocation, useParams } from 'react-router-dom';

import { Alert } from '../design/components';
import { matchSurfacePath } from './registry';
import { SurfaceParamsContext } from './surface-params';
import { SurfaceEmpty, SurfaceLoading } from './surface-state';

const LazyBoardSurface = lazy(() =>
  import('./board/BoardSurface').then((m) => ({ default: m.BoardSurface })),
);

/**
 * Роутер поверхностей проекта с ленивой загрузкой чанков (React.lazy + Suspense).
 *
 * Поверхность выбирается по реестру; неизвестная поверхность показывает предупреждение
 * и открывает доску; устаревший маршрут `/tools` перенаправляет на `/settings?section=tools`.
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

  // Редирект устаревшего адреса тулзов в объединённую поверхность настроек.
  if (shellPath === '/tools') {
    return <Navigate to={`${basePath}/settings?section=tools`} replace />;
  }

  const match = matchSurfacePath(shellPath);
  if (!match) {
    return <UnknownSurface basePath={basePath} />;
  }

  const Component = match.definition.component;
  if (!Component) {
    return <UnavailableSurface title={match.definition.title} />;
  }

  // Сохраняем смонтированность QueuesSurface при переключении вкладок questions ↔ approvals.
  const componentKey =
    match.definition.key === 'questions' || match.definition.key === 'approvals'
      ? 'queues'
      : shellPath;

  return (
    <SurfaceParamsContext.Provider value={match.params}>
      <Suspense fallback={<SurfaceLoading label="поверхности" />}>
        <Component key={componentKey} params={match.params} />
      </Suspense>
    </SurfaceParamsContext.Provider>
  );
}

/** Неизвестная поверхность: сообщение вместо падения, рядом открыта доска. */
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
      <Suspense fallback={<SurfaceLoading label="доски" />}>
        <LazyBoardSurface />
      </Suspense>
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
