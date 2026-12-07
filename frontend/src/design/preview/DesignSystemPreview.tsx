import { useState } from 'react';

import {
  Alert,
  Badge,
  Button,
  Card,
  EmptyState,
  List,
  SectionHeading,
  StatusLabel,
  Table,
  Tabs,
  TextField,
} from '../components';

/**
 * Превью дизайн-системы: страница для проверки доступности и токенов.
 *
 * Служит целью e2e-сценария design-system.spec.ts: контраст, фокус,
 * обход с клавиатуры, смысл состояния и prefers-reduced-motion.
 */
export function DesignSystemPreview() {
  const [title, setTitle] = useState('');
  const [tab, setTab] = useState('plan');

  return (
    <main className="bd-preview" data-testid="design-system-preview">
      <h1>Дизайн-система berry</h1>

      <SectionHeading title="Кнопки" />
      <div className="bd-preview__row">
        <Button variant="primary">Основная</Button>
        <Button variant="secondary">Вторичная</Button>
        <Button variant="ghost">Призрачная</Button>
        <Button variant="danger">Опасная</Button>
        <Button variant="secondary" loading>
          Загрузка
        </Button>
      </div>

      <SectionHeading title="Метки статусов" />
      <div className="bd-preview__row" data-testid="status-labels">
        <StatusLabel tone="neutral" label="Черновик" />
        <StatusLabel tone="accent" label="В работе" />
        <StatusLabel tone="running" label="Запущено" />
        <StatusLabel tone="success" label="Готово" />
        <StatusLabel tone="warning" label="Ждёт ответа" />
        <StatusLabel tone="danger" label="Отказ" />
        <Badge variant="accent">роль</Badge>
      </div>

      <SectionHeading title="Поле" />
      <Card title="Задача">
        <TextField
          id="preview-title"
          label="Название"
          value={title}
          onChange={setTitle}
          hint="Подсказка под полем"
        />
      </Card>

      <SectionHeading title="Вкладки" />
      <Tabs
        label="Разделы задачи"
        activeId={tab}
        onChange={setTab}
        items={[
          { id: 'plan', label: 'План', panel: 'План прогона' },
          { id: 'artifacts', label: 'Артефакты', panel: 'Список артефактов' },
          { id: 'history', label: 'История', panel: 'Журнал шагов' },
        ]}
      />

      <SectionHeading title="Список" />
      <List
        label="Шаги задачи"
        items={[
          { id: 'step-1', title: 'Собрать требования', description: 'Аналитик' },
          { id: 'step-2', title: 'Внести изменения', description: 'Разработчик' },
        ]}
      />

      <SectionHeading title="Таблица" />
      <Table headers={['Шаг', 'Статус', 'Роль']} caption="Попытки прогона">
        <tr>
          <td>Собрать требования</td>
          <td>
            <StatusLabel tone="success" label="Готово" />
          </td>
          <td>Аналитик</td>
        </tr>
        <tr>
          <td>Внести изменения</td>
          <td>
            <StatusLabel tone="running" label="В работе" />
          </td>
          <td>Разработчик</td>
        </tr>
      </Table>

      <SectionHeading title="Пустое состояние" />
      <EmptyState
        title="Артефактов нет"
        description="Спека и diff появятся после того, как агент закончит шаг."
        action={<Button variant="secondary">Обновить</Button>}
      />

      <SectionHeading title="Уведомление" />
      <Alert variant="error" title="Шаг не выполнен">
        Попытка завершилась ошибкой. Детали — в журнале прогона.
      </Alert>
    </main>
  );
}
