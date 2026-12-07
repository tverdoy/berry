/**
 * Типы модуля проверки логики поверхностей (surface-logic-check.mjs).
 *
 * Модуль написан на JavaScript, чтобы его можно было запускать обычным
 * `node e2e/surface-logic-check.mjs` без сборки.
 */

export interface StreamRequestObservation {
    url: string;
    afterSeq: string | null;
    lastEventId: string | null;
    cursorAtRequest: number | null;
    eventsBefore: number;
}

export interface StreamEventObservation {
    seq: number;
    type: string;
}

export interface StreamGapObservation {
    fromSeq: number;
    toSeq: number;
}

export interface StreamObservation {
    requests: StreamRequestObservation[];
    events: StreamEventObservation[];
    gaps: StreamGapObservation[];
    statuses?: string[];
    errors?: string[];
}

export interface DiffLineObservation {
    kind: string;
    text: string;
    prefix: string;
}

export interface ParsedDiffObservation {
    lines: DiffLineObservation[];
    added: number;
    removed: number;
}

export interface SourceFile {
    path: string;
    text: string;
}

export const FRONTEND_DIR: string;
export const ARTIFACTS_DIR: string;
export const DIFF_SOURCE: string;
export const DIFF_WITHOUT_CHANGES: string;
export const DIFF_WITH_MARKUP: string;

export function checkStreamResume(observation: StreamObservation): string[];
export function checkStreamGap(observation: StreamObservation): string[];
export function checkDiffResult(parsed: ParsedDiffObservation, sourceLines: string[]): string[];
export function checkMarkupSafety(files: SourceFile[]): string[];
export function collectArtifactSources(): SourceFile[];
export function runStreamChecks(): Promise<string[]>;
export function runDiffChecks(): string[];
export function runSelfTests(): string[];
export function runSurfaceLogicChecks(): Promise<string[]>;
