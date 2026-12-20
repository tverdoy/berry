//! Обёртка над Docker CLI, режимы демона песочницы (`local_rootful`, `rootless`, `remote`,
//! `proxy`), строгая проверка `rootless` и обновление метрик `sandbox_daemon_*` без утечки
//! учётных данных.

use std::collections::{BTreeSet, HashMap};
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::sync::LazyLock;
use std::time::{Duration, Instant};

use berry_core::{AppError, Result, Settings, redact_str};
use berry_observability::metrics;
use regex::Regex;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::process::{Child, Command};
use url::Url;
use uuid::Uuid;

use crate::contracts::{
    SANDBOX_DOCKER_MODE_LOCAL_ROOTFUL, SANDBOX_DOCKER_MODE_REMOTE, SANDBOX_DOCKER_MODE_ROOTLESS,
    SANDBOX_DOCKER_MODES,
};

/// Вид адреса демона для логов/метрик без раскрытия URL и паролей.
pub const ADDRESS_KIND_LOCAL: &str = "local";
pub const ADDRESS_KIND_UNIX: &str = "unix";
pub const ADDRESS_KIND_TCP: &str = "tcp";

/// Переменная окружения режима демона внутри контейнера.
pub const CONTAINER_MODE_ENV: &str = "BERRY_SANDBOX_DOCKER_MODE";

/// Унифицированные метки управляемых Docker-ресурсов `berry`.
pub const MANAGED_LABEL: &str = "berry.managed";
pub const SANDBOX_LABEL: &str = "berry.sandbox";
pub const RESOURCE_KIND_LABEL: &str = "berry.resource_kind";
pub const RUN_ID_LABEL: &str = "berry.run_id";

pub const RESOURCE_KIND_SANDBOX: &str = "sandbox";
pub const RESOURCE_KIND_SIDECAR: &str = "sidecar";
pub const RESOURCE_KIND_MCP_STDIO: &str = "mcp_stdio";
pub const RESOURCE_KIND_WORKSPACE_VOLUME: &str = "workspace_volume";
pub const RESOURCE_KIND_INTERNAL_NETWORK: &str = "internal_network";
pub const RESOURCE_KIND_AGENT_BINARY: &str = "agent_binary";
pub const RESOURCE_KIND_AGENT_LOADER: &str = "agent_loader";
pub const RESOURCE_KIND_CACHE: &str = "cache";
pub const RESOURCE_KIND_ENV_IMAGE: &str = "env_image";

pub const CONTAINER_PREFIX: &str = "berry-sandbox";
pub const VOLUME_PREFIX: &str = "berry-ws";
pub const NETWORK_PREFIX: &str = "berry-net";
pub const RUN_DIR: &str = "/run/berry";
pub const WORKSPACE_MARKER: &str = ".berry-sandbox-workspace";

pub const DAEMON_INFO_FORMAT: &str = "{{.ServerVersion}} {{json .SecurityOptions}}";
pub const DAEMON_TIMEOUT_SECS: u64 = 60;
pub const TIMEOUT_KILL_SECS: u64 = 5;
pub const HOST_TIMEOUT_GRACE_SECS: u64 = 10;

const FALLBACK_USER_UID: u32 = 1000;
const DAEMON_ERROR_MARKERS: &[&str] = &[
    "cannot connect to the docker daemon",
    "is the docker daemon running",
    "error during connect",
    "cannot connect to the docker daemon at",
    "docker daemon is not running",
    "dial unix",
];

static URL_CREDS_STRIP_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?P<scheme>[a-zA-Z][a-zA-Z0-9+.-]*://)[^/\s@]*@")
        .expect("valid credentials strip regex")
});

/// Результат проверки доступности Docker-демона песочницы.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DaemonStatus {
    pub reachable: bool,
    pub rootless: bool,
    pub version: Option<String>,
    pub error: Option<String>,
}

/// Конфигурация подключения к Docker-демону песочницы.
#[derive(Clone, PartialEq, Eq)]
pub struct SandboxDaemon {
    pub mode: String,
    pub host: Option<String>,
    pub cert_path: Option<String>,
}

impl std::fmt::Debug for SandboxDaemon {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("SandboxDaemon")
            .field("mode", &self.mode)
            .field("address_kind", &self.safe_address())
            .field("tls_verify", &self.tls_verify())
            .finish()
    }
}

impl SandboxDaemon {
    /// Создаёт и валидирует конфигурацию демона песочницы.
    pub fn new(
        mode: impl Into<String>,
        host: Option<String>,
        cert_path: Option<String>,
    ) -> Result<Self> {
        let mode = mode.into();
        if !SANDBOX_DOCKER_MODES.contains(&mode.as_str()) {
            return Err(AppError::validation(format!(
                "Недопустимое значение BERRY_SANDBOX_DOCKER_MODE: '{mode}'"
            )));
        }
        Ok(Self {
            mode,
            host: host.filter(|s| !s.trim().is_empty()),
            cert_path: cert_path.filter(|s| !s.trim().is_empty()),
        })
    }

    /// Строит конфигурацию демона из `Settings`.
    pub fn from_settings(settings: &Settings) -> Result<Self> {
        Self::new(
            settings.sandbox_docker_mode.clone(),
            settings.sandbox_docker_host.clone(),
            settings.sandbox_docker_cert_path.clone(),
        )
    }

    /// Вид адреса демона (`local`, `unix`, `tcp`) без раскрытия хоста и учётных данных.
    pub fn address_kind(&self) -> &'static str {
        let Some(host) = self.host.as_deref() else {
            return ADDRESS_KIND_LOCAL;
        };
        if let Ok(parsed) = Url::parse(host) {
            return match parsed.scheme() {
                "unix" => ADDRESS_KIND_UNIX,
                "tcp" | "http" | "https" => ADDRESS_KIND_TCP,
                _ => ADDRESS_KIND_LOCAL,
            };
        }
        if host.starts_with("unix://") {
            ADDRESS_KIND_UNIX
        } else if host.starts_with("tcp://")
            || host.starts_with("http://")
            || host.starts_with("https://")
        {
            ADDRESS_KIND_TCP
        } else {
            ADDRESS_KIND_LOCAL
        }
    }

    /// Безопасное представление адреса демона для логов и метрик.
    pub fn safe_address(&self) -> &'static str {
        self.address_kind()
    }

    /// Требуется ли TLS-верификация сертификатов (`remote` или задан `cert_path`).
    pub fn tls_verify(&self) -> bool {
        self.mode == SANDBOX_DOCKER_MODE_REMOTE || self.cert_path.is_some()
    }

    /// Работает ли демон на удалённом хосте (`mode == "remote"`).
    pub fn is_remote(&self) -> bool {
        self.mode == SANDBOX_DOCKER_MODE_REMOTE
    }

    /// Переменные окружения для дочерних вызовов `docker` CLI.
    pub fn env(&self) -> HashMap<String, String> {
        let mut env = HashMap::new();
        let effective_host = self.host.clone().or_else(|| {
            if self.mode == SANDBOX_DOCKER_MODE_ROOTLESS {
                Some(default_rootless_socket())
            } else {
                None
            }
        });
        if let Some(host) = effective_host {
            env.insert("DOCKER_HOST".to_string(), host);
        }
        if self.tls_verify() {
            env.insert("DOCKER_TLS_VERIFY".to_string(), "1".to_string());
        }
        if let Some(cert_path) = &self.cert_path {
            env.insert("DOCKER_CERT_PATH".to_string(), cert_path.clone());
        }
        env
    }
}

/// Возвращает безопасный сокет rootless Docker для текущего UID (`unix:///run/user/<uid>/docker.sock`).
pub fn default_rootless_socket() -> String {
    let uid = current_process_uid();
    format!("unix:///run/user/{uid}/docker.sock")
}

/// Безопасно (без `unsafe`) определяет UID текущего процесса на Unix.
pub fn current_process_uid() -> u32 {
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        if let Ok(meta) = std::fs::metadata("/proc/self") {
            return meta.uid();
        }
    }
    FALLBACK_USER_UID
}

/// Безопасно (без `unsafe`) определяет GID текущего процесса на Unix.
pub fn current_process_gid() -> u32 {
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        if let Ok(meta) = std::fs::metadata("/proc/self") {
            return meta.gid();
        }
    }
    FALLBACK_USER_UID
}

/// Удаляет учётные данные из адресов демона (`tcp://user:pass@host` -> `tcp://host`).
pub fn strip_credentials(text: &str) -> String {
    URL_CREDS_STRIP_RE.replace_all(text, "$scheme").into_owned()
}

/// Разбирает вывод `docker info --format '{{.ServerVersion}} {{json .SecurityOptions}}'`.
pub fn parse_daemon_info(output: &str) -> (bool, Option<String>) {
    let trimmed = output.trim();
    if trimmed.is_empty() {
        return (false, None);
    }
    let rootless = trimmed.to_ascii_lowercase().contains("rootless");
    let version = trimmed.split_whitespace().next().map(str::to_string);
    (rootless, version)
}

/// Нормализует архитектуру демона Docker к `amd64` или `arm64`.
pub fn normalize_docker_arch(raw: &str) -> String {
    match raw.trim().to_ascii_lowercase().as_str() {
        "x86_64" | "amd64" => "amd64".to_string(),
        "aarch64" | "arm64" | "arm64/v8" => "arm64".to_string(),
        "" => "amd64".to_string(),
        other => other.to_string(),
    }
}

/// Формирует опции tmpfs для `/run/berry` с учётом `mcp_uid`.
pub fn run_dir_tmpfs(mcp_uid: Option<u32>) -> String {
    match mcp_uid {
        Some(uid) => format!("{RUN_DIR}:uid={uid},gid={uid},mode=0700,noexec,nosuid,size=16m"),
        None => format!("{RUN_DIR}:rw,noexec,nosuid,size=16m"),
    }
}

/// Детерминированное имя контейнера песочницы `berry-sandbox-<run_id_hex>`.
pub fn container_identity(run_id: Option<Uuid>) -> (String, String) {
    let label = run_id.unwrap_or_else(Uuid::new_v4).simple().to_string();
    (format!("{CONTAINER_PREFIX}-{label}"), label)
}

/// Результат выполнения внешней CLI-команды (`docker` или `git`).
#[derive(Debug, Clone)]
pub struct CommandOutput {
    pub status_code: i32,
    pub stdout: Vec<u8>,
    pub stderr: Vec<u8>,
}

impl CommandOutput {
    /// Возвращает `true`, если процесс завершился с кодом 0.
    pub fn success(&self) -> bool {
        self.status_code == 0
    }

    /// Декодирует `stdout` в UTF-8 с заменой битых последовательностей.
    pub fn stdout_lossy(&self) -> String {
        String::from_utf8_lossy(&self.stdout).into_owned()
    }

    /// Декодирует `stderr` в UTF-8 с заменой битых последовательностей.
    pub fn stderr_lossy(&self) -> String {
        String::from_utf8_lossy(&self.stderr).into_owned()
    }
}

/// Возвращает `true`, если `stderr` указывает на недоступность Docker-демона.
pub fn is_daemon_error(output: &CommandOutput) -> bool {
    let low = output.stderr_lossy().to_ascii_lowercase();
    DAEMON_ERROR_MARKERS.iter().any(|m| low.contains(m))
}

/// Возвращает `true`, если контейнер/объект уже отсутствует.
pub fn is_missing_docker_object(output: &CommandOutput) -> bool {
    let low = output.stderr_lossy().to_ascii_lowercase();
    low.contains("no such container")
        || low.contains("no such object")
        || low.contains("no such volume")
        || low.contains("no such network")
        || low.contains("not found")
}

/// Форматирует безопасное сообщение об ошибке Docker-демона без секретов и паролей.
pub fn safe_daemon_error_message(output: &CommandOutput) -> String {
    let text = strip_credentials(&redact_str(output.stderr_lossy().trim()));
    let truncated: String = text.chars().take(400).collect();
    if truncated.is_empty() {
        "демон Docker не принял команду".to_string()
    } else {
        truncated
    }
}

/// Спецификация запуска контейнера песочницы.
#[derive(Debug, Clone)]
pub struct SandboxContainerSpec {
    pub image: String,
    pub workspace_path: String,
    pub mirror_path: Option<String>,
    pub memory: String,
    pub cpus: String,
    pub pids_limit: u32,
    pub user: String,
    pub timeout_seconds: u64,
    pub network: String,
    pub run_id: Option<Uuid>,
    pub mcp_uid: Option<u32>,
    pub read_only_rootfs: bool,
    pub ipc_mode: String,
    pub nofile_limit: u32,
    pub tmpfs_size_mb: u32,
    pub workspace_volume: Option<String>,
    pub agent_volume: Option<String>,
    pub extra_mounts: Vec<String>,
    pub extra_env: Vec<(String, String)>,
    pub resource_kind: String,
}

impl Default for SandboxContainerSpec {
    fn default() -> Self {
        Self {
            image: "alpine:3.20".to_string(),
            workspace_path: "/workspace".to_string(),
            mirror_path: None,
            memory: "1g".to_string(),
            cpus: "1".to_string(),
            pids_limit: 256,
            user: "1000:1000".to_string(),
            timeout_seconds: 120,
            network: "none".to_string(),
            run_id: None,
            mcp_uid: Some(65_534),
            read_only_rootfs: true,
            ipc_mode: "private".to_string(),
            nofile_limit: 1024,
            tmpfs_size_mb: 256,
            workspace_volume: None,
            agent_volume: None,
            extra_mounts: Vec::new(),
            extra_env: Vec::new(),
            resource_kind: RESOURCE_KIND_SANDBOX.to_string(),
        }
    }
}

/// Результат выполнения команды внутри контейнера через `docker exec`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ContainerExecResult {
    pub exit_code: i32,
    pub stdout: String,
    pub stderr: String,
    pub duration_ms: i32,
    pub truncated: bool,
}

/// Обёртка над CLI `docker` с поддержкой режимов `local_rootful`/`rootless`/`remote`/`proxy`.
#[derive(Debug, Clone)]
pub struct DockerCli {
    docker_binary: String,
    daemon: SandboxDaemon,
    sandbox_root: Option<PathBuf>,
    host_root: Option<PathBuf>,
    output_max_bytes: usize,
}

impl DockerCli {
    /// Создаёт клиент Docker CLI из `Settings`.
    pub fn from_settings(settings: &Settings) -> Result<Self> {
        let daemon = SandboxDaemon::from_settings(settings)?;
        Ok(Self {
            docker_binary: "docker".to_string(),
            daemon,
            sandbox_root: Some(PathBuf::from(&settings.sandbox_root)),
            host_root: settings.sandbox_host_root.as_ref().map(PathBuf::from),
            output_max_bytes: settings.sandbox_output_max_bytes,
        })
    }

    /// Создаёт клиент с явной конфигурацией демона (удобно в тестах и проверках).
    pub fn new(daemon: SandboxDaemon) -> Self {
        Self {
            docker_binary: "docker".to_string(),
            daemon,
            sandbox_root: None,
            host_root: None,
            output_max_bytes: 65_536,
        }
    }

    /// Возвращает имя бинарника `docker`.
    pub fn binary(&self) -> &str {
        &self.docker_binary
    }

    /// Возвращает конфигурацию демона.
    pub fn daemon(&self) -> &SandboxDaemon {
        &self.daemon
    }

    /// Возвращает режим демона (`local_rootful`, `rootless`, `remote`, `proxy`).
    pub fn mode(&self) -> &str {
        &self.daemon.mode
    }

    /// Выполняет команду `docker` с опциональным `stdin` и таймаутом.
    pub async fn run_docker(
        &self,
        args: &[String],
        stdin: Option<&[u8]>,
        timeout: Duration,
    ) -> Result<CommandOutput> {
        let mut cmd = Command::new(&self.docker_binary);
        cmd.args(args)
            .envs(self.daemon.env())
            .stdin(if stdin.is_some() {
                Stdio::piped()
            } else {
                Stdio::null()
            })
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .kill_on_drop(true);

        let mut child = cmd.spawn().map_err(|err| {
            AppError::service_unavailable(
                "sandbox_unavailable",
                format!("Не удалось запустить docker CLI: {err}"),
            )
        })?;

        if let Some(input) = stdin
            && let Some(mut child_stdin) = child.stdin.take()
        {
            let _ = child_stdin.write_all(input).await;
            let _ = child_stdin.shutdown().await;
        }

        let output = tokio::time::timeout(timeout, child.wait_with_output())
            .await
            .map_err(|_| {
                AppError::service_unavailable(
                    "sandbox_unavailable",
                    "Демон Docker не ответил за отведённое время",
                )
            })?
            .map_err(|err| {
                AppError::service_unavailable(
                    "sandbox_unavailable",
                    format!("Ошибка ожидания docker CLI: {err}"),
                )
            })?;

        Ok(CommandOutput {
            status_code: output.status.code().unwrap_or(-1),
            stdout: output.stdout,
            stderr: output.stderr,
        })
    }

    /// Запускает долгоживущий дочерний процесс `docker` с подключёнными `stdin`/`stdout`/`stderr`.
    pub fn spawn_docker(&self, args: &[String]) -> Result<Child> {
        let mut cmd = Command::new(&self.docker_binary);
        cmd.args(args)
            .envs(self.daemon.env())
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .kill_on_drop(true);

        cmd.spawn().map_err(|err| {
            AppError::service_unavailable(
                "sandbox_unavailable",
                format!("Не удалось запустить процесс docker: {err}"),
            )
        })
    }

    /// Проверяет доступность демона и строгое соответствие профилю `rootless`.
    pub async fn daemon_status(&self) -> DaemonStatus {
        let args = vec![
            "info".to_string(),
            "--format".to_string(),
            DAEMON_INFO_FORMAT.to_string(),
        ];
        let output = match self
            .run_docker(&args, None, Duration::from_secs(DAEMON_TIMEOUT_SECS))
            .await
        {
            Ok(out) => out,
            Err(err) => {
                return DaemonStatus {
                    reachable: false,
                    rootless: false,
                    version: None,
                    error: Some(strip_credentials(&redact_str(&err.message))),
                };
            }
        };

        if !output.success() {
            return DaemonStatus {
                reachable: false,
                rootless: false,
                version: None,
                error: Some(safe_daemon_error_message(&output)),
            };
        }

        let (rootless, version) = parse_daemon_info(&output.stdout_lossy());
        if self.daemon.mode == SANDBOX_DOCKER_MODE_ROOTLESS && !rootless {
            return DaemonStatus {
                reachable: false,
                rootless: false,
                version,
                error: Some("Демон Docker работает не в режиме rootless".to_string()),
            };
        }

        DaemonStatus {
            reachable: true,
            rootless,
            version,
            error: None,
        }
    }

    /// Определяет архитектуру Docker-демона (`amd64` или `arm64`).
    pub async fn daemon_arch(&self) -> Result<String> {
        let args = vec![
            "info".to_string(),
            "--format".to_string(),
            "{{.Architecture}}".to_string(),
        ];
        let output = self
            .run_docker(&args, None, Duration::from_secs(DAEMON_TIMEOUT_SECS))
            .await?;
        if !output.success() {
            return Err(AppError::service_unavailable(
                "sandbox_unavailable",
                safe_daemon_error_message(&output),
            ));
        }
        Ok(normalize_docker_arch(&output.stdout_lossy()))
    }

    /// Преобразует путь воркера в путь хоста для bind-монтирования.
    pub fn host_path(&self, path: &str) -> String {
        if self.daemon.is_remote() {
            return path.to_string();
        }
        let (Some(sb_root), Some(h_root)) = (&self.sandbox_root, &self.host_root) else {
            return path.to_string();
        };
        let sb_str = sb_root.to_string_lossy();
        let h_str = h_root.to_string_lossy();
        if path == sb_str.as_ref() {
            return h_str.into_owned();
        }
        let prefix = format!("{sb_str}/");
        if let Some(rest) = path.strip_prefix(&prefix) {
            return format!("{h_str}/{rest}");
        }
        path.to_string()
    }

    /// Формирует полный список аргументов `docker run -d ...` со всеми флагами безопасности.
    pub fn build_run_args(
        &self,
        spec: &SandboxContainerSpec,
        container_name: &str,
        run_label: &str,
    ) -> Vec<String> {
        let use_volume = spec.workspace_volume.is_some();
        let mut args = vec![
            "run".to_string(),
            "-d".to_string(),
            "--name".to_string(),
            container_name.to_string(),
            "--network".to_string(),
            spec.network.clone(),
        ];
        if spec.read_only_rootfs {
            args.push("--read-only".to_string());
        }
        args.extend([
            "--cap-drop".to_string(),
            "ALL".to_string(),
            "--security-opt".to_string(),
            "no-new-privileges".to_string(),
            "--ipc".to_string(),
            spec.ipc_mode.clone(),
            "--ulimit".to_string(),
            format!("nofile={}:{}", spec.nofile_limit, spec.nofile_limit),
            "--memory".to_string(),
            spec.memory.clone(),
            "--cpus".to_string(),
            spec.cpus.clone(),
            "--pids-limit".to_string(),
            spec.pids_limit.to_string(),
            "--user".to_string(),
            spec.user.clone(),
            "--tmpfs".to_string(),
            format!("/tmp:rw,noexec,nosuid,size={}m", spec.tmpfs_size_mb),
            "--tmpfs".to_string(),
            run_dir_tmpfs(spec.mcp_uid),
            "-e".to_string(),
            "GIT_OPTIONAL_LOCKS=0".to_string(),
            "-e".to_string(),
            format!("{CONTAINER_MODE_ENV}={}", self.daemon.mode),
            "--label".to_string(),
            format!("{MANAGED_LABEL}=true"),
            "--label".to_string(),
            format!("{RESOURCE_KIND_LABEL}={}", spec.resource_kind),
            "--label".to_string(),
            format!("{SANDBOX_LABEL}=true"),
            "--label".to_string(),
            format!("{RUN_ID_LABEL}={run_label}"),
            "--workdir".to_string(),
            "/workspace".to_string(),
        ]);

        if let Some(vol) = &spec.workspace_volume {
            args.extend(["-v".to_string(), format!("{vol}:/workspace")]);
        } else {
            args.extend([
                "-v".to_string(),
                format!("{}:/workspace", self.host_path(&spec.workspace_path)),
            ]);
        }
        if let Some(agent_vol) = &spec.agent_volume {
            args.extend(["-v".to_string(), format!("{agent_vol}:/opt/berry:ro")]);
        }
        if let Some(mirror) = &spec.mirror_path
            && !use_volume
        {
            args.extend([
                "-v".to_string(),
                format!("{}:{mirror}:ro", self.host_path(mirror)),
            ]);
        }
        for mount in &spec.extra_mounts {
            args.extend(["-v".to_string(), mount.clone()]);
        }
        for (k, v) in &spec.extra_env {
            args.extend(["-e".to_string(), format!("{k}={v}")]);
        }
        args.extend([
            spec.image.clone(),
            "sh".to_string(),
            "-c".to_string(),
            "while true; do sleep 3600; done".to_string(),
        ]);
        args
    }

    /// Запускает усиленный контейнер песочницы и возвращает его имя.
    pub async fn start_container(&self, spec: &SandboxContainerSpec) -> Result<String> {
        let (container_name, run_label) = container_identity(spec.run_id);
        let args = self.build_run_args(spec, &container_name, &run_label);
        let output = self
            .run_docker(&args, None, Duration::from_secs(DAEMON_TIMEOUT_SECS))
            .await?;
        if !output.success() {
            return Err(AppError::service_unavailable(
                "sandbox_unavailable",
                safe_daemon_error_message(&output),
            ));
        }
        tracing::info!(
            container = %container_name,
            image = %spec.image,
            docker_mode = %self.daemon.mode,
            docker_address = self.daemon.safe_address(),
            network_mode = %spec.network,
            mount_mode = if spec.workspace_volume.is_some() { "volume" } else { "bind" },
            "sandbox.container_started"
        );
        Ok(container_name)
    }

    /// Выполняет команду внутри контейнера через `docker exec -i ... timeout -k 5 ... sh -c`.
    pub async fn exec_in_container(
        &self,
        container_name: &str,
        command: &str,
        timeout_seconds: u64,
        user: Option<&str>,
        stdin: Option<&[u8]>,
    ) -> Result<ContainerExecResult> {
        let mut args = vec!["exec".to_string(), "-i".to_string()];
        if let Some(u) = user {
            args.extend(["--user".to_string(), u.to_string()]);
        }
        args.extend([
            container_name.to_string(),
            "timeout".to_string(),
            "-k".to_string(),
            TIMEOUT_KILL_SECS.to_string(),
            timeout_seconds.to_string(),
            "sh".to_string(),
            "-c".to_string(),
            command.to_string(),
        ]);
        let started = Instant::now();
        let host_timeout =
            Duration::from_secs(timeout_seconds.saturating_add(HOST_TIMEOUT_GRACE_SECS));
        let output = self
            .run_docker(&args, stdin, host_timeout)
            .await
            .map_err(|_| {
                AppError::service_unavailable(
                    "sandbox_exec_timeout",
                    "Команда в песочнице не завершилась за отведённое время",
                )
            })?;
        let duration_ms = started.elapsed().as_millis().min(i32::MAX as u128) as i32;

        if is_daemon_error(&output) {
            return Err(AppError::service_unavailable(
                "sandbox_unavailable",
                safe_daemon_error_message(&output),
            ));
        }
        if output.status_code == 124
            || (matches!(output.status_code, 137 | 143)
                && (duration_ms as u64) >= timeout_seconds.saturating_mul(1000).saturating_sub(500))
        {
            return Err(AppError::service_unavailable(
                "sandbox_exec_timeout",
                "Команда в песочнице превысила отведённое время и была прервана",
            ));
        }

        let (stdout, out_trunc) = truncate_bytes_utf8(&output.stdout, self.output_max_bytes);
        let (stderr, err_trunc) = truncate_bytes_utf8(&output.stderr, self.output_max_bytes);
        Ok(ContainerExecResult {
            exit_code: output.status_code,
            stdout: redact_str(&stdout),
            stderr: redact_str(&stderr),
            duration_ms,
            truncated: out_trunc || err_trunc,
        })
    }

    /// Останавливает и удаляет контейнер (`docker rm -f`), идемпотентно.
    pub async fn stop_container(&self, container_name: &str) -> Result<()> {
        let args = vec![
            "rm".to_string(),
            "-f".to_string(),
            container_name.to_string(),
        ];
        let output = self
            .run_docker(&args, None, Duration::from_secs(DAEMON_TIMEOUT_SECS))
            .await?;
        if !output.success() && !is_missing_docker_object(&output) {
            return Err(AppError::service_unavailable(
                "sandbox_unavailable",
                safe_daemon_error_message(&output),
            ));
        }
        tracing::info!(container = %container_name, "sandbox.container_stopped");
        Ok(())
    }

    /// Проверяет, запущен ли контейнер.
    pub async fn is_running(&self, container_name: &str) -> Result<bool> {
        let args = vec![
            "inspect".to_string(),
            "-f".to_string(),
            "{{.State.Running}}".to_string(),
            container_name.to_string(),
        ];
        let output = self
            .run_docker(&args, None, Duration::from_secs(DAEMON_TIMEOUT_SECS))
            .await?;
        if !output.success() {
            if is_missing_docker_object(&output) {
                return Ok(false);
            }
            if is_daemon_error(&output) {
                return Err(AppError::service_unavailable(
                    "sandbox_unavailable",
                    safe_daemon_error_message(&output),
                ));
            }
            return Ok(false);
        }
        Ok(output.stdout_lossy().trim() == "true")
    }

    /// Создаёт управляемый том с метками и опциональной tmpfs-квотой.
    pub async fn create_volume(
        &self,
        name: &str,
        run_id: Option<&str>,
        resource_kind: &str,
        disk_quota_mb: Option<u32>,
    ) -> Result<String> {
        let mut base = vec![
            "volume".to_string(),
            "create".to_string(),
            "--label".to_string(),
            format!("{MANAGED_LABEL}=true"),
            "--label".to_string(),
            format!("{RESOURCE_KIND_LABEL}={resource_kind}"),
        ];
        if let Some(rid) = run_id {
            base.extend(["--label".to_string(), format!("{RUN_ID_LABEL}={rid}")]);
        }
        if let Some(quota) = disk_quota_mb.filter(|&q| q > 0) {
            let mut quota_args = base.clone();
            quota_args.extend([
                "--opt".to_string(),
                "type=tmpfs".to_string(),
                "--opt".to_string(),
                format!("o=size={quota}m"),
                name.to_string(),
            ]);
            let out = self
                .run_docker(&quota_args, None, Duration::from_secs(DAEMON_TIMEOUT_SECS))
                .await?;
            if out.success() {
                return Ok(name.to_string());
            }
        }
        base.push(name.to_string());
        let out = self
            .run_docker(&base, None, Duration::from_secs(DAEMON_TIMEOUT_SECS))
            .await?;
        if !out.success() {
            return Err(AppError::service_unavailable(
                "sandbox_unavailable",
                safe_daemon_error_message(&out),
            ));
        }
        Ok(name.to_string())
    }

    /// Удаляет управляемый том (идемпотентно).
    pub async fn remove_volume(&self, name: &str) -> Result<()> {
        let args = vec![
            "volume".to_string(),
            "rm".to_string(),
            "-f".to_string(),
            name.to_string(),
        ];
        let out = self
            .run_docker(&args, None, Duration::from_secs(DAEMON_TIMEOUT_SECS))
            .await?;
        if !out.success() && !is_missing_docker_object(&out) {
            tracing::warn!(
                volume = %name,
                error = %safe_daemon_error_message(&out),
                "sandbox.volume_remove_failed"
            );
        }
        Ok(())
    }

    /// Создаёт изолированную `--internal` сеть Docker без выхода в интернет.
    pub async fn create_internal_network(
        &self,
        name: &str,
        run_id: Option<&str>,
    ) -> Result<String> {
        let mut args = vec![
            "network".to_string(),
            "create".to_string(),
            "--internal".to_string(),
            "--label".to_string(),
            format!("{MANAGED_LABEL}=true"),
            "--label".to_string(),
            format!("{RESOURCE_KIND_LABEL}={RESOURCE_KIND_INTERNAL_NETWORK}"),
        ];
        if let Some(rid) = run_id {
            args.extend(["--label".to_string(), format!("{RUN_ID_LABEL}={rid}")]);
        }
        args.push(name.to_string());
        let out = self
            .run_docker(&args, None, Duration::from_secs(DAEMON_TIMEOUT_SECS))
            .await?;
        if !out.success() {
            return Err(AppError::service_unavailable(
                "sandbox_unavailable",
                safe_daemon_error_message(&out),
            ));
        }
        Ok(name.to_string())
    }

    /// Удаляет управляемую сеть Docker (идемпотентно).
    pub async fn remove_network(&self, name: &str) -> Result<()> {
        let args = vec!["network".to_string(), "rm".to_string(), name.to_string()];
        let out = self
            .run_docker(&args, None, Duration::from_secs(DAEMON_TIMEOUT_SECS))
            .await?;
        if !out.success() && !is_missing_docker_object(&out) {
            tracing::warn!(
                network = %name,
                error = %safe_daemon_error_message(&out),
                "sandbox.network_remove_failed"
            );
        }
        Ok(())
    }

    /// Перечисляет все управляемые контейнеры (`berry.managed=true` или `berry.sandbox=true`).
    pub async fn list_managed_containers(&self) -> Result<Vec<String>> {
        let mut found = BTreeSet::new();
        for filter in [
            format!("label={MANAGED_LABEL}=true"),
            format!("label={SANDBOX_LABEL}=true"),
        ] {
            let args = vec![
                "ps".to_string(),
                "-a".to_string(),
                "--filter".to_string(),
                filter,
                "--format".to_string(),
                "{{.Names}}".to_string(),
            ];
            let out = self
                .run_docker(&args, None, Duration::from_secs(DAEMON_TIMEOUT_SECS))
                .await?;
            if is_daemon_error(&out) {
                return Err(AppError::service_unavailable(
                    "sandbox_unavailable",
                    safe_daemon_error_message(&out),
                ));
            }
            for line in out.stdout_lossy().lines() {
                let s = line.trim();
                if !s.is_empty() {
                    found.insert(s.to_string());
                }
            }
        }
        Ok(found.into_iter().collect())
    }

    /// Перечисляет все управляемые `--internal` сети.
    pub async fn list_managed_networks(&self) -> Result<Vec<String>> {
        let args = vec![
            "network".to_string(),
            "ls".to_string(),
            "--filter".to_string(),
            format!("label={MANAGED_LABEL}=true"),
            "--filter".to_string(),
            format!("label={RESOURCE_KIND_LABEL}={RESOURCE_KIND_INTERNAL_NETWORK}"),
            "--format".to_string(),
            "{{.Name}}".to_string(),
        ];
        let out = self
            .run_docker(&args, None, Duration::from_secs(DAEMON_TIMEOUT_SECS))
            .await?;
        if is_daemon_error(&out) {
            return Err(AppError::service_unavailable(
                "sandbox_unavailable",
                safe_daemon_error_message(&out),
            ));
        }
        if !out.success() {
            return Ok(Vec::new());
        }
        Ok(out
            .stdout_lossy()
            .lines()
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::to_string)
            .collect())
    }

    /// Перечисляет эфемерные рабочие тома (`workspace_volume`), не затрагивая `agent_binary` и `cache`.
    pub async fn list_managed_ephemeral_volumes(&self) -> Result<Vec<String>> {
        let args = vec![
            "volume".to_string(),
            "ls".to_string(),
            "--filter".to_string(),
            format!("label={MANAGED_LABEL}=true"),
            "--filter".to_string(),
            format!("label={RESOURCE_KIND_LABEL}={RESOURCE_KIND_WORKSPACE_VOLUME}"),
            "--format".to_string(),
            "{{.Name}}".to_string(),
        ];
        let out = self
            .run_docker(&args, None, Duration::from_secs(DAEMON_TIMEOUT_SECS))
            .await?;
        if is_daemon_error(&out) {
            return Err(AppError::service_unavailable(
                "sandbox_unavailable",
                safe_daemon_error_message(&out),
            ));
        }
        if !out.success() {
            return Ok(Vec::new());
        }
        Ok(out
            .stdout_lossy()
            .lines()
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::to_string)
            .collect())
    }

    /// Потоково читает `stdout` из `docker exec` в файл с жёстким лимитом `max_bytes`.
    pub async fn stream_exec_to_file(
        &self,
        container_name: &str,
        command_args: &[String],
        stdout_path: &Path,
        max_bytes: usize,
        timeout: Duration,
        user: Option<&str>,
    ) -> Result<(i32, usize, String)> {
        let mut args = vec!["exec".to_string()];
        if let Some(u) = user {
            args.extend(["--user".to_string(), u.to_string()]);
        }
        args.push(container_name.to_string());
        args.extend(command_args.iter().cloned());

        let mut child = self.spawn_docker(&args)?;
        drop(child.stdin.take());
        let mut stdout_pipe = child.stdout.take().ok_or_else(|| {
            AppError::service_unavailable(
                "sandbox_unavailable",
                "Поток stdout docker exec недоступен",
            )
        })?;
        let mut stderr_pipe = child.stderr.take().ok_or_else(|| {
            AppError::service_unavailable(
                "sandbox_unavailable",
                "Поток stderr docker exec недоступен",
            )
        })?;

        let mut out_file = tokio::fs::File::create(stdout_path).await.map_err(|err| {
            AppError::internal(format!("Не удалось создать файл потока песочницы: {err}"))
        })?;

        let pump = async {
            let err_handle = tokio::spawn(async move {
                let mut err_buf = Vec::new();
                let mut tmp = [0u8; 4096];
                while let Ok(n) = stderr_pipe.read(&mut tmp).await {
                    if n == 0 {
                        break;
                    }
                    if err_buf.len() < 16_384 {
                        let avail = 16_384 - err_buf.len();
                        err_buf.extend_from_slice(&tmp[..n.min(avail)]);
                    }
                }
                err_buf
            });

            let mut written = 0usize;
            let mut buf = vec![0u8; 65_536];
            loop {
                let n = stdout_pipe.read(&mut buf).await.map_err(|err| {
                    AppError::internal(format!("Ошибка чтения потока docker exec: {err}"))
                })?;
                if n == 0 {
                    break;
                }
                written += n;
                if written > max_bytes {
                    let _ = child.kill().await;
                    let _ = child.wait().await;
                    return Err(AppError::validation(format!(
                        "Поток превысил предельный размер {max_bytes} байт"
                    )));
                }
                out_file.write_all(&buf[..n]).await.map_err(|err| {
                    AppError::internal(format!("Ошибка записи потока docker exec: {err}"))
                })?;
            }
            out_file.flush().await.map_err(|err| {
                AppError::internal(format!("Ошибка сброса файла потока docker exec: {err}"))
            })?;
            let status = child.wait().await.map_err(|err| {
                AppError::service_unavailable(
                    "sandbox_unavailable",
                    format!("Ошибка docker exec: {err}"),
                )
            })?;
            let err_bytes = err_handle.await.unwrap_or_default();
            let stderr_text = redact_str(&String::from_utf8_lossy(&err_bytes));
            Ok((status.code().unwrap_or(-1), written, stderr_text))
        };

        tokio::time::timeout(timeout, pump).await.map_err(|_| {
            AppError::service_unavailable(
                "sandbox_exec_timeout",
                "Потоковая операция в песочнице не завершилась за отведённое время",
            )
        })?
    }
}

/// Проверяет доступность демона песочницы, обновляет метрики Prometheus
/// `sandbox_daemon_reachable` и `sandbox_daemon_info{mode=...}` и логирует статус без кредов.
pub async fn check_daemon(settings: &Settings) -> DaemonStatus {
    let daemon = match SandboxDaemon::from_settings(settings) {
        Ok(d) => d,
        Err(err) => {
            record_sandbox_daemon_metrics(false, SANDBOX_DOCKER_MODE_LOCAL_ROOTFUL);
            return DaemonStatus {
                reachable: false,
                rootless: false,
                version: None,
                error: Some(err.message),
            };
        }
    };
    let cli = DockerCli::new(daemon.clone());
    let status = cli.daemon_status().await;
    record_sandbox_daemon_metrics(status.reachable, &daemon.mode);
    tracing::info!(
        docker_mode = %daemon.mode,
        docker_address = daemon.safe_address(),
        reachable = status.reachable,
        rootless = status.rootless,
        version = status.version.as_deref().unwrap_or(""),
        error = status.error.as_deref().unwrap_or(""),
        "sandbox.daemon_checked"
    );
    status
}

/// Обновляет gauge-метрики `sandbox_daemon_reachable` и `sandbox_daemon_info{mode}`.
pub fn record_sandbox_daemon_metrics(reachable: bool, mode: &str) {
    let reg = metrics();
    reg.set_gauge(
        "sandbox_daemon_reachable",
        &[],
        if reachable { 1.0 } else { 0.0 },
    );
    for known in SANDBOX_DOCKER_MODES {
        reg.set_gauge(
            "sandbox_daemon_info",
            &[("mode", *known)],
            if *known == mode { 1.0 } else { 0.0 },
        );
    }
}

fn truncate_bytes_utf8(data: &[u8], limit: usize) -> (String, bool) {
    if data.len() <= limit {
        return (String::from_utf8_lossy(data).into_owned(), false);
    }
    let slice = &data[..limit];
    (String::from_utf8_lossy(slice).into_owned(), true)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn daemon_env_and_credential_redaction() {
        let rootless = SandboxDaemon::new("rootless", None, None).unwrap();
        let env = rootless.env();
        assert!(
            env.get("DOCKER_HOST")
                .unwrap()
                .starts_with("unix:///run/user/")
        );
        assert!(!env.contains_key("DOCKER_TLS_VERIFY"));

        let remote = SandboxDaemon::new(
            "remote",
            Some("tcp://alice:s3cr3t@docker.internal:2376".to_string()),
            Some("/etc/berry/certs".to_string()),
        )
        .unwrap();
        assert_eq!(remote.safe_address(), ADDRESS_KIND_TCP);
        assert!(remote.tls_verify());
        let renv = remote.env();
        assert_eq!(renv.get("DOCKER_TLS_VERIFY").map(String::as_str), Some("1"));
        assert_eq!(
            renv.get("DOCKER_CERT_PATH").map(String::as_str),
            Some("/etc/berry/certs")
        );
        // Debug никогда не выводит пароль или хост
        let dbg = format!("{remote:?}");
        assert!(!dbg.contains("s3cr3t"));
        assert!(!dbg.contains("alice"));
        assert_eq!(
            strip_credentials("error connecting to tcp://user:pass@10.0.0.5:2376"),
            "error connecting to tcp://10.0.0.5:2376"
        );
    }

    #[test]
    fn parse_daemon_info_detects_rootless_security_option() {
        let (rl, ver) = parse_daemon_info(r#"27.3.1 ["name=seccomp","name=rootless"]"#);
        assert!(rl);
        assert_eq!(ver.as_deref(), Some("27.3.1"));

        let (rl2, ver2) = parse_daemon_info(r#"27.3.1 ["name=seccomp","name=apparmor"]"#);
        assert!(!rl2);
        assert_eq!(ver2.as_deref(), Some("27.3.1"));
    }

    #[test]
    fn docker_run_args_include_all_hardening_flags() {
        let cli = DockerCli::new(SandboxDaemon::new("rootless", None, None).unwrap());
        let run_id = Uuid::new_v4();
        let spec = SandboxContainerSpec {
            image: "alpine:3.20".to_string(),
            workspace_path: "/tmp/ws".to_string(),
            memory: "1g".to_string(),
            cpus: "1".to_string(),
            pids_limit: 256,
            user: "1000:1000".to_string(),
            network: "none".to_string(),
            run_id: Some(run_id),
            mcp_uid: Some(65534),
            read_only_rootfs: true,
            ipc_mode: "private".to_string(),
            nofile_limit: 1024,
            tmpfs_size_mb: 256,
            workspace_volume: Some("berry-ws-abc".to_string()),
            agent_volume: Some("berry-agent-123-amd64".to_string()),
            ..Default::default()
        };
        let (name, label) = container_identity(spec.run_id);
        let args = cli.build_run_args(&spec, &name, &label);
        assert!(args.contains(&"--read-only".to_string()));
        assert!(args.windows(2).any(|w| w == ["--cap-drop", "ALL"]));
        assert!(
            args.windows(2)
                .any(|w| w == ["--security-opt", "no-new-privileges"])
        );
        assert!(args.windows(2).any(|w| w == ["--ipc", "private"]));
        assert!(
            args.windows(2)
                .any(|w| w == ["--ulimit", "nofile=1024:1024"])
        );
        assert!(args.windows(2).any(|w| w == ["--memory", "1g"]));
        assert!(args.windows(2).any(|w| w == ["--cpus", "1"]));
        assert!(args.windows(2).any(|w| w == ["--pids-limit", "256"]));
        assert!(args.windows(2).any(|w| w == ["--user", "1000:1000"]));
        assert!(args.iter().any(|a| a.starts_with("/tmp:rw,noexec,nosuid,")));
        assert!(
            args.iter()
                .any(|a| a.starts_with("/run/berry:uid=65534,gid=65534,mode=0700"))
        );
        assert!(args.contains(&"berry.managed=true".to_string()));
        assert!(args.contains(&"berry.sandbox=true".to_string()));
        assert!(args.contains(&"berry.resource_kind=sandbox".to_string()));
        assert!(args.contains(&format!("berry.run_id={label}")));
        assert!(args.contains(&"berry-agent-123-amd64:/opt/berry:ro".to_string()));
    }
}
