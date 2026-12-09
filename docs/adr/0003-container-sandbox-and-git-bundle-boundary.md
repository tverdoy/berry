# ADR-0003: Изоляция песочницы внутри контейнера, обмен через git bundle и Egress Proxy

- **Статус:** Accepted
- **Дата:** 2026-12-09
- **Связанные спеки / change:** `openspec/specs/sandbox/spec.md`, `openspec/specs/git-delivery/spec.md`, `openspec/specs/mcp/spec.md`

## Контекст

Исполнение файловых и git-тулзов агента на хосте воркера поверх bind-mount рабочей копии уязвимо к перезаписи `.git` симлинками, TOCTOU-гонкам, конфликтам UID в `rootless` Docker и не работает с удалённым Docker-демоном (`remote`).

## Решение

1. Все файловые (`read_file`, `edit_file`, `glob_files`, `grep_search`) и локальные git-операции исполняются **внутри контейнера песочницы** статическим агентом на daemon-local volume без bind-mount файловой системы хоста воркера.
2. Обмен коммитами и WIP-состоянием (`refs/berry/wip/<turn_id>`) между песочницей и bare-зеркалом проекта идёт только через потоковый валидируемый `git bundle`. Ветка `berry/task-<short_id>` живёт на уровне задачи и разделяется между узлами DAG и циклами rework.
3. Ожидание решения человека (`waiting_human`) сохраняет WIP в `refs/berry/wip/<turn_id>`, останавливает контейнер и полностью освобождает слот воркера (истинный durable suspend/resume без polling в RAM).
4. Исходящий сетевой трафик сборок окружений, git-хостов и провайдеров защищён от SSRF (DNS-pinned `ip.is_global` / `Berry Egress Proxy`), а каждый `stdio` MCP-сервер запускается в отдельном эфемерном контейнере вне `/workspace` агента.

## Отвергнутые альтернативы

- **Хостовые `fs_*` операции с проверкой `os.path.realpath` / `dir_fd`:** не устраняют тупик `rootless`/`remote` Docker и оставляют поверхность атаки на git-хуки хоста.

## Последствия

Образ песочницы монтируется с `--read-only` корнем, `noexec` `/tmp` и меткой `berry.managed=true` для детерминированной уборки.
