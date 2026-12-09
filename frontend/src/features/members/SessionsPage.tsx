import { useState } from 'react';

import { errorMessage } from '../../api/client';
import type { MemberSession } from '../../api/types';
import { formatDateTime, formatRelative, plural } from '../../app/format';
import { canManageSessions } from '../../app/permissions';
import { useSession } from '../../app/session/session-context';
import { useResource } from '../../app/use-resource';
import { useWorkspaceId } from '../../app/use-workspace-id';
import { useWorkspaceRole } from '../../app/use-workspace-role';
import {
  Alert,
  Badge,
  Button,
  Dialog,
  EmptyState,
  ErrorState,
  Glyph,
  SectionHeading,
  Skeleton,
  SurfaceHeader,
  Table,
  Truncate,
} from '../../design/components';
import { fetchMemberSessions, revokeMemberSession } from './api';

/** Активные сессии участников workspace: список и отзыв по правам owner и admin. */
export function SessionsPage() {
  const workspaceId = useWorkspaceId();
  const { workspaces } = useSession();
  const role = useWorkspaceRole(workspaceId);
  const canManage = canManageSessions(role);
  const workspaceName = workspaces.find((item) => item.workspace_id === workspaceId)?.name ?? null;

  const resource = useResource(
    () => (workspaceId ? fetchMemberSessions(workspaceId) : Promise.resolve([])),
    [workspaceId],
  );
  const [actionError, setActionError] = useState<string | null>(null);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [pendingRevoke, setPendingRevoke] = useState<MemberSession | null>(null);

  const handleRevoke = async (sessionId: string) => {
    setBusyId(sessionId);
    setActionError(null);
    try {
      await revokeMemberSession(workspaceId, sessionId);
      setPendingRevoke(null);
      await resource.reload();
    } catch (cause) {
      setActionError(errorMessage(cause));
    } finally {
      setBusyId(null);
    }
  };

  const sessions = resource.data ?? [];
  const uniqueUsers = new Set(sessions.map((session) => session.user_id)).size;
  const firstLoad = resource.loading && resource.data === null && !resource.error;

  return (
    <div className="page">
      <SurfaceHeader
        eyebrow={
          <>
            <Glyph name="session" size="sm" />
            <span>Workspace</span>
            {workspaceName ? (
              <span className="bd-surface-header__context">{workspaceName}</span>
            ) : null}
          </>
        }
        title="Сессии"
        badges={role ? <Badge variant="accent">{role}</Badge> : null}
        meta={
          resource.data ? (
            <>
              <span className="bd-num">
                {plural(sessions.length, 'активная сессия', 'активные сессии', 'активных сессий')}
              </span>
              {uniqueUsers > 0 ? (
                <span className="bd-num">
                  {plural(uniqueUsers, 'участник', 'участника', 'участников')}
                </span>
              ) : null}
              <span>Отзыв немедленно разрывает доступ.</span>
            </>
          ) : (
            'Активные сессии участников workspace. Отзыв немедленно разрывает доступ.'
          )
        }
        actions={
          <Button
            variant="secondary"
            size="sm"
            loading={resource.loading && resource.data !== null}
            onClick={() => void resource.reload()}
          >
            Обновить
          </Button>
        }
      />

      {actionError ? (
        <Alert variant="error" title="Действие не выполнено" role="alert">
          {actionError}
        </Alert>
      ) : null}

      {resource.error ? (
        <ErrorState title="Не удалось загрузить сессии" onRetry={() => void resource.reload()}>
          {resource.error}
        </ErrorState>
      ) : null}

      {firstLoad ? <Skeleton variant="rows" count={5} label="Загрузка сессий…" /> : null}

      {!resource.loading && !resource.error && sessions.length === 0 ? (
        <EmptyState
          glyph="session"
          title="Активных сессий нет"
          description="Здесь появятся активные сессии участников workspace."
        />
      ) : null}

      {sessions.length > 0 ? (
        <section className="bd-section ws-table-end">
          <SectionHeading title="Активные подключения" count={sessions.length} />
          <Table
            headers={[
              'Участник',
              'IP',
              'User agent',
              'Создана',
              'Активность',
              'Истекает',
              'Действия',
            ]}
          >
            {sessions.map((session) => (
              <tr key={session.id} data-testid="session-row">
                <td className="ws-table-nowrap">
                  <div className="ws-table-session-user">
                    <span>{session.username}</span>
                    <span className="ws-table-session-id" title={session.id}>
                      #{session.id.slice(0, 8)}
                    </span>
                  </div>
                </td>
                <td className="bd-mono bd-num ws-table-nowrap">{session.ip_address ?? '—'}</td>
                <td className="ws-table-ua">
                  {session.user_agent ? (
                    <Truncate className="bd-mono">{session.user_agent}</Truncate>
                  ) : (
                    <span className="ws-readonly-note">—</span>
                  )}
                </td>
                <td
                  className="bd-mono bd-num ws-table-nowrap"
                  title={formatDateTime(session.created_at)}
                >
                  {formatRelative(session.created_at)}
                </td>
                <td
                  className="bd-mono bd-num ws-table-nowrap"
                  title={formatDateTime(session.last_seen_at)}
                >
                  {formatRelative(session.last_seen_at)}
                </td>
                <td
                  className="bd-mono bd-num ws-table-nowrap"
                  title={formatDateTime(session.expires_at)}
                >
                  {formatDateTime(session.expires_at)}
                </td>
                <td>
                  <div className="bd-table__actions ws-table-actions-end">
                    {canManage ? (
                      <Button
                        variant="danger"
                        size="sm"
                        loading={busyId === session.id}
                        onClick={() => setPendingRevoke(session)}
                      >
                        Отозвать
                      </Button>
                    ) : (
                      <span className="ws-readonly-note">только чтение</span>
                    )}
                  </div>
                </td>
              </tr>
            ))}
          </Table>
        </section>
      ) : null}

      <Dialog
        open={pendingRevoke !== null}
        onClose={() => setPendingRevoke(null)}
        title="Отозвать сессию?"
        description={
          pendingRevoke
            ? `Сессия участника ${pendingRevoke.username} (${pendingRevoke.ip_address ?? 'IP неизвестен'}) будет немедленно завершена.`
            : undefined
        }
        testId="session-revoke-dialog"
        footer={
          <>
            <Button variant="ghost" size="sm" onClick={() => setPendingRevoke(null)}>
              Отмена
            </Button>
            <Button
              variant="danger"
              size="sm"
              loading={pendingRevoke !== null && busyId === pendingRevoke.id}
              onClick={() => {
                if (pendingRevoke) {
                  void handleRevoke(pendingRevoke.id);
                }
              }}
            >
              Отозвать
            </Button>
          </>
        }
      />
    </div>
  );
}
