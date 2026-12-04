import { useState } from 'react';
import { errorMessage } from '../../api/client';
import type { Member, Role } from '../../api/types';
import { formatDateTime } from '../../app/format';
import { canAssignOwner, canManageMembers } from '../../app/permissions';
import { useResource } from '../../app/use-resource';
import { useWorkspaceId } from '../../app/use-workspace-id';
import { useWorkspaceRole } from '../../app/use-workspace-role';
import { Alert, Badge, Button, Card, SelectField, Table } from '../../design/components';
import { changeMemberRole, fetchMembers, removeMember } from './api';

const BASE_ROLE_OPTIONS = [
  { value: 'viewer', label: 'viewer — только чтение' },
  { value: 'member', label: 'member — работа с задачами' },
  { value: 'admin', label: 'admin — управление участниками и проектами' },
];

const OWNER_ROLE_OPTION = { value: 'owner', label: 'owner — владелец workspace' };

/** Участники workspace: смена роли и исключение по правам owner и admin. */
export function MembersPage() {
  const workspaceId = useWorkspaceId();
  const role = useWorkspaceRole(workspaceId);
  const canManage = canManageMembers(role);
  const mayAssignOwner = canAssignOwner(role);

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

  return (
    <div className="page">
      <header className="page__header">
        <div className="page__title-row">
          <h1>Участники</h1>
          {role ? <Badge variant="accent">{role}</Badge> : null}
        </div>
        <p className="page__subtitle">
          Роль участника определяет права в workspace. Назначить owner может только owner.
        </p>
      </header>

      {actionError ? (
        <Alert variant="error" title="Действие не выполнено" role="alert">
          {actionError}
        </Alert>
      ) : null}

      {resource.error ? (
        <Alert variant="error" title="Не удалось загрузить участников" role="alert">
          {resource.error}
        </Alert>
      ) : null}

      <Table
        headers={['Участник', 'Роль', 'В workspace с', 'Действия']}
        empty="Участников пока нет"
      >
        {members.map((member) => {
          const isOwnerRow = member.role === 'owner';
          const editable = canManage && (mayAssignOwner || !isOwnerRow);
          return (
            <tr key={member.user_id} data-testid="member-row">
              <td>{member.username}</td>
              <td>
                {editingUserId === member.user_id ? (
                  <SelectField
                    id={`member-role-${member.user_id}`}
                    label="Роль"
                    value={draftRole}
                    onChange={(value) => setDraftRole(value as Role)}
                    options={roleOptions}
                  />
                ) : (
                  <Badge variant={isOwnerRow ? 'accent' : 'neutral'}>{member.role}</Badge>
                )}
              </td>
              <td className="bd-mono">{formatDateTime(member.joined_at)}</td>
              <td>
                <div className="bd-table__actions">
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
                        <Button variant="ghost" size="sm" onClick={() => setEditingUserId(null)}>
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
                    <span className="page__subtitle">только чтение</span>
                  )}
                </div>
              </td>
            </tr>
          );
        })}
      </Table>

      {!canManage ? (
        <Card description="Управление участниками доступно owner и admin.">
          <p className="page__subtitle">
            Недоступные действия скрыты, но проверка прав выполняется на сервере.
          </p>
        </Card>
      ) : null}
    </div>
  );
}
