import { useState } from 'react';
import type { FormEvent } from 'react';

import { apiFieldError, errorMessage } from '../../api/client';
import type { McpServer, McpTransport } from '../../api/types';
import {
  Alert,
  Badge,
  Button,
  Card,
  CheckboxField,
  Glyph,
  SelectField,
  TextField,
} from '../../design/components';
import type { McpServerInput } from './api';
import { createMcpServer, updateMcpServer } from './api';

const TRANSPORT_OPTIONS = [
  { value: 'http', label: 'http — MCP по HTTP' },
  { value: 'stdio', label: 'stdio — MCP через процесс в песочнице' },
];

/** Секрет, который вводится пользователем: имя открыто, значение нет. */
interface SecretRow {
  name: string;
  value: string;
}

export interface McpServerFormProps {
  workspaceId: string;
  projectId: string;
  /** Сервер для изменения; null — создание нового сервера. */
  server: McpServer | null;
  onSaved: () => Promise<void>;
  onCancel: () => void;
}

/**
 * Форма MCP-сервера: транспорт, адрес или команда, таймаут и секреты.
 *
 * Значения заголовков и переменных окружения не читаются обратно: сервер
 * возвращает только имена. Поэтому при изменении показываются известные имена
 * с пустым значением, а в запрос уходят только введённые значения.
 */
export function McpServerForm({
  workspaceId,
  projectId,
  server,
  onSaved,
  onCancel,
}: McpServerFormProps) {
  const isEdit = server !== null;
  const [name, setName] = useState(server?.name ?? '');
  const [transport, setTransport] = useState<McpTransport>(server?.transport ?? 'http');
  const [url, setUrl] = useState(server?.url ?? '');
  const [command, setCommand] = useState(server?.command ?? '');
  const [argsText, setArgsText] = useState((server?.args ?? []).join('\n'));
  const [timeout, setTimeout] = useState(String(server?.timeout_seconds ?? 30));
  const [enabled, setEnabled] = useState(server?.enabled ?? true);
  const [headers, setHeaders] = useState<SecretRow[]>(
    (server?.header_names ?? []).map((headerName) => ({ name: headerName, value: '' })),
  );
  const [env, setEnv] = useState<SecretRow[]>(
    (server?.env_names ?? []).map((envName) => ({ name: envName, value: '' })),
  );
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [fieldErrors, setFieldErrors] = useState<Record<string, string | undefined>>({});

  const handleSubmit = async (event: FormEvent<HTMLFormElement>): Promise<void> => {
    event.preventDefault();
    setSubmitting(true);
    setError(null);
    setFieldErrors({});
    try {
      const payload = buildPayload({
        name,
        transport,
        url,
        command,
        argsText,
        timeout,
        enabled,
        headers,
        env,
      });
      if (server) {
        await updateMcpServer(workspaceId, projectId, server.id, payload);
      } else {
        await createMcpServer(workspaceId, projectId, payload);
      }
      await onSaved();
    } catch (cause) {
      setError(errorMessage(cause));
      setFieldErrors({
        name: apiFieldError(cause, 'name'),
        url: apiFieldError(cause, 'url'),
        command: apiFieldError(cause, 'command'),
        timeout_seconds: apiFieldError(cause, 'timeout_seconds'),
      });
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Card
      className="pt-form-card bd-dither-shadow"
      title={isEdit ? 'Изменение MCP-сервера: ' + server.name : 'Новый MCP-сервер'}
      description="Секреты вводятся один раз: сервер возвращает только имена, значения обратно не читаются."
      actions={<Badge variant="warning">с подтверждением</Badge>}
    >
      <form className="pt-stack" onSubmit={(event) => void handleSubmit(event)} noValidate>
        {error ? (
          <Alert variant="error" title="Сервер не сохранён" role="alert">
            {error}
          </Alert>
        ) : null}

        <div className="pt-grid">
          <TextField
            id="mcp-name"
            label="Название"
            value={name}
            onChange={setName}
            required
            error={fieldErrors['name'] ?? null}
            placeholder="Внутренний сервер"
          />
          <SelectField
            id="mcp-transport"
            label="Транспорт"
            value={transport}
            onChange={(value) => setTransport(value as McpTransport)}
            options={TRANSPORT_OPTIONS}
          />
          <TextField
            id="mcp-timeout"
            label="Таймаут, с"
            value={timeout}
            onChange={setTimeout}
            required
            error={fieldErrors['timeout_seconds'] ?? null}
            placeholder="30"
          />
        </div>

        {transport === 'http' ? (
          <TextField
            id="mcp-url"
            label="Адрес"
            value={url}
            onChange={setUrl}
            required
            error={fieldErrors['url'] ?? null}
            placeholder="https://mcp.example.com/mcp"
          />
        ) : (
          <div className="pt-grid">
            <TextField
              id="mcp-command"
              label="Команда"
              value={command}
              onChange={setCommand}
              required
              error={fieldErrors['command'] ?? null}
              placeholder="npx"
            />
            <div className="bd-field">
              <div className="bd-field__label-row">
                <label className="bd-field__label" htmlFor="mcp-args">
                  Аргументы
                </label>
              </div>
              <textarea
                id="mcp-args"
                className="bd-field__control bd-mono"
                value={argsText}
                placeholder={'Один аргумент в строке\n-mcp-server'}
                onChange={(event) => setArgsText(event.target.value)}
              />
              <p className="bd-field__hint">Каждый аргумент — с новой строки.</p>
            </div>
          </div>
        )}

        <div className="pt-secrets-grid">
          <SecretRows
            idPrefix="mcp-header"
            title="Заголовки"
            rows={headers}
            onChange={setHeaders}
            hint="Имена заголовков открыты, значения — секрет."
          />

          <SecretRows
            idPrefix="mcp-env"
            title="Переменные окружения"
            rows={env}
            onChange={setEnv}
            hint="Имена переменных открыты, значения — секрет."
          />
        </div>

        <div className="pt-flags">
          <CheckboxField
            id="mcp-enabled"
            label="Сервер включён"
            checked={enabled}
            onChange={setEnabled}
          />
          <span className="pt-mandatory">
            <Glyph name="lock" size="sm" />
            <span>Вызовы тулзов сервера всегда требуют подтверждения человека.</span>
          </span>
        </div>

        <div className="pt-actions-row">
          <Button type="submit" variant="primary" loading={submitting}>
            {isEdit ? 'Сохранить сервер' : 'Создать сервер'}
          </Button>
          <Button variant="ghost" onClick={onCancel}>
            Отмена
          </Button>
        </div>
      </form>
    </Card>
  );
}

interface SecretRowsProps {
  idPrefix: string;
  title: string;
  rows: SecretRow[];
  onChange: (rows: SecretRow[]) => void;
  hint: string;
}

/** Список секретов: имя и значение. Значение пустое — секрет не меняется. */
function SecretRows({ idPrefix, title, rows, onChange, hint }: SecretRowsProps) {
  const updateRow = (index: number, patch: Partial<SecretRow>): void => {
    onChange(rows.map((row, position) => (position === index ? { ...row, ...patch } : row)));
  };

  const removeRow = (index: number): void => {
    onChange(rows.filter((_, position) => position !== index));
  };

  return (
    <fieldset className="bd-fieldset pt-secret-group">
      <legend>{title}</legend>
      {rows.length === 0 ? (
        <p className="pt-facts">Секреты не заданы.</p>
      ) : (
        <div className="pt-secret-list">
          {rows.map((row, index) => (
            <div className="pt-row" key={idPrefix + '-row-' + index}>
              <TextField
                id={idPrefix + '-name-' + index}
                label="Имя"
                value={row.name}
                onChange={(value) => updateRow(index, { name: value })}
              />
              <TextField
                id={idPrefix + '-value-' + index}
                label="Значение"
                type="password"
                value={row.value}
                onChange={(value) => updateRow(index, { value })}
                hint={hint}
                autoComplete="off"
              />
              <Button
                variant="ghost"
                size="sm"
                onClick={() => removeRow(index)}
                aria-label="Удалить секрет"
              >
                Удалить
              </Button>
            </div>
          ))}
        </div>
      )}
      <div className="pt-actions-row">
        <Button
          variant="secondary"
          size="sm"
          onClick={() => onChange([...rows, { name: '', value: '' }])}
        >
          <Glyph name="plus" size="sm" />
          Добавить секрет
        </Button>
      </div>
    </fieldset>
  );
}

interface PayloadInput {
  name: string;
  transport: McpTransport;
  url: string;
  command: string;
  argsText: string;
  timeout: string;
  enabled: boolean;
  headers: SecretRow[];
  env: SecretRow[];
}

/**
 * Тело запроса: секреты уходят только введёнными значениями.
 *
 * Пустое значение означает «не менять», поэтому в объект попадают лишь строки
 * с непустым значением; если таких нет, объект не отправляется вовсе.
 */
function buildPayload(input: PayloadInput): McpServerInput {
  const payload: McpServerInput = {
    name: input.name,
    transport: input.transport,
    enabled: input.enabled,
    requires_approval: true,
    timeout_seconds: Number.parseInt(input.timeout, 10) || 30,
  };

  if (input.transport === 'http') {
    payload.url = input.url;
    payload.command = null;
    payload.args = [];
  } else {
    payload.command = input.command;
    payload.args = parseArgs(input.argsText);
    payload.url = null;
  }

  const headers = secretMap(input.headers);
  if (headers) {
    payload.headers = headers;
  }
  const env = secretMap(input.env);
  if (env) {
    payload.env = env;
  }

  return payload;
}

/** Аргументы команды: по одному в строке, пустые строки пропускаются. */
function parseArgs(text: string): string[] {
  return text
    .split('\n')
    .map((line) => line.trim())
    .filter((line) => line.length > 0);
}

/** Карта секретов: только имена с введённым значением. */
function secretMap(rows: SecretRow[]): Record<string, string> | null {
  const entries: [string, string][] = [];
  for (const row of rows) {
    const name = row.name.trim();
    if (name.length > 0 && row.value.length > 0) {
      entries.push([name, row.value]);
    }
  }
  return entries.length > 0 ? Object.fromEntries(entries) : null;
}
