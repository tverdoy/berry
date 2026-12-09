# Чеклист изоляции песочницы, Git-bundle и MCP (`ADR-0003`)

1. **Контейнер агента:**
   - `--read-only` корневая ФС, `tmpfs` `/tmp` с `noexec,nosuid,nodev`, `--ipc=private`, сброс Linux capabilities (`--cap-drop=ALL`), лимиты CPU/RAM/PIDs.
   - Рабочее дерево монтируется только из daemon-local Docker volume, никаких хостовых путей воркера внутри контейнера.
   - Все управляемые объекты (`container`, `volume`, `network`) несут лейблы `berry.managed=true`, `berry.workspace_id`, `berry.project_id`.
2. **Обмен Git (`git bundle`):**
   - Проверка размера бандла, формата refs и отсутствия git-хуков/конфигов перед импортом в bare-зеркало.
   - Скрытые ссылки ожидания `refs/berry/wip/<turn_id>` не пушатся во внешний удалённый репозиторий (PR-ветка остаётся чистой).
   - Запрет пуша в `default_branch` (например, `trunk` / `main`) даже при политике `allowed` на `git_push`.
3. **Сеть и SSRF:**
   - Сборка `EnvironmentConfig`, `git fetch/push` и сетевые вызовы идут только через `Berry Egress Proxy` / DNS-pinned транспорт с проверкой `ip.is_global`.
   - Заголовок авторизации Git (`http.<origin>.extraHeader`) привязан к точному origin и не следует кросс-доменным HTTP-редиректам.
4. **MCP (`stdio` и `HTTP`):**
   - `stdio` MCP — отдельный контейнер без доступа к `/workspace` кода задачи.
   - Схемы и описания тулзов внешнего MCP санитизируются и не получают автоматического статуса `allowed` по `readOnlyHint` без явного решения администратора проекта.
