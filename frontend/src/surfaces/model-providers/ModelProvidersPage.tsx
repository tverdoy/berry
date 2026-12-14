import { useCallback, useEffect, useRef, useState } from 'react';

import { errorMessage } from '../../api/client';
import type {
  ConnectionCheck,
  ModelAssignment,
  ModelProvider,
  Project,
  ProviderModel,
} from '../../api/types';
import { plural } from '../../app/format';
import { canManageProviders } from '../../app/permissions';
import { useSession } from '../../app/session/session-context';
import { useResource } from '../../app/use-resource';
import { useWorkspaceId } from '../../app/use-workspace-id';
import { useWorkspaceRole } from '../../app/use-workspace-role';
import {
  Alert,
  Badge,
  Button,
  Card,
  EmptyState,
  ErrorState,
  Glyph,
  SectionHeading,
  SelectField,
  Skeleton,
  SurfaceHeader,
  Truncate,
} from '../../design/components';
import { ChainEditor } from './ChainEditor';
import type { ChainOption } from './ChainEditor';
import { ProviderForm } from './ProviderForm';
import { ProviderModelsCard } from './ProviderModelsCard';
import {
  checkProviderConnection,
  deleteProvider,
  fetchProjectAssignment,
  fetchProjects,
  fetchProviderModels,
  fetchProviders,
  fetchWorkspaceAssignment,
  saveProjectAssignment,
  saveWorkspaceAssignment,
  updateProvider,
} from './api';

/** Человеческие названия кодов отказа проверки подключения. */
const CHECK_ERROR_LABELS: Record<string, string> = {
  provider_auth: 'неверный ключ или нет доступа',
  provider_rate_limited: 'превышен лимит запросов',
  provider_timeout: 'превышено время ожидания',
  provider_unavailable: 'провайдер недоступен',
  provider_bad_request: 'провайдер отклонил запрос',
  context_too_large: 'контекст слишком большой',
  provider_protocol: 'неожиданный ответ провайдера',
};

/**
 * Поверхность настройки провайдеров моделей: провайдеры, их модели и назначения цепочек.
 *
 * Ключ провайдера вводится один раз и обратно не читается: сервер отдаёт только маску.
 * Управляющие элементы показываются пользователям с правом управления провайдерами,
 * но решение о доступе принимает backend — отказ приходит как 403.
 */
export function ModelProvidersPage() {
  const workspaceId = useWorkspaceId();
  const { workspaces } = useSession();
  const role = useWorkspaceRole(workspaceId);
  const canManage = canManageProviders(role);
  const workspaceName = workspaces.find((item) => item.workspace_id === workspaceId)?.name ?? null;

  // Экран доступен только управляющим: участнику без права управления данные не запрашиваются.
  const providersResource = useResource(
    () => (canManage ? fetchProviders(workspaceId) : Promise.resolve<ModelProvider[]>([])),
    [workspaceId, canManage],
  );
  const providers = providersResource.data ?? [];
  const providersKey = providers.map((provider) => provider.id).join(',');

  // Модели провайдеров кешируются по id и догружаются порциями по 2, чтобы
  // не занимать все HTTP-слоты браузера при большом числе провайдеров.
  const [modelsByProvider, setModelsByProvider] = useState<Record<string, ProviderModel[]>>({});
  const loadedIdsRef = useRef<Set<string>>(new Set());

  useEffect(() => {
    loadedIdsRef.current = new Set();
    setModelsByProvider({});
    setSelectedProjectId('');
    setFormOpen(false);
    setEditingProvider(null);
    setSelectedProviderId(null);
    setConfirmDeleteId(null);
    setCheckResults({});
    setActionError(null);
    setChainError(null);
    setProjectChainError(null);
  }, [workspaceId]);

  useEffect(() => {
    if (!canManage) {
      loadedIdsRef.current = new Set();
      setModelsByProvider({});
      return undefined;
    }
    const ids = providersKey ? providersKey.split(',') : [];
    const idSet = new Set(ids);
    for (const id of loadedIdsRef.current) {
      if (!idSet.has(id)) {
        loadedIdsRef.current.delete(id);
      }
    }
    setModelsByProvider((current) => {
      let changed = false;
      const next: Record<string, ProviderModel[]> = {};
      for (const [id, list] of Object.entries(current)) {
        if (idSet.has(id)) {
          next[id] = list;
        } else {
          changed = true;
        }
      }
      return changed ? next : current;
    });

    const missing = ids.filter((id) => !loadedIdsRef.current.has(id));
    if (missing.length === 0) return undefined;

    let cancelled = false;
    const loadMissing = async () => {
      const BATCH_SIZE = 2;
      for (let index = 0; index < missing.length; index += BATCH_SIZE) {
        if (cancelled) return;
        const batch = missing.slice(index, index + BATCH_SIZE);
        const results = await Promise.all(
          batch.map(async (providerId) => {
            try {
              const items = await fetchProviderModels(workspaceId, providerId);
              return [providerId, items] as const;
            } catch {
              return null;
            }
          }),
        );
        if (cancelled) return;
        setModelsByProvider((current) => {
          const next = { ...current };
          for (const entry of results) {
            if (entry) {
              loadedIdsRef.current.add(entry[0]);
              next[entry[0]] = entry[1];
            }
          }
          return next;
        });
      }
    };
    void loadMissing();
    return () => {
      cancelled = true;
    };
  }, [workspaceId, canManage, providersKey]);

  const reloadProviderModels = useCallback(
    async (providerId: string) => {
      const items = await fetchProviderModels(workspaceId, providerId);
      loadedIdsRef.current.add(providerId);
      setModelsByProvider((current) => ({ ...current, [providerId]: items }));
    },
    [workspaceId],
  );
  const projectsResource = useResource(
    () => (canManage ? fetchProjects(workspaceId) : Promise.resolve<Project[]>([])),
    [workspaceId, canManage],
  );
  const assignmentResource = useResource(
    () =>
      canManage
        ? fetchWorkspaceAssignment(workspaceId)
        : Promise.resolve<ModelAssignment | null>(null),
    [workspaceId, canManage],
  );

  const [selectedProjectId, setSelectedProjectId] = useState('');
  const projectAssignmentResource = useResource(
    () =>
      canManage && selectedProjectId
        ? fetchProjectAssignment(workspaceId, selectedProjectId)
        : Promise.resolve<ModelAssignment | null>(null),
    [workspaceId, canManage, selectedProjectId],
  );

  const [actionError, setActionError] = useState<string | null>(null);
  const [formOpen, setFormOpen] = useState(false);
  const [editingProvider, setEditingProvider] = useState<ModelProvider | null>(null);
  const [selectedProviderId, setSelectedProviderId] = useState<string | null>(null);
  const [busyProviderId, setBusyProviderId] = useState<string | null>(null);
  const [checkingProviderId, setCheckingProviderId] = useState<string | null>(null);
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null);
  const [checkResults, setCheckResults] = useState<Record<string, ConnectionCheck>>({});
  const [chainError, setChainError] = useState<string | null>(null);
  const [projectChainError, setProjectChainError] = useState<string | null>(null);
  const [savingChain, setSavingChain] = useState(false);
  const [savingProjectChain, setSavingProjectChain] = useState(false);

  const selectedProvider = providers.find((provider) => provider.id === selectedProviderId) ?? null;
  const selectedProviderModels = selectedProvider
    ? (modelsByProvider[selectedProvider.id] ?? [])
    : [];

  const chainOptions: ChainOption[] = providers.flatMap((provider) =>
    (modelsByProvider[provider.id] ?? []).map((model) => ({
      id: model.id,
      label: `${provider.name} / ${model.model_id}`,
      available: model.enabled && provider.enabled,
    })),
  );

  const workspaceAssignment = assignmentResource.data;
  const projectAssignment = projectAssignmentResource.data;
  const projects = projectsResource.data ?? [];
  const enabledCount = providers.filter((provider) => provider.enabled).length;
  const modelsLoaded = providers.every((provider) => provider.id in modelsByProvider);
  const totalModels = Object.values(modelsByProvider).reduce((sum, items) => sum + items.length, 0);
  const firstLoad =
    canManage &&
    providersResource.loading &&
    providersResource.data === null &&
    !providersResource.error;
  const isFormVisible = canManage && (formOpen || editingProvider !== null);

  const reloadProviders = async () => {
    await providersResource.reload();
  };

  const handleToggleProvider = async (provider: ModelProvider) => {
    setBusyProviderId(provider.id);
    setActionError(null);
    try {
      await updateProvider(workspaceId, provider.id, { enabled: !provider.enabled });
      await reloadProviders();
    } catch (cause) {
      setActionError(errorMessage(cause));
    } finally {
      setBusyProviderId(null);
    }
  };

  const handleDeleteProvider = async (provider: ModelProvider) => {
    setBusyProviderId(provider.id);
    setActionError(null);
    try {
      await deleteProvider(workspaceId, provider.id);
      setConfirmDeleteId(null);
      if (selectedProviderId === provider.id) {
        setSelectedProviderId(null);
      }
      await reloadProviders();
    } catch (cause) {
      setActionError(errorMessage(cause));
    } finally {
      setBusyProviderId(null);
    }
  };

  const handleCheck = async (provider: ModelProvider) => {
    setCheckingProviderId(provider.id);
    setActionError(null);
    try {
      const result = await checkProviderConnection(workspaceId, provider.id);
      setCheckResults((current) => ({ ...current, [provider.id]: result }));
    } catch (cause) {
      setActionError(errorMessage(cause));
    } finally {
      setCheckingProviderId(null);
    }
  };

  const handleSaveWorkspaceChain = async (modelIds: string[]) => {
    setSavingChain(true);
    setChainError(null);
    try {
      await saveWorkspaceAssignment(workspaceId, modelIds);
      await assignmentResource.reload();
    } catch (cause) {
      setChainError(errorMessage(cause));
    } finally {
      setSavingChain(false);
    }
  };

  const handleSaveProjectChain = async (modelIds: string[]) => {
    if (!selectedProjectId) {
      return;
    }
    setSavingProjectChain(true);
    setProjectChainError(null);
    try {
      await saveProjectAssignment(workspaceId, selectedProjectId, modelIds);
      await projectAssignmentResource.reload();
    } catch (cause) {
      setProjectChainError(errorMessage(cause));
    } finally {
      setSavingProjectChain(false);
    }
  };

  const openCreateForm = () => {
    setEditingProvider(null);
    setFormOpen(true);
  };

  const openEditForm = (provider: ModelProvider) => {
    setEditingProvider(provider);
    setFormOpen(false);
  };

  const closeForm = () => {
    setEditingProvider(null);
    setFormOpen(false);
  };

  const headerEyebrow = (
    <>
      <Glyph name="provider" size="sm" />
      <span>Workspace</span>
      {workspaceName ? <span className="bd-surface-header__context">{workspaceName}</span> : null}
    </>
  );

  // Экран настройки доступен только пользователям с правом управления провайдерами:
  // участник без права видит сообщение, а не данные провайдеров.
  if (role !== null && !canManage) {
    return (
      <div className="page">
        <SurfaceHeader
          eyebrow={headerEyebrow}
          title="Провайдеры моделей"
          badges={<Badge variant="accent">{role}</Badge>}
        />
        <div data-testid="providers-permission-warning">
          <Alert variant="warning" title="Недостаточно прав" role="alert">
            Управление провайдерами доступно owner и admin. Экран настройки провайдеров для вашей
            роли недоступен, а изменяющие запросы отклоняются сервером.
          </Alert>
        </div>
      </div>
    );
  }

  return (
    <div className="page">
      <SurfaceHeader
        eyebrow={headerEyebrow}
        title="Провайдеры моделей"
        badges={role ? <Badge variant="accent">{role}</Badge> : null}
        meta={
          providersResource.data ? (
            <>
              <span className="bd-num">
                {plural(providers.length, 'провайдер', 'провайдера', 'провайдеров')}
              </span>
              <span className="bd-num">{enabledCount} включено</span>
              {modelsLoaded ? (
                <span className="bd-num">{plural(totalModels, 'модель', 'модели', 'моделей')}</span>
              ) : null}
              <span>API-ключ сохраняется однократно и читается только маской.</span>
            </>
          ) : (
            'Провайдеры, их модели и цепочка назначения моделей.'
          )
        }
        actions={
          canManage ? (
            <Button variant={isFormVisible ? 'secondary' : 'primary'} onClick={openCreateForm}>
              <Glyph name="plus" size="sm" />
              Добавить провайдера
            </Button>
          ) : null
        }
      />

      {actionError ? (
        <div data-testid="providers-action-error">
          <Alert variant="error" title="Действие не выполнено" role="alert">
            {actionError}
          </Alert>
        </div>
      ) : null}

      {providersResource.error ? (
        <div data-testid="providers-load-error">
          <ErrorState
            title="Не удалось загрузить провайдеров"
            onRetry={() => void reloadProviders()}
          >
            {providersResource.error}
          </ErrorState>
        </div>
      ) : null}

      {isFormVisible ? (
        <ProviderForm
          key={editingProvider?.id ?? 'new-provider'}
          workspaceId={workspaceId}
          provider={editingProvider}
          onSaved={async () => {
            closeForm();
            await reloadProviders();
          }}
          onCancel={closeForm}
        />
      ) : null}

      {firstLoad ? <Skeleton variant="cards" count={4} label="Загрузка провайдеров…" /> : null}

      {!providersResource.loading && !providersResource.error && providers.length === 0 ? (
        <EmptyState
          glyph="provider"
          title="Провайдеров пока нет"
          description="Добавьте провайдера моделей, чтобы подключить API и настроить цепочку fallback."
          action={
            canManage ? (
              <Button variant="secondary" size="sm" onClick={openCreateForm}>
                Добавить провайдера
              </Button>
            ) : undefined
          }
        />
      ) : null}

      {providers.length > 0 ? (
        <section className="bd-section">
          <SectionHeading title="Подключённые провайдеры" count={providers.length} />
          <div className="mp-providers-grid">
            {providers.map((provider) => {
              const check = checkResults[provider.id];
              const providerModels = modelsByProvider[provider.id];
              const isSelected = selectedProviderId === provider.id;
              const cardClass = [
                'mp-card',
                isSelected ? 'mp-card--selected' : '',
                !provider.enabled ? 'mp-card--disabled' : '',
              ]
                .filter(Boolean)
                .join(' ');

              return (
                <article key={provider.id} className={cardClass} data-testid="provider-row">
                  <div className="mp-card__strip" aria-hidden="true" />
                  <div className="mp-card__body">
                    <header className="mp-card__head">
                      <div className="mp-card__title-group">
                        <h3 className="mp-card__title">
                          <Truncate>{provider.name}</Truncate>
                        </h3>
                        <div className="mp-card__badges">
                          <Badge variant="accent">{provider.type}</Badge>
                          <Badge
                            variant={provider.enabled ? 'success' : 'neutral'}
                            glyph={provider.enabled ? 'done' : 'cancelled'}
                          >
                            {provider.enabled ? 'включён' : 'выключен'}
                          </Badge>
                        </div>
                      </div>
                      {providerModels ? (
                        <span className="bd-mono bd-num mp-muted">
                          {plural(providerModels.length, 'модель', 'модели', 'моделей')}
                        </span>
                      ) : null}
                    </header>

                    <dl className="mp-card__specs">
                      <div className="mp-card__spec mp-card__spec--full">
                        <dt>Base URL</dt>
                        <dd>
                          <Truncate className="bd-mono">{provider.base_url}</Truncate>
                        </dd>
                      </div>
                      <div className="mp-card__spec mp-card__spec--full">
                        <dt>Прокси</dt>
                        <dd data-testid="provider-proxy-mask">
                          {provider.proxy_url_mask ? (
                            <Truncate className="bd-mono">{provider.proxy_url_mask}</Truncate>
                          ) : (
                            <span className="mp-muted">прямое подключение</span>
                          )}
                        </dd>
                      </div>
                      <div className="mp-card__spec">
                        <dt>Ключ</dt>
                        <dd className="bd-mono mp-nowrap" data-testid="provider-key-mask">
                          {provider.key_mask}
                        </dd>
                      </div>
                      <div className="mp-card__spec">
                        <dt>Проверка</dt>
                        <dd>
                          {check ? (
                            <div className="mp-check" data-testid="provider-check">
                              {check.ok ? (
                                <Badge variant="success">подключение работает</Badge>
                              ) : (
                                <>
                                  <Badge variant="danger">ошибка подключения</Badge>
                                  <span className="bd-mono">
                                    {check.error ?? 'неизвестная ошибка'} —{' '}
                                    {CHECK_ERROR_LABELS[check.error ?? ''] ??
                                      'тип ошибки от провайдера'}
                                  </span>
                                </>
                              )}
                            </div>
                          ) : (
                            <span className="mp-muted">не проверялся</span>
                          )}
                        </dd>
                      </div>
                    </dl>
                  </div>

                  <footer className="mp-card__footer">
                    <Button
                      variant="secondary"
                      size="sm"
                      onClick={() => setSelectedProviderId(provider.id)}
                    >
                      Модели
                    </Button>
                    <div className="mp-card__manage">
                      {canManage ? (
                        <>
                          <Button
                            variant="ghost"
                            size="sm"
                            loading={checkingProviderId === provider.id}
                            onClick={() => void handleCheck(provider)}
                          >
                            Проверить подключение
                          </Button>
                          <Button variant="ghost" size="sm" onClick={() => openEditForm(provider)}>
                            Изменить
                          </Button>
                          <Button
                            variant="ghost"
                            size="sm"
                            loading={busyProviderId === provider.id}
                            onClick={() => void handleToggleProvider(provider)}
                          >
                            {provider.enabled ? 'Выключить' : 'Включить'}
                          </Button>
                          {confirmDeleteId === provider.id ? (
                            <>
                              <Button
                                variant="danger"
                                size="sm"
                                loading={busyProviderId === provider.id}
                                onClick={() => void handleDeleteProvider(provider)}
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
                              onClick={() => setConfirmDeleteId(provider.id)}
                            >
                              Удалить
                            </Button>
                          )}
                        </>
                      ) : (
                        <span className="mp-muted">только чтение</span>
                      )}
                    </div>
                  </footer>
                </article>
              );
            })}
          </div>
        </section>
      ) : null}

      {selectedProvider ? (
        <ProviderModelsCard
          key={selectedProvider.id}
          workspaceId={workspaceId}
          provider={selectedProvider}
          models={selectedProviderModels}
          canManage={canManage}
          onChanged={() => reloadProviderModels(selectedProvider.id)}
        />
      ) : null}

      <section className="bd-section">
        <SectionHeading title="Назначение моделей" />
        <Card>
          <div className="mp-stack">
            {assignmentResource.error ? (
              <Alert variant="error" title="Не удалось загрузить назначение" role="alert">
                {assignmentResource.error}
              </Alert>
            ) : null}

            <ChainEditor
              key="workspace"
              idPrefix="chain-workspace"
              heading="Цепочка workspace"
              description="Цепочка fallback по умолчанию для всех проектов workspace: от одной до пяти моделей, порядок значим."
              options={chainOptions}
              chain={workspaceAssignment?.model_ids ?? []}
              effective={workspaceAssignment?.effective_model_ids ?? []}
              canManage={canManage}
              saving={savingChain}
              error={chainError}
              onSave={handleSaveWorkspaceChain}
            />

            <div className="mp-section mp-section--bordered">
              <div className="mp-section__head">
                <h3 className="mp-section__title">Переопределение для проекта</h3>
                <p className="mp-muted">
                  Назначение проекта переопределяет назначение workspace, если оно задано.
                </p>
              </div>
              <div className="mp-project-picker">
                <SelectField
                  id="assignment-project"
                  label="Проект"
                  value={selectedProjectId}
                  onChange={setSelectedProjectId}
                  options={projects.map((project) => ({ value: project.id, label: project.name }))}
                  placeholder="Выберите проект"
                  disabled={projects.length === 0}
                />
              </div>
              {selectedProjectId
                ? (() => {
                    const activeProjectAssignment =
                      projectAssignment?.project_id === selectedProjectId
                        ? projectAssignment
                        : null;
                    return (
                      <ChainEditor
                        key={`project-${selectedProjectId}`}
                        idPrefix="chain-project"
                        heading="Цепочка проекта"
                        description="Своя цепочка проекта и эффективная цепочка этого проекта."
                        options={chainOptions}
                        chain={activeProjectAssignment?.model_ids ?? []}
                        effective={activeProjectAssignment?.effective_model_ids ?? []}
                        canManage={canManage}
                        saving={savingProjectChain}
                        error={projectChainError}
                        onSave={handleSaveProjectChain}
                      />
                    );
                  })()
                : null}
            </div>
          </div>
        </Card>
      </section>
    </div>
  );
}
