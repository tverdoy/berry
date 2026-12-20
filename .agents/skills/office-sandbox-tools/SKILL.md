---
name: office-sandbox-tools
description: >-
  Безопасность контейнерной песочницы, файловых/git/shell тулзов, Berry Egress Proxy и MCP-серверов
  в berry. Используй при любой правке backend/crates/berry-tools/, backend/crates/berry-sandbox-agent/,
  политик доверия тулзов, git-доставки и запуска Docker-контейнеров.
---

# Office Sandbox & Tools

## Inputs to collect
- Какой инструмент или компонент изоляции меняется: встроенный тулз (`backend/crates/berry-tools/`), `backend/crates/berry-tools/src/sandbox/`, контейнерный агент `backend/crates/berry-sandbox-agent/`, драйвер Docker, `Berry Egress Proxy`, Git-доставка или MCP (`stdio` / `HTTP`).
- Какой уровень политики доверия (`disabled`, `allowed`, `approval_required`) и какие внешние сети затрагиваются.

## Procedure
1. Прочитай `docs/adr/0003-container-sandbox-and-git-bundle-boundary.md`, спеки `openspec/specs/{sandbox,tool-registry,git-delivery,mcp}/spec.md` и чеклист [references/sandbox-checklist.md](references/sandbox-checklist.md).
2. Никогда не выполняй файловые (`read_file`, `edit_file`, `glob_files`, `grep_search`) и рабочие `git`-операции агента на хосте воркера: они исполняются **только внутри контейнера песочницы** на daemon-local volume без bind-mount ФС хоста.
   Причина: хостовые операции на bind-mount уязвимы к перезаписи `.git` симлинками, TOCTOU RCE и не работают в режимах `rootless` и `remote` Docker.
3. Синхронизируй коммиты ветки задачи `berry/task-<short_id>` и WIP-снимки `refs/berry/wip/<turn_id>` с хостовым bare-зеркалом только через потоковый валидируемый `git bundle` под сериализованной блокировкой зеркала.
4. Запускай каждый `stdio` MCP-сервер в **отдельном эфемерном контейнере** вне `/workspace` агента (секреты — только тому контейнеру, которому они принадлежат, без попадания в логи и переменные чужих процессов).
5. Пропускай весь исходящий трафик сборок окружений, git-хостов, HTTP MCP и провайдеров через DNS-pinned `ip.is_global` проверку / `Berry Egress Proxy` (защита от SSRF и утечки `extraHeader` на редиректах).
6. Соблюдай жёсткие лимиты вывода тулзов (построчный `read_file(offset, limit)`, head+tail усечение `shell_exec` с явным маркером усечения) и защищай `default_branch` от пуша независимо от политики доверия проекта.

## Output contract
- Все ресурсы Docker помечены `berry.managed=true`, корень контейнера `--read-only`, `/tmp` — `noexec`, уборка `sandbox.cleanup` детерминированно очищает тома, сети и контейнеры.
- Секреты тулзов и MCP вырезаются редакцией до записи в журнал, БД и трейсы.
- Покрыты unit- и Docker-интеграционные тесты (включая негативные проверки выхода из `/workspace`, SSRF и запрета пуша в защищённую ветку).

## Failure handling
- Демон песочницы недоступен или образ не собран: возвращай типизированный отказ `sandbox_unavailable` без fallback на выполнение команд на хосте воркера!
