---
name: office-identity-access
description: >-
  Аутентификация, сессии, приглашения, PAT scopes, флаг is_superadmin, restricted-проекты
  и policy-слой RBAC в berry. Используй при любой работе с входом, сессиями, CSRF, токенами,
  ролями и проверками доступа на маршрутах и в SSE.
---

# Office Identity & Access

## Inputs to collect
- Какое действие `Action` защищается и на каком уровне: инсталляция (`is_superadmin`), `workspace` или `project` (включая `restricted`-проекты).
- Какая роль и какой `PAT scope` должны иметь право выполнять операцию.

## Procedure
1. Сверься с `openspec/specs/identity-access/spec.md`, `docs/adr/0002-policy-layer-rbac-and-secret-redaction.md` и справочником [references/rbac-matrix.md](references/rbac-matrix.md).
2. Проверяй доступ **только** через `backend/crates/berry-identity/src/policy.rs`, никогда не пиши `.role == ...` в роутах (`ARCH-BE-002`).
3. Не смешивай глобального администратора инсталляции (`users.is_superadmin` с защитой последнего суперадмина) и владельца отдельного рабочего пространства (`Role::Owner`).
4. На всех проектных маршрутах передавай `project_id` в `authorize(...)`: для участника без доступа к `restricted`-проекту ресурс обязан выглядеть неотличимо от отсутствующего (`404`), а кросс-проектные списки и поток `/api/events*` обязаны фильтроваться по видимым проектам.
5. Для аутентификации по Personal Access Token проверяй пересечение роли участника и запрошенного `PAT scope`; при отзыве сессии или исключении участника доступ прекращается немедленно (включая живые SSE-подключения).
6. Соблюдай криптографические инварианты: `argon2id` (с фиктивной проверкой хеша для несуществующих пользователей против тайминг-атаки), `httpOnly` + `Secure` cookie, CSRF на мутирующих cookie-запросах, хранение токенов и инвайтов только в виде хеша, `X-Forwarded-For` только при `BERRY_TRUST_PROXY_HEADERS`.
7. Отрази новое право `Action` или событие аудита в `docs/ACCESS.md` (`scripts/ai/check_docs.py --only access`).

## Output contract
- Проверка прав и `PAT scope` реализована в `backend/crates/berry-identity/src/policy.rs`, отказ публикует событие класса `audit`.
- Табличный интеграционный тест покрывает 4 роли, `401`, CSRF, чужой `workspace`, невидимый `restricted`-проект и `PAT scope`.
- `docs/ACCESS.md` синхронизирован (`python3 scripts/ai/check_docs.py --only access` зелёный).

## Failure handling
- Действия нет в матрице прав: остановись и согласуй матрицу через OpenSpec change, не выдавай доступ по умолчанию.
- Обнаружен обход авторизации на существующем маршруте: зафиксируй находку как дефект безопасности и закрой регрессионным тестом.
