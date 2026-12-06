import { useState } from 'react';

import { errorMessage } from '../../api/client';
import type { ToolCatalogEntry, ToolMode } from '../../api/types';
import { TOOL_MODE_LABELS, TOOL_MODES } from '../../api/types';
import { Alert, Badge, Card, SelectField, Table } from '../../design/components';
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

  return (
    <Card
      title="Политика тулзов"
      description="Режим тулза в проекте: отключён, разрешён или требует подтверждения человека."
    >
      {error ? (
        <Alert variant="error" title="Режим не изменён" role="alert">
          {error}
        </Alert>
      ) : null}

      <Table
        headers={['Тулз', 'Вид', 'Назначение', 'По умолчанию', 'Режим в проекте']}
        empty="Каталог тулзов пуст"
      >
        {tools.map((tool) => (
          <tr key={tool.name} data-testid="tool-policy-row" data-tool-name={tool.name}>
            <td>
              <span className="bd-mono pt-name">{tool.name}</span>
            </td>
            <td>
              <Badge>{tool.kind}</Badge>
            </td>
            <td className="pt-description">{tool.description}</td>
            <td>
              <Badge>{TOOL_MODE_LABELS[tool.default_mode]}</Badge>
            </td>
            <td>
              {canManage ? (
                <SelectField
                  id={'tool-mode-' + tool.name}
                  label="Режим"
                  value={tool.mode}
                  disabled={busyTool === tool.name}
                  onChange={(value) => void handleChange(tool, value as ToolMode)}
                  options={modeOptions(tool)}
                  hint={
                    tool.approval_mandatory
                      ? 'Тулз всегда требует человека: режим «разрешён» недоступен.'
                      : undefined
                  }
                />
              ) : (
                <Badge variant={tool.mode === 'allowed' ? 'success' : 'warning'}>
                  {TOOL_MODE_LABELS[tool.mode]}
                </Badge>
              )}
            </td>
          </tr>
        ))}
      </Table>
    </Card>
  );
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
  const options = TOOL_MODES.map((mode) => ({
    value: mode,
    label: TOOL_MODE_LABELS[mode],
    disabled: tool.approval_mandatory && mode === 'allowed',
  }));
  return options;
}
