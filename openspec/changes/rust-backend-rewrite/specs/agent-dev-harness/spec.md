# Spec Delta: agent-dev-harness

## MODIFIED Requirements

### Requirement: Статический архитектурный линтер слоёв
Проверка `make check-ai` SHALL включать статический архитектурный линтер кодовой базы `berry`. Линтер MUST проверять граф зависимостей Cargo-крейтов в `backend/crates/*/Cargo.toml`, блокировать запрещённые межслойные зависимости и прямые проверки ролей в маршрутах `backend/crates/berry-api/src/routes/*.rs` в обход policy-слоя `berry-identity`, а также прямые кросс-импорты между клиентскими поверхностями `frontend/src/surfaces/*` и хранение секретов в `localStorage`.

#### Scenario: Нарушение границы слоёв или изоляции поверхностей
- **WHEN** в коде появляется запрещённый импорт между двумя независимыми поверхностями `frontend/src/surfaces/` или зависимость маршрутов `berry-api` внутри `backend/crates/berry-core/Cargo.toml`
- **THEN** архитектурный линтер завершается с ошибкой и выводит код правила, файл, строку и инструкцию по исправлению

#### Scenario: Прямая проверка роли в Rust-маршруте API
- **WHEN** в `backend/crates/berry-api/src/routes/` появляется прямое сравнение `.role ==` в обход `berry-identity::policy`
- **THEN** архитектурный линтер фиксирует нарушение `ARCH-BE-002` и блокирует сборку
