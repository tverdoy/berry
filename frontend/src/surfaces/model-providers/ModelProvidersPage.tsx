import { useState } from 'react';

import { errorMessage } from '../../api/client';
import type {
  ConnectionCheck,
  ModelAssignment,
  ModelProvider,
  Project,
  ProviderModel,
} from '../../api/types';
import { canManageProviders } from '../../app/permissions';
import { useResource } from '../../app/use-resource';
import { useWorkspaceId } from '../../app/use-workspace-id';
import { useWorkspaceRole } from '../../app/use-workspace-role';
import { Alert, Badge, Button, Card, SelectField, Table } from '../../design/components';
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
  const role = useWorkspaceRole(workspaceId);
  const canManage = canManageProviders(role);

  // Экран доступен только управляющим: участнику без права управления данные не запрашиваются.
  const providersResource = useResource(
    () => (canManage ? fetchProviders(workspaceId) : Promise.resolve<ModelProvider[]>([])),
    [workspaceId, canManage],
  );
  const providers = providersResource.data ?? [];
  const providersKey = providers.map((provider) => provider.id).join(',');

  const modelsResource = useResource(
    () => Promise.all(providers.map((provider) => fetchProviderModels(workspaceId, provider.id))),
    [workspaceId, providersKey],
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

  const modelsByProvider = new Map<string, ProviderModel[]>();
  (modelsResource.data ?? []).forEach((models, index) => {
    const provider = providers[index];
    if (provider) {
      modelsByProvider.set(provider.id, models);
    }
  });

  const selectedProvider = providers.find((provider) => provider.id === selectedProviderId) ?? null;
  const selectedProviderModels = selectedProvider
    ? (modelsByProvider.get(selectedProvider.id) ?? [])
    : [];

  const chainOptions: ChainOption[] = providers.flatMap((provider) =>
    (modelsByProvider.get(provider.id) ?? []).map((model) => ({
      id: model.id,
      label: `${provider.name} / ${model.model_id}`,
      available: model.enabled && provider.enabled,
    })),
  );

  const workspaceAssignment = assignmentResource.data;
  const projectAssignment = projectAssignmentResource.data;
  const projects = projectsResource.data ?? [];

  const reloadProviders = async () => {
    await providersResource.reload();
  };

  const reloadModels = async () => {
    await modelsResource.reload();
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

  // Экран настройки доступен только пользователям с правом управления провайдерами:
  // участник без права видит сообщение, а не данные провайдеров.
  if (role !== null && !canManage) {
    return (
      <div className="page">
        <header className="page__header">
          <div className="page__title-row">
            <h1>Провайдеры моделей</h1>
            <Badge variant="accent">{role}</Badge>
          </div>
        </header>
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
      <header className="page__header">
        <div className="page__title-row">
          <h1>Провайдеры моделей</h1>
          <div className="bd-row">
            {role ? <Badge variant="accent">{role}</Badge> : null}
            {canManage ? (
              <Button variant="primary" onClick={openCreateForm}>
                Добавить провайдера
              </Button>
            ) : null}
          </div>
        </div>
        <p className="page__subtitle">
          Провайдеры, их модели и цепочка назначения моделей. API-ключ вводится один раз: после
          сохранения доступна только маска, значение ключа обратно не читается.
        </p>
      </header>

      {actionError ? (
        <div data-testid="providers-action-error">
          <Alert variant="error" title="Действие не выполнено" role="alert">
            {actionError}
          </Alert>
        </div>
      ) : null}

      {providersResource.error ? (
        <div data-testid="providers-load-error">
          <Alert variant="error" title="Не удалось загрузить провайдеров" role="alert">
            {providersResource.error}
          </Alert>
        </div>
      ) : null}

      {canManage && (formOpen || editingProvider !== null) ? (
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

      <Table
        headers={['Название', 'Тип', 'Base URL', 'Ключ', 'Статус', 'Проверка', 'Действия']}
        empty="Провайдеров пока нет"
      >
        {providers.map((provider) => {
          const check = checkResults[provider.id];
          return (
            <tr key={provider.id} data-testid="provider-row">
              <td>
                <span className="mp-name">{provider.name}</span>
              </td>
              <td>
                <Badge>{provider.type}</Badge>
              </td>
              <td className="bd-mono mp-break">{provider.base_url}</td>
              <td className="bd-mono" data-testid="provider-key-mask">
                {provider.key_mask}
              </td>
              <td>
                <Badge variant={provider.enabled ? 'success' : 'neutral'}>
                  {provider.enabled ? 'включён' : 'выключен'}
                </Badge>
              </td>
              <td>
                {check ? (
                  <div className="mp-check" data-testid="provider-check">
                    {check.ok ? (
                      <Badge variant="success">подключение работает</Badge>
                    ) : (
                      <>
                        <Badge variant="danger">ошибка подключения</Badge>
                        <span className="bd-mono">
                          {check.error ?? 'неизвестная ошибка'} —{' '}
                          {CHECK_ERROR_LABELS[check.error ?? ''] ?? 'тип ошибки от провайдера'}
                        </span>
                      </>
                    )}
                  </div>
                ) : (
                  <span className="page__subtitle">не проверялся</span>
                )}
              </td>
              <td>
                <div className="bd-table__actions">
                  <Button
                    variant="ghost"
                    size="sm"
                    onClick={() => setSelectedProviderId(provider.id)}
                  >
                    Модели
                  </Button>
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
                    <span className="page__subtitle">только чтение</span>
                  )}
                </div>
              </td>
            </tr>
          );
        })}
      </Table>

      {selectedProvider ? (
        <ProviderModelsCard
          key={selectedProvider.id}
          workspaceId={workspaceId}
          provider={selectedProvider}
          models={selectedProviderModels}
          canManage={canManage}
          onChanged={reloadModels}
        />
      ) : null}

      <Card
        title="Назначение моделей"
        description="Цепочка fallback: от одной до пяти моделей, порядок значим."
      >
        <div className="mp-stack">
          {assignmentResource.error ? (
            <Alert variant="error" title="Не удалось загрузить назначение" role="alert">
              {assignmentResource.error}
            </Alert>
          ) : null}

          <ChainEditor
            key={`workspace-${(workspaceAssignment?.model_ids ?? []).join(',')}`}
            idPrefix="chain-workspace"
            heading="Цепочка workspace"
            description="Цепочка по умолчанию для всех проектов workspace."
            options={chainOptions}
            chain={workspaceAssignment?.model_ids ?? []}
            effective={workspaceAssignment?.effective_model_ids ?? []}
            canManage={canManage}
            saving={savingChain}
            error={chainError}
            onSave={handleSaveWorkspaceChain}
          />

          <div className="mp-section">
            <div>
              <h3 className="mp-section__title">Переопределение для проекта</h3>
              <p className="page__subtitle">
                Назначение проекта переопределяет назначение workspace, если оно задано.
              </p>
            </div>
            <SelectField
              id="assignment-project"
              label="Проект"
              value={selectedProjectId}
              onChange={setSelectedProjectId}
              options={projects.map((project) => ({ value: project.id, label: project.name }))}
              placeholder="Выберите проект"
              disabled={projects.length === 0}
            />
            {selectedProjectId ? (
              <ChainEditor
                key={`project-${selectedProjectId}-${(projectAssignment?.model_ids ?? []).join(',')}`}
                idPrefix="chain-project"
                heading="Цепочка проекта"
                description="Своя цепочка проекта и эффективная цепочка этого проекта."
                options={chainOptions}
                chain={projectAssignment?.model_ids ?? []}
                effective={projectAssignment?.effective_model_ids ?? []}
                canManage={canManage}
                saving={savingProjectChain}
                error={projectChainError}
                onSave={handleSaveProjectChain}
              />
            ) : null}
          </div>
        </div>
      </Card>
    </div>
  );
}
