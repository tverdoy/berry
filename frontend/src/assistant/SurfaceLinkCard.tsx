import { Link } from 'react-router-dom';

import { Glyph } from '../design/components';

import type { SurfaceKind } from '../api/types';
import type { SurfaceLinkView } from './office-views';

const SURFACE_LABELS: Record<SurfaceKind, string> = {
  board: 'Открыть доску задач',
  task: 'Открыть задачу',
  workflow: 'Открыть граф воркфлоу',
  artifact: 'Открыть артефакт',
  questions: 'Открыть очередь вопросов',
  approvals: 'Открыть очередь подтверждений',
  settings: 'Открыть настройки проекта',
  coo: 'Открыть метрики и находки',
  improvements: 'Открыть предложения улучшения',
  improvement: 'Открыть предложение улучшения',
};

/**
 * Ссылка на поверхность проекта из события потока `surface_open` (D14).
 *
 * Переход выполняется роутером: правая панель открывает поверхность без перезагрузки
 * страницы. Адрес приходит из события потока и ведёт в пределах текущего проекта.
 */
export function SurfaceLinkCard({ link }: { link: SurfaceLinkView }) {
  const label = link.surface ? SURFACE_LABELS[link.surface] : 'Открыть поверхность';
  return (
    <div
      className="assistant-surface-link"
      data-testid="surface-link"
      data-surface={link.surface ?? undefined}
    >
      <span className="assistant-surface-link__hint">
        <Glyph name="arrow" size="sm" />
        Ассистент открыл поверхность:
      </span>
      <Link
        className="bd-button bd-button--secondary"
        to={link.path}
        data-testid="surface-link-anchor"
      >
        {label}
      </Link>
    </div>
  );
}
