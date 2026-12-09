import { useState } from 'react';
import type { FormEvent } from 'react';

import { errorMessage } from '../../api/client';
import type { InviteStatus, IssuedInvite, Role } from '../../api/types';
import { INVITE_STATUS_LABELS } from '../../api/types';
import { formatDateTime, plural } from '../../app/format';
import { canAssignOwner, canManageMembers } from '../../app/permissions';
import { useSession } from '../../app/session/session-context';
import { useResource } from '../../app/use-resource';
import { useWorkspaceId } from '../../app/use-workspace-id';
import { useWorkspaceRole } from '../../app/use-workspace-role';
import {
  Alert,
  Badge,
  Button,
  Card,
  CopyButton,
  EmptyState,
  ErrorState,
  Glyph,
  SectionHeading,
  SelectField,
  Skeleton,
  SurfaceHeader,
  Table,
} from '../../design/components';
import type { BadgeVariant } from '../../design/components';
import type { GlyphName } from '../../design/glyphs';
import { fetchInvites, issueInvite, revokeInvite } from './api';

const BASE_ROLE_OPTIONS = [
  { value: 'viewer', label: 'viewer — только чтение' },
  { value: 'member', label: 'member — работа с задачами' },
  { value: 'admin', label: 'admin — управление участниками и проектами' },
];

const OWNER_ROLE_OPTION = { value: 'owner', label: 'owner — владелец workspace' };

const STATUS_VARIANTS: Record<InviteStatus, BadgeVariant> = {
  pending: 'success',
  used: 'neutral',
  revoked: 'danger',
  expired: 'neutral',
};

const STATUS_GLYPHS: Record<InviteStatus, GlyphName> = {
  pending: 'clock',
  used: 'done',
  revoked: 'close',
  expired: 'cancelled',
};

/** Приглашения workspace: выпуск со ссылкой один раз, список и отзыв. */
export function InvitesPage() {
  const workspaceId = useWorkspaceId();
  const { workspaces } = useSession();
  const role = useWorkspaceRole(workspaceId);
  const canManage = canManageMembers(role);
  const mayAssignOwner = canAssignOwner(role);
  const workspaceName = workspaces.find((item) => item.workspace_id === workspaceId)?.name ?? null;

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
  const activeCount = invites.filter((item) => item.status === 'pending').length;
  const firstLoad = resource.loading && resource.data === null && !resource.error;
  const inviteUrl = issued ? `${window.location.origin}${issued.invite_path}` : null;

  return (
    <div className="page">
      <SurfaceHeader
        eyebrow={
          <>
            <Glyph name="invite" size="sm" />
            <span>Workspace</span>
            {workspaceName ? (
              <span className="bd-surface-header__context">{workspaceName}</span>
            ) : null}
          </>
        }
        title="Приглашения"
        badges={role ? <Badge variant="accent">{role}</Badge> : null}
        meta={
          resource.data ? (
            <>
              <span className="bd-num">
                {plural(invites.length, 'приглашение', 'приглашения', 'приглашений')}
              </span>
              {activeCount > 0 ? <span className="bd-num">{activeCount} активно</span> : null}
              <span>Действует 72 часа и используется один раз.</span>
            </>
          ) : (
            'Приглашение действует 72 часа и используется один раз. Ссылка показывается один раз.'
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

      {canManage ? (
        <Card className="ws-form-card">
          <div className="ws-form-card__head">
            <h2 className="ws-form-card__title">Выпустить приглашение</h2>
            <span className="ws-form-card__hint">
              Ссылка показывается один раз сразу после выпуска.
            </span>
          </div>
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
        <ErrorState title="Не удалось загрузить приглашения" onRetry={() => void resource.reload()}>
          {resource.error}
        </ErrorState>
      ) : null}

      {firstLoad ? <Skeleton variant="rows" count={4} label="Загрузка приглашений…" /> : null}

      {!resource.loading && !resource.error && invites.length === 0 ? (
        <EmptyState
          glyph="invite"
          title="Приглашений пока нет"
          description="Выпустите одноразовую ссылку выше, чтобы пригласить участника в workspace."
        />
      ) : null}

      {invites.length > 0 ? (
        <section className="bd-section ws-table-end">
          <SectionHeading title="Журнал приглашений" count={invites.length} />
          <Table headers={['Роль', 'Статус', 'Создано', 'Истекает', 'Действия']}>
            {invites.map((invite) => (
              <tr key={invite.id} data-testid="invite-row">
                <td>
                  <Badge variant="accent">{invite.role}</Badge>
                </td>
                <td>
                  <Badge
                    variant={STATUS_VARIANTS[invite.status] ?? 'neutral'}
                    glyph={STATUS_GLYPHS[invite.status]}
                  >
                    {INVITE_STATUS_LABELS[invite.status] ?? invite.status}
                  </Badge>
                </td>
                <td className="bd-mono bd-num ws-table-nowrap">
                  {formatDateTime(invite.created_at)}
                </td>
                <td className="bd-mono bd-num ws-table-nowrap">
                  {formatDateTime(invite.expires_at)}
                </td>
                <td>
                  <div className="bd-table__actions ws-table-actions-end">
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
                      <span className="ws-readonly-note">—</span>
                    )}
                  </div>
                </td>
              </tr>
            ))}
          </Table>
        </section>
      ) : null}
    </div>
  );
}
