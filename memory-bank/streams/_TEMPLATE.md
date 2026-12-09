# Stream: <slug>

- **Ветка / Worktree:** `feat/<slug>` (`.worktrees/<slug>`)
- **OpenSpec change:** `openspec/changes/<slug>/`
- **Изолированные БД:** `berry_wt_<snake_slug>`, `berry_eval_wt_<snake_slug>`
- **Статус:** In Progress | Ready for Review | Blocked

## Текущий чекпоинт

Коротко (3–7 пунктов): какие группы задач `tasks.md` уже закрыты и проверены, над чем идёт работа прямо сейчас.

## Локальные решения и расхождения

Только то, что выявлено в ходе реализации потока и требует отражения в `design.md`, `docs/adr/` или `memory-bank/lessons.md` до слияния.

## Статус проверок ветки

- `make check-ai`: не запускалось / OK / FAIL
- `make lint`: не запускалось / OK / FAIL
- Профильные тесты потока: какие наборы прогнаны и с каким итогом

## Передача следующей сессии (Next Step)

1. Конкретный следующий шаг по `openspec/changes/<slug>/tasks.md`.
2. Открытые вопросы человеку (если есть).

> При архивации change (`openspec archive <slug>`) удалите этот файл, перенеся долгоживущие выводы в `memory-bank/lessons.md` или `docs/adr/`.
