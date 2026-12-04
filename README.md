# berry

Командный сервер-оркестратор ИИ-агентов: доска задач, роли, dynamic workflow, human-in-the-loop и COO.

Человек ставит задачу CEO, тот создаёт карточку на доске и передаёт её Team Lead. Team Lead собирает workflow из нод (аналитик -> разработчик -> тестировщик -> приёмка человеком), движок исполняет ноды, роли делают handoff, человек отвечает на вопросы и принимает работу. COO следит за здоровьем офиса и предлагает улучшения (IMP), которые триажит человек.

## Статус

Идёт реализация Phase 1: каркас `backend/`, `frontend/` и `deploy/` уже есть, требования ядра зафиксированы в OpenSpec.

- План по фазам: [docs/ROADMAP.md](docs/ROADMAP.md)
- Карта архитектуры: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
- Текущий change (Phase 0-1): `openspec/changes/office-foundation/`
- Рабочая память для агентов: [memory-bank/](memory-bank/)
- Инструкции для AI-агентов: [AGENTS.md](AGENTS.md)

## Работа с репозиторием

Изменения идут через OpenSpec: explore -> propose -> apply -> archive. Требования лежат в `openspec/specs/`, изменения — в `openspec/changes/`.

```bash
openspec list --json
openspec status --change office-foundation --json
openspec validate office-foundation --strict
```
