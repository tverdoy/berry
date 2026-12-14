# Active Context

> Горячая оперативная точка входа (`<= 120` строк / `<= 8` КБ). Промежуточные заметки веток пишите **только** в `memory-bank/streams/<slug>.md`, чтобы исключить конфликты слияния между параллельными `git worktree`.

## Пульс `trunk` и текущая стадия проекта

- Базовый прототип фаз 1–4 заархивирован в `openspec/specs/`; дизайн-система и нативный каркас кокпита **Dither / Bitmap** (`premium-dither-frontend`, PR #12) и коммерческий ИИ-контур репозитория (`ai-engineering-harness`, 23 главные спеки) влиты в `trunk`.
- Полная историческая хроника фаз 1–8 вынесена в холодный архив `docs/history/PHASES_1_8_LOG.md` (не читать без прямой необходимости в археологии).
- Машиночитаемый прогресс всех изменений всегда берётся через `openspec list --json`.

## Активные потоки разработки (`memory-bank/streams/`)

Каждый параллельный поток создаёт собственную карточку `memory-bank/streams/<slug>.md` в своей ветке (шаблон — `memory-bank/streams/_TEMPLATE.md`) через `make worktree-new TASK=<slug>`.

- В `trunk` влиты: дизайн-система **Dither / Bitmap**, коммерческий ИИ-контур (`ai-engineering-harness`), полный стек `berry` v2 (`feat/berry-v2-complete`), изоляция параллельных worktree (`parallel-worktree-isolation`) и оптический слой LiquidGL.
- В изолированном worktree `feat/rust-backend-rewrite` выполнен полный перенос серверной части `berry` на Rust 2024 Cargo workspace из 14 крейтов (`ADR-0006`, `memory-bank/streams/rust-backend-rewrite.md`).

## Межпотоковые правила координации и блокеры

1. **Изоляция баз данных:** никогда не запускайте параллельные `make test-integration` или `make eval` на общей dev-базе `berry`, пока на ней работают API/воркер или соседний агент. Для каждого нового параллельного потока используйте `make worktree-new TASK=<slug>` (персональные БД `berry_wt_<slug>` и `berry_eval_wt_<slug>`).
2. **Обязательный быстрый гейт:** перед коммитом и PR прогоняйте `make check-ai` (бюджеты памяти, ссылки, синхронность харнесов, границы Cargo-крейтов и TS-поверхностей `check_arch.py`, актуальность `check_docs.py`).

## Чего категорически не делать

- Не менять поведенческие требования продукта в обход OpenSpec change (`openspec/changes/`).
- Не пушить напрямую в `trunk` (блокируется `PreToolUse`-гардом) и не мерджить PR в `trunk` в обход проверок (`make check-ai`, `make lint`, тесты) и ревью `office-reviewer`.
- Не читать и не коммитить `.env` и секреты (для справки по переменным есть `deploy/.env.example` и `backend/crates/berry-core/src/config.rs`).
- Не превращать `activeContext.md` в дневник выполненных задач: история фаз принадлежит `docs/history/`, решения — `docs/adr/`, грабли — `memory-bank/lessons.md`, прогресс ветки — `memory-bank/streams/<slug>.md`.
