import { AssistantPage } from '../../assistant/AssistantPage';
import { SurfaceRouter } from '../../surfaces/router';
import './office-layout.css';

/**
 * Оболочка проекта: слева панель ассистента, справа поверхность по маршруту (D14).
 *
 * Сейчас слева рендерится существующая страница чата: задача 9.3 превратит её
 * в панель основной сессии проекта с карточками вопроса и приёмки.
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
