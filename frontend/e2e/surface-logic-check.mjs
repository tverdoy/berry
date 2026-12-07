/**
 * Проверки логики поверхностей: возобновление потока и разбор unified diff (D2, D6).
 *
 * Проверяются два свойства, которые не видит браузерный e2e-прогон:
 *
 *  - клиент потока поверхностей возобновляется с последнего курсора и не теряет
 *    события при переподключении, а разрыв последовательности сообщает подписчику;
 *  - разбор unified diff помечает '+' как добавленные, '-' как удалённые, остальные
 *    строки как контекст, а содержимое остаётся текстом и не выполняется как разметка.
 *
 * Каждая проверка проверяет сама себя: сломанный вход обязан дать замечания, иначе
 * проверка ничего не проверяет. Скрипт завершается ненулевым кодом, если нашлись
 * замечания или если self-test не заметил сломанный вход.
 *
 * Запуск отдельно: node e2e/surface-logic-check.mjs
 */

import { readFileSync, readdirSync } from 'node:fs';
import path from 'node:path';
import { ReadableStream } from 'node:stream/web';
import { clearTimeout, setTimeout } from 'node:timers';
import { URL, fileURLToPath, pathToFileURL } from 'node:url';
import { TextEncoder } from 'node:util';

import { parseDiff } from '../src/surfaces/artifacts/diff.ts';
import { createSurfaceStreamClient } from '../src/surfaces/stream-client.ts';

const MODULE_DIR = path.dirname(fileURLToPath(import.meta.url));

/** Корень пакета frontend. */
export const FRONTEND_DIR = path.resolve(MODULE_DIR, '..');
/** Каталог исходников поверхности артефактов. */
export const ARTIFACTS_DIR = path.join(FRONTEND_DIR, 'src', 'surfaces', 'artifacts');

/** Таймаут ожидания событий потока: медленный стенд не должен вешать проверку. */
const STREAM_TIMEOUT_MS = 5000;

/** Источники разметки, которыми содержимое артефакта выполниться не может. */
const FORBIDDEN_MARKERS = [
    { name: 'dangerouslySetInnerHTML', pattern: /dangerouslySetInnerHTML/ },
    { name: 'innerHTML', pattern: /\binnerHTML\b/ },
    { name: 'outerHTML', pattern: /\bouterHTML\b/ },
    { name: 'insertAdjacentHTML', pattern: /insertAdjacentHTML/ },
    { name: 'document.write', pattern: /document\s*\.\s*write\s*\(/ },
    { name: 'eval', pattern: /\beval\s*\(/ },
    { name: 'new Function', pattern: /new\s+Function\s*\(/ },
];

/**
 * Кадр доменного события журнала в формате SSE.
 *
 * @param {number} seq
 * @param {string} type
 * @returns {string}
 */
function eventFrame(seq, type) {
    const data = JSON.stringify({
        seq,
        type,
        occurred_at: null,
        payload: { task_id: 'task-' + seq },
    });
    return 'id: ' + seq + '\nevent: ' + type + '\ndata: ' + data + '\n\n';
}

/**
 * Поток из одного куска: сервер отдаёт кадры и закрывает соединение.
 *
 * @param {string} text
 * @returns {ReadableStream}
 */
function streamOf(text) {
    return new ReadableStream({
        start(controller) {
            controller.enqueue(new TextEncoder().encode(text));
            controller.close();
        },
    });
}

/**
 * Подмена fetch: отдаёт заранее подготовленные соединения и записывает запросы.
 *
 * @param {Array<{status?: number, frames?: string}>} plan
 * @param {{client: unknown}} holder
 */
function createFakeFetch(plan, holder) {
    const requests = [];
    const impl = async (url, init) => {
        const parsed = new URL(String(url), 'http://surface-check.local');
        const headers = (init && init.headers) || {};
        requests.push({
            url: String(url),
            afterSeq: parsed.searchParams.get('after_seq'),
            lastEventId: headers['Last-Event-ID'] ?? null,
            cursorAtRequest: holder.client ? holder.client.lastSeq() : null,
            eventsBefore: holder.events ? holder.events.length : 0,
        });
        const step = plan.shift();
        if (!step) {
            throw new Error('поток переподключился сверх плана');
        }
        if (step.status && step.status !== 200) {
            return { ok: false, status: step.status, body: null };
        }
        return { ok: true, status: 200, body: streamOf(step.frames ?? '') };
    };
    return { impl, requests };
}

/**
 * Прогон клиента потока поверхностей по плану соединений.
 *
 * @param {Array<{status?: number, frames?: string}>} plan
 * @param {number} expectedCount сколько событий ждём до остановки
 * @returns {Promise<object>} наблюдения: запросы, события, разрывы, статусы, ошибки
 */
async function driveStream(plan, expectedCount) {
    const holder = { client: null, events: [] };
    const fake = createFakeFetch(plan, holder);
    const gaps = [];
    const statuses = [];
    const errors = [];
    const originalFetch = globalThis.fetch;
    globalThis.fetch = fake.impl;
    let timer = null;
    try {
        await new Promise((resolve, reject) => {
            const client = createSurfaceStreamClient({
                path: '/events/stream',
                query: { workspace_id: 'ws-1', project_id: 'project-1' },
                onEvent: (event) => {
                    holder.events.push({ seq: event.seq, type: event.type });
                    if (holder.events.length >= expectedCount) {
                        client.stop();
                        resolve();
                    }
                },
                onStatus: (status) => statuses.push(status),
                onGap: (gap) => gaps.push({ fromSeq: gap.fromSeq, toSeq: gap.toSeq }),
                onError: (message) => errors.push(message),
                baseDelayMs: 1,
                maxDelayMs: 1,
            });
            holder.client = client;
            timer = setTimeout(() => {
                client.stop();
                reject(new Error('поток не отдал события вовремя'));
            }, STREAM_TIMEOUT_MS);
            client.start(0);
        });
    } finally {
        if (timer) {
            clearTimeout(timer);
        }
        globalThis.fetch = originalFetch;
        if (holder.client) {
            holder.client.stop();
        }
    }
    return { requests: fake.requests, events: holder.events, gaps, statuses, errors };
}

/**
 * Инварианты возобновления потока: курсор, переподключение и отсутствие потерь.
 *
 * @param {object} observation
 * @returns {string[]} замечания
 */
export function checkStreamResume(observation) {
    const problems = [];
    const seqs = observation.events.map((event) => event.seq);

    if (seqs.length === 0) {
        problems.push('поток не доставил ни одного события');
        return problems;
    }

    for (let index = 1; index < seqs.length; index += 1) {
        const previous = seqs[index - 1];
        const current = seqs[index];
        if (current === previous) {
            problems.push('событие ' + current + ' доставлено дважды');
        } else if (current < previous) {
            problems.push('нарушен порядок событий: ' + previous + ' -> ' + current);
        } else if (current !== previous + 1) {
            problems.push('между ' + previous + ' и ' + current + ' пропущено событие');
        }
    }

    if (observation.requests.length < 2) {
        problems.push('поток не переподключился после обрыва соединения');
        return problems;
    }

    const first = observation.requests[0];
    const second = observation.requests[1];

    if (first.afterSeq !== '0') {
        problems.push('первое чтение началось не с начала журнала: after_seq=' + first.afterSeq);
    }
    if (first.lastEventId !== '0') {
        problems.push('заголовок Last-Event-ID в первом чтении не 0: ' + first.lastEventId);
    }

    const cursor = second.cursorAtRequest;
    const lastBefore = seqs[second.eventsBefore - 1];
    if (cursor === null) {
        problems.push('курсор переподключения неизвестен');
    } else if (cursor !== lastBefore) {
        problems.push(
            'переподключение началось не с последнего курсора: курсор ' +
                cursor +
                ', доставлено ' +
                lastBefore,
        );
    }
    if (second.afterSeq !== String(cursor)) {
        problems.push('параметр after_seq не совпал с курсором: ' + second.afterSeq);
    }
    if (second.lastEventId !== String(cursor)) {
        problems.push('заголовок Last-Event-ID не совпал с курсором: ' + second.lastEventId);
    }
    if (second.eventsBefore >= seqs.length) {
        problems.push('после переподключения не пришло ни одного события');
    }

    return problems;
}

/**
 * Инвариант разрыва: пропущенные события должны быть сообщены подписчику.
 *
 * @param {object} observation
 * @returns {string[]} замечания
 */
export function checkStreamGap(observation) {
    const problems = [];
    if (observation.gaps.length === 0) {
        problems.push('разрыв последовательности не сообщён подписчику');
        return problems;
    }
    const second = observation.requests[1];
    const seqs = observation.events.map((event) => event.seq);
    const expectedFrom = seqs[second.eventsBefore - 1];
    const expectedTo = seqs[second.eventsBefore];
    const gap = observation.gaps[0];
    if (gap.fromSeq !== expectedFrom || gap.toSeq !== expectedTo) {
        problems.push(
            'разрыв определён неверно: ' +
                gap.fromSeq +
                ' -> ' +
                gap.toSeq +
                ', ожидалось ' +
                expectedFrom +
                ' -> ' +
                expectedTo,
        );
    }
    return problems;
}

/**
 * Ожидаемый вид строки diff по её началу: повторная формулировка контракта.
 *
 * @param {string} raw
 * @returns {string}
 */
function expectedKind(raw) {
    if (
        raw.startsWith('diff --git') ||
        raw.startsWith('index ') ||
        raw.startsWith('--- ') ||
        raw.startsWith('+++ ')
    ) {
        return 'header';
    }
    if (raw.startsWith('@@')) {
        return 'hunk';
    }
    if (raw.startsWith('+')) {
        return 'added';
    }
    if (raw.startsWith('-')) {
        return 'removed';
    }
    return 'context';
}

/**
 * Ожидаемое содержимое строки diff без служебного префикса.
 *
 * @param {string} raw
 * @param {string} kind
 * @returns {string}
 */
function expectedText(raw, kind) {
    if (kind === 'added' || kind === 'removed') {
        return raw.slice(1);
    }
    if (kind === 'context' && raw.startsWith(' ')) {
        return raw.slice(1);
    }
    return raw;
}

/**
 * Инварианты разбора unified diff: виды строк, счётчики и снятый префикс.
 *
 * @param {object} parsed результат parseDiff
 * @param {string[]} sourceLines строки исходного diff
 * @returns {string[]} замечания
 */
export function checkDiffResult(parsed, sourceLines) {
    const problems = [];
    if (!parsed || !Array.isArray(parsed.lines)) {
        problems.push('разбор diff не вернул список строк');
        return problems;
    }
    if (parsed.lines.length !== sourceLines.length) {
        problems.push(
            'разобрано ' + parsed.lines.length + ' строк, а в источнике ' + sourceLines.length,
        );
    }
    let added = 0;
    let removed = 0;
    sourceLines.forEach((raw, index) => {
        const kind = expectedKind(raw);
        if (kind === 'added') {
            added += 1;
        }
        if (kind === 'removed') {
            removed += 1;
        }
        const line = parsed.lines[index];
        if (!line) {
            problems.push('строка ' + (index + 1) + ' не разобрана');
            return;
        }
        if (line.kind !== kind) {
            problems.push(
                'строка ' + (index + 1) + ' помечена как ' + line.kind + ', ожидалось ' + kind,
            );
        }
        if (line.text !== expectedText(raw, kind)) {
            problems.push('строка ' + (index + 1) + ': содержимое разобрано неверно');
        }
    });
    if (parsed.added !== added) {
        problems.push('счётчик добавленных строк ' + parsed.added + ', ожидалось ' + added);
    }
    if (parsed.removed !== removed) {
        problems.push('счётчик удалённых строк ' + parsed.removed + ', ожидалось ' + removed);
    }
    return problems;
}

/**
 * Инвариант «содержимое не выполняется как разметка».
 *
 * @param {Array<{path: string, text: string}>} files
 * @returns {string[]} замечания
 */
export function checkMarkupSafety(files) {
    const problems = [];
    for (const file of files) {
        for (const marker of FORBIDDEN_MARKERS) {
            if (marker.pattern.test(file.text)) {
                problems.push(
                    file.path + ': содержимое может выполниться как разметка — ' + marker.name,
                );
            }
        }
    }
    return problems;
}

/**
 * Исходники поверхности артефактов: содержимое не должно вставляться как разметка.
 *
 * @returns {Array<{path: string, text: string}>}
 */
export function collectArtifactSources() {
    const files = [];
    for (const entry of readdirSync(ARTIFACTS_DIR, { withFileTypes: true })) {
        if (!entry.isFile() || !/\.(ts|tsx|css)$/.test(entry.name)) {
            continue;
        }
        const full = path.join(ARTIFACTS_DIR, entry.name);
        files.push({
            path: path.relative(FRONTEND_DIR, full).split(path.sep).join('/'),
            text: readFileSync(full, 'utf8'),
        });
    }
    return files;
}

/** Diff из жизни: добавление, удаление, контекст и служебные заголовки. */
export const DIFF_SOURCE = [
    'diff --git a/app/office/surfaces.py b/app/office/surfaces.py',
    'index 1111111..2222222 100644',
    '--- a/app/office/surfaces.py',
    '+++ b/app/office/surfaces.py',
    '@@ -1,4 +1,5 @@',
    ' SURFACE_KEYS: tuple[str, ...] = tuple(',
    '-    definition.key for definition in SURFACE_DEFINITIONS',
    '+    definition.key for definition in SURFACE_DEFINITIONS  # один список',
    ' )',
    '',
].join('\n');

/** Diff без изменений: только заголовки и контекст. */
export const DIFF_WITHOUT_CHANGES = [
    'diff --git a/README.md b/README.md',
    'index 3333333..4444444 100644',
    '--- a/README.md',
    '+++ b/README.md',
    '@@ -1 +1 @@',
    ' berry',
].join('\n');

/** Diff, добавленная строка которого содержит разметку. */
export const DIFF_WITH_MARKUP = [
    '--- a/x',
    '+++ b/x',
    '@@ -1 +1 @@',
    '-old',
    '+<img src=x onerror="alert(1)">',
].join('\n');

/**
 * Проверка потока: возобновление с последнего курсора без потери событий.
 *
 * @returns {Promise<string[]>} замечания
 */
export async function runStreamChecks() {
    const problems = [];
    const resume = await driveStream(
        [
            {
                frames:
                    eventFrame(1, 'task.created') +
                    eventFrame(2, 'task.status_changed') +
                    eventFrame(3, 'question.asked'),
            },
            { frames: eventFrame(4, 'question.answered') + eventFrame(5, 'approval.approved') },
        ],
        5,
    );
    problems.push(...checkStreamResume(resume));
    if (resume.errors.length > 0) {
        problems.push('поток сообщил об ошибке: ' + resume.errors[0]);
    }

    const gap = await driveStream(
        [
            {
                frames:
                    eventFrame(1, 'task.created') +
                    eventFrame(2, 'task.status_changed') +
                    eventFrame(3, 'question.asked'),
            },
            { frames: eventFrame(7, 'approval.approved') },
        ],
        4,
    );
    problems.push(...checkStreamGap(gap));

    return problems;
}

/**
 * Проверка разбора diff: виды строк, счётчики и содержимое как текст.
 *
 * @returns {string[]} замечания
 */
export function runDiffChecks() {
    const problems = [];
    const sourceLines = DIFF_SOURCE.split('\n');
    problems.push(...checkDiffResult(parseDiff(DIFF_SOURCE), sourceLines));

    const plainLines = DIFF_WITHOUT_CHANGES.split('\n');
    const plain = parseDiff(DIFF_WITHOUT_CHANGES);
    problems.push(...checkDiffResult(plain, plainLines));
    if (plain.added !== 0 || plain.removed !== 0) {
        problems.push('diff без изменений: счётчики ' + plain.added + '/' + plain.removed);
    }

    const markup = parseDiff(DIFF_WITH_MARKUP);
    const markupLine = markup.lines[markup.lines.length - 1];
    if (!markupLine || markupLine.kind !== 'added') {
        problems.push('разметка в diff не помечена как добавленная строка');
    } else if (markupLine.text !== '<img src=x onerror="alert(1)">') {
        problems.push('содержимое строки diff изменено: ' + markupLine.text);
    } else if (typeof markupLine.text !== 'string') {
        problems.push('содержимое строки diff не строка');
    }

    problems.push(...checkMarkupSafety(collectArtifactSources()));

    return problems;
}

/**
 * Self-test: сломанный вход обязан давать замечания.
 *
 * @returns {string[]} замечания
 */
export function runSelfTests() {
    const problems = [];

    const brokenResume = {
        requests: [
            { afterSeq: '0', lastEventId: '0', cursorAtRequest: 0, eventsBefore: 0 },
            { afterSeq: '0', lastEventId: '0', cursorAtRequest: 0, eventsBefore: 3 },
        ],
        events: [
            { seq: 1, type: 'task.created' },
            { seq: 2, type: 'task.status_changed' },
            { seq: 3, type: 'question.asked' },
            { seq: 4, type: 'question.answered' },
            { seq: 5, type: 'approval.approved' },
        ],
        gaps: [],
    };
    if (checkStreamResume(brokenResume).length === 0) {
        problems.push('self-test: проверка потока не заметила переподключение не с того курсора');
    }

    const duplicated = {
        requests: brokenResume.requests,
        events: [
            { seq: 1, type: 'task.created' },
            { seq: 2, type: 'task.status_changed' },
            { seq: 2, type: 'task.status_changed' },
            { seq: 3, type: 'question.asked' },
        ],
        gaps: [],
    };
    if (checkStreamResume(duplicated).length === 0) {
        problems.push('self-test: проверка потока не заметила повторное событие');
    }

    const withoutGap = {
        requests: brokenResume.requests,
        events: brokenResume.events,
        gaps: [],
    };
    if (checkStreamGap(withoutGap).length === 0) {
        problems.push('self-test: проверка разрыва не заметила пропуск событий');
    }

    const parsed = parseDiff(DIFF_SOURCE);
    const sourceLines = DIFF_SOURCE.split('\n');
    const corrupted = {
        lines: parsed.lines.map((line, index) =>
            index === 6 ? { ...line, kind: 'context' } : line,
        ),
        added: parsed.added,
        removed: parsed.removed,
    };
    if (checkDiffResult(corrupted, sourceLines).length === 0) {
        problems.push('self-test: проверка diff не заметила неверный вид строки');
    }

    const wrongCounters = { ...parsed, added: parsed.added + 1 };
    if (checkDiffResult(wrongCounters, sourceLines).length === 0) {
        problems.push('self-test: проверка diff не заметила неверный счётчик');
    }

    const markupSource = {
        path: 'src/surfaces/artifacts/fake.tsx',
        text: 'dangerouslySetInnerHTML',
    };
    if (checkMarkupSafety([markupSource]).length === 0) {
        problems.push('self-test: проверка разметки не заметила вставку как HTML');
    }

    return problems;
}

/**
 * Все проверки логики поверхностей.
 *
 * @returns {Promise<string[]>} замечания
 */
export async function runSurfaceLogicChecks() {
    const problems = [];
    problems.push(...(await runStreamChecks()));
    problems.push(...runDiffChecks());
    problems.push(...runSelfTests());
    return problems;
}

/** Печать отчёта при запуске модуля как скрипта. */
async function main() {
    const problems = await runSurfaceLogicChecks();
    const lines = [];

    if (problems.length > 0) {
        lines.push('Замечания:');
        for (const problem of problems) {
            lines.push('  ' + problem);
        }
        process.exitCode = 1;
    } else {
        lines.push('Проверки логики поверхностей пройдены: замечаний нет.');
    }

    process.stdout.write(lines.join('\n') + '\n');
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
    await main();
}
