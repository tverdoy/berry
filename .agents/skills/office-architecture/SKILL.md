---
name: office-architecture
description: >-
  Навигация по архитектуре berry v2, выбор слоя и capability для новой возможности, работа с ADR.
  Используй, когда задача затрагивает границы слоёв, когда непонятно, какому capability принадлежит
  изменение, или когда фича может противоречить ADR и спекам. Не используй для рутинной реализации
  внутри одного слоя.
---

# Office Architecture

## Inputs to collect
- Какое наблюдаемое поведение добавляется или меняется (отдели от деталей реализации).
- Какие крейты `backend/crates/`, пакеты `frontend/src/` и capabilities OpenSpec затрагиваются.

## Procedure
1. Определи владеющий слой по матрице границ в [references/layer-boundaries.md](references/layer-boundaries.md) и `docs/ARCHITECTURE.md`.
   Причина: нарушение направления зависимостей ломает сборку Cargo и `scripts/ai/check_arch.py` (`make check-ai`) и создаёт циклы.
2. Сверься с действующими архитектурными решениями в `docs/adr/` (индекс — в `memory-bank/systemPatterns.md`).
   Причина: ADR фиксируют отвергнутые альтернативы (lock-free журнал, контейнерная песочница, policy-слой, единый SSE).
3. Найди нормативное требование в `openspec/specs/` и проверь открытые потоки через `openspec list --json` и `memory-bank/activeContext.md`.
   Причина: если поведение уже пересекается с активным change (`berry-v2-architecture`, `premium-dither-frontend`), правка должна быть согласована с ним.
4. Если решения нет в `docs/adr/` и `design.md` — не изобретай его молча в коде: сформулируй 2–3 варианта с компромиссами и вынеси человеку либо выпусти ADR через OpenSpec change.
5. Новое или изменённое поведение всегда оформляй через OpenSpec change (`openspec/AGENTS.md`).

## Output contract
- Назван владеющий слой (`backend/crates/<crate>` или `frontend/src/<pkg>`) и capability OpenSpec.
- Указаны связанные требования `spec.md` и номера `ADR` в `docs/adr/`.
- При отсутствии решения — явный список вариантов с последствиями вместо скрытого допущения.

## Failure handling
- Конфликт между `spec.md`, `design.md` и `docs/adr/`: остановись, процитируй расхождение и запроси решение человека.
- Изменение ломает границы в `scripts/ai/check_arch.py`: перепроектируй размещение кода через фасад/контракт, не добавляй обходных импортов.
