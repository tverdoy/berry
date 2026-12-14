import { useState } from 'react';

import { THEME_LABELS, useTheme } from '../../app/theme/theme-context';
import type { ThemeMode } from '../../app/theme/theme-context';
import {
  Alert,
  Badge,
  Button,
  Card,
  CheckboxField,
  Dialog,
  EmptyState,
  ErrorState,
  Glyph,
  Kbd,
  LIQUID_GLASS_LABELS,
  LiquidGlass,
  List,
  PanelErrorBoundary,
  PixelProgress,
  Popover,
  SectionHeading,
  SelectField,
  Skeleton,
  StatusGlyph,
  StatusLabel,
  SurfaceHeader,
  Table,
  Tabs,
  TextField,
  useLiquidGlass,
  useToast,
} from '../components';
import type { LiquidGlassPreference } from '../components';
import { GLYPHS } from '../glyphs';
import type { GlyphName } from '../glyphs';

const GLYPH_NAMES = Object.keys(GLYPHS) as GlyphName[];

function BrokenPanel({ broken }: { broken: boolean }) {
  if (broken) {
    throw new Error('Симуляция сбоя панели');
  }
  return <p className="bd-muted">Панель работает штатно.</p>;
}

/**
 * Превью дизайн-системы: витрина языка «Liquid Glass + Dither DNA» и цель e2e-проверок
 * `design-system.spec.ts` (токены, стекло, скругления, шрифты, дизер, глифы, контраст,
 * фокус, оверлеи, граница ошибок, `prefers-reduced-motion` и `prefers-reduced-transparency`).
 */
export function DesignSystemPreview() {
  const [title, setTitle] = useState('');
  const [modeValue, setModeValue] = useState('allowed');
  const [checked, setChecked] = useState(true);
  const [tab, setTab] = useState('plan');
  const [dialogOpen, setDialogOpen] = useState(false);
  const [broken, setBroken] = useState(false);
  const { mode, setMode } = useTheme();
  const { preference, effectiveMode, backend, setPreference } = useLiquidGlass();
  const toast = useToast();

  return (
    <main className="bd-preview" data-testid="design-system-preview">
      <SurfaceHeader
        eyebrow={
          <>
            <Glyph name="berry" size="sm" />
            <span>Liquid Glass + Dither</span>
            <span className="bd-surface-header__context">витрина дизайн-языка</span>
          </>
        }
        title="Дизайн-система berry"
        meta={
          <>
            <span>Geist · Geist Mono · Berry Pixel</span>
            <span>Emerald Primary · Liquid Glass</span>
            <span>8×8 битмап-глифы</span>
          </>
        }
        actions={
          <div className="bd-row bd-row--tight" role="group" aria-label="Тема превью">
            {(['light', 'dark', 'system'] as ThemeMode[]).map((item) => (
              <Button
                key={item}
                variant={mode === item ? 'primary' : 'secondary'}
                size="sm"
                onClick={() => setMode(item)}
              >
                {THEME_LABELS[item]}
              </Button>
            ))}
          </div>
        }
      />

      <SectionHeading title="Типографика" />
      <Card>
        <p className="bd-preview__pixel-specimen bd-pixel" data-testid="pixel-font-specimen">
          BERRY · ДОСКА 0123
        </p>
        <p>
          Основной интерфейс — Geist (база 13px): лаконичная плотность для работы с агентами,
          очередями и логами.
        </p>
        <p className="bd-mono bd-num">
          Geist Mono · task-26c4 · 12 480 ток. · 0,42 $ · 09.12.2026 18:06:35
        </p>
      </Card>

      <SectionHeading title="Палитра" />
      <ul className="bd-preview__swatches" aria-label="Цвета палитры">
        <li className="bd-preview__swatch">
          <span className="bd-preview__chip bd-preview__chip--bg" />
          <span className="bd-mono">bg</span>
        </li>
        <li className="bd-preview__swatch">
          <span className="bd-preview__chip bd-preview__chip--surface" />
          <span className="bd-mono">surface</span>
        </li>
        <li className="bd-preview__swatch">
          <span className="bd-preview__chip bd-preview__chip--raised" />
          <span className="bd-mono">raised</span>
        </li>
        <li className="bd-preview__swatch">
          <span className="bd-preview__chip bd-preview__chip--ink" />
          <span className="bd-mono">ink</span>
        </li>
        <li className="bd-preview__swatch">
          <span className="bd-preview__chip bd-preview__chip--accent" />
          <span className="bd-mono">emerald</span>
        </li>
        <li className="bd-preview__swatch">
          <span className="bd-preview__chip bd-preview__chip--danger" />
          <span className="bd-mono">danger</span>
        </li>
        <li className="bd-preview__swatch">
          <span className="bd-preview__chip bd-preview__chip--ok" />
          <span className="bd-mono">sage / ok</span>
        </li>
      </ul>

      <SectionHeading title="Жидкое стекло" />
      <div
        className="bd-preview__glass-stage bd-pattern bd-pattern--grid"
        data-testid="glass-primitives"
      >
        <div className="bd-preview__glass-card bd-glass-subtle">
          <span className="bd-preview__glass-title">Уровень 1 · Subtle</span>
          <span className="bd-preview__glass-meta">Сайдбар, шапка ассистента и тулбары</span>
        </div>
        <div className="bd-preview__glass-card bd-glass" data-testid="preview-glass-panel">
          <span className="bd-preview__glass-title">Уровень 2 · Elevated</span>
          <span className="bd-preview__glass-meta">Диалоги, ⌘K, поповеры, тосты и композер</span>
        </div>
        <div className="bd-preview__glass-card bd-glass-accent">
          <span className="bd-preview__glass-title">Уровень 3 · Emerald HITL</span>
          <span className="bd-preview__glass-meta">Вопросы, подтверждения, триаж и PR</span>
        </div>
      </div>

      <SectionHeading title="Оптическое стекло (liquidGL)" />
      <div className="bd-preview__liquid-controls">
        <div className="bd-row bd-row--tight">
          <span data-testid="liquid-backend">
            <Badge variant="accent">бэкенд: {backend}</Badge>
          </span>
          <span data-testid="liquid-effective-mode">
            <Badge variant="neutral">режим: {effectiveMode}</Badge>
          </span>
        </div>
        <div className="bd-row bd-row--tight" role="group" aria-label="Режим оптического стекла">
          {(['auto', 'css'] as LiquidGlassPreference[]).map((item) => (
            <Button
              key={item}
              variant={preference === item ? 'primary' : 'secondary'}
              size="sm"
              data-testid={`preview-liquid-${item}`}
              onClick={() => setPreference(item)}
            >
              {LIQUID_GLASS_LABELS[item]}
            </Button>
          ))}
        </div>
      </div>
      <div className="bd-preview__liquid-stage" data-testid="liquid-gl-stage">
        <div className="bd-preview__liquid-bg bd-dither bd-dither--12" aria-hidden="true" />
        <LiquidGlass
          preset="hero"
          snapshot=".bd-preview__liquid-stage"
          fluid
          className="bd-preview__glass-card"
          data-testid="liquid-preset-hero"
        >
          <span className="bd-preview__glass-title">Пресет · Hero</span>
          <span className="bd-preview__glass-meta">AuthShell и 404 поверх дизера (fluid)</span>
        </LiquidGlass>
        <LiquidGlass
          preset="overlay"
          snapshot=".bd-preview__liquid-stage"
          className="bd-preview__glass-card"
          data-testid="liquid-preset-overlay"
        >
          <span className="bd-preview__glass-title">Пресет · Overlay</span>
          <span className="bd-preview__glass-meta">Диалоги, ConfirmDialog и палитра ⌘K</span>
        </LiquidGlass>
        <LiquidGlass
          preset="popover"
          snapshot=".bd-preview__liquid-stage"
          className="bd-preview__glass-card"
          data-testid="liquid-preset-popover"
        >
          <span className="bd-preview__glass-title">Пресет · Popover</span>
          <span className="bd-preview__glass-meta">Меню темы и панель уведомлений</span>
        </LiquidGlass>
        <LiquidGlass
          preset="pill"
          snapshot=".bd-preview__liquid-stage"
          fluid
          className="bd-preview__glass-card"
          data-testid="liquid-preset-pill"
        >
          <span className="bd-preview__glass-title">Пресет · Pill</span>
          <span className="bd-preview__glass-meta">Тосты и кнопка возврата ассистента</span>
        </LiquidGlass>
        <LiquidGlass
          preset="dock"
          snapshot=".bd-preview__liquid-stage"
          className="bd-preview__glass-card"
          data-testid="liquid-preset-dock"
        >
          <span className="bd-preview__glass-title">Пресет · Dock</span>
          <span className="bd-preview__glass-meta">Плавающие контролы графа воркфлоу</span>
        </LiquidGlass>
        <LiquidGlass
          preset="accent"
          snapshot=".bd-preview__liquid-stage"
          fluid
          className="bd-preview__glass-card"
          data-testid="liquid-preset-accent"
        >
          <span className="bd-preview__glass-title">Пресет · Emerald Accent</span>
          <span className="bd-preview__glass-meta">Изумрудное оптическое стекло</span>
        </LiquidGlass>
      </div>

      <SectionHeading title="Дизер-примитивы" />
      <div className="bd-preview__dither-grid" data-testid="dither-primitives">
        <div className="bd-preview__tile bd-dither bd-dither--6">
          <span className="bd-preview__tile-label">6%</span>
        </div>
        <div className="bd-preview__tile bd-dither">
          <span className="bd-preview__tile-label">12%</span>
        </div>
        <div className="bd-preview__tile bd-dither bd-dither--25">
          <span className="bd-preview__tile-label">25%</span>
        </div>
        <div className="bd-preview__tile bd-dither bd-dither--50">
          <span className="bd-preview__tile-label">50%</span>
        </div>
        <div className="bd-preview__tile bd-preview__tile--raised bd-glass">
          <span className="bd-preview__tile-label">Оптическая глубина</span>
        </div>
      </div>
      <span className="bd-dither-rule" aria-hidden="true" />
      <Skeleton variant="lines" count={2} label="Пример скелетона" testId="preview-skeleton" />

      <SectionHeading title="Битмап-глифы" count={GLYPH_NAMES.length} />
      <ul className="bd-preview__glyphs" data-testid="glyph-gallery">
        {GLYPH_NAMES.map((name) => (
          <li key={name} className="bd-preview__glyph-item">
            <Glyph name={name} size="md" />
            <span className="bd-mono">{name}</span>
          </li>
        ))}
      </ul>

      <SectionHeading title="Кнопки" />
      <div className="bd-preview__row">
        <Button variant="primary">Основная</Button>
        <Button variant="secondary">Вторичная</Button>
        <Button variant="ghost">Призрачная</Button>
        <Button variant="danger">Опасная</Button>
        <Button variant="secondary" loading>
          Загрузка
        </Button>
        <Kbd keys={['⌘', 'K']} />
      </div>

      <SectionHeading title="Метки статусов" />
      <div className="bd-preview__row" data-testid="status-labels">
        <StatusLabel tone="neutral" label="Черновик" />
        <StatusLabel tone="accent" label="В очереди" />
        <StatusLabel tone="running" label="Запущено" />
        <StatusLabel tone="success" label="Готово" />
        <StatusLabel tone="warning" label="Ждёт ответа" />
        <StatusLabel tone="danger" label="Отказ" />
        <Badge variant="accent">роль</Badge>
      </div>
      <div className="bd-preview__row" data-testid="status-glyphs">
        <StatusGlyph status="new" label="Новая" />
        <StatusGlyph status="queued" label="В очереди" />
        <StatusGlyph status="running" label="В работе" />
        <StatusGlyph status="waiting_human" label="Ждёт человека" />
        <StatusGlyph status="blocked" label="Заблокирована" />
        <StatusGlyph status="failed" label="Ошибка" />
        <StatusGlyph status="done" label="Готова" />
        <StatusGlyph status="cancelled" label="Отменена" />
      </div>
      <PixelProgress
        cells={['done', 'done', 'active', 'waiting', 'failed', 'pending']}
        label="Прогресс шагов"
      />

      <SectionHeading title="Поля" />
      <Card title="Задача">
        <div className="bd-stack">
          <TextField
            id="preview-title"
            label="Название"
            value={title}
            onChange={setTitle}
            hint="Подсказка под полем"
          />
          <SelectField
            id="preview-mode"
            label="Режим тулза"
            value={modeValue}
            onChange={setModeValue}
            options={[
              { value: 'allowed', label: 'Разрешён' },
              { value: 'approval_required', label: 'Требует подтверждения' },
              { value: 'disabled', label: 'Отключён' },
            ]}
          />
          <CheckboxField
            id="preview-check"
            label="Запрашивать подтверждение на запись"
            checked={checked}
            onChange={setChecked}
          />
        </div>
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
          { id: 'step-1', title: 'Собрать требования', description: 'Аналитик', meta: '2,4 с' },
          { id: 'step-2', title: 'Внести изменения', description: 'Разработчик', meta: '14,1 с' },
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

      <SectionHeading title="Оверлеи и граница ошибок" />
      <div className="bd-preview__row">
        <Button
          variant="secondary"
          data-testid="preview-dialog-open"
          onClick={() => setDialogOpen(true)}
        >
          Открыть диалог
        </Button>
        <Popover
          label="Меню действий"
          trigger="Поповер"
          triggerClassName="bd-button bd-button--secondary"
        >
          {(close) => (
            <div className="bd-menu" role="menu">
              <button type="button" className="bd-menu__item" role="menuitem" onClick={close}>
                Пункт меню
              </button>
            </div>
          )}
        </Popover>
        <Button
          variant="secondary"
          data-testid="preview-toast-trigger"
          onClick={() => toast.show({ title: 'Настройки сохранены', tone: 'success' })}
        >
          Показать тост
        </Button>
        <Button
          variant="danger"
          data-testid="preview-crash-trigger"
          onClick={() => setBroken(true)}
        >
          Сломать панель
        </Button>
      </div>
      <PanelErrorBoundary
        label="Тестовая панель"
        resetKey={broken ? 'broken' : 'ok'}
        onRetry={() => setBroken(false)}
      >
        <BrokenPanel broken={broken} />
      </PanelErrorBoundary>
      <Dialog
        open={dialogOpen}
        onClose={() => setDialogOpen(false)}
        title="Подтверждение действия"
        description="Диалог удерживает фокус и закрывается клавишей Escape."
        testId="preview-dialog"
        footer={
          <Button variant="primary" size="sm" onClick={() => setDialogOpen(false)}>
            Понятно
          </Button>
        }
      />

      <SectionHeading title="Пустое состояние" />
      <EmptyState
        glyph="artifact"
        title="Артефактов нет"
        description="Спека и diff появятся после того, как агент закончит шаг."
        action={<Button variant="secondary">Обновить</Button>}
      />

      <SectionHeading title="Уведомления и ошибка" />
      <div className="bd-stack bd-stack--tight">
        <Alert variant="info" title="Информация">
          Поток событий подключён к проекту.
        </Alert>
        <Alert variant="success" title="Шаг завершён">
          Пул-реквест готов к проверке.
        </Alert>
        <Alert variant="warning" title="Требуется решение">
          Агент ждёт подтверждения запуска команды.
        </Alert>
        <Alert variant="error" title="Шаг не выполнен">
          Попытка завершилась ошибкой. Детали — в журнале прогона.
        </Alert>
        <ErrorState title="Не удалось загрузить данные" code="ERR · 503" onRetry={() => undefined}>
          Сервер временно недоступен. Попробуйте повторить запрос.
        </ErrorState>
      </div>
    </main>
  );
}
