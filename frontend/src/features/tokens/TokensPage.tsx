import { useState } from 'react';
import type { FormEvent } from 'react';

import { apiFieldError, errorMessage } from '../../api/client';
import type { IssuedAccessToken } from '../../api/types';
import { TOKEN_SCOPES } from '../../api/types';
import { formatDateTime, plural } from '../../app/format';
import { useResource } from '../../app/use-resource';
import {
  Alert,
  Badge,
  Button,
  Card,
  CheckboxField,
  CopyButton,
  EmptyState,
  ErrorState,
  Glyph,
  SectionHeading,
  SelectField,
  Skeleton,
  SurfaceHeader,
  Table,
  TextField,
  Truncate,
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
  const activeCount = tokens.filter((item) => !item.revoked_at).length;
  const firstLoad = resource.loading && resource.data === null && !resource.error;

  return (
    <div className="page">
      <SurfaceHeader
        eyebrow={
          <>
            <Glyph name="token" size="sm" />
            <span>Аккаунт</span>
          </>
        }
        title="Personal access tokens"
        meta={
          resource.data ? (
            <>
              <span className="bd-num">{plural(tokens.length, 'токен', 'токена', 'токенов')}</span>
              <span className="bd-num">{activeCount} активных</span>
              <span>Значение токена показывается один раз.</span>
            </>
          ) : (
            'Токены выдаются лично и действуют в пределах выбранных областей прав.'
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

      <Card className="ws-form-card">
        <div className="ws-form-card__head">
          <h2 className="ws-form-card__title">Выпустить токен</h2>
          <span className="ws-form-card__hint">
            Укажите название, срок действия и минимально нужные области прав.
          </span>
        </div>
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
            <div className="ws-scope-header">
              <legend className="bd-field__label">Области прав</legend>
              <span className="ws-scope-count">
                выбрано: {scopes.length} из {TOKEN_SCOPES.length}
              </span>
            </div>
            <div className="scope-list">
              {TOKEN_SCOPES.map((scope) => (
                <div key={scope} className="ws-scope-item">
                  <CheckboxField
                    id={`token-scope-${scope}`}
                    label={scope}
                    checked={scopes.includes(scope)}
                    onChange={(checked) => toggleScope(scope, checked)}
                  />
                </div>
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
        <ErrorState title="Не удалось загрузить токены" onRetry={() => void resource.reload()}>
          {resource.error}
        </ErrorState>
      ) : null}

      {firstLoad ? <Skeleton variant="rows" count={4} label="Загрузка токенов…" /> : null}

      {!resource.loading && !resource.error && tokens.length === 0 ? (
        <EmptyState
          glyph="token"
          title="Токенов пока нет"
          description="Выпустите личный токен выше для доступа через API и автоматизации."
        />
      ) : null}

      {tokens.length > 0 ? (
        <section className="bd-section ws-table-end">
          <SectionHeading title="Выпущенные токены" count={tokens.length} />
          <Table
            headers={[
              'Название',
              'Статус',
              'Области прав',
              'Создан',
              'Истекает',
              'Использован',
              'Действия',
            ]}
          >
            {tokens.map((token) => (
              <tr key={token.id} data-testid="token-row">
                <td>
                  <Truncate>{token.name}</Truncate>
                </td>
                <td>
                  {token.revoked_at ? (
                    <Badge
                      variant="danger"
                      glyph="close"
                      title={`Отозван: ${formatDateTime(token.revoked_at)}`}
                    >
                      отозван
                    </Badge>
                  ) : (
                    <Badge variant="success" glyph="done">
                      активен
                    </Badge>
                  )}
                </td>
                <td>
                  <div className="ws-table-scopes">
                    {token.scopes.map((scope) => (
                      <Badge key={scope} className="bd-mono">
                        {scope}
                      </Badge>
                    ))}
                  </div>
                </td>
                <td className="bd-mono bd-num ws-table-nowrap">
                  {formatDateTime(token.created_at)}
                </td>
                <td className="bd-mono bd-num ws-table-nowrap">
                  {token.expires_at ? formatDateTime(token.expires_at) : 'бессрочный'}
                </td>
                <td className="bd-mono bd-num ws-table-nowrap">
                  {token.last_used_at ? formatDateTime(token.last_used_at) : '—'}
                </td>
                <td>
                  <div className="bd-table__actions ws-table-actions-end">
                    {token.revoked_at ? (
                      <span className="ws-readonly-note">отозван</span>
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
        </section>
      ) : null}
    </div>
  );
}
