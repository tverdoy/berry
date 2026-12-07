import { createContext, useContext } from 'react';

/**
 * Параметры адреса поверхности (D11, D14).
 *
 * Маршрут оболочки проекта — сплат (`projects/:projectId/*`), поэтому React Router
 * не наполняет вложенные параметры адреса: `useParams()` их не возвращает, и
 * поверхность задачи или артефакта не знает своего идентификатора. Роутер
 * поверхностей разбирает путь по реестру и передаёт значения параметров через
 * этот контекст.
 */
export const SurfaceParamsContext = createContext<Readonly<Record<string, string>>>({});

/** Значения параметров адреса поверхности: `taskId`, `artifactId`. */
export function useSurfaceParams(): Readonly<Record<string, string>> {
  return useContext(SurfaceParamsContext);
}
