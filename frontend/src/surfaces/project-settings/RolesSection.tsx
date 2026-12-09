import { useCallback, useEffect, useMemo, useState } from 'react';

import { errorMessage } from '../../api/client';
import { getRoleAssignment, listProjectRoles, setRoleAssignment } from '../../api/office';
import type { RoleAssignment, RoleCatalogItem } from '../../api/types';
import { Badge, Glyph, SectionHeading, StatusGlyph } from '../../design/components';
import { ChainEditor } from '../model-providers/ChainEditor';
import { SurfaceEmpty, SurfaceError, SurfaceForbidden, SurfaceLoading } from '../surface-state';
import { useModelOptions } from './use-model-options';

export interface RolesSectionProps {
  workspaceId: string;
  projectId: string;
  /** Право `role.read`: без него раздел не показывается. */
  canRead: boolean;
  /** Право `provider.manage`: без него назначение не сохраняется. */
  canManage: boolean;
}

const SCOPE_LABELS: Record<string, string> = {
  workspace: 'workspace',
  project: 'проект',
  role: 'роль',
};

/**
 * Раздел ролей: каталог ролей и назначение цепочки моделей (D9, D10).
 *
 * Показывается набор тулзов, доступ к MCP, разрешённые handoff и эффективная цепочка
 * моделей с областью, из которой она взята. Промпт роли и её набор тулзов не
 * редактируются: это каталог кода, а не данные проекта.
 */
export function RolesSection({ workspaceId, projectId, canRead, canManage }: RolesSectionProps) {
  const [roles, setRoles] = useState<RoleCatalogItem[] | null>(null);
  const [assignments, setAssignments] = useState<Map<string, RoleAssignment>>(new Map());
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [savingRole, setSavingRole] = useState<string | null>(null);

  const models = useModelOptions(workspaceId);
  const modelLabels = useMemo(
    () => new Map(models.options.map((option) => [option.id, option.label])),
    [models.options],
  );

  const reload = useCallback(async () => {
    if (!projectId || !canRead) {
      setLoading(false);
      return;
    }
    setLoading(true);
    try {
      const catalog = await listProjectRoles(projectId);
      const loaded = new Map<string, RoleAssignment>();
      // Своя цепочка роли читается по праву provider.manage: без него достаточно
      // каталога — в нём уже есть эффективная цепочка роли и её область.
      if (canManage) {
        await Promise.all(
          catalog.map(async (role) => {
            const assignment = await getRoleAssignment(projectId, role.role_key);
            loaded.set(role.role_key, assignment);
          }),
        );
      }
      setRoles(catalog);
      setAssignments(loaded);
      setError(null);
    } catch (cause) {
      setRoles(null);
      setError(errorMessage(cause));
    } finally {
      setLoading(false);
    }
  }, [projectId, canRead, canManage]);

  useEffect(() => {
    void reload();
  }, [reload]);

  const save = useCallback(
    async (roleKey: string, modelIds: string[]): Promise<void> => {
      setSavingRole(roleKey);
      setSaveError(null);
      try {
        const assignment = await setRoleAssignment(projectId, roleKey, modelIds);
        setAssignments((current) => {
          const next = new Map(current);
          next.set(roleKey, assignment);
          return next;
        });
        setRoles((current) =>
          current
            ? current.map((role) =>
                role.role_key === roleKey
                  ? {
                      ...role,
                      effective_model_ids: assignment.effective_model_ids,
                      effective_scope: assignment.effective_scope,
                    }
                  : role,
              )
            : current,
        );
      } catch (cause) {
        setSaveError(errorMessage(cause));
      } finally {
        setSavingRole(null);
      }
    },
    [projectId],
  );

  if (!canRead) {
    return (
      <SurfaceForbidden title="Нет доступа к разделу ролей" permission="role.read">
        Каталог ролей проекта в этой роли недоступен.
      </SurfaceForbidden>
    );
  }

  if (loading && !roles) {
    return <SurfaceLoading label="Загрузка каталога ролей…" variant="cards" />;
  }

  if (!roles) {
    return (
      <SurfaceError
        title="Каталог ролей недоступен"
        message={error}
        onRetry={() => void reload()}
      />
    );
  }

  if (roles.length === 0) {
    return (
      <SurfaceEmpty glyph="agent" title="Ролей нет">
        В проекте пока нет ролей: каталог ролей задаётся кодом.
      </SurfaceEmpty>
    );
  }

  return (
    <div className="ps-stack" data-testid="settings-roles">
      <SectionHeading
        title="Каталог ролей"
        count={roles.length}
        actions={!canManage ? <Badge glyph="lock">только чтение</Badge> : undefined}
      />

      {saveError ? (
        <div data-testid="settings-roles-error">
          <SurfaceError
            title="Назначение не сохранено"
            message={saveError}
            onRetry={() => void reload()}
          />
        </div>
      ) : null}

      <ul className="ps-roles">
        {roles.map((role) => {
          const assignment = assignments.get(role.role_key) ?? null;
          const chain = assignment?.model_ids ?? [];
          const effective = assignment?.effective_model_ids ?? role.effective_model_ids;
          const scope = assignment?.effective_scope ?? role.effective_scope;

          return (
            <li key={role.role_key} className="ps-role" data-role-key={role.role_key}>
              <header className="ps-role__head">
                <div className="ps-role__title-block">
                  <div className="ps-role__identity">
                    <Glyph name="agent" size="sm" />
                    <h2 className="ps-role__name">{role.name}</h2>
                    <Badge variant="accent" className="bd-mono">
                      {role.role_key}
                    </Badge>
                  </div>
                  {role.purpose ? <p className="ps-role__purpose">{role.purpose}</p> : null}
                </div>
                <div className="ps-role__mcp" data-testid={`role-mcp-${role.role_key}`}>
                  <StatusGlyph
                    status={role.allow_mcp ? 'done' : 'cancelled'}
                    label={role.allow_mcp ? 'MCP разрешён' : 'MCP запрещён'}
                  />
                </div>
              </header>

              <dl className="ps-role__facts">
                <div className="ps-role__fact">
                  <dt>Тулзы</dt>
                  <dd data-testid={`role-tools-${role.role_key}`}>
                    {role.tool_names.length > 0 ? (
                      <span className="ps-badges">
                        {role.tool_names.map((name) => (
                          <Badge key={name} className="bd-mono">
                            {name}
                          </Badge>
                        ))}
                      </span>
                    ) : (
                      <span className="bd-muted">нет</span>
                    )}
                  </dd>
                </div>

                <div className="ps-role__fact">
                  <dt>Разрешённые handoff</dt>
                  <dd data-testid={`role-handoff-${role.role_key}`}>
                    {role.handoff_targets.length > 0 ? (
                      <span className="ps-badges">
                        {role.handoff_targets.map((target) => (
                          <Badge key={target} variant="accent" glyph="arrow">
                            {target}
                          </Badge>
                        ))}
                      </span>
                    ) : (
                      <span className="bd-muted">нет</span>
                    )}
                  </dd>
                </div>

                <div className="ps-role__fact">
                  <dt>Эффективная цепочка</dt>
                  <dd data-testid={`role-chain-${role.role_key}`}>
                    {effective.length > 0 ? (
                      <span className="ps-chain-inline">
                        <span className="bd-mono">
                          {effective.map((id) => modelLabels.get(id) ?? id).join(' → ')}
                        </span>
                        {scope ? <Badge>область: {SCOPE_LABELS[scope] ?? scope}</Badge> : null}
                      </span>
                    ) : (
                      <span className="bd-muted">не задана</span>
                    )}
                  </dd>
                </div>
              </dl>

              {assignment ? (
                <div className="ps-role__editor">
                  <ChainEditor
                    heading="Цепочка моделей роли"
                    idPrefix={`role-${role.role_key}`}
                    description="Порядок моделей определяет fallback роли в проекте."
                    options={models.options}
                    chain={chain}
                    effective={effective}
                    canManage={canManage}
                    saving={savingRole === role.role_key}
                    error={null}
                    onSave={(modelIds) => save(role.role_key, modelIds)}
                  />
                </div>
              ) : !canManage ? (
                <div className="ps-role__readonly">
                  <Badge glyph="lock">только чтение</Badge>
                  <span>Изменять назначение моделей могут owner и admin.</span>
                </div>
              ) : null}
            </li>
          );
        })}
      </ul>
    </div>
  );
}
