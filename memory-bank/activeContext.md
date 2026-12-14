# Active Context

> Горячая оперативная точка входа (`<= 120` строк / `<= 8` КБ). Промежуточные заметки веток пишите **только** в `memory-bank/streams/<slug>.md`, чтобы исключить конфликты слияния между параллельными `git worktree`.

## Пульс `trunk` и текущая стадия проекта

- Базовый прототип фаз 1–4 заархивирован в `openspec/specs/`; дизайн-система и нативный каркас кокпита **Dither / Bitmap** (`premium-dither-frontend`, PR #12) и коммерческий ИИ-контур репозитория (`ai-engineering-harness`, 23 главные спеки) влиты в `trunk`.
- Полная историческая хроника фаз 1–8 вынесена в холодный архив `docs/history/PHASES_1_8_LOG.md` (не читать без прямой необходимости в археологии).
- Машиночитаемый прогресс всех изменений всегда берётся через `openspec list --json`.

## Активные потоки разработки (`memory-bank/streams/`)

Каждый параллельный поток создаёт собственную карточку `memory-bank/streams/<slug>.md` в своей ветке (шаблон — `memory-bank/streams/_TEMPLATE.md`) через `make worktree-new TASK=<slug>`.

- В `trunk` влиты: дизайн-система **Dither / Bitmap**, коммерческий ИИ-контур (`ai-engineering-harness`) и фундамент `berry-v2-architecture` (группы 0–7).
- В ветке `feat/berry-v2-complete` завершены финальные группы 8–10 (`Engineering Ops v2`, `Frontend Mission Control` + `@xyflow/react` + единый SSE, `Production Ops` + 3-уровневая верификация + консолидация OpenSpec) и подготовлена архивация `berry-v2-architecture`.

## Межпотоковые правила координации и блокеры

1. **Изоляция баз данных:** никогда не запускайте параллельные `pytest tests/integration` или `make eval` на общей dev-базе `berry`, пока на ней работают API/воркер или соседний агент. Для каждого нового параллельного потока используйте `make worktree-new TASK=<slug>` (персональные БД `berry_wt_<slug>` и `berry_eval_wt_<slug>`).
2. **Обязательный быстрый гейт:** перед коммитом и PR прогоняйте `make check-ai` (бюджеты памяти, ссылки, синхронность харнесов, AST-границы слоёв `check_arch.py` и `check_docs.py`).

## Чего категорически не делать

- Не менять поведенческие требования продукта в обход OpenSpec change (`openspec/changes/`).
- Не пушить напрямую в `trunk` (блокируется `PreToolUse`-гардом) и не мерджить PR в `trunk` в обход проверок (`make check-ai`, `make lint`, тесты) и ревью `office-reviewer`.
- Не читать и не коммитить `.env` и секреты (для справки по переменным есть `deploy/.env.example` и `backend/app/core/config.py`).
- Не превращать `activeContext.md` в дневник выполненных задач: история фаз принадлежит `docs/history/`, решения — `docs/adr/`, грабли — `memory-bank/lessons.md`, прогресс ветки — `memory-bank/streams/<slug>.md`.
