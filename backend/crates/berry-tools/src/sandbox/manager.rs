//! Менеджер песочницы хода (`SandboxRun` CRUD, ленивый запуск контейнера со всеми
//! флагами безопасности, детерминированный teardown `containers -> networks -> volumes`
//! и 3-фазная уборка осиротевших песочниц `cleanup_orphan_sandboxes`).

use std::collections::HashSet;
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::{Duration, Instant};

use berry_agent::{FINAL_TURN_STATUSES, get_session_by_id};
use berry_core::redaction::redact_str_with_secrets;
use berry_core::{AppError, CryptoKeyring, Result, Settings};
use berry_events::{PublishInput, publish_event};
use berry_observability::metrics;
use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use serde_json::json;
use sqlx::{PgConnection, PgPool};
use tokio::sync::Mutex;
use uuid::Uuid;

use crate::contracts::{
    EVENT_SANDBOX_RUN_FAILED, EVENT_SANDBOX_RUN_STARTED, EVENT_SANDBOX_RUN_STOPPED,
    LIVE_SANDBOX_STATUSES, SANDBOX_CREATING, SANDBOX_DOCKER_MODE_REMOTE,
    SANDBOX_DOCKER_MODE_ROOTLESS, SANDBOX_FAILED, SANDBOX_RUNNING, SANDBOX_STOPPED,
    ToolExecContext,
};
use crate::git::{decrypt_repository_config, get_repository};
use crate::sandbox::agent_client::{SandboxAgentClient, ensure_agent_volume, find_agent_binary};
use crate::sandbox::daemon::{
    ContainerExecResult, DockerCli, RESOURCE_KIND_WORKSPACE_VOLUME, SandboxContainerSpec,
    VOLUME_PREFIX, current_process_gid, current_process_uid, safe_daemon_error_message,
};
use crate::sandbox::environments::{
    SIDECAR_READY_TIMEOUT_SECS, get_environment, start_environment_sidecars,
};
use crate::sandbox::git_mirror::{
    GIT_TIMEOUT_SECS, HostGitService, WIP_MAX_TARBALL_BYTES, WIP_REF_PREFIX, WIP_TARBALL_PREFIX,
    restore_wip_tarball, session_branch, snapshot_wip_tarball, task_branch, validate_branch_name,
    wip_ref_name,
};

/// Причина остановки осиротевшей песочницы.
pub const REASON_ORPHANED: &str = "orphaned";
/// Причина остановки песочницы при завершении хода.
pub const REASON_TURN_FINISHED: &str = "turn_finished";
/// Причина остановки песочницы при durable suspend (`waiting_human`).
pub const REASON_WAITING_HUMAN: &str = "waiting_human";

const SANDBOX_RUN_COLUMNS: &str = "id, session_id, turn_id, status, image, container_name, \
                                   workspace_path, branch, base_commit, docker_mode, \
                                   network_mode, mount_mode, reason, started_at, finished_at, \
                                   workspace_cleaned_at, created_at, updated_at";

/// Строка таблицы `sandbox_runs`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, sqlx::FromRow)]
pub struct SandboxRun {
    pub id: Uuid,
    pub session_id: Uuid,
    pub turn_id: Uuid,
    pub status: String,
    pub image: String,
    pub container_name: Option<String>,
    pub workspace_path: String,
    pub branch: Option<String>,
    pub base_commit: Option<String>,
    pub docker_mode: String,
    pub network_mode: String,
    pub mount_mode: String,
    pub reason: Option<String>,
    pub started_at: Option<DateTime<Utc>>,
    pub finished_at: Option<DateTime<Utc>>,
    pub workspace_cleaned_at: Option<DateTime<Utc>>,
    pub created_at: DateTime<Utc>,
    pub updated_at: DateTime<Utc>,
}

/// Входные данные создания новой строки `sandbox_runs`.
#[derive(Debug, Clone)]
pub struct NewSandboxRun {
    pub id: Uuid,
    pub session_id: Uuid,
    pub turn_id: Uuid,
    pub image: String,
    pub workspace_path: String,
    pub branch: Option<String>,
    pub base_commit: Option<String>,
    pub docker_mode: String,
    pub network_mode: String,
    pub mount_mode: String,
}

/// Текущая информация о запущенной песочнице хода.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SandboxRunInfo {
    pub id: Uuid,
    pub status: String,
    pub workspace_path: PathBuf,
    pub branch: Option<String>,
    pub container_name: Option<String>,
    pub base_commit: Option<String>,
    pub image: String,
    pub sandbox_uid: u32,
    pub workspace_volume: Option<String>,
    pub network_mode: String,
    pub mount_mode: String,
    pub docker_mode: String,
}

/// Итог 3-фазной уборки осиротевших песочниц и ресурсов Docker.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct CleanupResult {
    pub runs_stopped: usize,
    pub containers_removed: usize,
    pub networks_removed: usize,
    pub volumes_removed: usize,
    pub workspaces_removed: usize,
}

/// Возвращает последнюю запись `sandbox_runs` для указанной сессии агента.
pub async fn get_latest_session_sandbox(
    conn: &mut PgConnection,
    session_id: Uuid,
) -> Result<Option<SandboxRun>> {
    let sql = format!(
        "SELECT {SANDBOX_RUN_COLUMNS} \
         FROM sandbox_runs \
         WHERE session_id = $1 \
         ORDER BY created_at DESC, id DESC \
         LIMIT 1"
    );
    let row = sqlx::query_as(&sql)
        .bind(session_id)
        .fetch_optional(&mut *conn)
        .await?;
    Ok(row)
}

/// Создаёт новую запись `sandbox_runs` в статусе `creating`.
pub async fn create_sandbox_run(
    conn: &mut PgConnection,
    input: &NewSandboxRun,
) -> Result<SandboxRun> {
    let now = Utc::now();
    let sql = format!(
        "INSERT INTO sandbox_runs ( \
             id, session_id, turn_id, status, image, workspace_path, branch, base_commit, \
             docker_mode, network_mode, mount_mode, created_at, updated_at \
         ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $12) \
         RETURNING {SANDBOX_RUN_COLUMNS}"
    );
    let row = sqlx::query_as(&sql)
        .bind(input.id)
        .bind(input.session_id)
        .bind(input.turn_id)
        .bind(SANDBOX_CREATING)
        .bind(&input.image)
        .bind(&input.workspace_path)
        .bind(&input.branch)
        .bind(&input.base_commit)
        .bind(&input.docker_mode)
        .bind(&input.network_mode)
        .bind(&input.mount_mode)
        .bind(now)
        .fetch_one(&mut *conn)
        .await?;
    Ok(row)
}

#[allow(clippy::too_many_arguments)]
fn build_sandbox_started_event(
    run_id: Uuid,
    session_id: Uuid,
    turn_id: Uuid,
    workspace_id: Uuid,
    project_id: Uuid,
    image: &str,
    branch: Option<&str>,
    docker_mode: &str,
    container_name: &str,
    network_mode: &str,
    mount_mode: &str,
) -> PublishInput {
    PublishInput::new(
        EVENT_SANDBOX_RUN_STARTED,
        format!("sandbox_run:{run_id}:started"),
        json!({
            "entity_type": "sandbox_run",
            "entity_id": run_id.to_string(),
            "session_id": session_id.to_string(),
            "turn_id": turn_id.to_string(),
            "image": image,
            "branch": branch,
            "docker_mode": docker_mode,
            "container_id": container_name,
            "network_mode": network_mode,
            "mount_mode": mount_mode,
        }),
    )
    .with_schema_version(2)
    .with_workspace_id(workspace_id)
    .with_project_id(project_id)
}

#[allow(clippy::too_many_arguments)]
fn build_sandbox_stopped_event(
    run_id: Uuid,
    session_id: Uuid,
    turn_id: Uuid,
    workspace_id: Uuid,
    project_id: Option<Uuid>,
    duration_ms: Option<i32>,
    reason: &str,
) -> PublishInput {
    PublishInput::new(
        EVENT_SANDBOX_RUN_STOPPED,
        format!("sandbox_run:{run_id}:stopped"),
        json!({
            "entity_type": "sandbox_run",
            "entity_id": run_id.to_string(),
            "session_id": session_id.to_string(),
            "turn_id": turn_id.to_string(),
            "status": SANDBOX_STOPPED,
            "duration_ms": duration_ms,
            "reason": reason,
        }),
    )
    .with_workspace_id(workspace_id)
    .with_project_id_opt(project_id)
}

fn build_sandbox_failed_event(
    run_id: Uuid,
    session_id: Uuid,
    turn_id: Uuid,
    workspace_id: Uuid,
    project_id: Uuid,
    error_code: &str,
) -> PublishInput {
    PublishInput::new(
        EVENT_SANDBOX_RUN_FAILED,
        format!("sandbox_run:{run_id}:failed"),
        json!({
            "entity_type": "sandbox_run",
            "entity_id": run_id.to_string(),
            "session_id": session_id.to_string(),
            "turn_id": turn_id.to_string(),
            "error_code": error_code,
        }),
    )
    .with_workspace_id(workspace_id)
    .with_project_id(project_id)
}

/// Загружает `git bundle` в `/workspace` запущенного контейнера через `docker exec -i`
/// (для `volume`-режима песочницы и `command_gate` workflow).
pub async fn seed_container_workspace_from_bundle(
    docker: &DockerCli,
    container_name: &str,
    user: &str,
    bundle_bytes: &[u8],
    branch: &str,
    bundle_ref: &str,
) -> Result<()> {
    let checked_branch = validate_branch_name(branch)?;
    if bundle_ref != "HEAD"
        && !bundle_ref.starts_with("refs/heads/")
        && !bundle_ref.starts_with(WIP_REF_PREFIX)
    {
        return Err(AppError::validation_code(
            "git_failed",
            "Недопустимая ссылка git bundle для загрузки в контейнер",
        ));
    }
    let script = concat!(
        "set -eu; ",
        "BRANCH=\"$1\"; REF=\"$2\"; ",
        "BUNDLE=\"/workspace/.berry-seed.bundle\"; ",
        "trap 'rm -f \"$BUNDLE\"' EXIT; ",
        "cat > \"$BUNDLE\"; ",
        "cd /workspace; ",
        "git init -q; ",
        "git -c core.hooksPath=/dev/null -c core.fsmonitor=false ",
        "-c transfer.fsckObjects=true -c fetch.fsckObjects=true ",
        "fetch --no-tags \"$BUNDLE\" \"$REF\"; ",
        "git -c core.hooksPath=/dev/null -c core.fsmonitor=false ",
        "checkout -f -B \"$BRANCH\" FETCH_HEAD"
    );
    let args = vec![
        "exec".to_string(),
        "-i".to_string(),
        "--user".to_string(),
        user.to_string(),
        container_name.to_string(),
        "sh".to_string(),
        "-c".to_string(),
        script.to_string(),
        "_".to_string(),
        checked_branch,
        bundle_ref.to_string(),
    ];
    let out = docker
        .run_docker(
            &args,
            Some(bundle_bytes),
            Duration::from_secs(GIT_TIMEOUT_SECS),
        )
        .await?;
    if !out.success() {
        return Err(AppError::service_unavailable(
            "git_failed",
            format!(
                "Не удалось развернуть git bundle в томе песочницы: {}",
                safe_daemon_error_message(&out)
            ),
        ));
    }
    Ok(())
}

/// Переводит запись `sandbox_runs` в `stopped` и публикует `sandbox.run_stopped`.
pub async fn stop_sandbox_run(
    conn: &mut PgConnection,
    run_id: Uuid,
    workspace_id: Uuid,
    project_id: Option<Uuid>,
    reason: &str,
) -> Result<Option<SandboxRun>> {
    let now = Utc::now();
    let sql = format!(
        "UPDATE sandbox_runs \
         SET status = $2, reason = $3, finished_at = COALESCE(finished_at, $4), \
             workspace_cleaned_at = COALESCE(workspace_cleaned_at, $4), updated_at = $4 \
         WHERE id = $1 \
         RETURNING {SANDBOX_RUN_COLUMNS}"
    );
    let row: Option<SandboxRun> = sqlx::query_as(&sql)
        .bind(run_id)
        .bind(SANDBOX_STOPPED)
        .bind(reason)
        .bind(now)
        .fetch_optional(&mut *conn)
        .await?;

    let Some(stopped) = row else {
        return Ok(None);
    };
    let duration_ms = stopped
        .started_at
        .map(|s| (now - s).num_milliseconds().max(0).min(i32::MAX as i64) as i32);
    let ev = build_sandbox_stopped_event(
        stopped.id,
        stopped.session_id,
        stopped.turn_id,
        workspace_id,
        project_id,
        duration_ms,
        reason,
    );
    let _ = publish_event(conn, &ev).await?;

    Ok(Some(stopped))
}

#[derive(Debug, Clone)]
struct SandboxState {
    id: Uuid,
    session_id: Uuid,
    turn_id: Uuid,
    workspace_id: Uuid,
    project_id: Uuid,
    workspace_path: PathBuf,
    branch: Option<String>,
    base_commit: Option<String>,
    mirror_path: Option<PathBuf>,
    wip_ref: Option<String>,
    container_name: Option<String>,
    workspace_volume: Option<String>,
    agent_volume: Option<String>,
    internal_network: Option<String>,
    sidecar_containers: Vec<String>,
    network_mode: String,
    mount_mode: String,
    image: String,
    started_at: Option<DateTime<Utc>>,
}

/// Менеджер песочницы одного хода: ленивый запуск, кэш контейнера, WIP-снимки и teardown.
pub struct SandboxManagerImpl {
    pool: PgPool,
    settings: Arc<Settings>,
    keyring: Arc<CryptoKeyring>,
    docker: Arc<DockerCli>,
    git: Arc<HostGitService>,
    state: Mutex<Option<SandboxState>>,
    secrets: Mutex<Vec<String>>,
}

impl std::fmt::Debug for SandboxManagerImpl {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("SandboxManagerImpl")
            .field("docker_mode", &self.docker.mode())
            .finish()
    }
}

impl SandboxManagerImpl {
    /// Создаёт менеджер песочницы хода.
    pub fn new(
        pool: PgPool,
        settings: Arc<Settings>,
        keyring: Arc<CryptoKeyring>,
        docker: Arc<DockerCli>,
        git: Arc<HostGitService>,
    ) -> Self {
        Self {
            pool,
            settings,
            keyring,
            docker,
            git,
            state: Mutex::new(None),
            secrets: Mutex::new(Vec::new()),
        }
    }

    /// Абсолютный путь корня песочниц.
    pub fn sandbox_root(&self) -> PathBuf {
        let p = PathBuf::from(&self.settings.sandbox_root);
        fs::canonicalize(&p).unwrap_or(p)
    }

    fn sandbox_ids(&self) -> (u32, u32) {
        if let (Some(uid), Some(gid)) = (self.settings.sandbox_uid, self.settings.sandbox_gid) {
            return (uid, gid);
        }
        (current_process_uid(), current_process_gid())
    }

    fn sandbox_user(&self) -> String {
        let (uid, gid) = self.sandbox_ids();
        format!("{uid}:{gid}")
    }

    fn should_use_volume(&self) -> bool {
        matches!(
            self.docker.mode(),
            SANDBOX_DOCKER_MODE_ROOTLESS | SANDBOX_DOCKER_MODE_REMOTE
        )
    }

    /// Лениво создаёт и запускает песочницу хода (с защитой от конкурентных вызовов).
    pub async fn ensure(&self, ctx: &ToolExecContext) -> Result<SandboxRunInfo> {
        let mut guard = self.state.lock().await;
        if let Some(existing) = guard.as_ref() {
            let _ = self.link_call(ctx.tool_call_id, existing.id).await;
            return Ok(self.info_from_state(existing));
        }

        let root = self.sandbox_root();
        fs::create_dir_all(&root).map_err(|err| {
            AppError::internal(format!("Не удалось создать корень песочниц: {err}"))
        })?;
        let run_id = Uuid::new_v4();
        let workspace_path = root.join("runs").join(run_id.to_string()).join("workspace");
        fs::create_dir_all(&workspace_path).map_err(|err| {
            AppError::internal(format!("Не удалось создать каталог рабочей копии: {err}"))
        })?;

        let mount_mode = if self.should_use_volume() {
            "volume"
        } else {
            "bind"
        };
        let mut state = SandboxState {
            id: run_id,
            session_id: ctx.session_id,
            turn_id: ctx.turn_id,
            workspace_id: ctx.workspace_id,
            project_id: ctx.project_id,
            workspace_path,
            branch: None,
            base_commit: None,
            mirror_path: None,
            wip_ref: None,
            container_name: None,
            workspace_volume: None,
            agent_volume: None,
            internal_network: None,
            sidecar_containers: Vec::new(),
            network_mode: "none".to_string(),
            mount_mode: mount_mode.to_string(),
            image: self.settings.sandbox_image.clone(),
            started_at: None,
        };

        // Записываем `creating` в короткой транзакции.
        {
            let mut tx = self.pool.begin().await?;
            let _ = create_sandbox_run(
                &mut tx,
                &NewSandboxRun {
                    id: state.id,
                    session_id: state.session_id,
                    turn_id: state.turn_id,
                    image: state.image.clone(),
                    workspace_path: state.workspace_path.to_string_lossy().into_owned(),
                    branch: None,
                    base_commit: None,
                    docker_mode: self.docker.mode().to_string(),
                    network_mode: state.network_mode.clone(),
                    mount_mode: state.mount_mode.clone(),
                },
            )
            .await?;
            tx.commit().await?;
        }

        let launch_res: Result<()> = async {
            self.prepare_workspace(ctx, &mut state).await?;
            self.start_container(ctx, &mut state).await?;
            Ok(())
        }
        .await;

        if let Err(err) = launch_res {
            self.cleanup_state_resources(&state).await;
            let _ = self.mark_failed(&state, &err.code).await;
            return Err(err);
        }

        let info = self.info_from_state(&state);
        *guard = Some(state);
        let _ = self.link_call(ctx.tool_call_id, info.id).await;
        Ok(info)
    }

    /// Возвращает `SandboxAgentClient` для запущенного контейнера (fail-closed без хостового fallback).
    pub async fn agent_client(&self, ctx: &ToolExecContext) -> Result<SandboxAgentClient> {
        let _ = self.ensure(ctx).await?;
        let guard = self.state.lock().await;
        let state = guard.as_ref().ok_or_else(|| {
            AppError::service_unavailable(
                "sandbox_unavailable",
                "Песочница хода не инициализирована",
            )
        })?;
        if state.agent_volume.is_none() {
            return Err(AppError::service_unavailable(
                "sandbox_unavailable",
                "Том berry-sandbox-agent не подключён к контейнеру песочницы",
            ));
        }
        let cname = state.container_name.as_deref().ok_or_else(|| {
            AppError::service_unavailable("sandbox_unavailable", "Контейнер песочницы не запущен")
        })?;
        let secrets = self.secrets.lock().await.clone();
        Ok(SandboxAgentClient::new(
            Arc::clone(&self.docker),
            cname,
            Some(self.sandbox_user()),
            self.settings.sandbox_exec_timeout_seconds,
            secrets,
        ))
    }

    /// Синхронизирует коммиты из контейнерного тома обратно в хостовое bare-зеркало через `git bundle`
    /// (`fsckObjects=true` + `--is-ancestor`). В `bind`-режиме возвращает `Ok(None)`.
    pub async fn sync_volume_to_mirror(&self) -> Result<Option<String>> {
        let state_opt = self.state.lock().await.clone();
        let Some(state) = state_opt else {
            return Ok(None);
        };
        self.sync_volume_state_to_mirror(&state).await
    }

    async fn sync_volume_state_to_mirror(&self, state: &SandboxState) -> Result<Option<String>> {
        if state.mount_mode != "volume" || state.mirror_path.is_none() {
            return Ok(None);
        }
        let (Some(cname), Some(branch)) =
            (state.container_name.as_deref(), state.branch.as_deref())
        else {
            return Ok(None);
        };
        let checked_branch = validate_branch_name(branch)?;
        let base_commit = state.base_commit.as_deref().unwrap_or("");
        let max_bytes = self.settings.git_max_bundle_bytes.max(1024);

        let script = concat!(
            "set -eu; ",
            "BRANCH=\"$1\"; BASE=\"$2\"; ",
            "cd /workspace; ",
            "if [ ! -d .git ] && [ ! -f .git ]; then exit 0; fi; ",
            "REF=\"refs/heads/$BRANCH\"; ",
            "if ! CUR=$(git -c core.hooksPath=/dev/null rev-parse --verify --quiet \"$REF\" 2>/dev/null); then exit 0; fi; ",
            "if [ -n \"$BASE\" ] && [ \"$CUR\" = \"$BASE\" ]; then exit 0; fi; ",
            "git -c core.hooksPath=/dev/null -c core.fsmonitor=false bundle create - \"$REF\""
        );
        let args = vec![
            "exec".to_string(),
            "--user".to_string(),
            self.sandbox_user(),
            cname.to_string(),
            "sh".to_string(),
            "-c".to_string(),
            script.to_string(),
            "_".to_string(),
            checked_branch.clone(),
            base_commit.to_string(),
        ];
        let out = self
            .docker
            .run_docker(&args, None, Duration::from_secs(GIT_TIMEOUT_SECS))
            .await?;
        if !out.success() {
            return Err(AppError::service_unavailable(
                "git_failed",
                format!(
                    "Не удалось извлечь git bundle из тома песочницы: {}",
                    safe_daemon_error_message(&out)
                ),
            ));
        }
        if out.stdout.is_empty() {
            return Ok(None);
        }
        if out.stdout.len() > max_bytes {
            return Err(AppError::validation_code(
                "git_failed",
                format!(
                    "Входящий git bundle из тома песочницы ({} байт) превысил лимит {max_bytes} байт",
                    out.stdout.len()
                ),
            ));
        }

        let tmpdir = tempfile::Builder::new()
            .prefix("berry-vol-import-")
            .tempdir()
            .map_err(|err| {
                AppError::internal(format!("Не удалось создать tmpdir bundle: {err}"))
            })?;
        let bundle_path = tmpdir.path().join("branch.bundle");
        fs::write(&bundle_path, &out.stdout)
            .map_err(|err| AppError::internal(format!("Не удалось записать git bundle: {err}")))?;

        let new_sha = self
            .git
            .import_branch_bundle(
                state.project_id,
                &bundle_path,
                &checked_branch,
                state.base_commit.as_deref(),
                Some(max_bytes),
            )
            .await?;
        Ok(Some(new_sha))
    }

    /// Выполняет shell-команду внутри контейнера песочницы через `docker exec`.
    pub async fn exec(
        &self,
        ctx: &ToolExecContext,
        command: &str,
        timeout_seconds: Option<u64>,
        user: Option<&str>,
        stdin: Option<&[u8]>,
    ) -> Result<ContainerExecResult> {
        let info = self.ensure(ctx).await?;
        let cname = info.container_name.ok_or_else(|| {
            AppError::service_unavailable("sandbox_unavailable", "Контейнер песочницы не запущен")
        })?;
        let limit = timeout_seconds.unwrap_or(self.settings.sandbox_exec_timeout_seconds);
        let res = self
            .docker
            .exec_in_container(&cname, command, limit, user, stdin)
            .await;

        let reg = metrics();
        match res {
            Ok(mut exec_res) => {
                let outcome = if exec_res.exit_code == 0 {
                    "success"
                } else {
                    "error"
                };
                reg.inc_counter("sandbox_exec_total", &[("result", outcome)]);
                reg.observe_histogram(
                    "sandbox_exec_duration_seconds",
                    &[],
                    f64::from(exec_res.duration_ms) / 1000.0,
                );
                let secrets = self.secrets.lock().await.clone();
                if !secrets.is_empty() {
                    exec_res.stdout = redact_str_with_secrets(&exec_res.stdout, &secrets);
                    exec_res.stderr = redact_str_with_secrets(&exec_res.stderr, &secrets);
                }
                Ok(exec_res)
            }
            Err(err) => {
                let label = if err.code == "sandbox_exec_timeout" {
                    "timeout"
                } else {
                    "error"
                };
                reg.inc_counter("sandbox_exec_total", &[("result", label)]);
                reg.observe_histogram("sandbox_exec_duration_seconds", &[], limit as f64);
                Err(err)
            }
        }
    }

    /// Делает WIP-снимок рабочей копии для durable suspend (`refs/berry/wip/<turn>` или `tarball:`).
    pub async fn snapshot_wip(&self, turn_id: Uuid) -> Result<Option<String>> {
        let state_opt = self.state.lock().await.clone();
        let Some(state) = state_opt else {
            return Ok(None);
        };
        if state.mount_mode == "volume" {
            return self.snapshot_volume_wip(&state, turn_id).await;
        }
        if let Some(mirror_path) = state.mirror_path.as_deref() {
            return self
                .git
                .snapshot_wip(
                    &state.workspace_path,
                    mirror_path,
                    turn_id,
                    Some(state.project_id),
                )
                .await;
        }
        snapshot_wip_tarball(
            &state.workspace_path,
            &self.sandbox_root(),
            turn_id,
            WIP_MAX_TARBALL_BYTES,
        )
    }

    async fn snapshot_volume_wip(
        &self,
        state: &SandboxState,
        turn_id: Uuid,
    ) -> Result<Option<String>> {
        let Some(cname) = state.container_name.as_deref() else {
            return Ok(None);
        };

        if state.mirror_path.is_some() {
            // Сначала переносим уже созданные коммиты из контейнерного тома в bare-зеркало.
            let _ = self.sync_volume_state_to_mirror(state).await?;

            let wip_ref = wip_ref_name(turn_id);
            let max_bytes = self.settings.git_max_bundle_bytes.max(1024);
            let script = concat!(
                "set -eu; ",
                "WIP_REF=\"$1\"; NAME=\"$2\"; EMAIL=\"$3\"; TURN=\"$4\"; ",
                "cd /workspace; ",
                "if [ ! -d .git ] && [ ! -f .git ]; then exit 0; fi; ",
                "STATUS=$(git -c core.hooksPath=/dev/null status --porcelain --untracked-files=all || true); ",
                "if [ -z \"$STATUS\" ]; then exit 0; fi; ",
                "TMPIDX=\"/tmp/berry-wip-idx-$$.idx\"; ",
                "trap 'rm -f \"$TMPIDX\"' EXIT; ",
                "PARENT=$(git -c core.hooksPath=/dev/null rev-parse --verify HEAD 2>/dev/null || true); ",
                "if [ -n \"$PARENT\" ]; then GIT_INDEX_FILE=\"$TMPIDX\" git -c core.hooksPath=/dev/null read-tree \"$PARENT\"; fi; ",
                "GIT_INDEX_FILE=\"$TMPIDX\" git -c core.hooksPath=/dev/null add -A; ",
                "TREE=$(GIT_INDEX_FILE=\"$TMPIDX\" git -c core.hooksPath=/dev/null write-tree); ",
                "if [ -n \"$PARENT\" ]; then ",
                "  COMMIT=$(GIT_AUTHOR_NAME=\"$NAME\" GIT_AUTHOR_EMAIL=\"$EMAIL\" ",
                "    GIT_COMMITTER_NAME=\"$NAME\" GIT_COMMITTER_EMAIL=\"$EMAIL\" ",
                "    git -c core.hooksPath=/dev/null commit-tree \"$TREE\" -p \"$PARENT\" -m \"berry wip snapshot $TURN\"); ",
                "else ",
                "  COMMIT=$(GIT_AUTHOR_NAME=\"$NAME\" GIT_AUTHOR_EMAIL=\"$EMAIL\" ",
                "    GIT_COMMITTER_NAME=\"$NAME\" GIT_COMMITTER_EMAIL=\"$EMAIL\" ",
                "    git -c core.hooksPath=/dev/null commit-tree \"$TREE\" -m \"berry wip snapshot $TURN\"); ",
                "fi; ",
                "git -c core.hooksPath=/dev/null update-ref \"$WIP_REF\" \"$COMMIT\"; ",
                "git -c core.hooksPath=/dev/null bundle create - \"$WIP_REF\"; ",
                "git -c core.hooksPath=/dev/null update-ref -d \"$WIP_REF\" >/dev/null 2>&1 || true"
            );
            let args = vec![
                "exec".to_string(),
                "--user".to_string(),
                self.sandbox_user(),
                cname.to_string(),
                "sh".to_string(),
                "-c".to_string(),
                script.to_string(),
                "_".to_string(),
                wip_ref.clone(),
                self.settings.git_author_name.clone(),
                self.settings.git_author_email.clone(),
                turn_id.to_string(),
            ];
            let out = self
                .docker
                .run_docker(&args, None, Duration::from_secs(GIT_TIMEOUT_SECS))
                .await?;
            if !out.success() {
                return Err(AppError::service_unavailable(
                    "git_failed",
                    format!(
                        "Не удалось создать WIP git bundle в контейнере: {}",
                        safe_daemon_error_message(&out)
                    ),
                ));
            }
            if out.stdout.is_empty() {
                return Ok(None);
            }
            if out.stdout.len() > max_bytes {
                return Err(AppError::validation_code(
                    "git_failed",
                    format!(
                        "Размер WIP git bundle ({} байт) превысил лимит {max_bytes} байт",
                        out.stdout.len()
                    ),
                ));
            }
            let tmpdir = tempfile::Builder::new()
                .prefix("berry-wip-vol-")
                .tempdir()
                .map_err(|err| {
                    AppError::internal(format!("Не удалось создать tmpdir WIP: {err}"))
                })?;
            let bundle_path = tmpdir.path().join("wip.bundle");
            fs::write(&bundle_path, &out.stdout).map_err(|err| {
                AppError::internal(format!("Не удалось записать WIP bundle: {err}"))
            })?;
            let _ = self
                .git
                .import_ref_bundle(state.project_id, &bundle_path, &wip_ref, Some(max_bytes))
                .await?;
            return Ok(Some(wip_ref));
        }

        // Проект без git в volume-режиме: безопасно извлекаем архив и перепаковываем через хостовую валидацию.
        let args = vec![
            "exec".to_string(),
            "--user".to_string(),
            self.sandbox_user(),
            cname.to_string(),
            "tar".to_string(),
            "-czf".to_string(),
            "-".to_string(),
            "-C".to_string(),
            "/workspace".to_string(),
            ".".to_string(),
        ];
        let out = self
            .docker
            .run_docker(&args, None, Duration::from_secs(GIT_TIMEOUT_SECS))
            .await?;
        if !out.success() || out.stdout.is_empty() {
            return Ok(None);
        }
        if out.stdout.len() > WIP_MAX_TARBALL_BYTES {
            return Err(AppError::validation_code(
                "git_failed",
                format!(
                    "Размер WIP-архива из контейнера превысил лимит {WIP_MAX_TARBALL_BYTES} байт"
                ),
            ));
        }
        let tmpdir = tempfile::Builder::new()
            .prefix("berry-wip-tar-")
            .tempdir()
            .map_err(|err| AppError::internal(format!("Не удалось создать tmpdir WIP: {err}")))?;
        let raw_root = tmpdir.path().join("sb");
        let raw_wip_dir = raw_root.join("wip");
        fs::create_dir_all(&raw_wip_dir)
            .map_err(|err| AppError::internal(format!("Не удалось создать каталог WIP: {err}")))?;
        let token = turn_id.simple().to_string();
        fs::write(raw_wip_dir.join(format!("{token}.tar.gz")), &out.stdout).map_err(|err| {
            AppError::internal(format!("Не удалось записать временный WIP: {err}"))
        })?;
        let staged = tmpdir.path().join("staged");
        let _ = restore_wip_tarball(&staged, &raw_root, &format!("{WIP_TARBALL_PREFIX}{token}"))?;
        snapshot_wip_tarball(
            &staged,
            &self.sandbox_root(),
            turn_id,
            WIP_MAX_TARBALL_BYTES,
        )
    }

    /// Останавливает песочницу и освобождает ресурсы строго в порядке `containers -> networks -> volumes`.
    pub async fn stop(&self, reason: &str) -> Result<()> {
        let state_opt = self.state.lock().await.take();
        let Some(state) = state_opt else {
            return Ok(());
        };
        if state.mount_mode == "volume"
            && let Err(err) = self.sync_volume_state_to_mirror(&state).await
        {
            tracing::warn!(
                sandbox_run_id = %state.id,
                error = %err.message,
                "sandbox.volume_sync_on_stop_failed"
            );
        }
        self.cleanup_state_resources(&state).await;
        let mut tx = self.pool.begin().await?;
        let _ = stop_sandbox_run(
            &mut tx,
            state.id,
            state.workspace_id,
            Some(state.project_id),
            reason,
        )
        .await?;
        tx.commit().await?;

        let elapsed = state
            .started_at
            .map(|s| (Utc::now() - s).num_milliseconds().max(0) as f64 / 1000.0)
            .unwrap_or(0.0);
        let reg = metrics();
        reg.inc_counter("sandbox_runs_total", &[("result", "success")]);
        reg.observe_histogram("sandbox_run_duration_seconds", &[], elapsed);
        Ok(())
    }

    async fn cleanup_state_resources(&self, state: &SandboxState) {
        // 1. Контейнеры (основной + sidecars).
        if let Some(cname) = state.container_name.as_deref() {
            let _ = self.docker.stop_container(cname).await;
        }
        for sidecar in &state.sidecar_containers {
            let _ = self.docker.stop_container(sidecar).await;
        }
        // 2. Управляемые `--internal` сети.
        if let Some(net) = state.internal_network.as_deref() {
            let _ = self.docker.remove_network(net).await;
        }
        // 3. Эфемерные рабочие тома (никогда не удаляем agent_binary и cache).
        if let Some(vol) = state.workspace_volume.as_deref() {
            let _ = self.docker.remove_volume(vol).await;
        }
    }

    async fn prepare_workspace(
        &self,
        ctx: &ToolExecContext,
        state: &mut SandboxState,
    ) -> Result<()> {
        let wip_ref: Option<String> =
            sqlx::query_scalar("SELECT wip_ref FROM agent_turns WHERE id = $1")
                .bind(ctx.turn_id)
                .fetch_optional(&self.pool)
                .await?
                .flatten();
        state.wip_ref = wip_ref.clone();

        let repo_row = {
            let mut conn = self.pool.acquire().await?;
            get_repository(&mut conn, ctx.project_id).await?
        };
        let Some(row) = repo_row else {
            if state.mount_mode == "bind"
                && let Some(wref) = wip_ref.as_deref()
                && wref.starts_with(WIP_TARBALL_PREFIX)
            {
                let _ = restore_wip_tarball(&state.workspace_path, &self.sandbox_root(), wref)?;
            }
            return Ok(());
        };
        let repo_cfg = decrypt_repository_config(&row, &self.keyring)?;
        let branch = self.resolve_branch(ctx).await?;

        if state.mount_mode == "volume" {
            let (mirror_path, base_commit) =
                self.git.ensure_branch_in_mirror(&repo_cfg, &branch).await?;
            state.branch = Some(branch);
            state.base_commit = Some(base_commit);
            state.mirror_path = Some(mirror_path);
        } else {
            let worktree = self
                .git
                .prepare_worktree(&repo_cfg, &state.workspace_path, &branch)
                .await?;

            state.branch = Some(worktree.branch);
            state.base_commit = Some(worktree.base_commit);
            state.mirror_path = Some(worktree.mirror_path.clone());

            if let Some(wref) = wip_ref.as_deref()
                && wref.starts_with(WIP_REF_PREFIX)
            {
                let _ = self
                    .git
                    .restore_wip(&state.workspace_path, &worktree.mirror_path, wref)
                    .await?;
            }
        }
        if let Some(token) = repo_cfg.token.filter(|t| !t.is_empty()) {
            self.secrets.lock().await.push(token);
        }
        Ok(())
    }

    async fn resolve_branch(&self, ctx: &ToolExecContext) -> Result<String> {
        let mut conn = self.pool.acquire().await?;
        if let Some(hook) = ctx.services.task_git_hook.as_deref()
            && let Some(branch) = hook.resolve_task_branch(&mut conn, ctx.session_id).await?
        {
            return Ok(branch);
        }
        if let Some(sess) = get_session_by_id(&mut conn, ctx.session_id).await?
            && let Some(task_id) = sess.task_id
        {
            return Ok(task_branch(task_id, None));
        }
        Ok(session_branch(ctx.session_id))
    }

    async fn start_container(&self, ctx: &ToolExecContext, state: &mut SandboxState) -> Result<()> {
        let env_cfg = {
            let mut conn = self.pool.acquire().await?;
            get_environment(&mut conn, ctx.project_id)
                .await?
                .filter(|e| e.approved_by.is_some())
        };

        let mut image = state.image.clone();
        let mut memory = self.settings.sandbox_memory.clone();
        let mut cpus = self.settings.sandbox_cpus.clone();
        let mut pids_limit = self.settings.sandbox_pids_limit;
        let mut disk_quota_mb = self.settings.sandbox_disk_quota_mb;

        if let Some(env) = env_cfg {
            image = env.built_image_tag.unwrap_or(env.base_image);
            state.image = image.clone();
            memory = format!("{}m", env.memory_mb);
            cpus = env.cpu_limit;
            pids_limit = env.pids_limit.max(32) as u32;
            disk_quota_mb = env.disk_quota_mb.max(256) as u32;

            if !env.sidecars.is_empty() {
                let (net_name, sidecars) = start_environment_sidecars(
                    &self.docker,
                    &env.sidecars,
                    state.id,
                    Duration::from_secs(SIDECAR_READY_TIMEOUT_SECS),
                )
                .await?;
                state.internal_network = Some(net_name);
                state.sidecar_containers = sidecars;
                state.network_mode = "internal".to_string();
            }
        }

        if state.mount_mode == "volume" {
            let vol_name = format!("{VOLUME_PREFIX}-{}", state.id.simple());
            let run_hex = state.id.simple().to_string();
            let created = self
                .docker
                .create_volume(
                    &vol_name,
                    Some(&run_hex),
                    RESOURCE_KIND_WORKSPACE_VOLUME,
                    Some(disk_quota_mb),
                )
                .await?;
            state.workspace_volume = Some(created);
        }

        // Обязательно монтируем read-only том `berry-sandbox-agent` (fail-closed без хостового fallback).
        let arch = self.docker.daemon_arch().await.map_err(|err| {
            AppError::service_unavailable(
                "sandbox_unavailable",
                format!(
                    "Не удалось определить архитектуру Docker для berry-sandbox-agent: {}",
                    err.message
                ),
            )
        })?;
        let bin_path = find_agent_binary(&arch, self.settings.sandbox_agent_bin_dir.as_deref())
            .ok_or_else(|| {
                AppError::service_unavailable(
                    "sandbox_unavailable",
                    format!(
                        "Бинарник berry-sandbox-agent для архитектуры {arch} не найден: хостовый fallback запрещён"
                    ),
                )
            })?;
        let agent_vol = ensure_agent_volume(&self.docker, &arch, &bin_path).await?;
        state.agent_volume = Some(agent_vol);

        let spec = SandboxContainerSpec {
            image: image.clone(),
            workspace_path: state.workspace_path.to_string_lossy().into_owned(),
            mirror_path: if state.mount_mode == "bind" {
                state
                    .mirror_path
                    .as_ref()
                    .map(|p| p.to_string_lossy().into_owned())
            } else {
                None
            },
            memory,
            cpus,
            pids_limit,
            user: self.sandbox_user(),
            timeout_seconds: self.settings.sandbox_exec_timeout_seconds,
            network: state
                .internal_network
                .clone()
                .unwrap_or_else(|| state.network_mode.clone()),
            run_id: Some(state.id),
            mcp_uid: Some(self.settings.sandbox_mcp_uid),
            read_only_rootfs: true,
            ipc_mode: "private".to_string(),
            nofile_limit: self.settings.sandbox_nofile_limit,
            tmpfs_size_mb: self.settings.sandbox_tmpfs_size_mb,
            workspace_volume: state.workspace_volume.clone(),
            agent_volume: state.agent_volume.clone(),
            ..SandboxContainerSpec::default()
        };

        let container_name = self.docker.start_container(&spec).await?;
        state.container_name = Some(container_name.clone());

        if state.mount_mode == "volume" {
            self.seed_volume_container(&container_name, state).await?;
        }

        let now = Utc::now();
        state.started_at = Some(now);

        let mut tx = self.pool.begin().await?;
        sqlx::query(
            "UPDATE sandbox_runs \
             SET status = $2, container_name = $3, branch = $4, base_commit = $5, \
                 network_mode = $6, mount_mode = $7, started_at = $8, updated_at = $8 \
             WHERE id = $1",
        )
        .bind(state.id)
        .bind(SANDBOX_RUNNING)
        .bind(&container_name)
        .bind(&state.branch)
        .bind(&state.base_commit)
        .bind(&state.network_mode)
        .bind(&state.mount_mode)
        .bind(now)
        .execute(&mut *tx)
        .await?;

        let ev = build_sandbox_started_event(
            state.id,
            state.session_id,
            state.turn_id,
            state.workspace_id,
            state.project_id,
            &image,
            state.branch.as_deref(),
            self.docker.mode(),
            &container_name,
            &state.network_mode,
            &state.mount_mode,
        );
        let _ = publish_event(&mut tx, &ev).await?;
        tx.commit().await?;

        Ok(())
    }

    async fn seed_volume_container(
        &self,
        container_name: &str,
        state: &SandboxState,
    ) -> Result<()> {
        let user = self.sandbox_user();
        let max_bytes = self.settings.git_max_bundle_bytes.max(1024);

        if state.mirror_path.is_some()
            && let Some(branch) = state.branch.as_deref()
        {
            let tmpdir = tempfile::Builder::new()
                .prefix("berry-vol-seed-")
                .tempdir()
                .map_err(|err| {
                    AppError::internal(format!("Не удалось создать tmpdir bundle: {err}"))
                })?;
            let bundle_path = tmpdir.path().join("branch.bundle");
            let exported = self
                .git
                .export_branch_bundle(state.project_id, branch, &bundle_path, Some(max_bytes))
                .await?;
            if let Some(path) = exported {
                let bytes = fs::read(&path).map_err(|err| {
                    AppError::internal(format!("Не удалось прочитать git bundle: {err}"))
                })?;
                let ref_spec = format!("refs/heads/{branch}");
                seed_container_workspace_from_bundle(
                    &self.docker,
                    container_name,
                    &user,
                    &bytes,
                    branch,
                    &ref_spec,
                )
                .await?;
            } else {
                let checked_branch = validate_branch_name(branch)?;
                let args = vec![
                    "exec".to_string(),
                    "--user".to_string(),
                    user.clone(),
                    container_name.to_string(),
                    "sh".to_string(),
                    "-c".to_string(),
                    "set -eu; cd /workspace; git init -q -b \"$1\"".to_string(),
                    "_".to_string(),
                    checked_branch,
                ];
                let out = self
                    .docker
                    .run_docker(&args, None, Duration::from_secs(GIT_TIMEOUT_SECS))
                    .await?;
                if !out.success() {
                    return Err(AppError::service_unavailable(
                        "git_failed",
                        format!(
                            "Не удалось инициализировать пустой git-репозиторий в контейнере: {}",
                            safe_daemon_error_message(&out)
                        ),
                    ));
                }
            }

            if let Some(wref) = state.wip_ref.as_deref()
                && wref.starts_with(WIP_REF_PREFIX)
            {
                let wip_bundle_path = tmpdir.path().join("wip.bundle");
                if let Some(path) = self
                    .git
                    .export_ref_bundle(state.project_id, wref, &wip_bundle_path, Some(max_bytes))
                    .await?
                {
                    let bytes = fs::read(&path).map_err(|err| {
                        AppError::internal(format!("Не удалось прочитать WIP git bundle: {err}"))
                    })?;
                    self.restore_container_wip_from_bundle(container_name, &user, &bytes, wref)
                        .await?;
                }
            }
            return Ok(());
        }

        if let Some(wref) = state.wip_ref.as_deref()
            && wref.starts_with(WIP_TARBALL_PREFIX)
        {
            let tmpdir = tempfile::Builder::new()
                .prefix("berry-wip-restore-")
                .tempdir()
                .map_err(|err| {
                    AppError::internal(format!("Не удалось создать tmpdir WIP: {err}"))
                })?;
            let staged = tmpdir.path().join("staged");
            if restore_wip_tarball(&staged, &self.sandbox_root(), wref)? {
                let tar_bytes = pack_dir_to_tar_bytes(&staged)?;
                if !tar_bytes.is_empty() {
                    let args = vec![
                        "exec".to_string(),
                        "-i".to_string(),
                        "--user".to_string(),
                        user,
                        container_name.to_string(),
                        "tar".to_string(),
                        "-xf".to_string(),
                        "-".to_string(),
                        "-C".to_string(),
                        "/workspace".to_string(),
                    ];
                    let out = self
                        .docker
                        .run_docker(
                            &args,
                            Some(&tar_bytes),
                            Duration::from_secs(GIT_TIMEOUT_SECS),
                        )
                        .await?;
                    if !out.success() {
                        return Err(AppError::service_unavailable(
                            "git_failed",
                            format!(
                                "Не удалось восстановить WIP-архив в томе песочницы: {}",
                                safe_daemon_error_message(&out)
                            ),
                        ));
                    }
                }
            }
        }
        Ok(())
    }

    async fn restore_container_wip_from_bundle(
        &self,
        container_name: &str,
        user: &str,
        bundle_bytes: &[u8],
        wip_ref: &str,
    ) -> Result<()> {
        let script = concat!(
            "set -eu; ",
            "REF=\"$1\"; ",
            "BUNDLE=\"/workspace/.berry-wip.bundle\"; ",
            "trap 'rm -f \"$BUNDLE\"' EXIT; ",
            "cat > \"$BUNDLE\"; ",
            "cd /workspace; ",
            "git -c core.hooksPath=/dev/null -c core.fsmonitor=false ",
            "-c transfer.fsckObjects=true -c fetch.fsckObjects=true ",
            "fetch --no-tags \"$BUNDLE\" \"$REF\"; ",
            "git -c core.hooksPath=/dev/null read-tree --reset -u FETCH_HEAD; ",
            "if git -c core.hooksPath=/dev/null rev-parse --verify HEAD >/dev/null 2>&1; then ",
            "  git -c core.hooksPath=/dev/null reset --mixed HEAD >/dev/null; ",
            "fi"
        );
        let args = vec![
            "exec".to_string(),
            "-i".to_string(),
            "--user".to_string(),
            user.to_string(),
            container_name.to_string(),
            "sh".to_string(),
            "-c".to_string(),
            script.to_string(),
            "_".to_string(),
            wip_ref.to_string(),
        ];
        let out = self
            .docker
            .run_docker(
                &args,
                Some(bundle_bytes),
                Duration::from_secs(GIT_TIMEOUT_SECS),
            )
            .await?;
        if !out.success() {
            return Err(AppError::service_unavailable(
                "git_failed",
                format!(
                    "Не удалось восстановить WIP-снимок в томе песочницы: {}",
                    safe_daemon_error_message(&out)
                ),
            ));
        }
        Ok(())
    }

    async fn mark_failed(&self, state: &SandboxState, error_code: &str) -> Result<()> {
        let reg = metrics();
        reg.inc_counter("sandbox_runs_total", &[("result", "failed")]);
        let now = Utc::now();
        let mut tx = self.pool.begin().await?;
        sqlx::query(
            "UPDATE sandbox_runs \
             SET status = $2, reason = $3, finished_at = $4, updated_at = $4 \
             WHERE id = $1",
        )
        .bind(state.id)
        .bind(SANDBOX_FAILED)
        .bind(error_code)
        .bind(now)
        .execute(&mut *tx)
        .await?;

        let ev = build_sandbox_failed_event(
            state.id,
            state.session_id,
            state.turn_id,
            state.workspace_id,
            state.project_id,
            error_code,
        );
        let _ = publish_event(&mut tx, &ev).await?;
        tx.commit().await?;
        Ok(())
    }

    async fn link_call(&self, tool_call_id: Uuid, sandbox_run_id: Uuid) -> Result<()> {
        if tool_call_id.is_nil() {
            return Ok(());
        }
        sqlx::query("UPDATE agent_tool_calls SET sandbox_run_id = $2 WHERE id = $1")
            .bind(tool_call_id)
            .bind(sandbox_run_id)
            .execute(&self.pool)
            .await?;
        Ok(())
    }

    fn info_from_state(&self, state: &SandboxState) -> SandboxRunInfo {
        SandboxRunInfo {
            id: state.id,
            status: if state.container_name.is_some() {
                SANDBOX_RUNNING.to_string()
            } else {
                SANDBOX_CREATING.to_string()
            },
            workspace_path: state.workspace_path.clone(),
            branch: state.branch.clone(),
            container_name: state.container_name.clone(),
            base_commit: state.base_commit.clone(),
            image: state.image.clone(),
            sandbox_uid: self.sandbox_ids().0,
            workspace_volume: state.workspace_volume.clone(),
            network_mode: state.network_mode.clone(),
            mount_mode: state.mount_mode.clone(),
            docker_mode: self.docker.mode().to_string(),
        }
    }
}

#[derive(sqlx::FromRow)]
struct OrphanRow {
    id: Uuid,
    session_id: Uuid,
    turn_id: Uuid,
    container_name: Option<String>,
    workspace_path: String,
    started_at: Option<DateTime<Utc>>,
    created_at: DateTime<Utc>,
    turn_status: Option<String>,
    workspace_id: Option<Uuid>,
    project_id: Option<Uuid>,
}

/// 3-фазная уборка осиротевших песочниц и управляемых Docker-ресурсов (DB -> Docker -> DB).
///
/// Порядок уборки Docker-ресурсов строго детерминирован:
/// `containers -> networks -> ephemeral volumes` (никогда не удаляет `agent_binary` и `cache`).
pub async fn cleanup_orphan_sandboxes(
    pool: &PgPool,
    docker: Option<&DockerCli>,
    settings: &Settings,
    now: Option<DateTime<Utc>>,
) -> Result<CleanupResult> {
    let started = Instant::now();
    let moment = now.unwrap_or_else(Utc::now);
    let cutoff = moment - chrono::Duration::hours(settings.sandbox_orphan_hours.max(1));

    // Фаза 1 (короткое чтение БД): выбираем живые песочницы-кандидаты.
    let live_rows: Vec<OrphanRow> = sqlx::query_as(
        "SELECT sr.id, sr.session_id, sr.turn_id, sr.container_name, sr.workspace_path, \
                sr.started_at, sr.created_at, t.status AS turn_status, s.workspace_id, s.project_id \
         FROM sandbox_runs sr \
         LEFT JOIN agent_turns t ON t.id = sr.turn_id \
         LEFT JOIN agent_sessions s ON s.id = sr.session_id \
         WHERE sr.status = ANY($1)",
    )
    .bind(LIVE_SANDBOX_STATUSES)
    .fetch_all(pool)
    .await?;

    let candidates: Vec<OrphanRow> = live_rows
        .into_iter()
        .filter(|row| {
            let turn_finished = row
                .turn_status
                .as_deref()
                .is_some_and(|st| FINAL_TURN_STATUSES.contains(&st));
            turn_finished || row.created_at < cutoff
        })
        .collect();

    // Фаза 2 (вне транзакции БД): останавливаем контейнеры и удаляем рабочие копии.
    let mut containers_removed = 0usize;
    let mut workspaces_removed = 0usize;
    for item in &candidates {
        if let (Some(cli), Some(cname)) = (docker, item.container_name.as_deref()) {
            if cli.stop_container(cname).await.is_ok() {
                containers_removed += 1;
            }
        }
        if remove_workspace_dir(&item.workspace_path) {
            workspaces_removed += 1;
        }
    }

    // Фаза 3 (короткая tx БД): фиксируем статус `stopped` с причиной `orphaned` и публикуем события.
    let mut runs_stopped = 0usize;
    if !candidates.is_empty() {
        let mut tx = pool.begin().await?;
        for item in &candidates {
            let locked: Option<(Uuid,)> = sqlx::query_as(
                "SELECT id FROM sandbox_runs \
                 WHERE id = $1 AND status = ANY($2) \
                 FOR UPDATE SKIP LOCKED",
            )
            .bind(item.id)
            .bind(LIVE_SANDBOX_STATUSES)
            .fetch_optional(&mut *tx)
            .await?;
            if locked.is_none() {
                continue;
            }
            let duration_ms = item
                .started_at
                .map(|s| (moment - s).num_milliseconds().max(0).min(i32::MAX as i64) as i32);
            sqlx::query(
                "UPDATE sandbox_runs \
                 SET status = $2, reason = $3, finished_at = $4, workspace_cleaned_at = $4, updated_at = $4 \
                 WHERE id = $1",
            )
            .bind(item.id)
            .bind(SANDBOX_STOPPED)
            .bind(REASON_ORPHANED)
            .bind(moment)
            .execute(&mut *tx)
            .await?;
            runs_stopped += 1;

            if let Some(ws_id) = item.workspace_id {
                let ev = build_sandbox_stopped_event(
                    item.id,
                    item.session_id,
                    item.turn_id,
                    ws_id,
                    item.project_id,
                    duration_ms,
                    REASON_ORPHANED,
                );
                let _ = publish_event(&mut tx, &ev).await?;
            }
        }
        tx.commit().await?;
    }

    // Унифицированная уборка осиротевших Docker-ресурсов: containers -> networks -> ephemeral volumes.
    let mut networks_removed = 0usize;
    let mut volumes_removed = 0usize;
    if let Some(cli) = docker {
        let active_rows: Vec<(Uuid, Option<String>)> =
            sqlx::query_as("SELECT id, container_name FROM sandbox_runs WHERE status = ANY($1)")
                .bind(LIVE_SANDBOX_STATUSES)
                .fetch_all(pool)
                .await?;

        let live_hexes: Vec<String> = active_rows
            .iter()
            .map(|(id, _)| id.simple().to_string())
            .collect();
        let live_names: HashSet<String> = active_rows
            .into_iter()
            .filter_map(|(_, cname)| cname)
            .collect();

        // 1. Контейнеры
        if let Ok(daemon_containers) = cli.list_managed_containers().await {
            for cname in daemon_containers {
                if live_names.contains(&cname) || live_hexes.iter().any(|h| cname.contains(h)) {
                    continue;
                }
                // Повторная проверка БД перед удалением (защита от гонок с новым ходом).
                let still_live: Option<(Uuid,)> = sqlx::query_as(
                    "SELECT id FROM sandbox_runs \
                     WHERE container_name = $1 AND status = ANY($2) LIMIT 1",
                )
                .bind(&cname)
                .bind(LIVE_SANDBOX_STATUSES)
                .fetch_optional(pool)
                .await?;
                if still_live.is_some() {
                    continue;
                }
                if cli.stop_container(&cname).await.is_ok() {
                    containers_removed += 1;
                }
            }
        }

        // 2. Управляемые `--internal` сети
        if let Ok(daemon_networks) = cli.list_managed_networks().await {
            for net_name in daemon_networks {
                if live_hexes.iter().any(|h| net_name.contains(h)) {
                    continue;
                }
                if cli.remove_network(&net_name).await.is_ok() {
                    networks_removed += 1;
                }
            }
        }

        // 3. Эфемерные рабочие тома (agent_binary и cache никогда не попадают в список).
        if let Ok(daemon_volumes) = cli.list_managed_ephemeral_volumes().await {
            for vol_name in daemon_volumes {
                if live_hexes.iter().any(|h| vol_name.contains(h)) {
                    continue;
                }
                if cli.remove_volume(&vol_name).await.is_ok() {
                    volumes_removed += 1;
                }
            }
        }
    }

    tracing::info!(
        runs_stopped,
        containers_removed,
        networks_removed,
        volumes_removed,
        workspaces_removed,
        elapsed_ms = started.elapsed().as_millis() as u64,
        "sandbox.cleanup_finished"
    );
    Ok(CleanupResult {
        runs_stopped,
        containers_removed,
        networks_removed,
        volumes_removed,
        workspaces_removed,
    })
}

fn pack_dir_to_tar_bytes(dir: &Path) -> Result<Vec<u8>> {
    let mut buf = Vec::new();
    {
        let mut builder = tar::Builder::new(&mut buf);
        builder.append_dir_all(".", dir).map_err(|err| {
            AppError::internal(format!("Не удалось упаковать WIP-каталог в tar: {err}"))
        })?;
        builder.finish().map_err(|err| {
            AppError::internal(format!("Не удалось завершить упаковку WIP-архива: {err}"))
        })?;
    }
    Ok(buf)
}

fn remove_workspace_dir(workspace_path: &str) -> bool {
    if workspace_path.trim().is_empty() {
        return false;
    }
    let path = PathBuf::from(workspace_path);
    if !path.exists() {
        return false;
    }
    let _ = fs::remove_dir_all(&path);
    if let Some(parent) = path.parent()
        && parent.is_dir()
        && fs::read_dir(parent).is_ok_and(|mut it| it.next().is_none())
    {
        let _ = fs::remove_dir(parent);
    }
    !path.exists()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sandbox_run_events_always_include_project_id() {
        let run_id = Uuid::new_v4();
        let session_id = Uuid::new_v4();
        let turn_id = Uuid::new_v4();
        let ws_id = Uuid::new_v4();
        let project_id = Uuid::new_v4();

        let started = build_sandbox_started_event(
            run_id,
            session_id,
            turn_id,
            ws_id,
            project_id,
            "alpine:3.20",
            Some("berry/task-12345678"),
            "rootless",
            "berry-sandbox-1",
            "none",
            "volume",
        );
        assert_eq!(started.event_type, EVENT_SANDBOX_RUN_STARTED);
        assert_eq!(started.workspace_id, Some(ws_id));
        assert_eq!(started.project_id, Some(project_id));

        let stopped = build_sandbox_stopped_event(
            run_id,
            session_id,
            turn_id,
            ws_id,
            Some(project_id),
            Some(120),
            REASON_TURN_FINISHED,
        );
        assert_eq!(stopped.event_type, EVENT_SANDBOX_RUN_STOPPED);
        assert_eq!(stopped.workspace_id, Some(ws_id));
        assert_eq!(stopped.project_id, Some(project_id));

        let failed = build_sandbox_failed_event(
            run_id,
            session_id,
            turn_id,
            ws_id,
            project_id,
            "sandbox_unavailable",
        );
        assert_eq!(failed.event_type, EVENT_SANDBOX_RUN_FAILED);
        assert_eq!(failed.workspace_id, Some(ws_id));
        assert_eq!(failed.project_id, Some(project_id));
    }
}
