# Design

## Context

Мотивация и границы изменения описаны в `proposal.md`. Реализация опирается на наблюдаемую архитектуру `frontend/` (React 19, TypeScript `strict`, Vite 7, дизайн-система «Liquid Glass + Dither DNA» на трёхслойных CSS-токенах) и внутреннее устройство [`naughtyduk/liquidGL`](https://github.com/naughtyduk/liquidGL) v3.0.0 (`liquid-gl` на npm, MIT):

- **Ограничения `liquid-gl` v3.0.0:**
  - Пакет распространяется как ESM (`export default liquidGL`), не имеет runtime-зависимостей (встроенный оффскринный растеризатор фона), весит `~297` КБ raw / `~61,6` КБ gzip и **не содержит `.d.ts`**.
  - При активации линзы (`liquidGLLens._activate()`) библиотека перезаписывает на целевом DOM-узле `background: transparent`, `backdropFilter: none`, `opacity: 0` и `pointerEvents: none` (если `draggable: false`), а собственный `<canvas>` прикрепляет к ближайшему `fixed`/`sticky`-предку или `document.body`.
  - Автоматический трекер прокрутки в `liquidGL` отслеживает `window.scrollY`, а не `scrollTop` внутренних скролл-контейнеров. В `berry` оболочка `.shell` занимает `100dvh` (`overflow: hidden`), а прокрутка происходит внутри `.shell__main`, `.bd-split__end`, `.assistant-thread` и `.sidebar__scroll`.
  - В Safari возможна нестабильность, если оптический элемент `liquidGL` занимает более `50%` ширины или высоты вьюпорта.
  - Несколько линз на одном `snapshot` и одном `anchor` должны разделять одинаковый `zIndex` для работы на общем GPU-канвасе.
- **Инварианты `berry`:**
  - `design-system-v2`: начальный JS-бандл после route-level code splitting `<= 150` КБ gzip.
  - `design-system-check.mjs`: сканирует не только `.css`, но и `.ts`/`.tsx` — **любые прямые цвета (`#hex`, `rgba(...)`, именованные цвета) и прямые размеры (`px`/`rem`) вне `tokens.css` блокируют CI**; все токены светлой темы обязаны иметь пару в `:root[data-theme='dark']` и `@media (prefers-color-scheme: dark)` и проходить проверку композитного контраста `>= 4.5:1`.
  - `ARCH-FE-001` (`scripts/ai/check_arch.py`): поверхности `frontend/src/surfaces/<A>` не импортируют `surfaces/<B>`; общий код живёт в `frontend/src/design/` или `frontend/src/features/`.
  - `ARCH-FE-002`: в `localStorage` допустимы только несекретные UI-настройки с разрешённым префиксом (`berry:ui:...`).
  - `frontend/e2e/design-system.spec.ts`: проверяет контраст текста (`TEXT_SAMPLES`), видимый фокус, `prefers-reduced-motion`, `prefers-reduced-transparency` и CSS-примитивы на витрине `DesignSystemPreview`.

## Goals / Non-Goals

**Goals:**
- Внедрить настоящее аппаратное преломление `liquid-gl` v3 на WebGPU/WebGL с бесшовной цепочкой деградации `WebGPU → WebGL2 → WebGL1 → CSS backdrop-filter → непрозрачный мат`.
- Изолировать `liquid-gl` за единым безопасным React-примитивом `<LiquidGlass>` и провайдером `<LiquidGlassProvider>`, гарантирующим ненарушимость кликов, ввода текста, фокуса, `data-testid` и корректную очистку при `React.StrictMode` и частых открытиях/закрытиях оверлеев.
- Сохранить начальный JS-бандл `<= 150` КБ gzip через ленивую подгрузку `import('liquid-gl')`.
- Задать прозрачную, аргументированную 3-уровневую матрицу материалов по **всем** страницам, поверхностям и компонентам `berry`.

**Non-Goals:**
- Замена композиторного CSS-стекла на прокручиваемых списках, полновысотном сайдбаре (`100dvh`) или элементах, обновляемых в такт стримингу LLM.
- Использование `draggable: true` или тяжёлого `tilt: true` на рабочих элементах интерфейса (диалоги и контролы `berry` не должны «уплывать» из-под курсора).
- Изменение backend API, SSE, RBAC, маршрутов или существующих `data-testid`.

## Decisions

### D1. Ленивая загрузка `liquid-gl` и разделение бандла (`loader.ts`, `vite.config.ts`)

- **Решение:** установить `liquid-gl@^3.0.0` в `frontend/package.json` и завести локальную декларацию типов `frontend/src/design/liquid-gl/liquid-gl.d.ts`. Ни один модуль приложения не делает статический `import liquidGL from 'liquid-gl'`. Загрузка выполняется только через мемоизированный асинхронный загрузчик `loadLiquidGL()` (`import('liquid-gl')`) внутри `frontend/src/design/liquid-gl/loader.ts` **только тогда**, когда:
  1. среда — браузер с доступным WebGPU или WebGL2/WebGL1 (проверка возможностей без создания лишних контекстов);
  2. отключены `prefers-reduced-transparency: reduce` и `prefers-reduced-motion: reduce`;
  3. пользовательский режим стекла не переключён в `'css'`;
  4. на экране смонтирован хотя бы один экземпляр `<LiquidGlass>`.
- **Сборка Vite:** в `frontend/vite.config.ts` добавляется `build.rollupOptions.output.manualChunks`, выносящий пакет `liquid-gl` в отдельный ленивый чанк `liquid-gl`. Начальный чанк приложения не получает `+61,6` КБ gzip и остаётся в рамках `<= 150` КБ gzip.
- **Альтернативы:**
  - *Статический импорт в `main.tsx`*: отклонено — пробивает бюджет начального бандла и загружает WebGPU/WebGL-шейдеры даже пользователям с `prefers-reduced-transparency` или на экранах без линз.
  - *Подключение `<script src>` с CDN*: отклонено — противоречит политике локального self-hosted продукта без сторонних CDN (`design-language` spec).

### D2. Неразрушающий паттерн фоновой линзы (`<LiquidGlass>` с `content: false`)

Поскольку `liquidGLLens._activate()` принудительно выставляет на `target` стили `opacity: 0`, `background: transparent`, `backdrop-filter: none` и `pointer-events: none`, прямое навешивание `liquidGL` на интерактивный контейнер React (`Dialog`, `CommandPalette`, `Popover`, `Toast`, `button`) ломает клики, выделение текста и тесты.

- **Решение:** компонент `<LiquidGlass>` в `frontend/src/design/liquid-gl/LiquidGlass.tsx` рендерит контейнер-хост с базовым CSS-классом `.bd-glass` (или `.bd-glass-subtle` / `.bd-glass-accent` — мгновенный первый кадр без FOUC) и внутренний неинтерактивный узел-подложку для линзы:
  ```tsx
  <Tag
    className={clsx(fallbackGlassClass, 'bd-liquid-host', className)}
    data-liquid-preset={preset}
    data-liquid-state={state} // 'css' | 'loading' | 'active'
    {...rest}
  >
    <span
      ref={lensRef}
      className="bd-liquid-lens"
      data-liquid-lens-id={lensId}
      aria-hidden="true"
    />
    <div className="bd-liquid-content">{children}</div>
  </Tag>
  ```
- **Слои и стили (`frontend/src/design/liquid-gl/liquid-glass.css`):**
  - `.bd-liquid-host`: `position: relative` (если не `fixed`/`sticky`/`absolute`), `isolation: isolate`; сохраняет концентрический `border-radius`, рамку `--glass-border-*` и внешнюю оптическую тень `--shadow-glass-*`.
  - `.bd-liquid-lens`: `position: absolute; inset: 0; border-radius: inherit; z-index: 0; pointer-events: none;`. Именно на `[data-liquid-lens-id="<lensId>"]` инициализируется `liquidGL({ target, content: false, shadow: false, reveal: 'fade', ... })`.
  - `.bd-liquid-content`: `position: relative; z-index: 3; display: contents;` (или flex/grid-наследование через класс-модификатор, чтобы не ломать существующие flex-раскладки `.bd-dialog`, `.palette`, `.bd-toast`, `.notifications__panel`, `.auth-art__caption`, `.nf-panel` — для этого дочерним элементам `.bd-liquid-host > :not(.bd-liquid-lens)` напрямую задаётся `position: relative; z-index: 3;` без лишней обёртки!).
  - **Ключевое уточнение без лишней обёртки:** отказ от промежуточного `<div className="bd-liquid-content">` в пользу CSS-правила `.bd-liquid-host > :not(.bd-liquid-lens) { position: relative; z-index: 3; }` сохраняет 100% существующих flex/grid-правил (`gap`, `flex-direction`, `align-items`) и все CSS-селекторы прямых потомков!
  - После срабатывания колбэка `on.init(instance)` хост получает `data-liquid-state="active"`: его собственные `backdrop-filter` и `background-image` отключаются (исключается двойное размытие), а `background-color` заменяется лёгкой тонированной защитной вуалью или остаётся в `tint` самой линзы (при этом для расчёта контраста и мгновенного фолбэка при смене состояния CSS-переменная всегда определена).
- **Жизненный цикл и `React.StrictMode`:**
  - Инициализация запускается в `useEffect` с флагом отмены `cancelled` и отложенным `requestAnimationFrame` (чтобы DOM после портала/анимации уже имел финальный `getBoundingClientRect()`).
  - В cleanup `useEffect` вызывается `lens.destroy()`, а при `StrictMode` двойном mount/unmount отменённый промис `loadLiquidGL()` немедленно уничтожает неактуальный инстанс или не вызывает `liquidGL()` вовсе.
  - При провале WebGPU/WebGL или исключении внутри `liquidGL()` компонент бесшумно остаётся в `data-liquid-state="css"` без падения ErrorBoundary.
- **Альтернатива:** оборачивать `target` напрямую с `pointer-events: auto !important` (как в демо `ai-search.html`) — отклонено, так как в React при размонтировании/ререндере inline-стили `liquidGL` (`opacity: 0`, `transition: none`, `background: transparent`) конфликтуют с CSS-анимациями `bd-rise`, Radix/custom focus-trap и E2E-проверками вычисленных стилей.

### D3. Провайдер `<LiquidGlassProvider>`, синхронизация темы и переключатель режима

- **Место в дереве (`frontend/src/app/App.tsx`):** `<LiquidGlassProvider>` монтируется сразу внутри `<ThemeProvider>` (над `<ToastProvider>` и `<BrowserRouter>`), чтобы все порталы (`Toast`, `Dialog`, `CommandPalette`) и страницы имели доступ к контексту. Также подключается в `frontend/src/design/preview/main.tsx` для витрины дизайн-системы.
- **Контракт состояния:**
  - `preference`: `'auto' | 'css'` — хранится в `localStorage` под несекретным ключом `berry:ui:liquid-glass` (разрешён правилом `ARCH-FE-002` в `scripts/ai/check_arch.py` по префиксу `berry:ui:`). По умолчанию `'auto'`.
  - `effectiveMode`: `'optical' | 'css' | 'matte'` — вычисляется реактивно из:
    - `preference === 'css'` → `'css'`;
    - `matchMedia('(prefers-reduced-transparency: reduce)')` → `'matte'`;
    - `matchMedia('(prefers-reduced-motion: reduce)')` → `'css'`;
    - отсутствие WebGPU и WebGL2/WebGL1 (включая `jsdom` в Vitest) → `'css'`;
    - иначе → `'optical'`.
  - `backend`: `'webgpu' | 'webgl2' | 'webgl' | 'css'` — определяется один раз и отображается на витрине `DesignSystemPreview`.
  - `canFluidInteract`: `boolean` — `true` только при `effectiveMode === 'optical'` и `matchMedia('(hover: hover) and (pointer: fine)')`.
  - `requestRecapture(snapshotSelector?: string)` — дебаунсенный (~120 мс) запрос переснимка активных рендереров (для смены маршрута, смены темы `resolved` и завершения pan/zoom графа воркфлоу).
- **Реакция на смену темы (`ThemeProvider`):** при изменении `resolved` (`'light' | 'dark'`) провайдер дожидается следующего кадра (`requestAnimationFrame`), перечитывает CSS-токены `--liquid-tint-*` из `document.documentElement`, вызывает `lens.setTint(nextTint)` на всех зарегистрированных линзах и запускает единый дебаунсенный `captureSnapshot()`.
- **Переключатель в UI (`AppLayout.tsx`):** в существующем поповере `ThemeSwitcher` (меню «Тема» в подвале сайдбара) добавляется разделитель `.bd-menu__separator`, секция «Оптическое стекло» с двумя пунктами `menuitemradio`: `Авто (WebGPU/WebGL)` и `Упрощённое (CSS)`. Аналогичные команды регистрируются в `CommandPalette` (`⌘K`, группа «Действия»).

### D4. Токенизированные оптические пресеты (нулевой хардкод цветов в TS/CSS)

Поскольку `frontend/e2e/design-system-check.mjs` запрещает любые `rgba(...)` и `#hex` во всех `.ts`/`.tsx`/`.css` файлах кроме `frontend/src/design/tokens.css`, **все tint-цвета оптического стекла определяются исключительно в `tokens.css`** (во всех трёх блоках: `:root`, `:root[data-theme='dark']` и `@media (prefers-color-scheme: dark)`):

| Токен в `tokens.css` | Светлая тема | Тёмная тема | Назначение |
|---|---|---|---|
| `--liquid-tint-hero` | `rgba(255, 255, 255, 0.72)` | `rgba(18, 20, 23, 0.74)` | Hero-карточки поверх дизера (`AuthShell`, `NotFoundPage`) |
| `--liquid-tint-overlay` | `rgba(255, 255, 255, 0.82)` | `rgba(22, 24, 28, 0.82)` | Модальные окна и `⌘K` (высокий контраст форм и списков) |
| `--liquid-tint-popover` | `rgba(255, 255, 255, 0.80)` | `rgba(22, 24, 28, 0.80)` | Поповеры, меню темы, панель уведомлений |
| `--liquid-tint-pill` | `rgba(255, 255, 255, 0.78)` | `rgba(22, 24, 28, 0.78)` | Тосты, кнопка возврата ассистента `.office-layout__expand` |
| `--liquid-tint-dock` | `rgba(255, 255, 255, 0.76)` | `rgba(19, 21, 25, 0.78)` | Плавающая панель масштаба графа воркфлоу |
| `--liquid-tint-accent` | `rgba(228, 247, 239, 0.84)` | `rgba(11, 41, 31, 0.82)` | Изумрудный оптический пресет витрины / HITL-акцента |

В `frontend/src/design/liquid-gl/presets.ts` задаются только числовые оптические параметры без цветов (цвет читается функцией `readCssToken('--liquid-tint-...')` из вычисленного стиля `:root`):

| Пресет | `refraction` | `bevelDepth` | `bevelWidth` | `frost` | `aberration` | `specular` | `magnify` | `interaction` | `resolution` |
|---|---:|---:|---:|---:|---:|---|---:|---|---:|
| `hero` | `0.018` | `0.095` | `0.16` | `3.2` | `0.14` | `true` | `1.02` | `'fluid'` (на fine pointer) | `1.5` |
| `overlay` | `0.008` | `0.075` | `0.11` | `5.0` | `0.05` | `true` | `1.0` | `'none'` | `1.25` |
| `popover` | `0.010` | `0.080` | `0.13` | `4.2` | `0.06` | `true` | `1.0` | `'none'` | `1.25` |
| `pill` | `0.014` | `0.090` | `0.18` | `3.0` | `0.10` | `true` | `1.03` | `'fluid'` (на compact pill) | `1.5` |
| `dock` | `0.012` | `0.085` | `0.15` | `3.6` | `0.08` | `true` | `1.02` | `'none'` | `1.5` |
| `accent` | `0.012` | `0.085` | `0.14` | `3.8` | `0.08` | `true` | `1.01` | `'fluid'` (на витрине) | `1.5` |

- **Почему такие калибровки:**
  - На `overlay` и `popover` `magnify: 1.0`, низкий `refraction` (`0.008–0.010`) и высокий `frost` (`4.2–5.0`) + плотный `tint` (`0.80–0.82`) — оптическая фаска и световой блик отчётливо видны по периметру, но текст внутри диалогов, `⌘K` и уведомлений остаётся бритвенно-чётким с контрастом `>= 4.5:1`.
  - На `hero` (`AuthShell` поверх `DitherArt`, `NotFoundPage` поверх `bd-dither--6`) и `pill` (`.office-layout__expand`, `Toast`) чуть выраженнее `bevelDepth`, `aberration` и вязкое взаимодействие `interaction: 'fluid'` (`interactionStrength: 0.35`, `interactionRadius: 0.32`, `interactionViscosity: 0.65`) — создаётся фирменное тактильное ощущение «живого стекла» без мельтешения.
  - `resolution` ограничен `1.25–1.5` (вместо дефолтных `2.0`), что снижает потребление видеопамяти почти вдвое на HiDPI-экранах при сохранении визуальной чёткости за размытием `frost`.
  - `checkPalette()` в `design-system-check.mjs` расширяется проверкой всех `--liquid-tint-*` (наличие в светлой и обеих тёмных ветках, формат `rgba()`, композитный контраст текста `>= 4.5:1`).

### D5. Скоупинг `snapshot`, `zIndex` и изоляция слоёв

- **Локальные `snapshot`-контейнеры вместо `body` везде, где это возможно:**
  - `AuthShell` `.auth-art__caption` → `snapshot=".auth-art"` (захватывается только правая дизер-панель, а не форма входа с паролями!).
  - `NotFoundPage` `.nf-panel` → `snapshot=".nf-screen"`.
  - `WorkflowGraphSurface` контролы масштаба → `snapshot=".wf-graph__flow-stage"`.
  - `DesignSystemPreview` витрина → `snapshot=".bd-preview__liquid-stage"`.
  - Портальные оверлеи (`CommandPalette`, `Dialog`, `Toast`) и боковые поповеры (`Popover`, `NotificationsMenu`, `.office-layout__expand`) → `snapshot="body"`, при этом затемняющая вуаль `.bd-overlay::before` и прелоадеры помечаются `data-liquid-ignore`, чтобы линза преломляла реальное рабочее пространство, а не саму себя.
- **Стек `zIndex`:** каждая группа линз передаёт явный `zIndex`, синхронизированный с токенами `tokens.css`:
  - `dock` / `sticky` (`.office-layout__expand`, контролы графа) → `10` (`--z-sticky`);
  - `popover` (`Popover`, `NotificationsMenu`) → `40` (`--z-popover`);
  - `overlay` (`Dialog`, `ConfirmDialog`, `CommandPalette`) → `50` (`--z-dialog`);
  - `pill` (`Toast` — до 3 одновременно) → `60` (`--z-toast`, все активные тосты автоматически разделяют один общий WebGL-канвас!).
- **Синхронизация с `DitherArt` и `@xyflow/react`:**
  - На `AuthShell` `DitherArt` рисует Bayer-анимацию на `<canvas>` 24 fps. Чтобы не перегружать CPU полной растеризацией DOM каждый кадр, `AuthShell` НЕ вызывает `captureSnapshot` на каждый тик `requestAnimationFrame`: начальный снимок захватывается после первого кадра `DitherArt`, а затем при активной вкладке и отсутствии `reduced-motion` выполняется мягкий троттленный ресинхрон (`~4` раза в секунду только для узкого элемента `.auth-art` или регистрация `<canvas>` через `registerDynamic` с замером производительности на реализации и пороговым откатом на троттлинг).
  - На `WorkflowGraphSurface` переснимок `.wf-graph__flow-stage` вызывается **только** в `onMoveEnd` (после окончания панорамирования/зума) и при изменении набора нод/статусов, поэтому во время перетаскивания графа сохраняется 60 fps.

### D6. Полная карта покрытия всех страниц, поверхностей и компонентов

Аудит проведён по всем маршрутам `frontend/src/app/routes.tsx`, всем 10 поверхностям `frontend/src/surfaces/registry.ts`, панели ассистента, экранам workspace и примитивам `frontend/src/design/`:

| Раздел / страница | Компонент / элемент | Уровень материала | Пресет / класс | `snapshot` / политика обновления | Обоснование |
|---|---|---|---|---|---|
| **Глобальные примитивы** (`design/components/`) | `Dialog`, `ConfirmDialog`, `ShortcutsDialog` | **Уровень 1 (`liquidGL`)** | `overlay` + `.bd-glass` | `body` (при открытии) | Парящий fixed-портал над статичным фоном; максимум эффекта, 0 дрейфа скролла |
| | `Popover` (включая `ThemeSwitcher`) | **Уровень 1 (`liquidGL`)** | `popover` + `.bd-glass` | `body` (при открытии) | Компактное парящее меню (`22rem`), оптическая фаска поверх контента |
| | `Toast` (`ToastProvider`) | **Уровень 1 (`liquidGL`)** | `pill` + `.bd-glass` | `body`, общий `zIndex: 60` | Компактные парящие пилюли (до 3), общий WebGL-канвас, Safari-safe |
| | `Card`, `Table`, `List`, `Tabs`, `TextField`, `SelectField`, `Alert`, `EmptyState`, `ErrorState`, `MarkdownView`, `Skeleton` | **Уровень 3 (Мат)** | `--color-surface*` | — | Плотные рабочие зоны чтения, ввода и сканирования |
| **Глобальный каркас** (`app/`) | `CommandPalette` (`⌘K`) | **Уровень 1 (`liquidGL`)** | `overlay` + `.bd-glass` | `body` (при открытии) | Флагманский парящий оверлей над рабочим столом; центр чёткий, край с фаской |
| | `NotificationsMenu` (`.notifications__panel`) | **Уровень 1 (`liquidGL`)** | `popover` + `.bd-glass` | `body` (при открытии) | Парящая панель над краем основного экрана |
| | `AppLayout` (`.sidebar`, `100dvh`) | **Уровень 2 (CSS)** | `.bd-glass-subtle` | — | Высота `100dvh` (> 50% экрана — ограничение Safari) и грид-сосед без перекрытия контента |
| | `OfficeLayout` (`.office-layout__expand`) | **Уровень 1 (`liquidGL`)** | `pill` + `.bd-glass` | `body` (`zIndex: 10`) | Компактная sticky-пилюля поверх правой поверхности с тактильным `fluid` |
| | `OfficeLayout` (`SplitPane` handle, `PanelErrorBoundary`) | **Уровень 3 (Мат)** | токены разделителя/ошибки | — | Узкая полоса перетаскивания 8px и высококонтрастное восстановление ошибки |
| **Публичные экраны** (`features/auth/`, `app/`) | `AuthShell` → `.auth-art__caption` (`LoginPage`, `BootstrapForm`, `InvitePage`) | **Уровень 1 (`liquidGL`)** | `hero` + `.bd-glass` (`fluid`) | `.auth-art` | Флагманский showcase поверх 8×8 Bayer `DitherArt`; не захватывает форму с паролем |
| | `LoginForm`, `BootstrapForm`, `InvitePage` (`.auth-card`, `.auth-meta`) | **Уровень 3 (Мат)** | `--color-bg` / `--color-surface-raised` | — | Поля пароля и ошибки валидации требуют максимальной чёткости |
| | `NotFoundPage` (`.nf-panel`) | **Уровень 1 (`liquidGL`)** | `hero` + `.bd-glass` | `.nf-screen` | Центрированная консольная карточка поверх дизер-фона `.bd-dither--6` |
| **Ассистент** (`assistant/`) | `AssistantPage` (`.assistant-head`, `.assistant-waitings`) | **Уровень 2 (CSS)** | `.bd-glass-subtle` / `.bd-glass-accent` | — | Не перекрывают скролл-поток, часто обновляются (токены, статус SSE, счётчики) |
| | `Composer` (`.assistant-composer`) | **Уровень 2 (CSS)** | `.bd-glass` | — | Активный ввод текста рядом со стримингом 20–60 Гц; CSS гарантирует 0 задержек ввода |
| | `QuestionCard`, `ApprovalCard`, `AcceptanceCard`, `PlanVersionCard` | **Уровень 2 (CSS)** | `.bd-glass-accent` | — | Живут внутри скроллируемого `.assistant-thread` во время стриминга |
| | `MessageThread`, `ToolCallBlock`, `SubagentBlock`, `SurfaceLinkCard` | **Уровень 3 (Мат)** | `--color-surface*` | — | Чтение ответов LLM, код и JSON вызовов тулзов |
| **Поверхность `board`** | Модал создания задачи (`Dialog`) | **Уровень 1 (`liquidGL`)** | `overlay` (через `Dialog`) | `body` | Наследует оптику `Dialog` автоматически |
| | `BoardSurface`, `StatusDistribution`, колонки, `TaskCard` | **Уровень 3 (Мат)** | `--color-surface*` + emerald-акцент | — | 10–100+ карточек в прокручиваемом гриде с SSE-обновлениями |
| **Поверхность `task`** | Модал отмены задачи (`ConfirmDialog`) | **Уровень 1 (`liquidGL`)** | `overlay` (через `Dialog`) | `body` | Наследует оптику `ConfirmDialog` автоматически |
| | `.task-inspector` (липкий инспектор справа) | **Уровень 2 (CSS)** | `.bd-glass-subtle` | — | Визуально якорит сводку задачи при прокрутке без WebGL-дрейфа |
| | `TaskQuestionCard`, `TaskAcceptanceCard`, `TaskPlanVersionCard` (`pending`) | **Уровень 2 (CSS)** | `.bd-glass-accent` | — | Внутри прокручиваемого `.task-stack`, содержат поля ответа |
| | `TaskStepsCard`, `TaskPlanCard`, `TaskRunCard`, `TaskArtifactsCard`, `TaskCommentsCard`, live thinking/shell, steering | **Уровень 3 (Мат)** | `--color-surface*` | — | Плотные логи, консоль `shell_exec`, бюджет и формы |
| **Поверхность `workflow`** | `WorkflowGraphSurface` — панель контролов масштаба поверх графа | **Уровень 1 (`liquidGL`)** | `dock` + `.bd-glass` | `.wf-graph__flow-stage` (`onMoveEnd`) | Компактный плавающий док поверх сетки, нод и изумрудных рёбер DAG |
| | `BerryFlowNode` (`waiting_human`) | **Уровень 2 (CSS)** | `.bd-glass-accent` | — | Внутри CSS-трансформируемого ReactFlow viewport (60 fps при pan/zoom) |
| | Метрики прогона, инспектор попытки, список артефактов | **Уровень 3 (Мат)** | `--color-surface*` | — | Табличные числа и ссылки |
| **Поверхность `artifact`** | `.af-pr-card`, `.af-link-card` | **Уровень 2 (CSS)** | `.bd-glass-accent` | — | Акцентные карточки PR и ссылок в прокручиваемой области |
| | Unified `diff`, Markdown `spec`/`report`, редактор спеки, raw-код | **Уровень 3 (Мат)** | `--color-surface-raised` | — | Максимальная читаемость кода и diff |
| **Поверхности `questions` и `approvals`** | `QueuesSurface` (`.hq-controls`), `QuestionQueueCard`, `ApprovalQueueCard` | **Уровень 2 (CSS)** | `.bd-glass-subtle` / `.bd-glass-accent` | — | Динамические прокручиваемые очереди с живыми SSE-обновлениями |
| **Поверхность `coo`** | `.coo-window-bar`, тост запуска анализа (`Toast`) | **Уровень 2 (CSS)** + **Уровень 1 (`Toast`)** | `.bd-glass-subtle` / `pill` | — | Тулбар прокручивается, а уведомление о запуске использует оптический `Toast` |
| | KPI-плитки, здоровье доски, дизер-бары, фильтры, список находок | **Уровень 3 (Мат)** | `--color-surface*` + Bayer-бары | — | Количественная аналитика и плотные ряды данных |
| **Поверхности `improvements` и `improvement`** | `.imp-toolbar`, `.imp-triage--waiting`, `.imp-triage--ready` | **Уровень 2 (CSS)** | `.bd-glass-subtle` / `.bd-glass-accent` / `.bd-glass` | — | Тулбар и липкая форма триажа внутри прокручиваемого контейнера |
| | Таблица предложений, доказательства, находки, инспектор | **Уровень 3 (Мат)** | `--color-surface*` | — | Плотные таблицы и доказательные метрики |
| **Поверхности `settings` и `project-tools`** | `McpServerForm` (`.pt-form-card`) | **Уровень 2 (CSS)** | `.bd-glass` | — | Приподнятая инлайн-форма с полями секретов |
| | `ProjectSettingsSurface`, `ProjectToolsPage`, `ToolPolicyCard`, `RepositoryCard`, `McpServersCard`, `RolesSection`, `ModelsSection` | **Уровень 3 (Мат)** | `--color-surface*` | — | Конфигурация, таблицы политик и ввод секретов |
| **Экраны workspace и аккаунта** (`features/`, `surfaces/model-providers/`) | Модалы подтверждения в `ProjectsPage`, `SessionsPage` (`Dialog`) | **Уровень 1 (`liquidGL`)** | `overlay` (через `Dialog`) | `body` | Автоматически через примитив `Dialog` |
| | `WorkspacesPage`, `ProjectsPage`, `ModelProvidersPage`, `MembersPage`, `InvitesPage`, `SessionsPage`, `TokensPage` | **Уровень 3 (Мат)** | `--color-surface*` + Bayer-обложки | — | Карточные сетки, таблицы, API-ключи провайдеров, PAT-токены и приглашения |
| **Витрина дизайн-системы** (`design/preview/`) | `DesignSystemPreview` — новая секция «Оптическое стекло (`liquidGL`)» + существующие карточки CSS-стекла | **Уровень 1 (`liquidGL`)** + **Уровень 2 (CSS)** | `hero`, `overlay`, `pill`, `accent` | `.bd-preview__liquid-stage` | Наглядная демонстрация пресетов, активного бэкенда (`webgpu`/`webgl2`/`css`) и автоматическая цель для Playwright e2e |

### D7. Безопасность, доступность и автоматический контроль

- **Контраст в `design-system.spec.ts` (`TEXT_SAMPLES`):** при активном `data-liquid-state="active"` хост может сохранять полупрозрачную защитную подложку или корректно просчитываться `TEXT_SAMPLES`, а при `prefers-reduced-motion: reduce` (в котором запускается проверка контраста `design-system.spec.ts`!) и при `prefers-reduced-transparency: reduce` оптические линзы не активируются, поэтому все существующие проверки контраста и CSS-стекла продолжают проходить стабильно.
- **Новые проверки:**
  - `design-system-check.mjs`: проверяет наличие и контраст `--liquid-tint-*` в светлой и обеих тёмных темах; проверяет, что ни один файл `src/` вне `tokens.css` не содержит прямых `rgba(...)` для `tint`.
  - Vitest (`frontend/src/design/liquid-gl/LiquidGlass.test.tsx`): проверяет ленивую загрузку (мок `liquid-gl`), вызов `lens.destroy()` при размонтировании (в т.ч. в `StrictMode`), переключение `preference: 'css'` с сохранением в `berry:ui:liquid-glass`, реакцию на `prefers-reduced-motion` и `prefers-reduced-transparency`, сохранение кликабельности и фокуса дочерних контролов, смену темы с вызовом `setTint`.
  - Playwright e2e (`frontend/e2e/design-system.spec.ts`): проверяет витрину оптического стекла, корректную деградацию при `prefers-reduced-transparency: reduce` и `prefers-reduced-motion: reduce`, отсутствие внешних сетевых запросов (в т.ч. без CDN) и проверку бюджета начального бандла на сборке `pnpm build`.

## Risks / Trade-offs

- **[Risk] Переснимок живого `<canvas>` `DitherArt` (24 fps) на экране входа может нагружать CPU на слабых ноутбуках** → **Mitigation:** ограничить область `snapshot=".auth-art"`, использовать `resolution: 1.5`, приостанавливать обновление при `document.hidden` и вне вьюпорта (`IntersectionObserver`), ограничивать частоту обновления до `~4` Гц (или использовать встроенный `registerDynamic` только после замера профилем), а при `prefers-reduced-motion` делать один статичный кадр.
- **[Risk] Конфликт слоёв `z-index` в `Popover` / `NotificationsMenu`, расположенных внутри `.sidebar` (`z-index: 20`)** → **Mitigation:** проверить stacking context `.sidebar` и при необходимости рендерить выпадающие панели через портал или явный `zIndex: 40` с `anchor`, гарантируя, что `<canvas>` линзы не обрезается `overflow` родителя и не перекрывает интерактивный контент (`z-index: 3`).
- **[Risk] Двойной mount/unmount в `React.StrictMode` при асинхронной загрузке `import('liquid-gl')` может создать «осиротевшую» линзу** → **Mitigation:** строгий токен отмены в `useEffect` — если эффект уже очищен к моменту резолва `loadLiquidGL()`, `liquidGL()` не вызывается; при синхронном unmount после создания немедленно вызывается `lens.destroy()`.
- **[Risk] Headless Chromium в CI без аппаратного GPU (SwiftShader или отсутствие WebGL)** → **Mitigation:** `liquidGL` штатно откатывается в CSS fallback; в `design-system.spec.ts` проверяется контракт деградации (в т.ч. с флагом `window.__liquidGLNoWebGL__` / `prefers-reduced-transparency` / переключением в CSS-режим), не привязывая прохождение CI к наличию WebGPU-адаптера.
- **[Risk] Нестабильность Safari на крупных линзах (`> 50%` экрана)** → **Mitigation:** полновысотный сайдбар (`100dvh`) и крупные прокручиваемые секции осознанно оставлены на Уровне 2 (CSS `.bd-glass*`); все элементы Уровня 1 — компактные оверлеи, пилюли, доки и локальные hero-плашки.
- **[Risk] Отсутствие `.d.ts` у `liquid-gl@3.0.0`** → **Mitigation:** поддерживаем типизированную локальную декларацию `frontend/src/design/liquid-gl/liquid-gl.d.ts`, строго соответствующую реальному API v3.0.0 (`engine`, `snapshot`, `target`, `resolution`, `zIndex`, `content`, `refraction`, `aberration`, `bevelDepth`, `bevelWidth`, `frost`, `shadow`, `specular`, `reveal`, `interaction*`, `magnify`, `tint`, `on.init`, `setTint`, `destroy`, `registerDynamic`).

## Migration Plan

1. Установить `liquid-gl@^3.0.0`, добавить типизацию, ленивый загрузчик, токены `--liquid-tint-*` и примитив `<LiquidGlass>` / `<LiquidGlassProvider>` без изменения визуального поведения существующих экранов до подключения.
2. Поэтапно подключить Уровень 1 к глобальным оверлеям (`Dialog`, `CommandPalette`, `Popover`, `NotificationsMenu`, `Toast`), контролам оболочки (`.office-layout__expand`, переключатель в `ThemeSwitcher`), публичным экранам (`AuthShell`, `NotFoundPage`), контролам графа (`WorkflowGraphSurface`) и витрине (`DesignSystemPreview`), а также актуализировать `.task-inspector` на Уровне 2.
3. Обновить автоматические проверки (`design-system-check.mjs`, Vitest, `design-system.spec.ts`), проверить размер начального бандла (`<= 150` КБ gzip) и прогнать `pnpm typecheck && pnpm lint && pnpm format && pnpm build`, `make check-ai` и Playwright e2e.
4. **Откат:** архитектура построена как прогрессивное улучшение поверх `.bd-glass*`; глобальное переключение дефолта `preference` на `'css'` или снятие обёртки `<LiquidGlass>` мгновенно возвращает исходный CSS Liquid Glass без потерь функциональности и без изменений backend.
