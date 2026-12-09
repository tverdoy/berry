import { useMemo, useState } from 'react';
import { Link, useParams } from 'react-router-dom';

import { errorMessage } from '../../api/client';
import { getArtifact, updateArtifact } from '../../api/office';
import type { Artifact, ArtifactKind } from '../../api/types';
import { formatDateTime, formatRelative, formatTokens } from '../../app/format';
import { canReadArtifacts, canWriteTasks } from '../../app/permissions';
import { useResource } from '../../app/use-resource';
import { useWorkspaceRole } from '../../app/use-workspace-role';
import {
  Alert,
  Badge,
  Button,
  CopyButton,
  Glyph,
  MarkdownView,
  SurfaceHeader,
} from '../../design/components';
import type { GlyphName } from '../../design/glyphs';
import { safeExternalUrl } from '../../domain/url';
import { useSurfaceParams } from '../surface-params';
import { SurfaceEmpty, SurfaceError, SurfaceForbidden, SurfaceLoading } from '../surface-state';
import { toArtifactView, toDiffMetadata } from './artifact-view';
import type { DiffLine } from './diff';
import './artifacts.css';

/**
 * Поверхность артефакта (D6).
 *
 * Spec и отчёты показываются с чистой типографикой в комфортной ширине чтения,
 * diff — моноширинным блоком с отдельной невыделяемой колонкой номеров строк и
 * горизонтальной прокруткой, pull request и ссылки — акцентной карточкой с глифом
 * ветки. Содержимое отображается как текст: разметка не выполняется.
 */

/** Названия видов артефакта. */
const ARTIFACT_KIND_LABELS: Record<string, string> = {
  spec: 'спецификация',
  report: 'отчёт',
  diff: 'diff',
  pull_request: 'pull request',
  link: 'ссылка',
  file: 'файл',
};

/** Строка diff с вычисленными номерами строк старого и нового файла. */
interface NumberedDiffLine {
  line: DiffLine;
  oldNum: number | null;
  newNum: number | null;
}

/** Извлечённые поля контекста из metadata артефакта (роль, шаг, файл). */
interface ArtifactContextMeta {
  role: string | null;
  step: string | null;
  filePath: string | null;
}

export function ArtifactSurface() {
  const params = useParams<{
    workspaceId: string;
    projectId: string;
    taskId: string;
    artifactId: string;
  }>();
  // Маршрут оболочки — сплат: вложенные идентификаторы приходят из реестра.
  const surfaceParams = useSurfaceParams();
  const workspaceId = params.workspaceId ?? '';
  const projectId = params.projectId ?? '';
  const taskId = params.taskId || surfaceParams.taskId || '';
  const artifactId = params.artifactId || surfaceParams.artifactId || '';
  const role = useWorkspaceRole(workspaceId);
  const canRead = canReadArtifacts(role);
  const canEditSpec = canWriteTasks(role);

  const resource = useResource<Artifact | null>(
    () => (canRead && artifactId ? getArtifact(artifactId) : Promise.resolve(null)),
    [artifactId, canRead],
  );

  const [editingSpec, setEditingSpec] = useState(false);
  const [specDraft, setSpecDraft] = useState('');
  const [savingSpec, setSavingSpec] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);

  const artifact = resource.data;
  const view = useMemo(() => (artifact ? toArtifactView(artifact) : null), [artifact]);
  const numberedDiff = useMemo(
    () => (view?.diff ? numberDiffLines(view.diff.lines) : []),
    [view?.diff],
  );
  const taskPath = `/workspaces/${workspaceId}/projects/${projectId}/tasks/${taskId}`;

  if (!artifactId) {
    return (
      <div className="page af-page" data-testid="artifact-surface">
        <SurfaceEmpty glyph="artifact" title="Артефакт не указан">
          В адресе поверхности нет идентификатора артефакта.
        </SurfaceEmpty>
      </div>
    );
  }

  if (!canRead) {
    return (
      <div className="page af-page" data-testid="artifact-surface">
        <SurfaceForbidden title="Нет доступа к артефакту" permission="artifact.read">
          Чтение артефактов в этой роли недоступно.
        </SurfaceForbidden>
      </div>
    );
  }

  if (resource.loading && !artifact) {
    return (
      <div className="page af-page" data-testid="artifact-surface">
        <SurfaceLoading label="Загрузка артефакта…" variant="lines" />
      </div>
    );
  }

  if (!artifact || !view) {
    return (
      <div className="page af-page" data-testid="artifact-surface">
        <SurfaceError
          title="Артефакт недоступен"
          message={resource.error}
          onRetry={() => void resource.reload()}
        />
      </div>
    );
  }

  const diffMeta = toDiffMetadata(artifact.metadata ?? {});
  const contextMeta = extractContextMeta(artifact.metadata ?? {});
  const addedCount = diffMeta.added_lines ?? view.diff?.added ?? 0;
  const removedCount = diffMeta.removed_lines ?? view.diff?.removed ?? 0;
  const copyValue =
    artifact.kind === 'pull_request'
      ? (view.pullRequest?.url ?? artifact.url ?? artifact.content ?? '')
      : artifact.kind === 'link'
        ? (artifact.url ?? artifact.content ?? '')
        : (artifact.content ?? artifact.url ?? '');
  const copyLabel =
    artifact.kind === 'pull_request' || artifact.kind === 'link'
      ? 'Скопировать ссылку'
      : 'Скопировать';
  const isProse =
    artifact.kind === 'spec' || artifact.kind === 'report' || artifact.kind === 'link';
  const diffFileLabel = contextMeta.filePath ?? extractDiffFileName(view.diff?.lines ?? []);
  const safePrUrl = safeExternalUrl(view.pullRequest?.url);
  const safeArtifactUrl = safeExternalUrl(artifact.url);

  const startEditingSpec = () => {
    setSpecDraft(artifact.content ?? '');
    setSaveError(null);
    setEditingSpec(true);
  };

  const handleSaveSpec = async () => {
    setSavingSpec(true);
    setSaveError(null);
    try {
      await updateArtifact(artifact.id, { content_text: specDraft });
      setEditingSpec(false);
      await resource.reload();
    } catch (cause) {
      setSaveError(errorMessage(cause));
    } finally {
      setSavingSpec(false);
    }
  };

  return (
    <div className="page af-page" data-testid="artifact-surface" data-kind={artifact.kind}>
      <SurfaceHeader
        eyebrow={
          <>
            <Glyph name="artifact" size="sm" />
            <span>Артефакт</span>
            <span className="bd-surface-header__context">
              {taskId ? (
                <>
                  <Link to={taskPath} data-testid="artifact-task-link">
                    Задача #{taskId.slice(0, 8)}
                  </Link>
                  {' / '}
                </>
              ) : null}
              <span className="bd-mono">#{artifact.id.slice(0, 8)}</span>
            </span>
          </>
        }
        title={artifact.title}
        badges={
          <Badge variant="accent" glyph={artifactKindGlyph(artifact.kind)}>
            {ARTIFACT_KIND_LABELS[artifact.kind] ?? artifact.kind}
          </Badge>
        }
        meta={
          <>
            {contextMeta.role ? (
              <span className="af-header-meta-item">
                <Glyph name="agent" size="sm" />
                <span>{contextMeta.role}</span>
              </span>
            ) : null}
            {contextMeta.step ? <span className="bd-mono">шаг {contextMeta.step}</span> : null}
            <span title={formatDateTime(artifact.created_at)}>
              создан {formatRelative(artifact.created_at)}
            </span>
            <span className="bd-mono">{formatDateTime(artifact.created_at)}</span>
            {artifact.kind === 'diff' && view.diff ? (
              <span className="af-header-diffstat bd-mono bd-num">
                <span className="af-stat--added">+{addedCount}</span>
                <span className="af-stat--removed">−{removedCount}</span>
              </span>
            ) : null}
            {view.fullSize !== null ? (
              <span className="bd-mono bd-num">{formatTokens(view.fullSize)} байт</span>
            ) : null}
          </>
        }
        actions={
          <div className="bd-row">
            {artifact.kind === 'spec' && canEditSpec && !editingSpec ? (
              <Button
                variant="secondary"
                size="sm"
                data-testid="artifact-edit-spec"
                onClick={startEditingSpec}
              >
                Редактировать
              </Button>
            ) : null}
            {copyValue ? <CopyButton value={copyValue} label={copyLabel} /> : null}
          </div>
        }
      />

      {view.truncated ? (
        <div data-testid="artifact-truncated">
          <Alert variant="warning" title="Содержимое обрезано">
            Показана часть содержимого
            {view.fullSize ? ` (полный размер: ${formatTokens(view.fullSize)} байт)` : ''}.
          </Alert>
        </div>
      ) : null}

      {artifact.kind === 'diff' && view.diff ? (
        <section className="af-diff-frame" aria-label="Просмотр diff">
          <header className="af-diff-frame__head">
            <div className="af-diff-frame__title">
              <Glyph name="terminal" size="sm" />
              <span className="af-diff-frame__label">Diff</span>
              {diffFileLabel ? (
                <span className="af-diff-frame__file bd-mono" title={diffFileLabel}>
                  {diffFileLabel}
                </span>
              ) : null}
            </div>
            <div className="af-diff-frame__stats bd-mono bd-num">
              <span className="af-stat--added">+{addedCount}</span>
              <span className="af-stat--removed">−{removedCount}</span>
              <span className="af-diff-frame__desc">строк: {view.diff.lines.length}</span>
            </div>
          </header>

          <div className="af-diff" data-testid="artifact-diff">
            <div className="af-diff__body">
              {numberedDiff.map(({ line, oldNum, newNum }, index) => (
                <div
                  key={index}
                  className={`af-diff__line af-diff__line--${line.kind}`}
                  data-kind={line.kind}
                  data-testid={`artifact-diff-line-${line.kind}`}
                >
                  <span className="af-diff__gutter bd-num" aria-hidden="true">
                    {line.kind === 'hunk' ? '···' : (oldNum ?? '')}
                  </span>
                  <span className="af-diff__gutter bd-num" aria-hidden="true">
                    {line.kind === 'hunk' ? '···' : (newNum ?? '')}
                  </span>
                  <span className="af-diff__prefix" aria-hidden="true">
                    {line.prefix}
                  </span>
                  <span className="af-diff__text">{line.text}</span>
                </div>
              ))}
            </div>
          </div>
        </section>
      ) : null}

      {artifact.kind === 'pull_request' && view.pullRequest ? (
        <div className="af-pr-wrap" data-testid="artifact-pull-request">
          <section className="af-pr-card bd-dither-shadow">
            <header className="af-pr-card__head">
              <span className="af-pr-card__icon" aria-hidden="true">
                <Glyph name="branch" size="lg" />
              </span>
              <div className="af-pr-card__titles">
                <span className="af-pr-card__eyebrow">Pull request</span>
                <div className="af-pr-card__headline">
                  <span className="bd-mono">{view.pullRequest.repository ?? 'репозиторий'}</span>
                  {view.pullRequest.number !== null ? (
                    <span className="af-pr-card__num bd-mono bd-num">
                      #{view.pullRequest.number}
                    </span>
                  ) : null}
                </div>
              </div>
              {safePrUrl ? (
                <a
                  className="bd-button bd-button--primary bd-button--sm af-pr-card__cta"
                  href={safePrUrl}
                  target="_blank"
                  rel="noreferrer"
                >
                  Открыть PR
                  <Glyph name="arrow" size="sm" />
                </a>
              ) : null}
            </header>

            <dl className="af-meta">
              <div className="af-meta__row">
                <dt>Провайдер</dt>
                <dd data-testid="artifact-pr-provider">{view.pullRequest.provider ?? '—'}</dd>
              </div>
              <div className="af-meta__row">
                <dt>Репозиторий</dt>
                <dd className="bd-mono" data-testid="artifact-pr-repository">
                  {view.pullRequest.repository ?? '—'}
                </dd>
              </div>
              <div className="af-meta__row">
                <dt>Номер</dt>
                <dd className="bd-mono bd-num" data-testid="artifact-pr-number">
                  {view.pullRequest.number ?? '—'}
                </dd>
              </div>
              <div className="af-meta__row">
                <dt>Ветки</dt>
                <dd className="af-pr-branches" data-testid="artifact-pr-branches">
                  <code className="af-branch-chip">{view.pullRequest.head_branch ?? '—'}</code>
                  <span className="af-branch-arrow" aria-hidden="true">
                    →
                  </span>
                  <code className="af-branch-chip">{view.pullRequest.base_branch ?? '—'}</code>
                </dd>
              </div>
              <div className="af-meta__row">
                <dt>Адрес</dt>
                <dd className="bd-mono" data-testid="artifact-pr-url">
                  {safePrUrl ? (
                    <a href={safePrUrl} target="_blank" rel="noreferrer">
                      {safePrUrl}
                    </a>
                  ) : (
                    (view.pullRequest.url ?? '—')
                  )}
                </dd>
              </div>
            </dl>
          </section>

          {artifact.content ? (
            <section className="af-doc-card">
              <header className="af-doc-card__head">
                <Glyph name="artifact" size="sm" />
                <span className="af-doc-card__label">Описание изменения</span>
              </header>
              <div className="af-prose">
                <MarkdownView content={artifact.content} />
              </div>
            </section>
          ) : null}
        </div>
      ) : null}

      {artifact.url ? (
        <section className="af-link-card bd-dither-shadow" aria-label="Внешняя ссылка артефакта">
          <span className="af-link-card__icon" aria-hidden="true">
            <Glyph name="branch" size="md" />
          </span>
          <div className="af-link-card__body">
            <span className="af-link-card__eyebrow">Внешняя ссылка</span>
            {safeArtifactUrl ? (
              <a
                className="af-link-card__url bd-mono"
                href={safeArtifactUrl}
                target="_blank"
                rel="noreferrer"
                data-testid="artifact-url"
              >
                {safeArtifactUrl}
              </a>
            ) : (
              <span className="af-link-card__url bd-mono" data-testid="artifact-url">
                {artifact.url} (небезопасный протокол заблокирован)
              </span>
            )}
          </div>
          {safeArtifactUrl ? (
            <a
              className="bd-button bd-button--secondary bd-button--sm"
              href={safeArtifactUrl}
              target="_blank"
              rel="noreferrer"
            >
              Открыть
              <Glyph name="arrow" size="sm" />
            </a>
          ) : null}
        </section>
      ) : null}

      {artifact.kind !== 'diff' && artifact.kind !== 'pull_request' ? (
        editingSpec && artifact.kind === 'spec' ? (
          <section className="af-doc-card" data-testid="artifact-spec-editor-panel">
            <header className="af-doc-card__head">
              <Glyph name="artifact" size="sm" />
              <span className="af-doc-card__label">Редактирование спецификации</span>
            </header>
            <div className="bd-stack">
              {saveError ? (
                <Alert variant="error" title="Не удалось сохранить спецификацию" role="alert">
                  {saveError}
                </Alert>
              ) : null}
              <textarea
                className="bd-field__control bd-mono"
                rows={12}
                data-testid="artifact-spec-editor"
                value={specDraft}
                onChange={(event) => setSpecDraft(event.target.value)}
              />
              <div className="bd-row">
                <Button
                  variant="primary"
                  size="sm"
                  loading={savingSpec}
                  data-testid="artifact-save-spec"
                  onClick={() => void handleSaveSpec()}
                >
                  Сохранить ревизию
                </Button>
                <Button variant="ghost" size="sm" onClick={() => setEditingSpec(false)}>
                  Отмена
                </Button>
              </div>
            </div>
          </section>
        ) : artifact.content ? (
          <section className="af-doc-card">
            <header className="af-doc-card__head">
              <Glyph name={artifactKindGlyph(artifact.kind)} size="sm" />
              <span className="af-doc-card__label">
                {artifact.kind === 'link'
                  ? 'Описание'
                  : (ARTIFACT_KIND_LABELS[artifact.kind] ?? 'Содержимое')}
              </span>
              {contextMeta.filePath ? (
                <span className="af-doc-card__file bd-mono">{contextMeta.filePath}</span>
              ) : null}
            </header>
            {isProse ? (
              <div className="af-prose" data-testid="artifact-content">
                <MarkdownView content={artifact.content} />
              </div>
            ) : (
              <pre className="af-content bd-mono" data-testid="artifact-content">
                {artifact.content}
              </pre>
            )}
          </section>
        ) : !artifact.url ? (
          <SurfaceEmpty glyph="artifact" title="Содержимого нет">
            Артефакт не содержит текста и внешней ссылки.
          </SurfaceEmpty>
        ) : null
      ) : null}
    </div>
  );
}

/** Глиф для вида артефакта. */
function artifactKindGlyph(kind: ArtifactKind): GlyphName {
  switch (kind) {
    case 'pull_request':
      return 'branch';
    case 'diff':
      return 'terminal';
    case 'report':
      return 'chart';
    case 'link':
      return 'branch';
    default:
      return 'artifact';
  }
}

/**
 * Нумерует строки разобранного diff по заголовкам hunk (`@@ -a,b +c,d @@`).
 * Если заголовков hunk нет, строки нумеруются последовательно с 1.
 */
function numberDiffLines(lines: readonly DiffLine[]): NumberedDiffLine[] {
  let oldLine: number | null = null;
  let newLine: number | null = null;
  const hasHunk = lines.some((line) => line.kind === 'hunk');
  if (!hasHunk) {
    oldLine = 1;
    newLine = 1;
  }

  return lines.map((line) => {
    if (line.kind === 'header') {
      return { line, oldNum: null, newNum: null };
    }
    if (line.kind === 'hunk') {
      const match = /^@@\s*-(\d+)(?:,\d+)?\s+\+(\d+)(?:,\d+)?\s*@@/.exec(line.text);
      if (match) {
        oldLine = Number(match[1]);
        newLine = Number(match[2]);
      }
      return { line, oldNum: null, newNum: null };
    }
    if (line.kind === 'removed') {
      const current = oldLine;
      if (oldLine !== null) oldLine += 1;
      return { line, oldNum: current, newNum: null };
    }
    if (line.kind === 'added') {
      const current = newLine;
      if (newLine !== null) newLine += 1;
      return { line, oldNum: null, newNum: current };
    }
    const currentOld = oldLine;
    const currentNew = newLine;
    if (oldLine !== null) oldLine += 1;
    if (newLine !== null) newLine += 1;
    return { line, oldNum: currentOld, newNum: currentNew };
  });
}

/** Извлекает имя файла из заголовка `+++ b/...` или `diff --git` для шапки diff. */
function extractDiffFileName(lines: readonly DiffLine[]): string | null {
  for (const line of lines) {
    if (line.kind !== 'header') continue;
    if (line.text.startsWith('+++ ')) {
      const raw = line.text.slice(4).trim();
      if (raw && raw !== '/dev/null') {
        return raw.startsWith('b/') ? raw.slice(2) : raw;
      }
    }
  }
  return null;
}

/** Извлекает необязательные поля контекста (роль, шаг, путь файла) из metadata. */
function extractContextMeta(metadata: Record<string, unknown>): ArtifactContextMeta {
  const readStr = (key: string): string | null => {
    const val = metadata[key];
    return typeof val === 'string' && val.trim() ? val.trim() : null;
  };
  const readNumOrStr = (key: string): string | null => {
    const val = metadata[key];
    if (typeof val === 'number' && Number.isFinite(val)) return String(val);
    return typeof val === 'string' && val.trim() ? val.trim() : null;
  };

  return {
    role: readStr('role_key') ?? readStr('role'),
    step:
      readNumOrStr('step_seq') ?? readNumOrStr('step') ?? readStr('step_id')?.slice(0, 8) ?? null,
    filePath: readStr('file_path') ?? readStr('path') ?? readStr('filename'),
  };
}
