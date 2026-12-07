import { useEffect, useRef, useState } from 'react';

import { listTaskArtifacts } from '../../api/office';
import type { Artifact } from '../../api/types';

/**
 * Артефакты задачи.
 *
 * Основной источник — маршрут `GET /tasks/{id}/artifacts`. Пока он не
 * реализован в backend, показываются артефакты из карточки задачи: состав
 * данных тот же (вид, название, содержимое или адрес).
 */
export function useTaskArtifacts(taskId: string, fallback: Artifact[]): Artifact[] {
  const [routeArtifacts, setRouteArtifacts] = useState<Artifact[] | null>(null);

  // Карточка обновляется чаще маршрута артефактов: запасной набор хранится в ref,
  // чтобы запрос артефактов не перезапускался на каждом обновлении карточки.
  const fallbackRef = useRef(fallback);
  fallbackRef.current = fallback;

  useEffect(() => {
    let cancelled = false;
    void (async () => {
      try {
        const page = await listTaskArtifacts(taskId);
        if (!cancelled) {
          setRouteArtifacts(page.artifacts);
        }
      } catch {
        // Маршрут списка артефактов может быть недоступен: остаются данные карточки.
        if (!cancelled) {
          setRouteArtifacts(null);
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [taskId]);

  // Артефакты карточки и маршрута объединяются по идентификатору: карточка
  // приносит свежие записи, маршрут — полное содержимое.
  return mergeArtifacts(fallbackRef.current, routeArtifacts);
}

/** Объединение артефактов карточки и маршрута по идентификатору. */
function mergeArtifacts(card: Artifact[], route: Artifact[] | null): Artifact[] {
  if (!route) {
    return card;
  }
  const byId = new Map(card.map((artifact) => [artifact.id, artifact]));
  for (const artifact of route) {
    byId.set(artifact.id, artifact);
  }
  return [...byId.values()];
}
