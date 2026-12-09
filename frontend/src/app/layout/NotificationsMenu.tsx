import { useCallback, useEffect, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';

import { ApiError, errorMessage } from '../../api/client';
import {
  fetchUnreadCount,
  getTaskCard,
  listNotifications,
  markAllNotificationsRead,
  markNotificationRead,
} from '../../api/office';
import { NOTIFICATION_KIND_LABELS } from '../../api/types';
import type { Notification, Role } from '../../api/types';
import { formatDateTime, formatRelative } from '../format';
import { canReadNotifications, canWriteNotifications } from '../permissions';
import { Badge, Button, Glyph } from '../../design/components';
import { getImprovement } from '../../surfaces/improvements/api';
import { notificationPath } from '../../surfaces/improvements/improvements-model';
import './notifications.css';

/** Интервал опроса счётчика непрочитанных уведомлений (D10). */
const POLL_INTERVAL_MS = 30_000;

export interface NotificationsMenuProps {
  /** Роль участника: по ней решается видимость уведомлений и отметка прочитанным. */
  role: Role | null;
}

/**
 * Уведомления в шапке: счётчик непрочитанных, список и переход к задаче (D10).
 *
 * Счётчик обновляется опросом API раз в 30 секунд: запросы не накапливаются, пока
 * предыдущий не завершён, а таймер снимается при размонтировании. Список
 * открывается по кнопке шапки и содержит свои уведомления от новых к старым.
 *
 * Уведомление хранит только идентификатор задачи, поэтому перед переходом
 * загружается карточка задачи: из неё берутся workspace и проект. Если карточка
 * недоступна, показывается понятное сообщение, а не падение.
 *
 * Отметка прочитанным событий не публикует: состояние обновляется из ответа API.
 */
export function NotificationsMenu({ role }: NotificationsMenuProps) {
  const navigate = useNavigate();
  const canRead = canReadNotifications(role);
  const canWrite = canWriteNotifications(role);

  const [open, setOpen] = useState(false);
  const [unreadCount, setUnreadCount] = useState<number | null>(null);
  const [items, setItems] = useState<Notification[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [markingAll, setMarkingAll] = useState(false);
  const rootRef = useRef<HTMLDivElement | null>(null);

  // Опрос счётчика: запросы не накапливаются, состояние не меняется после размонтирования.
  useEffect(() => {
    if (!canRead) return;
    let disposed = false;
    let inFlight = false;

    const poll = async () => {
      if (inFlight) return;
      inFlight = true;
      try {
        const result = await fetchUnreadCount();
        if (!disposed) setUnreadCount(result.unread_count);
      } catch (cause) {
        if (!disposed) setError(errorMessage(cause));
      } finally {
        inFlight = false;
      }
    };

    void poll();
    const timer = window.setInterval(() => {
      void poll();
    }, POLL_INTERVAL_MS);

    return () => {
      disposed = true;
      window.clearInterval(timer);
    };
  }, [canRead]);

  const loadList = useCallback(async () => {
    setLoading(true);
    try {
      const result = await listNotifications();
      // Список приходит от новых к старым; порядок уточняется на клиенте.
      setItems(
        [...result.notifications].sort(
          (left, right) => Date.parse(right.created_at) - Date.parse(left.created_at),
        ),
      );
      setError(null);
    } catch (cause) {
      setError(errorMessage(cause));
    } finally {
      setLoading(false);
    }
  }, []);

  // Клик вне списка закрывает его.
  useEffect(() => {
    if (!open) return;
    const handlePointerDown = (event: MouseEvent) => {
      const node = rootRef.current;
      if (node && event.target instanceof Node && !node.contains(event.target)) {
        setOpen(false);
      }
    };
    // Escape закрывает список и возвращает фокус на кнопку (спека `design-language`).
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return;
      event.stopPropagation();
      setOpen(false);
      rootRef.current?.querySelector<HTMLElement>('[data-testid="notifications-trigger"]')?.focus();
    };
    document.addEventListener('mousedown', handlePointerDown);
    document.addEventListener('keydown', handleKeyDown, true);
    return () => {
      document.removeEventListener('mousedown', handlePointerDown);
      document.removeEventListener('keydown', handleKeyDown, true);
    };
  }, [open]);

  const handleToggle = () => {
    const next = !open;
    setOpen(next);
    if (next) {
      void loadList();
    }
  };

  /**
   * Отметка одного уведомления прочитанным: счётчик и список обновляются.
   * Возвращает false, если отметка не удалась: ошибка показана, переход не выполняется.
   */
  const handleMarkRead = async (notification: Notification): Promise<boolean> => {
    if (!canWrite || notification.read_at) return true;
    setBusyId(notification.id);
    try {
      const updated = await markNotificationRead(notification.id);
      setItems((current) => current.map((item) => (item.id === updated.id ? updated : item)));
      setUnreadCount((count) => (count === null ? count : Math.max(0, count - 1)));
      setError(null);
      return true;
    } catch (cause) {
      setError(errorMessage(cause));
      return false;
    } finally {
      setBusyId(null);
    }
  };

  /** Массовая отметка: сервер отвечает числом отмеченных, состояние — из ответа. */
  const handleMarkAll = async () => {
    setMarkingAll(true);
    try {
      const result = await markAllNotificationsRead();
      setUnreadCount((count) => (count === null ? count : Math.max(0, count - result.marked)));
      const readAt = new Date().toISOString();
      setItems((current) =>
        current.map((item) => (item.read_at ? item : { ...item, read_at: readAt })),
      );
      setError(null);
    } catch (cause) {
      setError(errorMessage(cause));
    } finally {
      setMarkingAll(false);
    }
  };

  /**
   * Переход к поверхности уведомления: адрес собирается из самой сущности.
   *
   * Уведомление о предложении улучшения ведёт на карточку предложения, остальные —
   * на задачу. Workspace и проект берутся из карточки: в уведомлении их нет.
   */
  const handleOpenTarget = async (notification: Notification) => {
    if (notification.kind === 'imp_proposed') {
      if (!notification.imp_id) {
        setError('Уведомление не связано с предложением.');
        return;
      }
      setBusyId(notification.id);
      try {
        const card = await getImprovement(notification.imp_id);
        setOpen(false);
        navigate(notificationPath(notification, card));
      } catch (cause) {
        setError(targetUnavailableMessage(cause));
      } finally {
        setBusyId(null);
      }
      return;
    }

    if (!notification.task_id) {
      setError('Уведомление не связано с задачей.');
      return;
    }
    setBusyId(notification.id);
    try {
      const card = await getTaskCard(notification.task_id);
      const task = card.task;
      setOpen(false);
      navigate(notificationPath(notification, task));
    } catch (cause) {
      setError(targetUnavailableMessage(cause));
    } finally {
      setBusyId(null);
    }
  };

  /** Выбор уведомления: отметка прочитанным и переход к поверхности. */
  const handleSelect = async (notification: Notification) => {
    setError(null);
    const marked = await handleMarkRead(notification);
    if (!marked) return;
    await handleOpenTarget(notification);
  };

  if (!canRead) return null;

  return (
    <div className="notifications" ref={rootRef}>
      <Button
        variant="ghost"
        size="sm"
        className="notifications__trigger"
        data-testid="notifications-trigger"
        aria-expanded={open}
        aria-haspopup="true"
        title={error ?? 'Уведомления'}
        onClick={handleToggle}
      >
        <Glyph name="bell" size="sm" className="notifications__icon" />
        <span className="notifications__label">Уведомления</span>
        {unreadCount !== null && unreadCount > 0 ? (
          <span className="notifications__count" data-testid="notifications-unread-count">
            {unreadCount}
          </span>
        ) : null}
      </Button>

      {open ? (
        <div
          className="notifications__panel bd-dither-shadow"
          data-testid="notifications-panel"
          role="dialog"
          aria-label="Уведомления"
        >
          <div className="notifications__head">
            <span className="notifications__title">Уведомления</span>
            {canWrite ? (
              <Button
                variant="ghost"
                size="sm"
                data-testid="notifications-read-all"
                loading={markingAll}
                onClick={() => void handleMarkAll()}
              >
                Прочитать все
              </Button>
            ) : null}
          </div>

          {error ? (
            <p className="notifications__error" data-testid="notifications-error" role="alert">
              {error}
            </p>
          ) : null}

          {loading ? <p className="notifications__hint">Загрузка уведомлений…</p> : null}

          {!loading && items.length === 0 ? (
            <p className="notifications__hint" data-testid="notifications-empty">
              Уведомлений пока нет
            </p>
          ) : null}

          <ul className="notifications__list" data-testid="notifications-list">
            {items.map((item) => (
              <li className="notifications__item" key={item.id}>
                <button
                  type="button"
                  className="notifications__item-button"
                  data-testid="notification-item"
                  data-notification-id={item.id}
                  data-read={item.read_at ? 'true' : 'false'}
                  disabled={busyId === item.id}
                  onClick={() => void handleSelect(item)}
                >
                  <span className="notifications__item-dot" aria-hidden="true" />
                  <span className="notifications__item-kind">
                    {NOTIFICATION_KIND_LABELS[item.kind]}
                  </span>
                  <span
                    className="notifications__item-time"
                    title={formatDateTime(item.created_at)}
                  >
                    {formatRelative(item.created_at)}
                  </span>
                  <Badge variant={item.read_at ? 'neutral' : 'warning'} glyph={null}>
                    {item.read_at ? 'Прочитано' : 'Новое'}
                  </Badge>
                </button>
              </li>
            ))}
          </ul>
        </div>
      ) : null}
    </div>
  );
}

/** Сообщение о недоступной сущности уведомления: 404 и 403 — разные причины. */
function targetUnavailableMessage(cause: unknown): string {
  if (cause instanceof ApiError && (cause.status === 403 || cause.status === 404)) {
    return 'Объект уведомления недоступен: нет прав доступа или он удалён.';
  }
  return errorMessage(cause);
}
