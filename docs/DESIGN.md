# Дизайн-язык berry: Dither / Bitmap

Руководство по интерфейсу berry. Требования — в OpenSpec (`design-language`, `app-shell`,
`surface-presentation`, `office-shell`), решения — в
`openspec/changes/premium-dither-frontend/design.md`. Здесь — как этим пользоваться в коде.

## Direction card «Dither Console»

- **Человек:** техлид или продакт, который ведёт команду ИИ-агентов и принимает решения, когда агенты ждут человека.
- **Глагол:** наблюдать и решать.
- **Ощущение:** точный аппаратный инструмент — пульт Teenage Engineering, экран Playdate, лабораторный журнал. Тихий интерфейс, громкий только там, где ждут человека.
- **Сигнатура:** битмап-глифы статусов 8×8; дизер вместо полутонов и теней; один сигнальный оранжевый; пиксельный шрифт Berry Pixel в бренде, метках разделов и крупных цифрах.
- **Запрещено:** размытые тени, glass, градиенты-украшения, цветные пилюли статусов, пиксельный шрифт в основном тексте, белый текст на оранжевом.

## Токены (`frontend/src/design/tokens.css`)

Три слоя: примитивы (`--paper-*`, `--ink-*`, `--coal-*`, `--chalk-*`, `--signal-*`,
`--danger-*`, `--ok-*`) → семантика (`--color-*`) → компонентные (`--control-*`,
`--size-*`, `--sidebar-*`). Компоненты и поверхности читают только семантику и компонентные
токены. Прямые цвета и размеры вне `tokens.css` запрещены и ловятся `pnpm check:design`.

| Роль | Токен |
|---|---|
| фон приложения / панели / поднятые / утопленные | `--color-bg` / `--color-surface` / `--color-surface-raised` / `--color-surface-sunken` |
| декоративная линия / линия контрола (≥3:1) / чернильная линия | `--color-border` / `--color-control-border` / `--color-border-strong` |
| текст / приглушённый / слабый | `--color-text` / `--color-text-muted` / `--color-text-subtle` |
| сигнал: заливка / мягкий фон / текст / текст на заливке | `--color-accent` / `--color-accent-soft` / `--color-accent-text` / `--color-on-accent` |
| ошибки и успех (только глифы, diff, алерты) | `--color-danger*`, `--color-success*` |
| инверсия (тултипы, активный пункт палитры) | `--color-inverse-bg` / `--color-inverse-text` |

**Где сигнал:** главное действие экрана, активный пункт навигации (пиксельный маркер),
всё, что ждёт человека (статус `waiting`, счётчик очередей, карточки решений). Больше нигде.

Типографика: база 13px (`--font-size-sm`), шкала `2xs 11 · xs 12 · sm 13 · md 14 · lg 16 ·
xl 20 · 2xl 24 · 3xl 32`. Пиксельный шрифт — только кегли `--font-size-pixel-sm` (8px),
`--font-size-pixel` (16px), `-lg` (24), `-xl` (32), `-2xl` (48): пиксель глифа попадает в
сетку экрана. Числа — `font-variant-numeric: tabular-nums` (класс `bd-num`), ID и хэши —
`--font-mono`.

Темы: `data-theme="light|dark"` на `<html>`, без атрибута — системная. Переключатель — в
боковой панели и палитре команд, предпочтение — `localStorage['berry.theme']`.

## Шрифты (`frontend/src/design/fonts/`)

- Geist, Geist Mono — вариативные woff2 (latin + cyrillic), OFL 1.1.
- Berry Pixel — собственный 5×7, генерируется `node scripts/build-pixel-font.mjs`
  (детерминированно). Новый глиф — строка в таблице `G` скрипта, затем пересборка.
  Строчные отображаются капителью.

## Дизер (`dither.css`, тайлы в токенах)

Упорядоченный дизеринг Bayer 4×4, уровни `--dither-6/12/25/50/75` — маски; цвет задаёт
фон элемента, поэтому один тайл работает в обеих темах.

| Класс | Назначение |
|---|---|
| `bd-dither bd-dither--{6,25,50}` | полутон-заливка слоем под контентом |
| `bd-dither-shadow` | смещённая дизерная тень поднятого элемента (диалог, палитра, тост) |
| `bd-skeleton` | марширующий дизер-скелетон загрузки |
| `bd-dither-rule` | разделитель-полутон |
| `bd-dither-fill` | сплошной дизер-блок (бары, сегменты) |

Правила: размер тайла — целые пиксели, без `transform: scale`; анимация — только
`steps()`; при `prefers-reduced-motion` всё замирает.

## Глифы (`glyphs.ts`, `Glyph`, `StatusGlyph`, `status.ts`)

`<Glyph name="running" size="sm|md|lg|xl|hero" label?>` — inline SVG 8×8 цветом текста.
Многокадровые (`running`, `waiting`, `caret`) анимируются шагами. Статусы любых сущностей
сводятся функцией `statusKind()` к восьми видам: `idle`, `queued`, `running`, `waiting`,
`blocked`, `error`, `done`, `cancelled` — у каждого своя форма. `<StatusGlyph status label>`
показывает глиф и подпись; `waiting` — единственный акцентный.

Новый глиф: матрица 8×8 в `GLYPHS`; форма должна читаться без цвета и на 12px.

## Компоненты (`frontend/src/design/components/`)

Базовые: `Button` (primary — одно на экран), `Badge` (`warning` = ждёт человека, `accent` =
тег роли/вида/счётчика), `Alert` (с `action`), `Card`, `List`, `Table`, `Tabs`,
`TextField`, `SelectField`, `CheckboxField`, `StatusLabel`, `SectionHeading`, `CopyButton`
(с тостом).

Контракт поверхностей (спека `surface-presentation`):

- `SurfaceHeader` — `eyebrow` (глиф + пиксельная метка + `bd-surface-header__context` с
  именем обычным шрифтом), `title`, `badges`, `meta` (строка сводки), `actions` (≤1 primary).
- `Skeleton` — `lines | rows | cards | columns`, только при первой загрузке; обновление
  показанных данных скелетоном не заменяется.
- `EmptyState` — глиф, фраза, ≤1 действие; `compact` для разделов.
- `ErrorState` — что, почему, «Повторить».
- `Truncate`, `Kbd`, `PixelProgress`, `PanelErrorBoundary`.
- Состояния поверхностей с `data-testid` — `surfaces/surface-state.tsx`
  (`SurfaceLoading`, `SurfaceEmpty`, `SurfaceError`, `SurfaceForbidden`).

Оверлеи: `Dialog` (focus-trap, `Escape`, возврат фокуса; разрушающие действия —
только через диалог подтверждения), `Popover` + `bd-menu`, `useToast()` (≤3, 4 с),
`[data-tooltip]` для подсказок у иконок.

## Каркас

- `AppLayout` — боковая панель (`⌘B` сворачивает в рейку) и контент; группы «Проект»,
  «Workspace», «Аккаунт»; уведомления, тема, профиль внизу.
- Палитра команд `⌘K` — `app/commands/`. Команды регистрируются хуком
  `useRegisterCommands(source, commands)`; хоткей — поле `hotkey` (`{ key, mod?, prefix? }`).
  Справка — `?`.
- `OfficeLayout` — `SplitPane` (перетаскивание, стрелки, двойной клик — сброс),
  ассистент сворачивается `⌘\`.

## Плотность и движение

- Сетка 4px, строки 28–32px (`--row-height`, `--row-height-dense`), контролы 24/28/32.
- Движение ≤300 мс, только `transform`/`opacity`, кривая `--ease-out`; hover — только под
  `@media (hover: hover) and (pointer: fine)`.

## Проверки

- `pnpm check:design` — токены, градиенты только в дизайн-слое, растр только шрифтами,
  контраст текста 4.5:1 и границ контролов 3:1 в обеих темах, один акцент, без размытых теней.
- `pnpm test:e2e e2e/design-system.spec.ts e2e/app-shell.spec.ts` — отрисованные инварианты,
  палитра команд, тема, сплит, хоткеи, тосты.
- Снимки экранов для ревью: `node e2e/tools/screens.mjs <каталог> [light|dark] [фильтр]`.
