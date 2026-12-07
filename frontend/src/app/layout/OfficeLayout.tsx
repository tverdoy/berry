import { AssistantPage } from '../../assistant/AssistantPage';
import { SurfaceRouter } from '../../surfaces/router';
import './office-layout.css';

/**
 * Оболочка проекта: слева панель ассистента, справа поверхность по маршруту (D14).
 *
 * Слева — панель основной сессии проекта: переписка, карточки вопроса и приёмки
 * по правам участника и ссылки на поверхности по событию `surface_open`.
 * Поверхность справа выбирает `surfaces/router.tsx`.
 */
export function OfficeLayout() {
  return (
    <div className="office-layout">
      <section
        className="office-layout__assistant"
        data-testid="office-assistant"
        aria-label="Ассистент проекта"
      >
        <AssistantPage />
      </section>
      <section
        className="office-layout__surface"
        data-testid="office-surface"
        aria-label="Поверхность проекта"
      >
        <SurfaceRouter />
      </section>
    </div>
  );
}
