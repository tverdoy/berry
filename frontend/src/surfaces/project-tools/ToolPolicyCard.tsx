import { useState } from 'react';

import { errorMessage } from '../../api/client';
import type { ToolCatalogEntry, ToolMode } from '../../api/types';
import { TOOL_MODE_LABELS, TOOL_MODES } from '../../api/types';
import { Alert, Badge, Card, EmptyState, Glyph, StatusGlyph, Table } from '../../design/components';
import type { BadgeVariant } from '../../design/components';
import type { GlyphName } from '../../design/glyphs';
import { updateToolMode } from './api';

export interface ToolPolicyCardProps {
  workspaceId: string;
  projectId: string;
  /** Каталог тулзов с эффективным режимом проекта. */
  tools: ToolCatalogEntry[];
  /** Режим тулза меняют owner и admin (D13). */
  canManage: boolean;
  onChanged: () => Promise<void>;
}

/**
 * Политика тулзов проекта: режим каждого тулза.
 *
 * Тулз с обязательным подтверждением нельзя перевести в режим allowed: сервер
 * отклоняет такой запрос, поэтому и в интерфейсе вариант недоступен.
 */
export function ToolPolicyCard({
  workspaceId,
  projectId,
  tools,
  canManage,
  onChanged,
}: ToolPolicyCardProps) {
  const [busyTool, setBusyTool] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const handleChange = async (tool: ToolCatalogEntry, mode: ToolMode): Promise<void> => {
    setBusyTool(tool.name);
    setError(null);
    try {
      await updateToolMode(workspaceId, projectId, tool.name, mode);
      await onChanged();
    } catch (cause) {
      setError(errorMessage(cause));
    } finally {
      setBusyTool(null);
    }
  };

  const approvalCount = tools.filter((tool) => tool.mode === 'approval_required').length;
  const disabledCount = tools.filter((tool) => tool.mode === 'disabled').length;

  return (
    <Card
      title="Политика тулзов"
      description="Режим тулза в проекте: отключён, разрешён или требует подтверждения человека."
      actions={
        tools.length > 0 ? (
          <div className="pt-card-summary">
            <Badge>
              всего: <span className="bd-num">{tools.length}</span>
            </Badge>
            {approvalCount > 0 ? (
              <Badge variant="warning">
                с подтверждением: <span className="bd-num">{approvalCount}</span>
              </Badge>
            ) : null}
            {disabledCount > 0 ? (
              <Badge variant="neutral" glyph="cancelled">
                отключено: <span className="bd-num">{disabledCount}</span>
              </Badge>
            ) : null}
          </div>
        ) : null
      }
    >
      {error ? (
        <Alert variant="error" title="Режим не изменён" role="alert">
          {error}
        </Alert>
      ) : null}

      {tools.length === 0 ? (
        <EmptyState
          compact
          glyph="terminal"
          title="Каталог тулзов пуст"
          description="Тулзы проекта появятся здесь после загрузки каталога."
        />
      ) : (
        <Table headers={['Тулз', 'Назначение', 'По умолчанию', 'Режим в проекте']}>
          {tools.map((tool) => (
            <tr key={tool.name} data-testid="tool-policy-row" data-tool-name={tool.name}>
              <td className="pt-tool-col">
                <div className="pt-tool-cell">
                  <span className="bd-mono pt-name">{tool.name}</span>
                  <div className="pt-tool-meta">
                    <Badge variant="accent">{tool.kind}</Badge>
                    {tool.requires_sandbox ? (
                      <span className="pt-sandbox-tag" title="Исполняется в песочнице">
                        <Glyph name="terminal" size="sm" />
                        <span>песочница</span>
                      </span>
                    ) : null}
                  </div>
                </div>
              </td>
              <td className="pt-description">{tool.description}</td>
              <td className="pt-default-col">
                <StatusGlyph
                  status={toolModeStatus(tool.default_mode)}
                  label={TOOL_MODE_LABELS[tool.default_mode]}
                />
              </td>
              <td className="pt-mode-col">
                {canManage ? (
                  <div className="pt-mode-cell">
                    <div className="pt-mode-control">
                      <StatusGlyph
                        status={toolModeStatus(tool.mode)}
                        srLabel={TOOL_MODE_LABELS[tool.mode]}
                      />
                      <label className="bd-visually-hidden" htmlFor={'tool-mode-' + tool.name}>
                        Режим тулза {tool.name}
                      </label>
                      <select
                        id={'tool-mode-' + tool.name}
                        className="bd-field__control pt-mode-select"
                        value={tool.mode}
                        disabled={busyTool === tool.name}
                        onChange={(event) =>
                          void handleChange(tool, event.target.value as ToolMode)
                        }
                      >
                        {modeOptions(tool).map((option) => (
                          <option
                            key={option.value}
                            value={option.value}
                            disabled={option.disabled}
                          >
                            {option.label}
                          </option>
                        ))}
                      </select>
                    </div>
                    {tool.approval_mandatory ? (
                      <span className="pt-mandatory">
                        <Glyph name="lock" size="sm" />
                        <span>всегда требует человека</span>
                      </span>
                    ) : null}
                  </div>
                ) : (
                  <Badge variant={toolModeBadgeVariant(tool.mode)} glyph={toolModeGlyph(tool.mode)}>
                    {TOOL_MODE_LABELS[tool.mode]}
                  </Badge>
                )}
              </td>
            </tr>
          ))}
        </Table>
      )}
    </Card>
  );
}

/** Статус для StatusGlyph по режиму тулза: ожидание человека — единственный сигнальный. */
function toolModeStatus(mode: ToolMode): string {
  switch (mode) {
    case 'allowed':
      return 'done';
    case 'approval_required':
      return 'waiting';
    case 'disabled':
      return 'cancelled';
  }
}

/** Вариант бейджа режима тулза в режиме только чтения. */
function toolModeBadgeVariant(mode: ToolMode): BadgeVariant {
  switch (mode) {
    case 'allowed':
      return 'success';
    case 'approval_required':
      return 'warning';
    case 'disabled':
      return 'neutral';
  }
}

/** Глиф режима тулза в режиме только чтения. */
function toolModeGlyph(mode: ToolMode): GlyphName {
  switch (mode) {
    case 'allowed':
      return 'done';
    case 'approval_required':
      return 'waiting';
    case 'disabled':
      return 'cancelled';
  }
}

/**
 * Варианты режима тулза.
 *
 * Для тулза с обязательным подтверждением режим allowed запрещён: публикация
 * ветки и открытие pull request всегда требуют человека (D3).
 */
function modeOptions(
  tool: ToolCatalogEntry,
): { value: string; label: string; disabled?: boolean }[] {
  return TOOL_MODES.map((mode) => ({
    value: mode,
    label: TOOL_MODE_LABELS[mode],
    disabled: tool.approval_mandatory && mode === 'allowed',
  }));
}
