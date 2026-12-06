import { useState } from 'react';

import { errorMessage } from '../../api/client';
import type { McpCheckResult, McpServer } from '../../api/types';
import { Alert, Badge, Button, Card, Table } from '../../design/components';
import { McpServerForm } from './McpServerForm';
import { checkMcpServer, deleteMcpServer, updateMcpServer } from './api';

export interface McpServersCardProps {
  workspaceId: string;
  projectId: string;
  /** MCP-серверы проекта. */
  servers: McpServer[];
  /** Создание, изменение, удаление и проверка доступны owner и admin (D13). */
  canManage: boolean;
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
  onChanged,
}: McpServersCardProps) {
  const [formOpen, setFormOpen] = useState(false);
  const [editing, setEditing] = useState<McpServer | null>(null);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [checkingId, setCheckingId] = useState<string | null>(null);
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null);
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
      setConfirmDeleteId(null);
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

  return (
    <Card
      title="MCP-серверы"
      description="Серверы проекта: тулзы предлагаются модели с префиксом mcp__<сервер>__<тулз>."
      actions={
        canManage ? (
          <Button
            variant="primary"
            size="sm"
            onClick={() => {
              setEditing(null);
              setFormOpen(true);
            }}
          >
            Добавить сервер
          </Button>
        ) : null
      }
    >
      {error ? (
        <Alert variant="error" title="Действие не выполнено" role="alert">
          {error}
        </Alert>
      ) : null}

      {canManage && (formOpen || editing !== null) ? (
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
        empty="MCP-серверов пока нет"
      >
        {servers.map((server) => {
          const check = checks[server.id];
          return (
            <tr key={server.id} data-testid="mcp-server-row" data-server-name={server.name}>
              <td>
                <span className="pt-name">{server.name}</span>
              </td>
              <td>
                <Badge>{server.transport}</Badge>
              </td>
              <td className="bd-mono pt-break">
                {server.transport === 'http'
                  ? (server.url ?? '—')
                  : [server.command ?? '', ...server.args].filter(Boolean).join(' ')}
              </td>
              <td className="pt-secrets">
                {[
                  ...server.header_names.map((name) => 'заголовок ' + name),
                  ...server.env_names.map((name) => 'переменная ' + name),
                ].join(', ') || '—'}
              </td>
              <td>
                <Badge variant={server.enabled ? 'success' : 'neutral'}>
                  {server.enabled ? 'включён' : 'выключен'}
                </Badge>
                {server.requires_approval ? (
                  <Badge variant="warning">с подтверждением</Badge>
                ) : null}
              </td>
              <td>
                {check ? (
                  <div className="pt-check" data-testid="mcp-check">
                    {check.ok ? (
                      <Badge variant="success">подключение работает</Badge>
                    ) : (
                      <>
                        <Badge variant="danger">ошибка подключения</Badge>
                        <span className="bd-mono">
                          {check.error_code ?? 'неизвестная ошибка'}
                          {check.message ? ' — ' + check.message : ''}
                        </span>
                      </>
                    )}
                    {check.tools.length > 0 ? (
                      <span className="pt-facts">
                        Тулзы: {check.tools.map((tool) => tool.name).join(', ')}
                      </span>
                    ) : null}
                  </div>
                ) : (
                  <span className="page__subtitle">не проверялся</span>
                )}
              </td>
              <td>
                <div className="bd-table__actions">
                  {canManage ? (
                    <>
                      <Button
                        variant="ghost"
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
                      {confirmDeleteId === server.id ? (
                        <>
                          <Button
                            variant="danger"
                            size="sm"
                            loading={busyId === server.id}
                            onClick={() => void handleDelete(server)}
                          >
                            Точно удалить
                          </Button>
                          <Button
                            variant="ghost"
                            size="sm"
                            onClick={() => setConfirmDeleteId(null)}
                          >
                            Отмена
                          </Button>
                        </>
                      ) : (
                        <Button
                          variant="danger"
                          size="sm"
                          onClick={() => setConfirmDeleteId(server.id)}
                        >
                          Удалить
                        </Button>
                      )}
                    </>
                  ) : (
                    <span className="page__subtitle">только чтение</span>
                  )}
                </div>
              </td>
            </tr>
          );
        })}
      </Table>
    </Card>
  );
}
