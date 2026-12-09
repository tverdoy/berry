# Frontend Rules (`frontend/AGENTS.md`)

Правила клиентского слоя `berry` (React 19, TypeScript `strict`, Vite 7, split-screen кокпит). Дополняют корневой `AGENTS.md`.

## Архитектура пакетов `frontend/src/` (контролируется `scripts/ai/check_arch.py`)

- `frontend/src/design/` — трёхслойные дизайн-токены (`tokens.css`, `glass.css`, `dither.css`, `patterns.css`), шрифты и переиспользуемые примитивы дизайн-системы («Liquid Glass + Dither DNA»: нейтральный монохром, изумрудный primary, концентрические скругления, светлая и тёмная темы).
- `frontend/src/app/` — глобальный каркас приложения (`app-shell`), боковая навигация, палитра команд `⌘K`, тосты, хоткеи `?`, `ErrorBoundary` панелей и провайдеры потока/темы.
- `frontend/src/assistant/` — левая панель ассистента проекта: стриминг сессии, компактная шапка, блоки тулзов/саб-агентов, карточки решений человека и ссылки открытия поверхностей.
- `frontend/src/surfaces/` — изолированные поверхности правой панели (`board`, `task`, `workflow`, `artifact`, `human-queues`, `coo`, `improvements`, `project-settings`, `model-providers` и др.), маршрутизируемые по реестру `frontend/src/surfaces/registry.ts`.
- `frontend/src/features/` и `frontend/src/api/` — общие доменные хуки, HTTP/SSE клиент с `AbortController` и общие модели.

## Обязательные инварианты реализации

1. **Строгая изоляция поверхностей (`ARCH-FE-001`):** код внутри `frontend/src/surfaces/<surfaceA>/` **не имеет права** напрямую импортировать модули из `frontend/src/surfaces/<surfaceB>/`. Общие компоненты и форматтеры выносятся в `frontend/src/design/` или `frontend/src/features/`.
2. **Безопасность браузерного хранилища (`ARCH-FE-002`):** сессия живёт только в `httpOnly` cookie; хранить токены, PAT, API-ключи провайдеров или секреты в `localStorage` / `sessionStorage` запрещено (допустимы только несекретные UI-настройки темы и геометрии панелей). Внешние ссылки проходят проверку протокола (`http:` / `https:`).
3. **Сервер как источник истины и единый SSE:** состояние поверхностей, очередей и уведомлений обновляется по потоку событий сервера с курсором и корректным `AbortController` при размонтировании (защита от двойного монтирования в React `StrictMode`), без таймерного polling.
4. **Единый визуальный контракт:** цвета, отступы, дизеринг, битмап-глифы статусов и типографика берутся только из токенов `frontend/src/design/` (проверяется `frontend/e2e/design-system-check.mjs`). Каждая поверхность обязана реализовывать состояния `loading` (скелетон), `empty`, `error` (с повтором) и полную клавиатурную навигацию (контраст WCAG AA, закрытие по `Escape` с возвратом фокуса).
5. **Действия человека:** ответы на вопросы, подтверждения и отмены отправляются в API и ждут серверного подтверждения, не имитируя фиктивный успех локально.

## Профильные скилы и проверки

- Скилы: `office-frontend`, `office-architecture`, `office-verification` (для нетривиальной UI-полировки также доступны `magic-front` и `a11y-debugging`).
- Проверки из `frontend/`: `pnpm typecheck && pnpm lint && pnpm format && pnpm build`, дизайн-чек `node e2e/design-system-check.mjs`, браузерные сценарии — `make e2e` (на изолированном dev-стеке).
