import { useState } from 'react';
import type { FormEvent } from 'react';

import { apiFieldError, errorMessage } from '../../api/client';
import type { IssuedAccessToken } from '../../api/types';
import { TOKEN_SCOPES } from '../../api/types';
import { formatDateTime } from '../../app/format';
import { useResource } from '../../app/use-resource';
import {
  Alert,
  Badge,
  Button,
  Card,
  CheckboxField,
  CopyButton,
  SelectField,
  Table,
  TextField,
} from '../../design/components';
import { fetchTokens, issueToken, revokeToken } from './api';

const EXPIRY_OPTIONS = [
  { value: 'default', label: 'по умолчанию (90 дней)' },
  { value: '30', label: '30 дней' },
  { value: '90', label: '90 дней' },
  { value: '365', label: '365 дней' },
];

const EXPIRY_SECONDS: Record<string, number | null> = {
  default: null,
  '30': 30 * 24 * 60 * 60,
  '90': 90 * 24 * 60 * 60,
  '365': 365 * 24 * 60 * 60,
};

/** Personal access tokens: список, выпуск со значением один раз и отзыв. */
export function TokensPage() {
  const resource = useResource(fetchTokens, []);
  const [name, setName] = useState('');
  const [expiry, setExpiry] = useState('default');
  const [scopes, setScopes] = useState<string[]>(['workspaces:read']);
  const [issued, setIssued] = useState<IssuedAccessToken | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [issuing, setIssuing] = useState(false);
  const [nameError, setNameError] = useState<string | null>(null);
  const [busyId, setBusyId] = useState<string | null>(null);

  const toggleScope = (scope: string, checked: boolean) => {
    setScopes((current) =>
      checked ? [...new Set([...current, scope])] : current.filter((item) => item !== scope),
    );
  };

  const handleIssue = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setIssuing(true);
    setActionError(null);
    setNameError(null);
    try {
      const token = await issueToken({
        name,
        scopes,
        expires_in_seconds: EXPIRY_SECONDS[expiry] ?? null,
      });
      setIssued(token);
      setName('');
      await resource.reload();
    } catch (cause) {
      setActionError(errorMessage(cause));
      setNameError(apiFieldError(cause, 'name') ?? null);
    } finally {
      setIssuing(false);
    }
  };

  const handleRevoke = async (tokenId: string) => {
    setBusyId(tokenId);
    setActionError(null);
    try {
      await revokeToken(tokenId);
      await resource.reload();
    } catch (cause) {
      setActionError(errorMessage(cause));
    } finally {
      setBusyId(null);
    }
  };

  const tokens = resource.data ?? [];

  return (
    <div className="page">
      <header className="page__header">
        <div className="page__title-row">
          <h1>Personal access tokens</h1>
        </div>
        <p className="page__subtitle">
          Токены выдаются лично и действуют в пределах выбранных областей прав. Значение токена
          показывается один раз.
        </p>
      </header>

      {actionError ? (
        <Alert variant="error" title="Действие не выполнено" role="alert">
          {actionError}
        </Alert>
      ) : null}

      <Card title="Выпустить токен">
        <form className="bd-stack" onSubmit={(event) => void handleIssue(event)} noValidate>
          <div className="inline-form">
            <TextField
              id="token-name"
              label="Название"
              value={name}
              onChange={setName}
              error={nameError}
              placeholder="CI для deploy"
            />
            <SelectField
              id="token-expiry"
              label="Срок действия"
              value={expiry}
              onChange={setExpiry}
              options={EXPIRY_OPTIONS}
            />
          </div>
          <fieldset className="bd-stack bd-stack--tight bd-fieldset">
            <legend className="bd-field__label">Области прав</legend>
            <div className="scope-list">
              {TOKEN_SCOPES.map((scope) => (
                <CheckboxField
                  key={scope}
                  id={`token-scope-${scope}`}
                  label={scope}
                  checked={scopes.includes(scope)}
                  onChange={(checked) => toggleScope(scope, checked)}
                />
              ))}
            </div>
          </fieldset>
          <div className="bd-row">
            <Button
              type="submit"
              variant="primary"
              loading={issuing}
              disabled={scopes.length === 0}
            >
              Выпустить токен
            </Button>
          </div>
        </form>
      </Card>

      {issued ? (
        <Alert variant="success" title="Токен выпущен">
          <p>Значение токена показывается один раз: сохраните его сейчас.</p>
          <div className="secret-value">
            <input
              className="bd-field__control bd-mono"
              data-testid="issued-token"
              readOnly
              value={issued.token}
              aria-label="Значение токена"
            />
            <CopyButton value={issued.token} />
          </div>
        </Alert>
      ) : null}

      {resource.error ? (
        <Alert variant="error" title="Не удалось загрузить токены" role="alert">
          {resource.error}
        </Alert>
      ) : null}

      <Table
        headers={[
          'Название',
          'Области прав',
          'Создан',
          'Истекает',
          'Отозван',
          'Использован',
          'Действия',
        ]}
        empty="Токенов пока нет"
      >
        {tokens.map((token) => (
          <tr key={token.id} data-testid="token-row">
            <td>{token.name}</td>
            <td>
              <div className="bd-row bd-row--tight">
                {token.scopes.map((scope) => (
                  <Badge key={scope}>{scope}</Badge>
                ))}
              </div>
            </td>
            <td className="bd-mono">{formatDateTime(token.created_at)}</td>
            <td className="bd-mono">
              {token.expires_at ? formatDateTime(token.expires_at) : 'бессрочный'}
            </td>
            <td className="bd-mono">{token.revoked_at ? formatDateTime(token.revoked_at) : '—'}</td>
            <td className="bd-mono">
              {token.last_used_at ? formatDateTime(token.last_used_at) : '—'}
            </td>
            <td>
              <div className="bd-table__actions">
                {token.revoked_at ? (
                  <span className="page__subtitle">отозван</span>
                ) : (
                  <Button
                    variant="danger"
                    size="sm"
                    loading={busyId === token.id}
                    onClick={() => void handleRevoke(token.id)}
                  >
                    Отозвать
                  </Button>
                )}
              </div>
            </td>
          </tr>
        ))}
      </Table>
    </div>
  );
}
