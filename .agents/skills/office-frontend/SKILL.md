---
name: office-frontend
description: >-
  Правила реализации клиентского интерфейса berry (React 19, TypeScript, Vite): app-shell,
  split-screen кокпит, изолированные поверхности, единый SSE и дизайн-система Liquid Glass + Dither DNA.
  Используй при создании и правке экранов, поверхностей, стриминг-клиента, форм решений и токенов.
---

# Office Frontend

## Inputs to collect
- Где живёт изменение: глобальный каркас `frontend/src/app/`, панель ассистента `frontend/src/assistant/`, конкретная поверхность `frontend/src/surfaces/<name>/` или дизайн-система `frontend/src/design/`.
- Какие серверные маршруты API и события SSE питают экран и есть ли действия человека.

## Procedure
1. Прочитай `frontend/AGENTS.md`, `docs/adr/0004-split-screen-surfaces-and-workspace-sse.md` и релевантную спеку (`office-shell`, `agent-chat`, `design-language`, `app-shell`, `surface-presentation`).
2. Размещай каждую поверхность правой панели строго в `frontend/src/surfaces/<name>/` с регистрацией в `frontend/src/surfaces/registry.ts` и поддержкой deep-link из тулза `open_surface`.
   Причина: поверхности независимы; кросс-импорты `surfaces/<A>` → `surfaces/<B>` запрещены линтером `ARCH-FE-001` (общий код выноси в `frontend/src/design/` или `frontend/src/features/`).
3. Подписывайся на живые обновления через единый поток событий с курсором, композитной дедупликацией и обязательным `AbortController` при размонтировании (защита от гонок React `StrictMode`), без таймерного polling.
4. Отправляй действия человека (ответ на вопрос, апрув, отмена, запуск) в API и отображай подтверждённый сервером статус; ошибки действий оставляй видимыми в контексте формы, а не только в автоскрываемых тостах.
5. Бери палитру, типографику, тонировку `--liquid-tint-*`, дизеринг и битмап-глифы статусов только из токенов `frontend/src/design/` (светлая и тёмная темы, двойное кодирование статусов глиф + цвет, запрет прямых `rgba()` вне `tokens.css`). Соблюдай 3-уровневую матрицу материалов: оптический `<LiquidGlass>` — только на парящих оверлеях, hero-экранах и компактных плавающих контролах поверх холста; CSS `.bd-glass*` — на прокручиваемых HITL-карточках, липких панелях и полновысотной навигации; высококонтрастный мат — на коде, diff, таблицах и формах.
6. Реализуй все четыре состояния представления: `loading` (скелетон по форме контента), `empty` (с глифом и понятным действием), `error` (с кнопкой повтора) и `ready`, плюс клавиатурное управление (`Escape` с возвратом фокуса, контраст WCAG AA).
7. Не храни токены, ключи и секреты в `localStorage` / `sessionStorage` (`ARCH-FE-002`) и валидируй протокол внешних URL (`http:` / `https:`).

## Output contract
- Компонент/поверхность проходит `cd frontend && pnpm typecheck && pnpm lint && pnpm format && pnpm build`.
- Проходят `node frontend/e2e/design-system-check.mjs` и `python3 scripts/ai/check_arch.py`.
- Сценарий покрыт компонентным (Vitest) или браузерным (Playwright e2e) тестом.

## Failure handling
- В API не хватает поля: запроси доработку серверного контракта у `office-backend`, не изобретай суррогатные вычисления и фейковые данные на клиенте.
