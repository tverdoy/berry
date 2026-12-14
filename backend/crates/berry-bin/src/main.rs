//! Единый бинарный файл `berry` — точка входа API-сервера, фонового воркера,
//! egress-прокси, миграций БД, CLI шифрования, мок-серверов и нативного eval-раннера.

mod crypto_cli;
mod eval;
mod wiring;

use std::process::ExitCode;
use std::sync::Arc;

#[cfg(feature = "fake-servers")]
use axum::Router;
use berry_api::{AppState, serve_api};
#[cfg(feature = "fake-servers")]
use berry_core::AppError;
use berry_core::{CryptoKeyring, Database, Result, Settings, init_logging, redact_str};
#[cfg(feature = "fake-servers")]
use berry_fake_servers::{fake_git_host_router, fake_mcp_router, fake_provider_router};
use berry_tools::{EgressProxyConfig, check_daemon, serve_egress_proxy};
use berry_worker::{run_worker_pools, serve_metrics};
use clap::{Parser, Subcommand};
#[cfg(feature = "fake-servers")]
use tokio::net::TcpListener;
use tokio_util::sync::CancellationToken;

use crate::eval::EvalProviderMode;

/// Сервер-оркестратор командной ИИ-разработки `berry`.
#[derive(Debug, Parser)]
#[command(
    name = "berry",
    version,
    about = "Berry — self-hosted оркестратор командной ИИ-разработки"
)]
pub struct Cli {
    #[command(subcommand)]
    pub command: Command,
}

/// Подкоманды CLI `berry`.
#[derive(Debug, Subcommand)]
pub enum Command {
    /// Запустить HTTP/SSE-сервер API (`berry-api`).
    Api,
    /// Запустить фоновый воркер очередей (`default`, `workflow`, `agent`) и сервер метрик.
    Worker,
    /// Запустить `Berry Egress Proxy` для изоляции сетевого доступа песочницы.
    EgressProxy,
    /// Применить встроенные SQL-миграции PostgreSQL и вывести статус схемы.
    Migrate,
    /// Управление мастер-ключами и перешифрованием секретов at rest.
    Crypto {
        #[command(subcommand)]
        command: CryptoCommand,
    },
    /// Запустить фиктивный OpenAI-совместимый LLM-провайдер для тестов и разработки.
    #[cfg(feature = "fake-servers")]
    FakeProvider {
        /// Адрес привязки сокета.
        #[arg(long, default_value = "0.0.0.0")]
        host: String,
        /// Порт HTTP-сервера.
        #[arg(long, default_value_t = 8001)]
        port: u16,
        /// Ожидаемый Bearer API-ключ провайдера.
        #[arg(long, env = "BERRY_FAKE_PROVIDER_API_KEY", default_value = "fake-key")]
        api_key: String,
    },
    /// Запустить фиктивный GitHub REST git-хост в памяти для тестов и разработки.
    #[cfg(feature = "fake-servers")]
    FakeGitHost {
        /// Адрес привязки сокета.
        #[arg(long, default_value = "0.0.0.0")]
        host: String,
        /// Порт HTTP-сервера.
        #[arg(long, default_value_t = 8002)]
        port: u16,
        /// Необязательный ожидаемый Bearer-токен (если не задан — принимается любой непустой).
        #[arg(long, env = "BERRY_FAKE_GIT_HOST_TOKEN")]
        token: Option<String>,
    },
    /// Запустить фиктивный Streamable HTTP MCP-сервер для тестов и разработки.
    #[cfg(feature = "fake-servers")]
    FakeMcp {
        /// Адрес привязки сокета.
        #[arg(long, default_value = "0.0.0.0")]
        host: String,
        /// Порт HTTP-сервера.
        #[arg(long, default_value_t = 8003)]
        port: u16,
        /// Необязательный ожидаемый Bearer-токен.
        #[arg(long, env = "BERRY_FAKE_MCP_TOKEN")]
        token: Option<String>,
    },
    /// Выполнить нативный набор Postgres-eval кейсов (`fake` или `real` провайдер).
    Eval {
        /// Режим LLM-провайдера (`fake` или `real`).
        #[arg(long, value_enum, default_value_t = EvalProviderMode::Fake)]
        provider: EvalProviderMode,
        /// Запустить только указанные кейсы (можно передавать флаг несколько раз).
        #[arg(long = "case")]
        cases: Vec<String>,
    },
}

/// Подкоманды управления шифрованием (`berry crypto ...`).
#[derive(Debug, Subcommand)]
pub enum CryptoCommand {
    /// Перешифровать секреты в БД на активный `kid` и канонический формат v2.
    Rewrap {
        /// Перешифровать даже записи, уже упакованные актуальным `kid` и AAD.
        #[arg(long)]
        force: bool,
    },
    /// Сгенерировать новый случайный 32-байтовый мастер-ключ в url-safe base64.
    Keygen,
}

/// Ожидает сигнал завершения процесса (`SIGINT` или `SIGTERM` на Unix).
pub async fn shutdown_signal() {
    let ctrl_c = async {
        let _ = tokio::signal::ctrl_c().await;
    };

    #[cfg(unix)]
    let terminate = async {
        match tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate()) {
            Ok(mut sigterm) => {
                let _ = sigterm.recv().await;
            }
            Err(_) => {
                std::future::pending::<()>().await;
            }
        }
    };

    #[cfg(not(unix))]
    let terminate = std::future::pending::<()>();

    tokio::select! {
        _ = ctrl_c => {
            tracing::info!("process.signal_received_sigint");
        }
        _ = terminate => {
            tracing::info!("process.signal_received_sigterm");
        }
    }
}

fn spawn_shutdown_token() -> CancellationToken {
    let token = CancellationToken::new();
    let trigger = token.clone();
    tokio::spawn(async move {
        shutdown_signal().await;
        trigger.cancel();
    });
    token
}

#[cfg(feature = "fake-servers")]
async fn serve_router_graceful(
    name: &str,
    host: &str,
    port: u16,
    router: Router,
    shutdown: CancellationToken,
) -> Result<()> {
    let addr = format!("{host}:{port}");
    let listener = TcpListener::bind(&addr).await.map_err(|err| {
        AppError::internal(format!("Не удалось открыть сокет {name} на {addr}: {err}"))
    })?;
    tracing::info!(server = name, address = %addr, "fake_server.started");
    let res = axum::serve(listener, router)
        .with_graceful_shutdown(shutdown.cancelled_owned())
        .await;
    tracing::info!(server = name, address = %addr, "fake_server.stopped");
    res.map_err(|err| AppError::internal(format!("Ошибка сервера {name} на {addr}: {err}")))
}

async fn run_cli(cli: Cli) -> Result<ExitCode> {
    match cli.command {
        Command::Api => {
            let settings = Settings::from_env()?;
            settings.validate()?;
            init_logging(&settings);

            let db = Database::connect_lazy(&settings)?;
            let state = AppState::new(db, Arc::new(settings));
            let shutdown = spawn_shutdown_token();
            serve_api(state, shutdown).await?;
            Ok(ExitCode::SUCCESS)
        }
        Command::Worker => {
            let settings = Settings::from_env()?;
            settings.validate()?;
            init_logging(&settings);
            let settings = Arc::new(settings);

            let db = Database::connect_lazy(&settings)?;

            let daemon_settings = Arc::clone(&settings);
            tokio::spawn(async move {
                let daemon = check_daemon(&daemon_settings).await;
                if daemon.reachable {
                    tracing::info!(
                        docker_mode = %daemon_settings.sandbox_docker_mode,
                        version = ?daemon.version,
                        rootless = daemon.rootless,
                        "worker.sandbox_daemon_ready"
                    );
                } else {
                    tracing::warn!(
                        docker_mode = %daemon_settings.sandbox_docker_mode,
                        error = ?daemon.error,
                        "worker.sandbox_daemon_unavailable"
                    );
                }
            });

            let registry = Arc::new(wiring::build_worker_registry(
                db.clone(),
                Arc::clone(&settings),
            )?);
            let shutdown = spawn_shutdown_token();

            let metrics_settings = Arc::clone(&settings);
            let metrics_shutdown = shutdown.clone();
            let metrics_task = tokio::spawn(async move {
                if let Err(err) = serve_metrics(&metrics_settings, metrics_shutdown).await {
                    tracing::warn!(error = %err, "worker.metrics_server_error");
                }
            });

            let worker_res = run_worker_pools(db, settings, registry, shutdown.clone()).await;
            shutdown.cancel();
            let _ = metrics_task.await;
            worker_res?;
            Ok(ExitCode::SUCCESS)
        }
        Command::EgressProxy => {
            let settings = Settings::from_env().unwrap_or_default();
            init_logging(&settings);
            let config = EgressProxyConfig::from_env()?;
            let shutdown = spawn_shutdown_token();
            serve_egress_proxy(config, shutdown).await?;
            Ok(ExitCode::SUCCESS)
        }
        Command::Migrate => {
            let settings = Settings::from_env()?;
            init_logging(&settings);
            let db = Database::connect(&settings).await?;
            let status = db.run_migrations().await?;
            println!(
                "Миграции применены: current={}, expected={}, pending={}, up_to_date={}",
                status.current.as_deref().unwrap_or("none"),
                status.expected,
                status.pending_count,
                status.up_to_date
            );
            Ok(ExitCode::SUCCESS)
        }
        Command::Crypto { command } => match command {
            CryptoCommand::Keygen => {
                println!("{}", CryptoKeyring::generate_key_b64());
                Ok(ExitCode::SUCCESS)
            }
            CryptoCommand::Rewrap { force } => {
                let settings = Settings::from_env()?;
                init_logging(&settings);
                let db = Database::connect(&settings).await?;
                let _ = crypto_cli::run_crypto_rewrap(&db, &settings, force).await?;
                Ok(ExitCode::SUCCESS)
            }
        },
        #[cfg(feature = "fake-servers")]
        Command::FakeProvider {
            host,
            port,
            api_key,
        } => {
            let settings = Settings::from_env().unwrap_or_default();
            init_logging(&settings);
            let shutdown = spawn_shutdown_token();
            serve_router_graceful(
                "fake-provider",
                &host,
                port,
                fake_provider_router(Some(api_key)),
                shutdown,
            )
            .await?;
            Ok(ExitCode::SUCCESS)
        }
        #[cfg(feature = "fake-servers")]
        Command::FakeGitHost { host, port, token } => {
            let settings = Settings::from_env().unwrap_or_default();
            init_logging(&settings);
            let shutdown = spawn_shutdown_token();
            serve_router_graceful(
                "fake-git-host",
                &host,
                port,
                fake_git_host_router(token),
                shutdown,
            )
            .await?;
            Ok(ExitCode::SUCCESS)
        }
        #[cfg(feature = "fake-servers")]
        Command::FakeMcp { host, port, token } => {
            let settings = Settings::from_env().unwrap_or_default();
            init_logging(&settings);
            let shutdown = spawn_shutdown_token();
            serve_router_graceful("fake-mcp", &host, port, fake_mcp_router(token), shutdown)
                .await?;
            Ok(ExitCode::SUCCESS)
        }
        Command::Eval { provider, cases } => {
            let settings = Settings::from_env()?;
            init_logging(&settings);
            let db = Database::connect(&settings).await?;
            let report = eval::run_eval(&db, &settings, provider, &cases).await?;
            if report.all_passed() {
                Ok(ExitCode::SUCCESS)
            } else {
                Ok(ExitCode::FAILURE)
            }
        }
    }
}

#[tokio::main]
async fn main() -> ExitCode {
    let cli = Cli::parse();
    match run_cli(cli).await {
        Ok(code) => code,
        Err(err) => {
            eprintln!("Ошибка [{}]: {}", err.code, redact_str(&err.message));
            ExitCode::FAILURE
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn parse(args: &[&str]) -> Cli {
        Cli::try_parse_from(args).expect("CLI аргументы должны корректно разбираться")
    }

    #[test]
    fn cli_parses_core_runtime_subcommands() {
        assert!(matches!(parse(&["berry", "api"]).command, Command::Api));
        assert!(matches!(
            parse(&["berry", "worker"]).command,
            Command::Worker
        ));
        assert!(matches!(
            parse(&["berry", "egress-proxy"]).command,
            Command::EgressProxy
        ));
        assert!(matches!(
            parse(&["berry", "migrate"]).command,
            Command::Migrate
        ));
    }

    #[test]
    fn cli_parses_crypto_subcommands() {
        match parse(&["berry", "crypto", "keygen"]).command {
            Command::Crypto {
                command: CryptoCommand::Keygen,
            } => {}
            other => panic!("Ожидался crypto keygen, получено: {other:?}"),
        }

        match parse(&["berry", "crypto", "rewrap"]).command {
            Command::Crypto {
                command: CryptoCommand::Rewrap { force },
            } => assert!(!force),
            other => panic!("Ожидался crypto rewrap, получено: {other:?}"),
        }

        match parse(&["berry", "crypto", "rewrap", "--force"]).command {
            Command::Crypto {
                command: CryptoCommand::Rewrap { force },
            } => assert!(force),
            other => panic!("Ожидался crypto rewrap --force, получено: {other:?}"),
        }
    }

    #[cfg(feature = "fake-servers")]
    #[test]
    fn cli_parses_fake_servers_defaults_and_overrides() {
        match parse(&["berry", "fake-provider"]).command {
            Command::FakeProvider {
                host,
                port,
                api_key,
            } => {
                assert_eq!(host, "0.0.0.0");
                assert_eq!(port, 8001);
                assert_eq!(api_key, "fake-key");
            }
            other => panic!("Ожидался fake-provider, получено: {other:?}"),
        }

        match parse(&[
            "berry",
            "fake-provider",
            "--host",
            "127.0.0.1",
            "--port",
            "9001",
            "--api-key",
            "custom-key",
        ])
        .command
        {
            Command::FakeProvider {
                host,
                port,
                api_key,
            } => {
                assert_eq!(host, "127.0.0.1");
                assert_eq!(port, 9001);
                assert_eq!(api_key, "custom-key");
            }
            other => panic!("Ожидался fake-provider с флагами, получено: {other:?}"),
        }

        match parse(&[
            "berry",
            "fake-git-host",
            "--host",
            "127.0.0.1",
            "--port",
            "8102",
            "--token",
            "gh-tok",
        ])
        .command
        {
            Command::FakeGitHost { host, port, token } => {
                assert_eq!(host, "127.0.0.1");
                assert_eq!(port, 8102);
                assert_eq!(token.as_deref(), Some("gh-tok"));
            }
            other => panic!("Ожидался fake-git-host, получено: {other:?}"),
        }

        match parse(&["berry", "fake-mcp"]).command {
            Command::FakeMcp { host, port, token } => {
                assert_eq!(host, "0.0.0.0");
                assert_eq!(port, 8003);
                assert!(token.is_none());
            }
            other => panic!("Ожидался fake-mcp, получено: {other:?}"),
        }

        match parse(&["berry", "fake-mcp", "--port", "8203", "--token", "mcp-tok"]).command {
            Command::FakeMcp { host, port, token } => {
                assert_eq!(host, "0.0.0.0");
                assert_eq!(port, 8203);
                assert_eq!(token.as_deref(), Some("mcp-tok"));
            }
            other => panic!("Ожидался fake-mcp с флагами, получено: {other:?}"),
        }
    }

    #[cfg(not(feature = "fake-servers"))]
    #[test]
    fn cli_rejects_fake_server_subcommands_without_feature() {
        assert!(Cli::try_parse_from(["berry", "fake-provider"]).is_err());
        assert!(Cli::try_parse_from(["berry", "fake-git-host"]).is_err());
        assert!(Cli::try_parse_from(["berry", "fake-mcp"]).is_err());
    }

    #[test]
    fn cli_parses_eval_defaults_and_case_filters() {
        match parse(&["berry", "eval"]).command {
            Command::Eval { provider, cases } => {
                assert_eq!(provider, EvalProviderMode::Fake);
                assert!(cases.is_empty());
            }
            other => panic!("Ожидался eval по умолчанию, получено: {other:?}"),
        }

        match parse(&[
            "berry",
            "eval",
            "--provider",
            "real",
            "--case",
            "stream_matches_message",
            "--case",
            "coo_projection_and_health",
        ])
        .command
        {
            Command::Eval { provider, cases } => {
                assert_eq!(provider, EvalProviderMode::Real);
                assert_eq!(
                    cases,
                    vec![
                        "stream_matches_message".to_string(),
                        "coo_projection_and_health".to_string()
                    ]
                );
            }
            other => panic!("Ожидался eval с фильтрами, получено: {other:?}"),
        }
    }
}
