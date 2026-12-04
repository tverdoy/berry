import { useState } from 'react';
import type { FormEvent } from 'react';
import { errorMessage } from '../../api/client';
import type { IssuedInvite, Role } from '../../api/types';
import { INVITE_STATUS_LABELS } from '../../api/types';
import { formatDateTime } from '../../app/format';
import { canAssignOwner, canManageMembers } from '../../app/permissions';
import { useResource } from '../../app/use-resource';
import { useWorkspaceId } from '../../app/use-workspace-id';
import { useWorkspaceRole } from '../../app/use-workspace-role';
import {
  Alert,
  Badge,
  Button,
  Card,
  CopyButton,
  SelectField,
  Table,
} from '../../design/components';
import { fetchInvites, issueInvite, revokeInvite } from './api';

const BASE_ROLE_OPTIONS = [
  { value: 'viewer', label: 'viewer — только чтение' },
  { value: 'member', label: 'member — работа с задачами' },
  { value: 'admin', label: 'admin — управление участниками и проектами' },
];

const OWNER_ROLE_OPTION = { value: 'owner', label: 'owner — владелец workspace' };

const STATUS_VARIANTS: Record<string, 'success' | 'warning' | 'danger' | 'neutral'> = {
  pending: 'success',
  used: 'neutral',
  revoked: 'danger',
  expired: 'warning',
};

/** Приглашения workspace: выпуск со ссылкой один раз, список и отзыв. */
export function InvitesPage() {
  const workspaceId = useWorkspaceId();
  const role = useWorkspaceRole(workspaceId);
  const canManage = canManageMembers(role);
  const mayAssignOwner = canAssignOwner(role);

  const resource = useResource(
    () => (workspaceId ? fetchInvites(workspaceId) : Promise.resolve([])),
    [workspaceId],
  );
  const [inviteRole, setInviteRole] = useState<Role>('member');
  const [issued, setIssued] = useState<IssuedInvite | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [issuing, setIssuing] = useState(false);
  const [busyId, setBusyId] = useState<string | null>(null);

  const roleOptions = mayAssignOwner
    ? [...BASE_ROLE_OPTIONS, OWNER_ROLE_OPTION]
    : BASE_ROLE_OPTIONS;

  const handleIssue = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setIssuing(true);
    setActionError(null);
    try {
      const invite = await issueInvite(workspaceId, inviteRole);
      setIssued(invite);
      await resource.reload();
    } catch (cause) {
      setActionError(errorMessage(cause));
    } finally {
      setIssuing(false);
    }
  };

  const handleRevoke = async (inviteId: string) => {
    setBusyId(inviteId);
    setActionError(null);
    try {
      await revokeInvite(workspaceId, inviteId);
      await resource.reload();
    } catch (cause) {
      setActionError(errorMessage(cause));
    } finally {
      setBusyId(null);
    }
  };

  const invites = resource.data ?? [];
  const inviteUrl = issued ? `${window.location.origin}${issued.invite_path}` : null;

  return (
    <div className="page">
      <header className="page__header">
        <div className="page__title-row">
          <h1>Приглашения</h1>
          {role ? <Badge variant="accent">{role}</Badge> : null}
        </div>
        <p className="page__subtitle">
          Приглашение действует 72 часа и используется один раз. Ссылка показывается один раз.
        </p>
      </header>

      {actionError ? (
        <Alert variant="error" title="Действие не выполнено" role="alert">
          {actionError}
        </Alert>
      ) : null}

      {canManage ? (
        <Card title="Выпустить приглашение">
          <form className="inline-form" onSubmit={(event) => void handleIssue(event)} noValidate>
            <SelectField
              id="invite-role"
              label="Роль по приглашению"
              value={inviteRole}
              onChange={(value) => setInviteRole(value as Role)}
              options={roleOptions}
            />
            <Button type="submit" variant="primary" loading={issuing}>
              Выпустить приглашение
            </Button>
          </form>
        </Card>
      ) : null}

      {issued && inviteUrl ? (
        <Alert variant="success" title="Ссылка приглашения выпущена">
          <p>Ссылка показывается один раз: сохраните её сейчас.</p>
          <div className="secret-value">
            <input
              className="bd-field__control bd-mono"
              data-testid="invite-link"
              readOnly
              value={inviteUrl}
              aria-label="Ссылка приглашения"
            />
            <CopyButton value={inviteUrl} />
          </div>
        </Alert>
      ) : null}

      {resource.error ? (
        <Alert variant="error" title="Не удалось загрузить приглашения" role="alert">
          {resource.error}
        </Alert>
      ) : null}

      <Table
        headers={['Роль', 'Статус', 'Создано', 'Истекает', 'Действия']}
        empty="Приглашений пока нет"
      >
        {invites.map((invite) => (
          <tr key={invite.id} data-testid="invite-row">
            <td>
              <Badge variant="accent">{invite.role}</Badge>
            </td>
            <td>
              <Badge variant={STATUS_VARIANTS[invite.status] ?? 'neutral'}>
                {INVITE_STATUS_LABELS[invite.status] ?? invite.status}
              </Badge>
            </td>
            <td className="bd-mono">{formatDateTime(invite.created_at)}</td>
            <td className="bd-mono">{formatDateTime(invite.expires_at)}</td>
            <td>
              <div className="bd-table__actions">
                {canManage && invite.status === 'pending' ? (
                  <Button
                    variant="danger"
                    size="sm"
                    loading={busyId === invite.id}
                    onClick={() => void handleRevoke(invite.id)}
                  >
                    Отозвать
                  </Button>
                ) : (
                  <span className="page__subtitle">—</span>
                )}
              </div>
            </td>
          </tr>
        ))}
      </Table>
    </div>
  );
}
