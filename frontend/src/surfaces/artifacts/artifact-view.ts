import type { Artifact, DiffMetadata, PullRequestMetadata } from '../../api/types';
import { parseDiff } from './diff';
import type { ParsedDiff } from './diff';

/**
 * Представление артефакта для поверхности просмотра (D6).
 *
 * Содержимое артефакта — это текст: разметка не выполняется. Разбор diff и чтение
 * метаданных pull request делаются на клиенте, потому что сервер отдаёт только
 * идентификаторы и числа.
 */

export interface ArtifactView {
  artifact: Artifact;
  /** Разобранный diff: null для артефактов других видов. */
  diff: ParsedDiff | null;
  /** Метаданные pull request: null для артефактов других видов. */
  pullRequest: PullRequestMetadata | null;
  /** Признак усечения содержимого. */
  truncated: boolean;
  /** Полный размер содержимого артефакта в байтах. */
  fullSize: number | null;
}

export function toArtifactView(artifact: Artifact): ArtifactView {
  const metadata = artifact.metadata ?? {};
  const content = artifact.content ?? '';

  const diff = artifact.kind === 'diff' ? parseDiff(content) : null;
  const pullRequest = artifact.kind === 'pull_request' ? toPullRequest(metadata) : null;

  return {
    artifact,
    diff,
    pullRequest,
    truncated: readBoolean(artifact.truncated) ?? readBoolean(metadata['truncated']) ?? false,
    fullSize:
      readNumber(artifact.size) ??
      readNumber(metadata['size']) ??
      readNumber(metadata['size_bytes']) ??
      readNumber(metadata['content_size']) ??
      null,
  };
}

/** Метаданные diff: число добавленных и удалённых строк. */
export function toDiffMetadata(metadata: Record<string, unknown>): DiffMetadata {
  return {
    added_lines:
      readNumber(metadata['added_lines']) ??
      readNumber(metadata['additions']) ??
      readNumber(metadata['lines_added']) ??
      null,
    removed_lines:
      readNumber(metadata['removed_lines']) ??
      readNumber(metadata['deletions']) ??
      readNumber(metadata['lines_removed']) ??
      null,
  };
}

/** Метаданные pull request: провайдер, репозиторий, номер, адрес и ветки. */
export function toPullRequest(metadata: Record<string, unknown>): PullRequestMetadata {
  return {
    provider: readString(metadata['provider']) ?? readString(metadata['provider_name']),
    repository:
      readString(metadata['repository']) ??
      readString(metadata['repo']) ??
      readString(metadata['slug']),
    number: readNumber(metadata['number']) ?? readNumber(metadata['pull_request_number']),
    url: readString(metadata['url']) ?? readString(metadata['html_url']),
    head_branch: readString(metadata['head_branch']) ?? readString(metadata['source_branch']),
    base_branch: readString(metadata['base_branch']) ?? readString(metadata['target_branch']),
  };
}

function readString(value: unknown): string | null {
  return typeof value === 'string' && value ? value : null;
}

function readNumber(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

function readBoolean(value: unknown): boolean | null {
  return typeof value === 'boolean' ? value : null;
}
