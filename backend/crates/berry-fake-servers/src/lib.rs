//! `berry-fake-servers` — нативные Rust Axum мок-серверы для тестов, eval и локальной разработки.
//!
//! Заменяет Python-скрипты `scripts/{fake_provider.py,fake_git_host.py,fake_mcp_server.py}`:
//! - [`fake_provider`] — фиктивный OpenAI-совместимый LLM-провайдер (`/health`, `/v1/models`, `/v1/chat/completions`);
//! - [`fake_git_host`] — фиктивный GitHub REST git-хост в памяти (`/health`, `/repos/...`, `/_fake/requests`);
//! - [`fake_mcp`] — фиктивный Streamable HTTP/SSE JSON-RPC 2.0 MCP-сервер (`/health`, `/mcp`).

pub mod fake_git_host;
pub mod fake_mcp;
pub mod fake_provider;

pub use fake_git_host::{RequestLogEntry, fake_git_host_router, serve_fake_git_host};
pub use fake_mcp::{fake_mcp_router, serve_fake_mcp};
pub use fake_provider::{
    Behavior, CooAggregate, CooContext, CooFinding, FakeProviderConfig, ToolSpec,
    fake_provider_router, fake_provider_router_with_config, serve_fake_provider,
    serve_fake_provider_with_config,
};
