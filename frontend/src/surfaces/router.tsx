import { Link, Navigate, Route, Routes, useParams } from 'react-router-dom';

import { Alert } from '../design/components';
import { BoardSurface } from './board/BoardSurface';
import { ProjectToolsPage } from './project-tools/ProjectToolsPage';
import { TaskSurface } from './task/TaskSurface';

/**
 * Роутер поверхностей проекта (D14).
 *
 * Поверхность выбирается по сегменту адреса после идентификатора проекта:
 * `board` — доска, `tasks/:taskId` — задача, `tools` — настройки тулзов.
 * Корневой маршрут проекта и маршрут ассистента открывают доску, неизвестная
 * поверхность — понятное состояние вместо падения.
 */
export function SurfaceRouter() {
  return (
    <Routes>
      <Route index element={<BoardRedirect />} />
      <Route path="assistant" element={<BoardRedirect />} />
      <Route path="board" element={<BoardSurface />} />
      <Route path="tasks/:taskId" element={<TaskSurface />} />
      <Route path="tools" element={<ProjectToolsPage />} />
      <Route path="*" element={<UnknownSurface />} />
    </Routes>
  );
}

/** Переход на поверхность доски: корень проекта и маршрут ассистента. */
function BoardRedirect() {
  const { workspaceId = '', projectId = '' } = useParams<{
    workspaceId: string;
    projectId: string;
  }>();

  return <Navigate to={`/workspaces/${workspaceId}/projects/${projectId}/board`} replace />;
}

/**
 * Неизвестная поверхность: сообщение вместо падения, рядом открыта доска.
 *
 * Спека `office-shell` требует для неизвестной поверхности доску, поэтому
 * состояние сообщает о ненайденной поверхности и показывает доску.
 */
function UnknownSurface() {
  const { workspaceId = '', projectId = '' } = useParams<{
    workspaceId: string;
    projectId: string;
  }>();

  return (
    <>
      <div className="page" data-testid="unknown-surface">
        <Alert variant="warning" title="Поверхность не найдена" role="alert">
          Такой поверхности у проекта нет. Открыта доска.
        </Alert>
        <div className="bd-row">
          <Link
            className="bd-button bd-button--primary"
            to={`/workspaces/${workspaceId}/projects/${projectId}/board`}
          >
            Открыть доску
          </Link>
        </div>
      </div>
      <BoardSurface />
    </>
  );
}
