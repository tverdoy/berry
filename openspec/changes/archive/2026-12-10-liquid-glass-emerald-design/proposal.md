# Proposal

## Why

Первый редизайн `berry` (`premium-dither-frontend`, Dither/Bitmap) собрал цельный каркас и сильную типографику, но визуально интерфейс перегружен острыми прямоугольными «коробками» (`1–2px` радиусы, жёсткие смещённые тени `2–4px`, угловые засечки в графе), а тёплая желтоватая шкала бумаги и оранжево-жёлтый primary-акцент (`#FF4F00`) воспринимаются как шаблонный «AI-слоп». Нужна системная переработка всех экранов, поверхностей и компонентов: переход к выраженной скруглённой геометрии, слоистому материалу «Жидкое стекло» (Liquid Glass) и чистому изумрудно-зелёному primary-цвету на нейтральной чёрно-белой палитре с сохранением фирменной ДНК `berry` (битмап-глифы, `Berry Pixel` в акцентах и деликатный дизеринг на холстах).

## What Changes

- **Обновлённый визуальный язык «Liquid Glass + Dither DNA» (`design-language`).**
  - **BREAKING (палитра и семантика):** тёплая бежево-угольная шкала и оранжево-жёлтый акцент `#FF4F00` полностью заменяются нейтральной чёрно-белой шкалой (чистый светлый холст и нейтральный обсидиановый тёмный без чистого `#000000`) и единым чистым изумрудно-зелёным primary-цветом (Emerald). Главные действия, активная навигация и состояния ожидания человека (`waiting_human`, вопросы, подтверждения, приёмка, счётчики очередей) переводятся на единый изумрудный акцент без жёлтых и оранжевых оттенков; завершённые статусы (`done`/`ok`) отделяются спокойным приглушённым оттенком и собственным глифом.
  - **BREAKING (геометрия и материалы):** вместо жёстких квадратных рамок (`1–2px`), плоских смещённых теней (`2px 2px 0`) и запрета `backdrop-filter` вводится концентрическая шкала скруглений (`8px`–`24px` + pill) и слой управляемых материалов «Жидкое стекло» (полупрозрачные поверхности с `backdrop-filter: blur() saturate()`, световой спекулярной кромкой, мягкой оптической глубиной, фолбэком при отсутствии `backdrop-filter` и поддержкой `prefers-reduced-transparency`).
  - **Сохранение ДНК `berry`:** 8×8 битмап-глифы статусов, пиксельный шрифт `Berry Pixel` в бренде, микрозаголовках разделов и крупных метриках, а также упорядоченный дизеринг Bayer в скелетонах, холстах, полосах прогресса и иллюстрации экрана входа сохраняются и адаптируются к скруглённой стеклянной эстетике.
  - **BREAKING (автоматическая проверка дизайн-системы):** `frontend/e2e/design-system-check.mjs` и `frontend/e2e/design-system.spec.ts` переводятся с запрета размытия и плоских теней на проверку токенизированного стекла, допустимых радиусов, изумрудного акцента, нейтральной чёрно-белой шкалы и контрастности WCAG AA (включая композитную контрастность поверх полупрозрачных стеклянных слоёв).
- **Слоистый Liquid Glass в каркасе и публичных экранах (`app-shell`).**
  - Боковая навигация, триггер и диалог палитры команд `⌘K`, справка хоткеев `?`, поповеры, меню темы, панель уведомлений, тосты и подсказки получают скруглённую геометрию и материал «Жидкое стекло» с изумрудными индикаторами активности и счётчиками.
  - Публичные экраны входа, первичной установки, приглашения (`AuthShell`, `DitherArt`) и 404 (`NotFoundPage`), а также `theme-color` и SVG-фавикон в `frontend/index.html` переводятся на нейтральную чёрно-белую палитру, изумрудный акцент и стеклянные панели.
- **Сквозная переработка всех страниц, ассистента и поверхностей (`surface-presentation`).**
  - Все 10 поверхностей проекта (`board`, `task`, `workflow-graph`, `artifacts`, `human-queues`, `coo`, `improvements`, `improvement`, `project-settings`, `project-tools`), панель ассистента и все экраны workspace (`workspaces`, `projects`, `model-providers`, `members`, `invites`, `sessions`, `tokens`) перерабатываются комплексно: концентрические скругления на карточках, колонках, формах, фильтрах, бейджах и SVG-нодах графа (без квадратных угловых засечек); «Жидкое стекло» на шапке и парящем композере ассистента, карточках решений человека (HITL), панелях триажа, PR/ссылках и служебных тулбарах; сохранение высокой контрастности и чистой читаемости в плотных зонах чтения (переписка, код, unified diff, таблицы, поля ввода).
- Поведение API backend, права доступа, SSE-потоки, маршрутизация и семантические `data-testid` / доступные роли для e2e не меняются.

## Capabilities

### New Capabilities
- `design-language`: обновлённый визуальный язык «Liquid Glass + Dither DNA» — нейтральная чёрно-белая палитра с чистым изумрудным primary-цветом (без жёлтого/оранжевого), концентрическая скруглённая геометрия, слоистые материалы «Жидкое стекло» с деградацией и доступностью, сохранённые битмап-глифы, шрифтовая система, деликатный дизеринг и автоматическая проверка токенов и контраста.
- `app-shell`: визуальный контракт глобального каркаса и публичных экранов — стеклянная боковая панель со скруглённой навигацией и изумрудными маркерами, стеклянные оверлеи (`⌘K`, диалоги, поповеры, уведомления, тосты), брендированные экраны входа/приглашения/404 и метаданные приложения.
- `surface-presentation`: визуальный контракт всех поверхностей проекта, панели ассистента и экранов workspace — слоистый Liquid Glass на фокусе, HITL-карточках и парящих элементах, скруглённая геометрия карточек, колонок, форм и SVG-графа, высококонтрастные зоны чтения данных и кода, единая изумрудная семантика действий и ожиданий человека.

### Modified Capabilities
<!-- Изменений нормативных требований существующих главных спек в openspec/specs/ нет: поведение office-shell и agent-chat сохраняется без изменений. -->

## Impact

- **Дизайн-система и ассеты:** `frontend/index.html`, `frontend/src/design/tokens.css`, новый слой `frontend/src/design/glass.css`, `frontend/src/design/components.css`, `frontend/src/design/overlays.css`, `frontend/src/design/dither.css`, `frontend/src/design/patterns.css`, `frontend/src/design/global.css`, `frontend/src/design/components/{DitherArt,Dialog,Popover,Toast,ConfirmDialog,Tooltip,Card,Button,Badge,EmptyState,StatusLabel,StatusGlyph}.tsx`, витрина `frontend/src/design/preview/`.
- **Каркас и публичные экраны:** `frontend/src/app/layout/{AppLayout,OfficeLayout,NotificationsMenu}.tsx`, `frontend/src/app/layout/{app-layout,office-layout,notifications}.css`, `frontend/src/app/commands/{CommandPalette.tsx,command-palette.css}`, `frontend/src/app/{NotFoundPage.tsx,not-found.css}`, `frontend/src/features/auth/{AuthShell.tsx,auth.css}`.
- **Ассистент, workspace и все поверхности:** `frontend/src/assistant/**`, `frontend/src/features/workspace.css` и `frontend/src/features/{workspaces,projects,members,invites,tokens}/**`, а также стили и разметка всех каталогов `frontend/src/surfaces/{board,task,workflow-graph,artifacts,human-queues,coo,improvements,project-settings,project-tools,model-providers}/**`.
- **Проверки и тесты:** `frontend/e2e/design-system-check.mjs`, `frontend/e2e/design-system.spec.ts`, Vitest-тесты примитивов `frontend/src/design/components/primitives.test.tsx`, регрессионный прогон `pnpm typecheck && pnpm lint && pnpm build` и Playwright e2e.
- **Документация и связь с активными change:** визуальные требования незаархивированного `openspec/changes/premium-dither-frontend/` (`design-language`, `app-shell`, `surface-presentation`) эволюционно замещаются этим change; при архивации в `openspec/specs/` сводятся требования `liquid-glass-emerald-design` (а `docs/adr/0004-split-screen-surfaces-and-workspace-sse.md` и `frontend/AGENTS.md` синхронизируются в рамках реализации).
- **Зависимости и backend:** новых npm-зависимостей не требуется; backend, API, миграции БД, RBAC и SSE-контракты не затрагиваются.
