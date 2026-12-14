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

import { SURFACE_KEYS, SURFACE_KINDS } from '../src/api/types.ts';
import { parseDiff } from '../src/surfaces/artifacts/diff.ts';
import {
    applyQueueEvent,
    emptyQueues,
    mergeApproval,
    mergeQuestion,
} from '../src/surfaces/human-queues/queue-events.ts';
import { createSurfaceStreamClient } from '../src/surfaces/stream-client.ts';
import {
    buildMetricBlocks,
    normalizeCooFindings,
    normalizeCooMetrics,
} from '../src/surfaces/coo/coo-model.ts';
import {
    canConvertImprovement,
    canDecideImprovement,
    evidenceRows,
    improvementPath,
    normalizeImprovementCard,
    normalizeImprovementList,
    notificationPath,
} from '../src/surfaces/improvements/improvements-model.ts';
import {
    deriveEdgeStates,
    deriveNodeStates,
    layoutWorkflowGraph,
} from '../src/surfaces/workflow-graph/workflow-model.ts';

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
function eventFrame(seq, type, txid = '100') {
    const cursor = txid + ':' + seq;
    const data = JSON.stringify({
        seq,
        txid,
        cursor,
        type,
        occurred_at: null,
        payload: { task_id: 'task-' + seq },
    });
    return 'id: ' + cursor + '\nevent: ' + type + '\ndata: ' + data + '\n\n';
}

function gapFrame(cursor) {
    return 'id: ' + cursor + '\nevent: gap\ndata: ' + JSON.stringify({ cursor }) + '\n\n';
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
            afterCursor: parsed.searchParams.get('after_cursor'),
            lastEventId: headers['Last-Event-ID'] ?? null,
            cursorAtRequest: holder.client ? holder.client.lastCursor() : null,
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
                onGap: (gap) => gaps.push({ fromCursor: gap.fromCursor, toCursor: gap.toCursor }),
                onError: (message) => {
                    if (message !== null) {
                        errors.push(message);
                    }
                },
                baseDelayMs: 1,
                maxDelayMs: 1,
            });
            holder.client = client;
            timer = setTimeout(() => {
                client.stop();
                reject(new Error('поток не отдал события вовремя'));
            }, STREAM_TIMEOUT_MS);
            client.start('latest');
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

    if (first.afterCursor !== 'latest') {
        problems.push('первое чтение началось не с latest: after_cursor=' + first.afterCursor);
    }

    const cursor = second.cursorAtRequest;
    const lastBefore = seqs[second.eventsBefore - 1];
    const expectedCursor = '100:' + lastBefore;
    if (cursor === null) {
        problems.push('курсор переподключения неизвестен');
    } else if (cursor !== expectedCursor) {
        problems.push(
            'переподключение началось не с последнего курсора: курсор ' +
                cursor +
                ', ожидалось ' +
                expectedCursor,
        );
    }
    if (second.afterCursor !== String(cursor)) {
        problems.push('параметр after_cursor не совпал с курсором: ' + second.afterCursor);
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
 * Инвариант разрыва: явное событие `gap` от сервера должно сообщаться подписчику.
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
    const gap = observation.gaps[0];
    if (!gap.fromCursor || !gap.toCursor || gap.fromCursor === gap.toCursor) {
        problems.push('разрыв определён неверно: ' + gap.fromCursor + ' -> ' + gap.toCursor);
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
            { frames: gapFrame('100:6') + eventFrame(7, 'approval.approved') },
        ],
        4,
    );
    problems.push(...checkStreamGap(gap));

    return problems;
}

/**
 * Инварианты обновления очередей по событию потока.
 *
 * Проверяются состав, счётчики и адресное чтение: закрытая запись убирается из
 * списка сразу, а новая требует данных, которых в потоке нет, поэтому событие
 * возвращает адресное чтение. Счётчик всегда равен числу записей в списке.
 *
 * @param {object} queues очередь до события
 * @param {object} event доменное событие журнала
 * @param {object} expected ожидаемые счётчики и адресное чтение
 * @returns {string[]} замечания
 */
export function checkQueueEvent(queues, event, expected) {
    const problems = [];
    const result = applyQueueEvent(queues, event);
    const counts = result.queues.counts;

    if (counts.questions !== expected.questions) {
        problems.push('счётчик вопросов ' + counts.questions + ', ожидалось ' + expected.questions);
    }
    if (counts.approvals !== expected.approvals) {
        problems.push(
            'счётчик подтверждений ' + counts.approvals + ', ожидалось ' + expected.approvals,
        );
    }
    for (const [kind, value] of Object.entries(expected.approvalsByKind ?? {})) {
        const actual = counts.approvals_by_kind[kind] ?? 0;
        if (actual !== value) {
            problems.push(
                'счётчик подтверждений вида ' + kind + ': ' + actual + ', ожидалось ' + value,
            );
        }
    }
    if (counts.questions !== result.queues.questions.length) {
        problems.push('счётчик вопросов разошёлся со списком');
    }
    if (counts.approvals !== result.queues.approvals.length) {
        problems.push('счётчик подтверждений разошёлся со списком');
    }

    const request = result.request ? result.request.kind : 'нет';
    if (request !== (expected.request ?? 'нет')) {
        problems.push('адресное чтение: ' + request + ', ожидалось ' + (expected.request ?? 'нет'));
    }

    return problems;
}

/**
 * Инвариант ключей поверхностей: ассистент открывает ровно те поверхности,
 * что есть в реестре (D11).
 *
 * @param {string[]} keys ключи реестра поверхностей
 * @param {string[]} kinds поверхности, принимаемые разбором события потока
 * @returns {string[]} замечания
 */
export function checkSurfaceKinds(keys, kinds) {
    const problems = [];
    if (kinds.length !== keys.length) {
        problems.push(
            'поверхностей в списке ассистента ' + kinds.length + ', а в реестре ' + keys.length,
        );
    }
    for (const key of keys) {
        if (!kinds.includes(key)) {
            problems.push('поверхность ' + key + ' не открывается из ответа ассистента');
        }
    }
    return problems;
}

/** Очередь workspace: один ожидающий вопрос и одно ожидающее подтверждение. */
export const QUEUES_FIXTURE = {
    questions: [
        {
            id: 'q-1',
            task_id: 't-1',
            project_id: 'p-1',
            step_id: 's-1',
            status: 'pending',
            question: 'Какой вариант выбрать?',
            context: null,
            asked_at: '2026-01-01T10:00:00Z',
            expires_at: '2026-01-01T12:00:00Z',
        },
    ],
    approvals: [
        {
            id: 'a-1',
            kind: 'tool_call',
            status: 'pending',
            tool_name: 'fs_write',
            summary: null,
            task_id: 't-1',
            step_id: 's-1',
            requested_at: '2026-01-01T10:00:00Z',
            expires_at: '2026-01-01T12:00:00Z',
            decided_at: null,
            decided_by: null,
            comment: null,
            project_id: 'p-1',
            session_id: 's-1',
            turn_id: 'tu-1',
            tool_call_id: null,
            arguments: null,
        },
    ],
    counts: { questions: 1, approvals: 1, approvals_by_kind: { tool_call: 1 } },
};

/**
 * Проверка обновления очередей по событиям потока.
 *
 * @returns {string[]} замечания
 */
export function runQueueChecks() {
    const problems = [];

    const asked = {
        seq: 2,
        type: 'question.asked',
        occurred_at: null,
        payload: { entity_id: 'q-2', project_id: 'p-1', task_id: 't-1', status: 'pending' },
    };

    // Новый вопрос требует данных: поток их не несёт, поэтому нужно адресное чтение.
    problems.push(
        ...checkQueueEvent(QUEUES_FIXTURE, asked, {
            questions: 1,
            approvals: 1,
            approvalsByKind: { tool_call: 1 },
            request: 'questions',
        }),
    );

    // Данные вопроса приходят адресно: список растёт, счётчик следует за списком.
    const merged = mergeQuestion(QUEUES_FIXTURE, {
        id: 'q-2',
        task_id: 't-1',
        project_id: 'p-1',
        step_id: 's-1',
        status: 'pending',
        question: 'Нужен второй ответ',
        context: null,
        asked_at: '2026-01-01T10:05:00Z',
        expires_at: '2026-01-01T12:05:00Z',
    });
    if (merged.questions.length !== 2) {
        problems.push('после чтения данных вопросов в списке ' + merged.questions.length);
    }
    if (merged.counts.questions !== 2) {
        problems.push('после чтения данных счётчик вопросов ' + merged.counts.questions);
    }

    // Повторное чтение тех же данных не меняет список.
    const mergedTwice = mergeQuestion(merged, {
        id: 'q-2',
        task_id: 't-1',
        project_id: 'p-1',
        step_id: 's-1',
        status: 'pending',
        question: 'Нужен второй ответ',
        context: null,
        asked_at: '2026-01-01T10:05:00Z',
        expires_at: '2026-01-01T12:05:00Z',
    });
    if (mergedTwice.questions.length !== 2) {
        problems.push('повторное чтение данных продублировало вопрос');
    }

    // Известный вопрос не читается повторно.
    problems.push(
        ...checkQueueEvent(merged, asked, {
            questions: 2,
            approvals: 1,
            request: 'нет',
        }),
    );

    // Ответ человека убирает вопрос и уменьшает счётчик.
    problems.push(
        ...checkQueueEvent(
            merged,
            {
                seq: 4,
                type: 'question.answered',
                occurred_at: null,
                payload: { entity_id: 'q-1', status: 'answered' },
            },
            {
                questions: 1,
                approvals: 1,
                approvalsByKind: { tool_call: 1 },
                request: 'нет',
            },
        ),
    );

    // Запрос подтверждения требует адресного чтения.
    problems.push(
        ...checkQueueEvent(
            QUEUES_FIXTURE,
            {
                seq: 5,
                type: 'approval.requested',
                occurred_at: null,
                payload: {
                    entity_id: 'a-2',
                    kind: 'task_acceptance',
                    task_id: 't-1',
                    status: 'pending',
                },
            },
            {
                questions: 1,
                approvals: 1,
                approvalsByKind: { tool_call: 1 },
                request: 'approvals',
            },
        ),
    );

    // Данные подтверждения добавляются в список, счётчик по видам пересчитывается.
    const withApproval = mergeApproval(QUEUES_FIXTURE, {
        id: 'a-2',
        kind: 'task_acceptance',
        status: 'pending',
        tool_name: null,
        summary: 'Результат готов к проверке',
        task_id: 't-1',
        step_id: 's-1',
        requested_at: '2026-01-01T10:05:00Z',
        expires_at: '2026-01-01T12:05:00Z',
        decided_at: null,
        decided_by: null,
        comment: null,
        project_id: 'p-1',
        session_id: 's-1',
        turn_id: 'tu-1',
        tool_call_id: null,
        arguments: null,
    });
    if (withApproval.approvals.length !== 2) {
        problems.push(
            'после чтения данных подтверждений в списке ' + withApproval.approvals.length,
        );
    }
    if (withApproval.counts.approvals_by_kind['task_acceptance'] !== 1) {
        problems.push('счётчик подтверждений вида task_acceptance не посчитан');
    }

    // Решение человека убирает подтверждение и уменьшает счётчик по видам.
    problems.push(
        ...checkQueueEvent(
            QUEUES_FIXTURE,
            {
                seq: 6,
                type: 'approval.approved',
                occurred_at: null,
                payload: { entity_id: 'a-1', kind: 'tool_call', status: 'approved' },
            },
            {
                questions: 1,
                approvals: 0,
                approvalsByKind: { tool_call: 0 },
                request: 'нет',
            },
        ),
    );

    // Уведомление о вопросе требует перечитывания очереди: проект в нём неизвестен.
    problems.push(
        ...checkQueueEvent(
            QUEUES_FIXTURE,
            {
                seq: 3,
                type: 'notification.created',
                occurred_at: null,
                payload: { entity_id: 'n-1', kind: 'question_asked', question_id: 'q-2' },
            },
            {
                questions: 1,
                approvals: 1,
                request: 'full',
            },
        ),
    );

    // Пустая очередь: счётчики нулевые, событие ничего не ломает.
    const empty = emptyQueues();
    if (empty.counts.questions !== 0 || empty.counts.approvals !== 0) {
        problems.push('пустая очередь: счётчики не нулевые');
    }
    problems.push(
        ...checkQueueEvent(empty, asked, {
            questions: 0,
            approvals: 0,
            request: 'questions',
        }),
    );

    return problems;
}

/**
 * План с циклом: доработка ноды и отклонение человеком (D6).
 *
 * Цикл замыкают два ребра: `rework` ведёт ноду в себя, `human_reject` —
 * к стартовой ноде. Оба обходятся сбоку и в длине пути не участвуют.
 */
export const WORKFLOW_PLAN_WITH_CYCLE = {
    start: 'ask',
    nodes: [
        { key: 'ask', type: 'question', title: 'Уточнение требований', question: 'Какой вариант?' },
        { key: 'work', type: 'agent', title: 'Реализация', role: 'developer' },
        { key: 'review', type: 'agent', title: 'Проверка', role: 'tester' },
        { key: 'accept', type: 'human_approval', title: 'Приёмка' },
    ],
    edges: [
        { from_key: 'ask', to_key: 'work', condition: 'success' },
        { from_key: 'work', to_key: 'review', condition: 'success' },
        { from_key: 'review', to_key: 'accept', condition: 'success' },
        { from_key: 'work', to_key: 'work', condition: 'rework' },
        { from_key: 'accept', to_key: 'ask', condition: 'human_reject' },
    ],
    limits: { cost_usd: 5, tokens: 200000, max_iterations: 20, max_rework: 3 },
};

/**
 * План с двумя нодами в одном слое: порядок в слое — по ключу ноды (D6).
 */
export const WORKFLOW_PLAN_WITH_LAYER = {
    start: 'root',
    nodes: [
        { key: 'root', type: 'agent', title: 'Старт', role: 'ceo' },
        { key: 'beta', type: 'agent', title: 'Бета', role: 'developer' },
        { key: 'alpha', type: 'agent', title: 'Альфа', role: 'developer' },
    ],
    edges: [
        { from_key: 'root', to_key: 'beta', condition: 'success' },
        { from_key: 'root', to_key: 'alpha', condition: 'failure' },
    ],
    limits: {},
};

/**
 * Попытка ноды для проверок статуса.
 *
 * @param {string} nodeKey
 * @param {number} number номер попытки
 * @param {string} status статус попытки
 * @param {object} extra остальные поля попытки
 * @returns {object}
 */
function workflowAttempt(nodeKey, number, status, extra) {
    return {
        id: nodeKey + '-' + number,
        node_key: nodeKey,
        node_type: 'agent',
        role_key: 'developer',
        attempt_number: number,
        status: status,
        outcome: null,
        error_code: null,
        step_id: null,
        session_id: null,
        turn_id: null,
        started_at: null,
        finished_at: null,
        ...extra,
    };
}

/**
 * Инварианты статуса ноды: статус выводится по попыткам ноды (D5).
 *
 * @param {object} definition план
 * @param {Array<object>} attempts попытки прогона
 * @param {object} expected ожидаемые статус, код отказа и число попыток
 * @returns {string[]} замечания
 */
export function checkNodeStatus(definition, attempts, expected) {
    const problems = [];
    const states = deriveNodeStates(definition, attempts);
    const state = states.find((item) => item.key === expected.key);
    if (!state) {
        problems.push('нода ' + expected.key + ' без состояния');
        return problems;
    }
    if (state.status !== expected.status) {
        problems.push(
            'статус ноды ' + expected.key + ': ' + state.status + ', ожидалось ' + expected.status,
        );
    }
    if ((state.errorCode ?? null) !== (expected.errorCode ?? null)) {
        problems.push(
            'код отказа ноды ' +
                expected.key +
                ': ' +
                state.errorCode +
                ', ожидалось ' +
                expected.errorCode,
        );
    }
    if (state.attemptCount !== expected.attemptCount) {
        problems.push(
            'число попыток ноды ' +
                expected.key +
                ': ' +
                state.attemptCount +
                ', ожидалось ' +
                expected.attemptCount,
        );
    }
    return problems;
}

/**
 * Инварианты раскладки графа: слои, порядок в слое и обходные маршруты (D6).
 *
 * @param {object} layout раскладка
 * @param {object} expected ожидаемые слои нод
 * @returns {string[]} замечания
 */
export function checkGraphLayout(layout, expected) {
    const problems = [];
    for (const [key, layer] of Object.entries(expected.layers)) {
        const node = layout.nodes.find((item) => item.key === key);
        if (!node) {
            problems.push('нода ' + key + ' без положения');
            continue;
        }
        if (node.layer !== layer) {
            problems.push('слой ноды ' + key + ': ' + node.layer + ', ожидалось ' + layer);
        }
    }

    // Порядок в слое — по ключу ноды: ноды одного слоя стоят по ключу сверху вниз.
    const byLayer = new Map();
    for (const node of layout.nodes) {
        const list = byLayer.get(node.layer) ?? [];
        list.push(node);
        byLayer.set(node.layer, list);
    }
    for (const [layer, nodes] of byLayer) {
        const byPosition = [...nodes].sort((left, right) => left.y - right.y);
        const keys = byPosition.map((node) => node.key);
        const sorted = [...keys].sort();
        if (keys.join(',') !== sorted.join(',')) {
            problems.push('порядок нод слоя ' + layer + ' не по ключу: ' + keys.join(','));
        }
    }

    if (layout.nodes.length === 0) {
        problems.push('раскладка без нод');
        return problems;
    }
    const gridRight = Math.max(...layout.nodes.map((node) => node.x + node.width));

    for (const edge of layout.edges) {
        // Условия rework и human_reject обходят сбоку, остальные идут по потоку.
        const shouldBypass = edge.condition === 'rework' || edge.condition === 'human_reject';
        if (edge.bypass !== shouldBypass) {
            problems.push('ребро по условию ' + edge.condition + ' неверно помечено обходным');
        }
        const points = edge.points.split(' ').map((point) => point.split(',').map(Number));
        const xs = points.map((point) => point[0]);
        if (edge.bypass) {
            if (Math.max(...xs) <= gridRight) {
                problems.push(
                    'обходное ребро ' +
                        edge.fromKey +
                        '->' +
                        edge.toKey +
                        ' не идёт сбоку от сетки нод',
                );
            }
        } else if (points.length !== 4) {
            problems.push(
                'обычное ребро ' +
                    edge.fromKey +
                    '->' +
                    edge.toKey +
                    ' без ломаной из четырёх точек',
            );
        }
    }
    return problems;
}

/**
 * Проверки статуса ноды и раскладки графа (D5, D6).
 *
 * @returns {string[]} замечания
 */
export function runWorkflowGraphChecks() {
    const problems = [];
    const single = {
        start: 'n1',
        nodes: [{ key: 'n1', type: 'agent', title: 'Нода', role: 'developer' }],
        edges: [],
        limits: {},
    };

    // Статус ноды по попыткам: все случаи контракта (D5).
    const cases = [
        { status: null, expected: 'pending' },
        { status: 'queued', expected: 'pending' },
        { status: 'running', expected: 'running' },
        { status: 'waiting_human', expected: 'waiting_human' },
        { status: 'succeeded', expected: 'succeeded' },
        { status: 'failed', expected: 'failed' },
        { status: 'cancelled', expected: 'cancelled' },
    ];
    for (const testCase of cases) {
        const attempts =
            testCase.status === null
                ? []
                : [
                      workflowAttempt('n1', 1, testCase.status, {
                          error_code: testCase.status === 'failed' ? 'provider_unavailable' : null,
                      }),
                  ];
        problems.push(
            ...checkNodeStatus(single, attempts, {
                key: 'n1',
                status: testCase.expected,
                errorCode: testCase.status === 'failed' ? 'provider_unavailable' : null,
                attemptCount: attempts.length,
            }),
        );
    }

    // Повторная попытка: последняя попытка перекрывает исход предыдущей (D5).
    problems.push(
        ...checkNodeStatus(
            single,
            [
                workflowAttempt('n1', 1, 'failed', {
                    outcome: 'failure',
                    error_code: 'provider_unavailable',
                }),
                workflowAttempt('n1', 2, 'running'),
            ],
            { key: 'n1', status: 'running', errorCode: null, attemptCount: 2 },
        ),
    );
    problems.push(
        ...checkNodeStatus(
            single,
            [
                workflowAttempt('n1', 1, 'failed', {
                    outcome: 'failure',
                    error_code: 'provider_unavailable',
                }),
                workflowAttempt('n1', 2, 'succeeded', { outcome: 'success' }),
            ],
            { key: 'n1', status: 'succeeded', errorCode: null, attemptCount: 2 },
        ),
    );

    // Раскладка плана с циклом: слои и обходные маршруты (D6).
    problems.push(
        ...checkGraphLayout(layoutWorkflowGraph(WORKFLOW_PLAN_WITH_CYCLE), {
            layers: { ask: 0, work: 1, review: 2, accept: 3 },
        }),
    );

    // Порядок в слое — по ключу ноды (D6).
    problems.push(
        ...checkGraphLayout(layoutWorkflowGraph(WORKFLOW_PLAN_WITH_LAYER), {
            layers: { root: 0, alpha: 1, beta: 1 },
        }),
    );

    // Переход ноды: ребро помечено пройденным по исходу последней попытки (D5).
    const edgeStates = deriveEdgeStates(WORKFLOW_PLAN_WITH_CYCLE, [
        workflowAttempt('ask', 1, 'succeeded', { outcome: 'success' }),
        workflowAttempt('work', 1, 'failed', { outcome: 'rework' }),
    ]);
    const reworkEdge = edgeStates.find(
        (edge) => edge.fromKey === 'work' && edge.condition === 'rework',
    );
    if (!reworkEdge || !reworkEdge.bypass || !reworkEdge.taken) {
        problems.push('ребро доработки не помечено пройденным');
    }
    const successEdge = edgeStates.find(
        (edge) => edge.fromKey === 'ask' && edge.condition === 'success',
    );
    if (!successEdge || successEdge.bypass || !successEdge.taken) {
        problems.push('ребро успеха не помечено пройденным');
    }

    return problems;
}

/**
 * Проверка ключей поверхностей: реестр и список ассистента совпадают.
 *
 * @returns {string[]} замечания
 */
export function runSurfaceKindChecks() {
    return checkSurfaceKinds(SURFACE_KEYS, SURFACE_KINDS);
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
 * Ответ маршрута метрик COO: окно, свежесть проекции и ряды по разрезам (D4, D6).
 */
export const METRICS_RESPONSE = {
    project_id: 'pr-1',
    window_start: '2026-12-01T00:00:00Z',
    window_end: '2026-12-07T00:00:00Z',
    consistency: 'eventual',
    lag_events: 12,
    base_seq: 4200,
    series: [
        {
            metric_key: 'cycle_time',
            dimension: 'developer',
            count: 8,
            sum_value: 160,
            mean: 20,
            p50: 18,
            p90: 30,
            histogram: null,
        },
        {
            metric_key: 'cycle_time',
            dimension: 'analyst',
            count: 5,
            sum_value: 100,
            mean: 20,
            p50: 22,
            p90: 26,
            histogram: null,
        },
        {
            metric_key: 'rework_rate',
            dimension: '',
            count: 13,
            sum_value: 2,
            mean: 0.15,
            p50: 0,
            p90: 1,
            histogram: null,
        },
        {
            metric_key: 'human_wait',
            dimension: 'question',
            count: 4,
            sum_value: 400,
            mean: 100,
            p50: 90,
            p90: 120,
            histogram: null,
        },
        {
            metric_key: 'task_cost',
            dimension: 'task-1',
            count: 1,
            sum_value: 1.5,
            mean: 1.5,
            p50: 1.5,
            p90: 1.5,
            histogram: null,
        },
        {
            metric_key: 'failure_reason',
            dimension: 'timeout',
            count: 3,
            sum_value: 3,
            mean: 1,
            p50: 1,
            p90: 1,
            histogram: null,
        },
    ],
};

/**
 * Ответ маршрута находок: вид, серьёзность и признак предварительности (D6).
 */
export const FINDINGS_RESPONSE = {
    project_id: 'pr-1',
    findings: [
        {
            id: 'f-1',
            kind: 'stuck',
            severity: 'warning',
            status: 'open',
            subject_type: 'task',
            subject_id: 'task-1',
            task_id: 'task-1',
            run_id: null,
            metric_key: null,
            observed_value: null,
            baseline_value: null,
            threshold: 3600,
            evidence: {},
            tentative: true,
            detected_at: '2026-12-06T10:00:00Z',
        },
        {
            id: 'f-2',
            kind: 'rework_spike',
            severity: 'critical',
            status: 'open',
            subject_type: 'project',
            subject_id: 'pr-1',
            task_id: null,
            run_id: null,
            metric_key: 'rework_rate',
            observed_value: 0.4,
            baseline_value: 0.1,
            threshold: 0.3,
            evidence: {},
            tentative: false,
            detected_at: '2026-12-06T11:00:00Z',
        },
    ],
};

/** Ответ списка предложений улучшения. */
export const IMPROVEMENTS_RESPONSE = [
    {
        id: 'imp-1',
        workspace_id: 'ws-1',
        project_id: 'pr-1',
        title: 'Разгрузить очередь приёмки',
        summary: 'Задачи ждут приёмки дольше суток.',
        status: 'proposed',
        severity: 'warning',
        findings_count: 2,
        task_id: null,
        result_task_id: null,
        created_at: '2026-12-06T12:00:00Z',
        decided_at: null,
    },
];

/** Ответ карточки предложения улучшения с доказательствами и находками (D7). */
export const IMPROVEMENT_CARD = {
    id: 'imp-1',
    workspace_id: 'ws-1',
    project_id: 'pr-1',
    title: 'Разгрузить очередь приёмки',
    summary: 'Задачи ждут приёмки дольше суток.',
    problem: 'Очередь приёмки растёт быстрее, чем её разбирают.',
    status: 'accepted',
    severity: 'warning',
    finding_ids: ['f-1', 'f-2'],
    evidence: {
        analysis_id: 'an-1',
        window: { start: '2026-12-01T00:00:00Z', end: '2026-12-07T00:00:00Z' },
        base_seq: 4200,
        consistency: 'eventual',
        findings_count: 2,
        severity: 'warning',
        findings: [
            { finding_id: 'f-1', kind: 'stuck', severity: 'warning' },
            { finding_id: 'f-2', kind: 'rework_spike', severity: 'critical' },
        ],
        metrics: [{ metric_key: 'human_wait', dimension: 'question', count: 4 }],
    },
    task_id: null,
    result_task_id: null,
    created_by_user_id: 'user-1',
    decided_by: 'user-2',
    decided_at: '2026-12-06T13:00:00Z',
    decision_comment: 'Берём в работу.',
    created_at: '2026-12-06T12:00:00Z',
    updated_at: '2026-12-06T13:00:00Z',
    findings: [
        {
            id: 'f-1',
            analysis_id: 'an-1',
            kind: 'stuck',
            severity: 'warning',
            status: 'open',
            subject_type: 'task',
            subject_id: 'task-1',
            task_id: 'task-1',
            run_id: null,
            metric_key: null,
            observed_value: null,
            baseline_value: null,
            threshold: 3600,
            tentative: true,
            detected_at: '2026-12-06T10:00:00Z',
        },
    ],
};

/**
 * Инварианты метрик COO: свежесть проекции, порядок строк и значения блоков (D4, D6).
 *
 * @param {object} metrics разобранный ответ метрик
 * @param {Array<object>} blocks блоки дашборда
 * @returns {string[]} замечания
 */
export function checkCooMetrics(metrics, blocks) {
    const problems = [];
    if (metrics.consistency !== 'current' && metrics.consistency !== 'eventual') {
        problems.push('согласованность чтения метрик не распознана: ' + metrics.consistency);
    }
    if (metrics.lag_events < 0) {
        problems.push('отставание проекции отрицательное: ' + metrics.lag_events);
    }

    const cycle = blocks.find((block) => block.key === 'cycle_time');
    if (cycle) {
        for (let index = 1; index < cycle.rows.length; index += 1) {
            const previous = cycle.rows[index - 1].value ?? Number.NEGATIVE_INFINITY;
            const current = cycle.rows[index].value ?? Number.NEGATIVE_INFINITY;
            if (current > previous) {
                problems.push('строки цикла по типам нод не отсортированы по убыванию');
                break;
            }
        }
        if (cycle.dimensionLabel !== 'Тип ноды') {
            problems.push('разрез цикла назван не типами нод: ' + cycle.dimensionLabel);
        }
    }

    const rework = blocks.find((block) => block.key === 'rework_rate');
    if (rework && rework.rows.length > 0) {
        const row = rework.rows[0];
        const expected = row.count > 0 ? row.sum / row.count : null;
        if (row.value !== expected) {
            problems.push('доля переделок посчитана неверно: ' + row.value);
        }
        if (rework.total !== expected) {
            problems.push('итог блока переделок не совпадает с долей: ' + rework.total);
        }
    }

    const cost = blocks.find((block) => block.key === 'task_cost');
    if (cost) {
        const expected = cost.rows.reduce((total, row) => total + row.sum, 0);
        if (cost.total !== expected) {
            problems.push('итог стоимости не совпадает с суммой строк: ' + cost.total);
        }
    }

    const failures = blocks.find((block) => block.key === 'failure_reason');
    if (failures && failures.rows.length > 0) {
        const row = failures.rows[0];
        if (row.value !== row.count) {
            problems.push('причина отказа показана не числом случаев: ' + row.value);
        }
    }

    return problems;
}

/**
 * Инварианты состава дашборда: у каждой метрики с рядами есть блок и наоборот.
 *
 * @param {object} metrics разобранный ответ метрик
 * @param {Array<object>} blocks блоки дашборда
 * @returns {string[]} замечания
 */
export function checkCooBlocks(metrics, blocks) {
    const problems = [];
    const answered = new Set(metrics.series.map((series) => series.metric_key));
    const shown = new Set(blocks.map((block) => block.key));
    for (const key of answered) {
        if (!shown.has(key)) {
            problems.push('метрика без блока в дашборде: ' + key);
        }
    }
    for (const key of shown) {
        if (!answered.has(key)) {
            problems.push('блок дашборда без метрики в ответе: ' + key);
        }
    }
    return problems;
}

/**
 * Инварианты находок: предмет, вид и признак предварительности (D6).
 *
 * @param {Array<object>} findings разобранные находки
 * @returns {string[]} замечания
 */
export function checkCooFindings(findings) {
    const problems = [];
    for (const finding of findings) {
        if (!finding.id) {
            problems.push('находка без идентификатора');
        }
        if (!finding.kind) {
            problems.push('находка без вида: ' + finding.id);
        }
        if (typeof finding.tentative !== 'boolean') {
            problems.push('признак предварительности не логический: ' + finding.id);
        }
        if (!finding.detected_at) {
            problems.push('находка без времени обнаружения: ' + finding.id);
        }
    }
    return problems;
}

/**
 * Инварианты карточки предложения: права на решение, конвертация и доказательства (D7, D8, D9).
 *
 * @param {object} card разобранная карточка
 * @param {Array<object>} rows строки доказательств
 * @returns {string[]} замечания
 */
export function checkImprovementCard(card, rows) {
    const problems = [];
    if (canDecideImprovement(card.status) !== (card.status === 'proposed')) {
        problems.push('решение доступно не по статусу proposed: ' + card.status);
    }
    if (canConvertImprovement(card.status) !== (card.status === 'accepted')) {
        problems.push('превращение в задачу доступно не по статусу accepted: ' + card.status);
    }
    const ids = new Set(card.finding_ids);
    for (const finding of card.findings) {
        if (!ids.has(finding.id)) {
            problems.push('находка карточки не указана среди идентификаторов: ' + finding.id);
        }
    }
    for (const row of rows) {
        if (!row.label || !row.value) {
            problems.push('строка доказательств без подписи или значения');
            break;
        }
    }
    return problems;
}

/**
 * Инварианты списка предложений: предмет строки и порядок чтения.
 *
 * @param {Array<object>} items разобранный список
 * @returns {string[]} замечания
 */
export function checkImprovementList(items) {
    const problems = [];
    for (const item of items) {
        if (!item.id) {
            problems.push('предложение без идентификатора');
        }
        if (!item.title) {
            problems.push('предложение без названия: ' + item.id);
        }
    }
    return problems;
}

/**
 * Проверки логики поверхностей COO и предложений улучшения.
 *
 * @returns {string[]} замечания
 */
export function runCooChecks() {
    const problems = [];

    const metrics = normalizeCooMetrics(METRICS_RESPONSE);
    const blocks = buildMetricBlocks(metrics);
    problems.push(...checkCooMetrics(metrics, blocks));
    problems.push(...checkCooBlocks(metrics, blocks));

    const findings = normalizeCooFindings(FINDINGS_RESPONSE);
    problems.push(...checkCooFindings(findings.findings));

    const items = normalizeImprovementList(IMPROVEMENTS_RESPONSE);
    problems.push(...checkImprovementList(items));

    const card = normalizeImprovementCard(IMPROVEMENT_CARD);
    const rows = evidenceRows(card.evidence);
    problems.push(...checkImprovementCard(card, rows));

    const path = improvementPath('ws-1', 'pr-1', 'imp-1');
    if (path !== '/workspaces/ws-1/projects/pr-1/improvements/imp-1') {
        problems.push('адрес карточки предложения собран неверно: ' + path);
    }

    // Уведомление о предложении ведёт на карточку предложения, остальные — на задачу.
    const impNotification = {
        id: 'n-1',
        kind: 'imp_proposed',
        task_id: null,
        imp_id: 'imp-1',
        created_at: '2026-12-06T12:00:00Z',
        read_at: null,
    };
    const impTarget = notificationPath(impNotification, {
        workspace_id: 'ws-1',
        project_id: 'pr-1',
        id: 'imp-1',
    });
    if (impTarget !== '/workspaces/ws-1/projects/pr-1/improvements/imp-1') {
        problems.push('уведомление о предложении ведёт не на карточку предложения: ' + impTarget);
    }

    const taskNotification = {
        id: 'n-2',
        kind: 'task_done',
        task_id: 'task-9',
        imp_id: null,
        created_at: '2026-12-06T12:00:00Z',
        read_at: null,
    };
    const taskTarget = notificationPath(taskNotification, {
        workspace_id: 'ws-1',
        project_id: 'pr-1',
        id: 'task-9',
    });
    if (taskTarget !== '/workspaces/ws-1/projects/pr-1/tasks/task-9') {
        problems.push('уведомление о задаче ведёт не на поверхность задачи: ' + taskTarget);
    }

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
            {
                afterCursor: 'latest',
                lastEventId: null,
                cursorAtRequest: 'latest',
                eventsBefore: 0,
            },
            {
                afterCursor: 'latest',
                lastEventId: null,
                cursorAtRequest: 'latest',
                eventsBefore: 3,
            },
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

    const wrongCount = checkQueueEvent(
        QUEUES_FIXTURE,
        {
            seq: 2,
            type: 'question.asked',
            occurred_at: null,
            payload: { entity_id: 'q-2', project_id: 'p-1' },
        },
        { questions: 99, approvals: 1 },
    );
    if (wrongCount.length === 0) {
        problems.push('self-test: проверка очередей не заметила неверный счётчик');
    }
    if (
        checkQueueEvent(
            QUEUES_FIXTURE,
            {
                seq: 2,
                type: 'question.asked',
                occurred_at: null,
                payload: { entity_id: 'q-2', project_id: 'p-1' },
            },
            { questions: 1, approvals: 1, request: 'questions' },
        ).length !== 0
    ) {
        problems.push('self-test: проверка очередей не заметила верное обновление');
    }

    if (checkSurfaceKinds(SURFACE_KEYS, ['board']).length === 0) {
        problems.push('self-test: проверка поверхностей не заметила неполный список');
    }

    const metrics = normalizeCooMetrics(METRICS_RESPONSE);
    const brokenBlocks = buildMetricBlocks(metrics).map((block) =>
        block.key === 'rework_rate' ? { ...block, total: 1 } : block,
    );
    if (checkCooMetrics(metrics, brokenBlocks).length === 0) {
        problems.push('self-test: проверка метрик не заметила неверный итог доли переделок');
    }

    const droppedFinding = normalizeCooFindings({
        project_id: 'pr-1',
        findings: [{ id: 'f-3', severity: 'info' }],
    });
    if (droppedFinding.findings.length !== 0) {
        problems.push('self-test: находка без вида не отброшена при разборе ответа');
    }

    if (canDecideImprovement('accepted') || canConvertImprovement('proposed')) {
        problems.push('self-test: решение и конвертация проверены не по статусу предложения');
    }

    const droppedImprovement = normalizeImprovementList([{ title: 'Без идентификатора' }]);
    if (droppedImprovement.length !== 0) {
        problems.push('self-test: предложение без идентификатора не отброшено при разборе ответа');
    }

    const single = {
        start: 'n1',
        nodes: [{ key: 'n1', type: 'agent', title: 'Нода', role: 'developer' }],
        edges: [],
        limits: {},
    };
    if (
        checkNodeStatus(single, [workflowAttempt('n1', 1, 'succeeded')], {
            key: 'n1',
            status: 'failed',
            errorCode: null,
            attemptCount: 1,
        }).length === 0
    ) {
        problems.push('self-test: проверка статуса ноды не заметила неверный статус');
    }
    if (
        checkGraphLayout(layoutWorkflowGraph(WORKFLOW_PLAN_WITH_CYCLE), {
            layers: { ask: 5 },
        }).length === 0
    ) {
        problems.push('self-test: проверка раскладки не заметила неверный слой');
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
    problems.push(...runQueueChecks());
    problems.push(...runWorkflowGraphChecks());
    problems.push(...runSurfaceKindChecks());
    problems.push(...runCooChecks());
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
