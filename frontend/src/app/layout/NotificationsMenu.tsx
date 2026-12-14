import { useEffect, useRef, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useNavigate } from 'react-router-dom';

import { ApiError, errorMessage } from '../../api/client';
import {
  fetchImprovementSubject,
  fetchUnreadCount,
  getTaskCard,
  listNotifications,
  markAllNotificationsRead,
  markNotificationRead,
} from '../../api/office';
import { NOTIFICATION_KIND_LABELS } from '../../api/types';
import type { Notification, NotificationList, Role, UnreadCount } from '../../api/types';
import { Badge, Button, Glyph, LiquidGlass } from '../../design/components';
import { notificationPath } from '../../domain/navigation';
import { formatDateTime, formatRelative } from '../format';
import { canReadNotifications, canWriteNotifications } from '../permissions';
import './notifications.css';

export interface NotificationsMenuProps {
  /** Роль участника: по ней решается видимость уведомлений и отметка прочитанным. */
  role: Role | null;
}

/**
 * Уведомления в боковой панели: счётчик непрочитанных, список и переход к поверхности.
 *
 * Обновление выполняется без 30-секундного поллинга: кэш React Query инвалидируется
 * единым потоком `WorkspaceStreamProvider` при получении `notification.created` и при
 * переподключении (`reconcile on open`).
 */
export function NotificationsMenu({ role }: NotificationsMenuProps) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const canRead = canReadNotifications(role);
  const canWrite = canWriteNotifications(role);

  const [open, setOpen] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [markingAll, setMarkingAll] = useState(false);
  const rootRef = useRef<HTMLDivElement | null>(null);

  const unreadQuery = useQuery<UnreadCount>({
    queryKey: ['notifications', 'unread-count'],
    queryFn: fetchUnreadCount,
    enabled: canRead,
  });

  const listQuery = useQuery<NotificationList>({
    queryKey: ['notifications', 'list'],
    queryFn: () => listNotifications(),
    enabled: canRead && open,
  });

  const unreadCount = unreadQuery.data?.unread_count ?? null;
  const items: Notification[] = listQuery.data
    ? [...listQuery.data.notifications].sort(
        (left, right) => Date.parse(right.created_at) - Date.parse(left.created_at),
      )
    : [];
  const loading = listQuery.isLoading;
  const error =
    actionError ??
    (listQuery.error
      ? errorMessage(listQuery.error)
      : unreadQuery.error
        ? errorMessage(unreadQuery.error)
        : null);

  // Клик вне панели и клавиша Escape закрывают список с возвратом фокуса на триггер.
  useEffect(() => {
    if (!open) return;
    const handlePointerDown = (event: MouseEvent) => {
      const node = rootRef.current;
      if (node && event.target instanceof Node && !node.contains(event.target)) {
        setOpen(false);
      }
    };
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
      setActionError(null);
      void queryClient.invalidateQueries({ queryKey: ['notifications', 'list'] });
    }
  };

  /** Отметка одного уведомления прочитанным: обновляем кэш React Query. */
  const handleMarkRead = async (notification: Notification): Promise<boolean> => {
    if (!canWrite || notification.read_at) return true;
    setBusyId(notification.id);
    try {
      const updated = await markNotificationRead(notification.id);
      queryClient.setQueryData<NotificationList>(['notifications', 'list'], (current) =>
        current
          ? {
              ...current,
              notifications: current.notifications.map((item) =>
                item.id === updated.id ? updated : item,
              ),
            }
          : current,
      );
      queryClient.setQueryData<UnreadCount>(['notifications', 'unread-count'], (current) =>
        current ? { unread_count: Math.max(0, current.unread_count - 1) } : current,
      );
      setActionError(null);
      return true;
    } catch (cause) {
      setActionError(errorMessage(cause));
      return false;
    } finally {
      setBusyId(null);
    }
  };

  /** Массовая отметка прочитанными. */
  const handleMarkAll = async () => {
    setMarkingAll(true);
    try {
      const result = await markAllNotificationsRead();
      const readAt = new Date().toISOString();
      queryClient.setQueryData<UnreadCount>(['notifications', 'unread-count'], (current) =>
        current ? { unread_count: Math.max(0, current.unread_count - result.marked) } : current,
      );
      queryClient.setQueryData<NotificationList>(['notifications', 'list'], (current) =>
        current
          ? {
              ...current,
              notifications: current.notifications.map((item) =>
                item.read_at ? item : { ...item, read_at: readAt },
              ),
            }
          : current,
      );
      setActionError(null);
    } catch (cause) {
      setActionError(errorMessage(cause));
    } finally {
      setMarkingAll(false);
    }
  };

  /** Переход к поверхности уведомления: карточка предложения или задачи. */
  const handleOpenTarget = async (notification: Notification) => {
    if (notification.kind === 'imp_proposed') {
      if (!notification.imp_id) {
        setActionError('Уведомление не связано с предложением.');
        return;
      }
      setBusyId(notification.id);
      try {
        const subject = await fetchImprovementSubject(notification.imp_id);
        setOpen(false);
        navigate(notificationPath(notification, subject));
      } catch (cause) {
        setActionError(targetUnavailableMessage(cause));
      } finally {
        setBusyId(null);
      }
      return;
    }

    if (!notification.task_id) {
      setActionError('Уведомление не связано с задачей.');
      return;
    }
    setBusyId(notification.id);
    try {
      const card = await getTaskCard(notification.task_id);
      setOpen(false);
      navigate(notificationPath(notification, card.task));
    } catch (cause) {
      setActionError(targetUnavailableMessage(cause));
    } finally {
      setBusyId(null);
    }
  };

  const handleSelect = async (notification: Notification) => {
    setActionError(null);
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
        <LiquidGlass
          preset="popover"
          zIndex={40}
          className="notifications__panel"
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
        </LiquidGlass>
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
