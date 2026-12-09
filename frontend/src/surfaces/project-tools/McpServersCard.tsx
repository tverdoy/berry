import { useState } from 'react';

import { errorMessage } from '../../api/client';
import type { McpCheckResult, McpServer } from '../../api/types';
import {
  Alert,
  Badge,
  Button,
  Card,
  Dialog,
  EmptyState,
  Glyph,
  StatusGlyph,
  Table,
  Truncate,
} from '../../design/components';
import { McpServerForm } from './McpServerForm';
import { checkMcpServer, deleteMcpServer, updateMcpServer } from './api';

export interface McpServersCardProps {
  workspaceId: string;
  projectId: string;
  /** MCP-серверы проекта. */
  servers: McpServer[];
  /** Создание, изменение, удаление и проверка доступны owner и admin (D13). */
  canManage: boolean;
  /** Вариант кнопки «Добавить сервер»: secondary, когда рядом есть другое главное действие. */
  actionVariant?: 'primary' | 'secondary';
  onChanged: () => Promise<void>;
}

/**
 * Список MCP-серверов проекта: создание, изменение, удаление и проверка.
 *
 * Значения заголовков и переменных окружения сервер не возвращает: в таблице
 * видны только имена секретов.
 */
export function McpServersCard({
  workspaceId,
  projectId,
  servers,
  canManage,
  actionVariant = 'secondary',
  onChanged,
}: McpServersCardProps) {
  const [formOpen, setFormOpen] = useState(false);
  const [editing, setEditing] = useState<McpServer | null>(null);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [checkingId, setCheckingId] = useState<string | null>(null);
  const [confirmDelete, setConfirmDelete] = useState<McpServer | null>(null);
  const [checks, setChecks] = useState<Record<string, McpCheckResult>>({});
  const [error, setError] = useState<string | null>(null);

  const handleCheck = async (server: McpServer): Promise<void> => {
    setCheckingId(server.id);
    setError(null);
    try {
      const result = await checkMcpServer(workspaceId, projectId, server.id);
      setChecks((current) => ({ ...current, [server.id]: result }));
    } catch (cause) {
      setError(errorMessage(cause));
    } finally {
      setCheckingId(null);
    }
  };

  const handleToggle = async (server: McpServer): Promise<void> => {
    setBusyId(server.id);
    setError(null);
    try {
      await updateMcpServer(workspaceId, projectId, server.id, { enabled: !server.enabled });
      await onChanged();
    } catch (cause) {
      setError(errorMessage(cause));
    } finally {
      setBusyId(null);
    }
  };

  const handleDelete = async (server: McpServer): Promise<void> => {
    setBusyId(server.id);
    setError(null);
    try {
      await deleteMcpServer(workspaceId, projectId, server.id);
      setConfirmDelete(null);
      await onChanged();
    } catch (cause) {
      setError(errorMessage(cause));
    } finally {
      setBusyId(null);
    }
  };

  const closeForm = (): void => {
    setFormOpen(false);
    setEditing(null);
  };

  const showingForm = canManage && (formOpen || editing !== null);

  return (
    <Card
      title="MCP-серверы"
      description="Серверы проекта: тулзы предлагаются модели с префиксом mcp__<сервер>__<тулз>."
      actions={
        <div className="pt-card-summary">
          {servers.length > 0 ? (
            <Badge>
              серверов: <span className="bd-num">{servers.length}</span>
            </Badge>
          ) : null}
          {canManage && !showingForm ? (
            <Button
              variant={actionVariant}
              size="sm"
              onClick={() => {
                setEditing(null);
                setFormOpen(true);
              }}
            >
              <Glyph name="plus" size="sm" />
              Добавить сервер
            </Button>
          ) : null}
        </div>
      }
    >
      {error ? (
        <Alert variant="error" title="Действие не выполнено" role="alert">
          {error}
        </Alert>
      ) : null}

      {showingForm ? (
        <McpServerForm
          key={editing?.id ?? 'new-mcp-server'}
          workspaceId={workspaceId}
          projectId={projectId}
          server={editing}
          onSaved={async () => {
            closeForm();
            await onChanged();
          }}
          onCancel={closeForm}
        />
      ) : null}

      {servers.length === 0 ? (
        showingForm ? null : (
          <EmptyState
            compact
            glyph="terminal"
            title="MCP-серверов пока нет"
            description="Подключите HTTP или stdio MCP-сервер, чтобы расширить набор тулзов проекта."
          />
        )
      ) : (
        <Table
          headers={[
            'Название',
            'Транспорт',
            'Адрес или команда',
            'Секреты',
            'Статус',
            'Проверка',
            'Действия',
          ]}
        >
          {servers.map((server) => {
            const check = checks[server.id];
            const endpoint =
              server.transport === 'http'
                ? (server.url ?? '—')
                : [server.command ?? '', ...server.args].filter(Boolean).join(' ') || '—';
            const secretLabels = [
              ...server.header_names.map((name) => 'заголовок ' + name),
              ...server.env_names.map((name) => 'переменная ' + name),
            ];

            return (
              <tr key={server.id} data-testid="mcp-server-row" data-server-name={server.name}>
                <td className="pt-tool-col">
                  <span className="pt-name">{server.name}</span>
                </td>
                <td>
                  <Badge variant="accent" className="bd-mono">
                    {server.transport}
                  </Badge>
                </td>
                <td className="pt-endpoint-col">
                  <Truncate className="bd-mono pt-endpoint">{endpoint}</Truncate>
                </td>
                <td className="pt-secrets">
                  {secretLabels.length > 0 ? (
                    <span className="pt-secret-tags">
                      {secretLabels.map((item) => (
                        <span key={item} className="pt-secret-tag bd-mono">
                          <Glyph name="lock" size="sm" />
                          <span>{item}</span>
                        </span>
                      ))}
                    </span>
                  ) : (
                    '—'
                  )}
                </td>
                <td>
                  <div className="pt-status-stack">
                    <StatusGlyph
                      status={server.enabled ? 'active' : 'stopped'}
                      label={server.enabled ? 'включён' : 'выключен'}
                    />
                    {server.requires_approval ? (
                      <Badge variant="warning">с подтверждением</Badge>
                    ) : null}
                  </div>
                </td>
                <td>
                  {check ? (
                    <div className="pt-check" data-testid="mcp-check">
                      {check.ok ? (
                        <StatusGlyph status="done" label="подключение работает" />
                      ) : (
                        <>
                          <StatusGlyph status="error" label="ошибка подключения" />
                          <span className="bd-mono pt-check__error">
                            {check.error_code ?? 'неизвестная ошибка'}
                            {check.message ? ' — ' + check.message : ''}
                          </span>
                        </>
                      )}
                      {check.tools.length > 0 ? (
                        <span className="pt-check__tools">
                          {check.tools.map((tool) => (
                            <Badge key={tool.name} className="bd-mono">
                              {tool.name}
                            </Badge>
                          ))}
                        </span>
                      ) : null}
                    </div>
                  ) : (
                    <StatusGlyph status="idle" label="не проверялся" />
                  )}
                </td>
                <td>
                  <div className="bd-table__actions">
                    {canManage ? (
                      <>
                        <Button
                          variant="secondary"
                          size="sm"
                          loading={checkingId === server.id}
                          onClick={() => void handleCheck(server)}
                        >
                          Проверить подключение
                        </Button>
                        <Button
                          variant="ghost"
                          size="sm"
                          onClick={() => {
                            setEditing(server);
                            setFormOpen(false);
                          }}
                        >
                          Изменить
                        </Button>
                        <Button
                          variant="ghost"
                          size="sm"
                          loading={busyId === server.id}
                          onClick={() => void handleToggle(server)}
                        >
                          {server.enabled ? 'Выключить' : 'Включить'}
                        </Button>
                        <Button variant="danger" size="sm" onClick={() => setConfirmDelete(server)}>
                          Удалить
                        </Button>
                      </>
                    ) : (
                      <Badge glyph="lock">только чтение</Badge>
                    )}
                  </div>
                </td>
              </tr>
            );
          })}
        </Table>
      )}

      <Dialog
        open={confirmDelete !== null}
        onClose={() => setConfirmDelete(null)}
        title="Удалить MCP-сервер?"
        description={
          confirmDelete ? (
            <>
              Сервер <code className="bd-mono">{confirmDelete.name}</code> и его секреты будут
              удалены из проекта. Тулзы сервера станут недоступны ролям.
            </>
          ) : undefined
        }
        testId="mcp-delete-dialog"
        footer={
          <>
            <Button variant="ghost" size="sm" onClick={() => setConfirmDelete(null)}>
              Отмена
            </Button>
            <Button
              variant="danger"
              size="sm"
              loading={confirmDelete !== null && busyId === confirmDelete.id}
              onClick={() => {
                if (confirmDelete) {
                  void handleDelete(confirmDelete);
                }
              }}
            >
              Удалить
            </Button>
          </>
        }
      />
    </Card>
  );
}
