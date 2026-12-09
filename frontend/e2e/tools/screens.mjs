/**
 * Снимки экранов для визуального ревью дизайна (не входит в набор e2e).
 *
 * Запуск: node e2e/tools/screens.mjs <каталог> [light|dark]
 * Нужны: запущенный фронтенд (BERRY_E2E_BASE_URL, по умолчанию http://localhost:5173)
 * и владелец установки (BERRY_E2E_OWNER_USERNAME / BERRY_E2E_OWNER_PASSWORD).
 */
import { mkdirSync } from 'node:fs';
import path from 'node:path';

import { chromium } from '@playwright/test';

const BASE_URL = process.env.BERRY_E2E_BASE_URL ?? 'http://localhost:5173';
const USERNAME = process.env.BERRY_E2E_OWNER_USERNAME ?? 'owner';
const PASSWORD = process.env.BERRY_E2E_OWNER_PASSWORD ?? 'owner-password-123';

const outDir = path.resolve(process.argv[2] ?? 'screens');
const scheme = process.argv[3] === 'dark' ? 'dark' : 'light';
const only = process.argv[4] ? new RegExp(process.argv[4]) : null;
mkdirSync(outDir, { recursive: true });

const browser = await chromium.launch();
const context = await browser.newContext({
    viewport: { width: 1512, height: 900 },
    deviceScaleFactor: 1,
    colorScheme: scheme,
    locale: 'ru-RU',
});
const page = await context.newPage();

async function shot(name) {
    if (only && !only.test(name)) {
        return;
    }
    await page.waitForTimeout(900);
    await page.screenshot({ path: path.join(outDir, `${name}-${scheme}.png`) });
    console.log('shot', name);
}

await page.goto(`${BASE_URL}/login`);
await shot('00-login');
await page.getByLabel('Имя пользователя').fill(USERNAME);
await page.getByLabel('Пароль').fill(PASSWORD);
await page.getByRole('button', { name: 'Войти' }).click();
await page.waitForURL(/\/workspaces$/);
await shot('01-workspaces');

const api = context.request;
const workspaces = await (await api.get(`${BASE_URL}/api/workspaces`)).json();
const workspace = workspaces[0];
const wid = workspace.id;
await page.goto(`${BASE_URL}/workspaces/${wid}/projects`);
await shot('02-projects');

const projects = await (await api.get(`${BASE_URL}/api/workspaces/${wid}/projects`)).json();
// Проект с наибольшим числом задач — самый наглядный.
let best = projects[0];
let bestCount = -1;
for (const project of projects.slice(0, 60)) {
    const response = await api.get(`${BASE_URL}/api/projects/${project.id}/tasks`);
    if (!response.ok()) continue;
    const body = await response.json();
    const items = Array.isArray(body) ? body : (body.items ?? []);
    if (items.length > bestCount) {
        best = project;
        bestCount = items.length;
    }
}
const base = `${BASE_URL}/workspaces/${wid}/projects/${best.id}`;
for (const [name, suffix] of [
    ['03-board', '/board'],
    ['05-queues', '/queues/questions'],
    ['07-settings', '/settings'],
    ['08-coo', '/coo'],
    ['09-improvements', '/improvements'],
    ['10-tools', '/tools'],
]) {
    await page.goto(base + suffix);
    await shot(name);
}
const taskResponse = await api.get(`${BASE_URL}/api/projects/${best.id}/tasks`);
if (taskResponse.ok()) {
    const body = await taskResponse.json();
    const items = Array.isArray(body) ? body : (body.items ?? []);
    if (items[0]) {
        await page.goto(`${base}/tasks/${items[0].id}`);
        await shot('04-task');
    }
}

// Задача с артефактом и задача с планом — по проектам workspace (первые совпадения).
let artifactShot = null;
let workflowShot = null;
const wantDeep = !only || only.test('06-artifacts') || only.test('17-workflow');
for (const project of wantDeep ? projects.slice(0, 80) : []) {
    if (artifactShot && workflowShot) break;
    const response = await api.get(`${BASE_URL}/api/projects/${project.id}/tasks`);
    if (!response.ok()) continue;
    const body = await response.json();
    const items = Array.isArray(body) ? body : (body.items ?? []);
    for (const task of items.slice(0, 10)) {
        const projectBase = `${BASE_URL}/workspaces/${wid}/projects/${project.id}`;
        if (!artifactShot) {
            const artifacts = await api.get(`${BASE_URL}/api/tasks/${task.id}/artifacts`);
            if (artifacts.ok()) {
                const list = await artifacts.json();
                const entries = Array.isArray(list) ? list : (list.artifacts ?? list.items ?? []);
                const diff = entries.find((item) => item.kind === 'diff') ?? entries[0];
                if (diff) artifactShot = `${projectBase}/tasks/${task.id}/artifacts/${diff.id}`;
            }
        }
        if (!workflowShot) {
            const plan = await api.get(`${BASE_URL}/api/tasks/${task.id}/workflow`);
            if (plan.ok()) workflowShot = `${projectBase}/tasks/${task.id}/workflow`;
        }
        if (artifactShot && workflowShot) break;
    }
}
if (artifactShot) {
    await page.goto(artifactShot);
    await shot('06-artifacts');
}
if (workflowShot) {
    await page.goto(workflowShot);
    await shot('17-workflow');
}
for (const [name, suffix] of [
    ['11-providers', `/workspaces/${wid}/providers`],
    ['12-members', `/workspaces/${wid}/members`],
    ['13-invites', `/workspaces/${wid}/invites`],
    ['14-sessions', `/workspaces/${wid}/sessions`],
    ['15-tokens', '/tokens'],
    ['16-notfound', '/definitely-missing'],
]) {
    await page.goto(BASE_URL + suffix);
    await shot(name);
}

await browser.close();
