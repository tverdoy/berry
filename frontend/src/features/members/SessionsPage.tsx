import { useState } from 'react';
import { errorMessage } from '../../api/client';
import { formatDateTime } from '../../app/format';
import { canManageSessions } from '../../app/permissions';
import { useResource } from '../../app/use-resource';
import { useWorkspaceId } from '../../app/use-workspace-id';
import { useWorkspaceRole } from '../../app/use-workspace-role';
import { Alert, Badge, Button, Table } from '../../design/components';
import { fetchMemberSessions, revokeMemberSession } from './api';

/** Активные сессии участников workspace: список и отзыв по правам owner и admin. */
export function SessionsPage() {
  const workspaceId = useWorkspaceId();
  const role = useWorkspaceRole(workspaceId);
  const canManage = canManageSessions(role);

  const resource = useResource(
    () => (workspaceId ? fetchMemberSessions(workspaceId) : Promise.resolve([])),
    [workspaceId],
  );
  const [actionError, setActionError] = useState<string | null>(null);
  const [busyId, setBusyId] = useState<string | null>(null);

  const handleRevoke = async (sessionId: string) => {
    setBusyId(sessionId);
    setActionError(null);
    try {
      await revokeMemberSession(workspaceId, sessionId);
      await resource.reload();
    } catch (cause) {
      setActionError(errorMessage(cause));
    } finally {
      setBusyId(null);
    }
  };

  const sessions = resource.data ?? [];

  return (
    <div className="page">
      <header className="page__header">
        <div className="page__title-row">
          <h1>Сессии участников</h1>
          {role ? <Badge variant="accent">{role}</Badge> : null}
        </div>
        <p className="page__subtitle">
          Активные сессии участников workspace. Отзыв немедленно разрывает доступ.
        </p>
      </header>

      {actionError ? (
        <Alert variant="error" title="Действие не выполнено" role="alert">
          {actionError}
        </Alert>
      ) : null}

      {resource.error ? (
        <Alert variant="error" title="Не удалось загрузить сессии" role="alert">
          {resource.error}
        </Alert>
      ) : null}

      <Table
        headers={['Участник', 'IP', 'User agent', 'Создана', 'Активность', 'Истекает', 'Действия']}
        empty="Активных сессий нет"
      >
        {sessions.map((session) => (
          <tr key={session.id} data-testid="session-row">
            <td>{session.username}</td>
            <td className="bd-mono">{session.ip_address ?? '—'}</td>
            <td className="bd-mono">{session.user_agent ?? '—'}</td>
            <td className="bd-mono">{formatDateTime(session.created_at)}</td>
            <td className="bd-mono">{formatDateTime(session.last_seen_at)}</td>
            <td className="bd-mono">{formatDateTime(session.expires_at)}</td>
            <td>
              <div className="bd-table__actions">
                {canManage ? (
                  <Button
                    variant="danger"
                    size="sm"
                    loading={busyId === session.id}
                    onClick={() => void handleRevoke(session.id)}
                  >
                    Отозвать
                  </Button>
                ) : (
                  <span className="page__subtitle">только чтение</span>
                )}
              </div>
            </td>
          </tr>
        ))}
      </Table>
    </div>
  );
}
