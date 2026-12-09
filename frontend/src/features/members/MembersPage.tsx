import { useState } from 'react';

import { errorMessage } from '../../api/client';
import type { Member, Role } from '../../api/types';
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
  EmptyState,
  ErrorState,
  Glyph,
  SectionHeading,
  SelectField,
  Skeleton,
  SurfaceHeader,
  Table,
  Truncate,
} from '../../design/components';
import { changeMemberRole, fetchMembers, removeMember } from './api';

const BASE_ROLE_OPTIONS = [
  { value: 'viewer', label: 'viewer — только чтение' },
  { value: 'member', label: 'member — работа с задачами' },
  { value: 'admin', label: 'admin — управление участниками и проектами' },
];

const OWNER_ROLE_OPTION = { value: 'owner', label: 'owner — владелец workspace' };

/** Монограмма участника для компактной строки таблицы. */
function memberInitial(username: string): string {
  const trimmed = username.trim();
  return trimmed ? trimmed.charAt(0).toUpperCase() : '?';
}

/** Участники workspace: смена роли и исключение по правам owner и admin. */
export function MembersPage() {
  const workspaceId = useWorkspaceId();
  const { workspaces } = useSession();
  const role = useWorkspaceRole(workspaceId);
  const canManage = canManageMembers(role);
  const mayAssignOwner = canAssignOwner(role);
  const workspaceName = workspaces.find((item) => item.workspace_id === workspaceId)?.name ?? null;

  const resource = useResource(
    () => (workspaceId ? fetchMembers(workspaceId) : Promise.resolve([])),
    [workspaceId],
  );
  const [actionError, setActionError] = useState<string | null>(null);
  const [editingUserId, setEditingUserId] = useState<string | null>(null);
  const [draftRole, setDraftRole] = useState<Role>('viewer');
  const [busyUserId, setBusyUserId] = useState<string | null>(null);
  const [confirmRemoveId, setConfirmRemoveId] = useState<string | null>(null);

  const roleOptions = mayAssignOwner
    ? [...BASE_ROLE_OPTIONS, OWNER_ROLE_OPTION]
    : BASE_ROLE_OPTIONS;

  const handleRoleChange = async (member: Member) => {
    setBusyUserId(member.user_id);
    setActionError(null);
    try {
      await changeMemberRole(workspaceId, member.user_id, draftRole);
      setEditingUserId(null);
      await resource.reload();
    } catch (cause) {
      setActionError(errorMessage(cause));
    } finally {
      setBusyUserId(null);
    }
  };

  const handleRemove = async (member: Member) => {
    setBusyUserId(member.user_id);
    setActionError(null);
    try {
      await removeMember(workspaceId, member.user_id);
      setConfirmRemoveId(null);
      await resource.reload();
    } catch (cause) {
      setActionError(errorMessage(cause));
    } finally {
      setBusyUserId(null);
    }
  };

  const members = resource.data ?? [];
  const adminsCount = members.filter(
    (item) => item.role === 'owner' || item.role === 'admin',
  ).length;
  const firstLoad = resource.loading && resource.data === null && !resource.error;

  return (
    <div className="page">
      <SurfaceHeader
        eyebrow={
          <>
            <Glyph name="members" size="sm" />
            <span>Workspace</span>
            {workspaceName ? (
              <span className="bd-surface-header__context">{workspaceName}</span>
            ) : null}
          </>
        }
        title="Участники"
        badges={role ? <Badge variant="accent">{role}</Badge> : null}
        meta={
          resource.data ? (
            <>
              <span className="bd-num">
                {plural(members.length, 'участник', 'участника', 'участников')}
              </span>
              <span className="bd-num">
                {plural(adminsCount, 'управляющий', 'управляющих', 'управляющих')}
              </span>
              <span>Назначить owner может только owner.</span>
            </>
          ) : (
            'Роль участника определяет права в workspace. Назначить owner может только owner.'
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
        <ErrorState title="Не удалось загрузить участников" onRetry={() => void resource.reload()}>
          {resource.error}
        </ErrorState>
      ) : null}

      {firstLoad ? <Skeleton variant="rows" count={5} label="Загрузка участников…" /> : null}

      {!resource.loading && !resource.error && members.length === 0 ? (
        <EmptyState
          glyph="members"
          title="Участников пока нет"
          description="Пригласите коллег через раздел приглашений workspace."
        />
      ) : null}

      {members.length > 0 ? (
        <section className="bd-section ws-table-end">
          <SectionHeading title="Состав команды" count={members.length} />
          <Table headers={['Участник', 'Роль', 'В workspace с', 'Действия']}>
            {members.map((member) => {
              const isOwnerRow = member.role === 'owner';
              const editable = canManage && (mayAssignOwner || !isOwnerRow);
              return (
                <tr key={member.user_id} data-testid="member-row">
                  <td>
                    <div className="ws-table-user">
                      <span
                        className={
                          isOwnerRow ? 'ws-table-avatar ws-table-avatar--owner' : 'ws-table-avatar'
                        }
                        aria-hidden="true"
                      >
                        {memberInitial(member.username)}
                      </span>
                      <Truncate>{member.username}</Truncate>
                    </div>
                  </td>
                  <td>
                    {editingUserId === member.user_id ? (
                      <div className="ws-role-edit">
                        <SelectField
                          id={`member-role-${member.user_id}`}
                          label="Роль"
                          value={draftRole}
                          onChange={(value) => setDraftRole(value as Role)}
                          options={roleOptions}
                        />
                      </div>
                    ) : (
                      <Badge variant={isOwnerRow ? 'accent' : 'neutral'}>{member.role}</Badge>
                    )}
                  </td>
                  <td className="bd-mono bd-num ws-table-nowrap">
                    {formatDateTime(member.joined_at)}
                  </td>
                  <td>
                    <div className="bd-table__actions ws-table-actions-end">
                      {editable ? (
                        editingUserId === member.user_id ? (
                          <>
                            <Button
                              variant="primary"
                              size="sm"
                              loading={busyUserId === member.user_id}
                              onClick={() => void handleRoleChange(member)}
                            >
                              Сохранить
                            </Button>
                            <Button
                              variant="ghost"
                              size="sm"
                              onClick={() => setEditingUserId(null)}
                            >
                              Отмена
                            </Button>
                          </>
                        ) : (
                          <>
                            <Button
                              variant="ghost"
                              size="sm"
                              onClick={() => {
                                setEditingUserId(member.user_id);
                                setDraftRole(member.role);
                                setConfirmRemoveId(null);
                              }}
                            >
                              Изменить роль
                            </Button>
                            {confirmRemoveId === member.user_id ? (
                              <>
                                <Button
                                  variant="danger"
                                  size="sm"
                                  loading={busyUserId === member.user_id}
                                  onClick={() => void handleRemove(member)}
                                >
                                  Точно исключить
                                </Button>
                                <Button
                                  variant="ghost"
                                  size="sm"
                                  onClick={() => setConfirmRemoveId(null)}
                                >
                                  Отмена
                                </Button>
                              </>
                            ) : (
                              <Button
                                variant="danger"
                                size="sm"
                                onClick={() => setConfirmRemoveId(member.user_id)}
                              >
                                Исключить
                              </Button>
                            )}
                          </>
                        )
                      ) : (
                        <span className="ws-readonly-note">только чтение</span>
                      )}
                    </div>
                  </td>
                </tr>
              );
            })}
          </Table>
        </section>
      ) : null}

      {!canManage ? (
        <Alert variant="info" title="Режим чтения">
          Управление участниками доступно owner и admin. Недоступные действия скрыты, проверка прав
          выполняется на сервере.
        </Alert>
      ) : null}
    </div>
  );
}
