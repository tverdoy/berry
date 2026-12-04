import { Link } from 'react-router-dom';

import { Button, Card } from '../design/components';

/** Страница неизвестного маршрута. */
export function NotFoundPage() {
  return (
    <div className="page">
      <Card title="Страница не найдена" description="Проверьте адрес или вернитесь к списку.">
        <div className="bd-row">
          <Link to="/workspaces" className="bd-button bd-button--primary">
            К workspaces
          </Link>
          <Button variant="ghost" onClick={() => window.history.back()}>
            Назад
          </Button>
        </div>
      </Card>
    </div>
  );
}
