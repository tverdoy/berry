//! Нативный асинхронный TCP/HTTP/HTTPS (`CONNECT`) прокси `Berry Egress Proxy`
//! с DNS-pinning, проверкой `is_public_ip`, защитой от HTTP request smuggling
//! и фильтрацией hop-by-hop заголовков (RFC 9110).

use std::collections::{HashMap, HashSet};
use std::net::{IpAddr, Ipv4Addr, Ipv6Addr, SocketAddr};
use std::sync::Arc;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, Instant};

use base64::{
    Engine,
    engine::general_purpose::{STANDARD as B64_STANDARD, URL_SAFE_NO_PAD as B64_URL_SAFE_NO_PAD},
};
use berry_core::{AppError, Result, Settings};
use hmac::{Hmac, Mac};
use sha2::{Digest, Sha256};
use tokio::io::{AsyncBufReadExt, AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt, BufReader};
use tokio::net::{TcpListener, TcpStream};
use tokio::sync::Semaphore;
use tokio::task::JoinSet;
use tokio_util::sync::CancellationToken;
use url::Url;

type HmacSha256 = Hmac<Sha256>;

/// Хост привязки egress-прокси по умолчанию.
pub const DEFAULT_BIND_HOST: &str = "0.0.0.0";
/// Порт привязки egress-прокси по умолчанию.
pub const DEFAULT_PORT: u16 = 3128;
/// Порты назначения по умолчанию (HTTP и HTTPS).
pub const DEFAULT_ALLOW_PORTS: &[u16] = &[80, 443];
/// Максимум одновременных клиентских подключений к прокси по умолчанию.
pub const DEFAULT_MAX_CONNECTIONS: usize = 512;
/// Переменная окружения с HMAC-секретом аутентификации per-request политики доменов.
pub const ENV_EGRESS_POLICY_SECRET: &str = "BERRY_EGRESS_PROXY_POLICY_SECRET";
/// Псевдоним переменной окружения с HMAC-секретом аутентификации политики прокси.
pub const ENV_SANDBOX_EGRESS_POLICY_SECRET_ALIAS: &str = "BERRY_SANDBOX_EGRESS_PROXY_POLICY_SECRET";
/// Wildcard-сентинел в `Proxy-Authorization`, допускаемый ТОЛЬКО при валидной HMAC-подписи.
pub const POLICY_WILDCARD_SENTINEL: &str = "*";

const CHUNK_BUF_SIZE: usize = 65_536;
const MAX_CHUNK_LINE_BYTES: usize = 4_096;
const MAX_CHUNK_TRAILER_BYTES: usize = 16 * 1024;
const MAX_CHUNK_TRAILER_LINES: usize = 64;
const MAX_INFO_RESPONSES: usize = 5;
const POLICY_USER_PREFIX: &str = "berry-policy.";
const MAX_POLICY_DOMAINS: usize = 128;

const BODY_FORBIDDEN: &[u8] = b"Blocked by Berry Egress Proxy\n";
const BODY_PROXY_AUTH_REQUIRED: &[u8] = b"Proxy Authentication Required\n";
const BODY_BAD_REQUEST: &[u8] = b"Bad Request\n";
const BODY_BAD_GATEWAY: &[u8] = b"Bad Gateway\n";
const BODY_GATEWAY_TIMEOUT: &[u8] = b"Gateway Timeout\n";

const ALIBABA_META_IP: Ipv4Addr = Ipv4Addr::new(100, 100, 100, 200);
const AWS_IPV4_META_IP: Ipv4Addr = Ipv4Addr::new(169, 254, 169, 254);
const AWS_IPV6_IMDS_IP: Ipv6Addr = Ipv6Addr::new(0xfd00, 0x0ec2, 0, 0, 0, 0, 0, 0x0254);

const HOP_BY_HOP_HEADERS: &[&str] = &[
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "proxy-connection",
    "te",
    "trailers",
    "upgrade",
];

const PROTECTED_FRAMING_HEADERS: &[&str] = &["content-length", "transfer-encoding"];
const ALLOWED_HTTP_METHODS: &[&str] = &["GET", "POST", "HEAD", "PUT", "DELETE", "OPTIONS", "PATCH"];

/// Политика исходящего трафика для `Berry Egress Proxy`.
///
/// Реализует редактирующий `Debug`, маскируя `policy_hmac_secret` значением `"[REDACTED]"`.
#[derive(Clone, PartialEq, Eq)]
pub struct EgressPolicy {
    /// Глобальный белый список доменов (`example.com`, `*.example.com`, `.example.com`); пустой список
    /// разрешает любой публичный домен с публичными IP.
    pub allowed_domains: Vec<String>,
    /// Дополнительный per-request белый список доменов (из `Proxy-Authorization`), пересекаемый с
    /// глобальным `allowed_domains` — может только СУЖАТЬ, но никогда не расширять политику.
    pub request_allowed_domains: Vec<String>,
    /// Белый список портов назначения (по умолчанию `80`, `443`).
    pub allow_ports: Vec<u16>,
    /// Таймаут установки TCP-соединения с апстримом.
    pub connect_timeout: Duration,
    /// Таймаут простоя (общий для обоих направлений туннеля и чтения заголовков/тела).
    pub idle_timeout: Duration,
    /// Максимальный размер HTTP-блока заголовков в байтах.
    pub max_header_bytes: usize,
    /// Максимальное число одновременных клиентских подключений (`Semaphore`).
    pub max_connections: usize,
    /// Опциональный HMAC-секрет проверки `Proxy-Authorization` per-request политики доменов.
    pub policy_hmac_secret: Option<String>,
    /// Если `true`, каждый запрос обязан нести валидную политику в `Proxy-Authorization`.
    pub require_policy_auth: bool,
    /// Разрешать приватные/loopback IP (исключительно для интеграционных loopback-тестов!).
    pub allow_private_for_tests: bool,
}

impl std::fmt::Debug for EgressPolicy {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("EgressPolicy")
            .field("allowed_domains", &self.allowed_domains)
            .field("request_allowed_domains", &self.request_allowed_domains)
            .field("allow_ports", &self.allow_ports)
            .field("connect_timeout", &self.connect_timeout)
            .field("idle_timeout", &self.idle_timeout)
            .field("max_header_bytes", &self.max_header_bytes)
            .field("max_connections", &self.max_connections)
            .field(
                "policy_hmac_secret",
                &self.policy_hmac_secret.as_ref().map(|_| "[REDACTED]"),
            )
            .field("require_policy_auth", &self.require_policy_auth)
            .field("allow_private_for_tests", &self.allow_private_for_tests)
            .finish()
    }
}

impl Default for EgressPolicy {
    fn default() -> Self {
        Self {
            allowed_domains: Vec::new(),
            request_allowed_domains: Vec::new(),
            allow_ports: DEFAULT_ALLOW_PORTS.to_vec(),
            connect_timeout: Duration::from_secs(10),
            idle_timeout: Duration::from_secs(120),
            max_header_bytes: 32_768,
            max_connections: DEFAULT_MAX_CONNECTIONS,
            policy_hmac_secret: None,
            require_policy_auth: false,
            allow_private_for_tests: false,
        }
    }
}

/// Пользовательский резолвер динамической per-request политики доменов из заголовков запроса.
pub type PolicyResolver = Arc<
    dyn Fn(
            &[(String, String)],
            &EgressPolicy,
        ) -> std::result::Result<Option<Vec<String>>, EgressError>
        + Send
        + Sync,
>;

/// Конфигурация запуска `Berry Egress Proxy` из переменных окружения `BERRY_EGRESS_PROXY_*`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct EgressProxyConfig {
    pub bind_host: String,
    pub port: u16,
    pub policy: EgressPolicy,
}

impl Default for EgressProxyConfig {
    fn default() -> Self {
        Self {
            bind_host: DEFAULT_BIND_HOST.to_string(),
            port: DEFAULT_PORT,
            policy: EgressPolicy::default(),
        }
    }
}

impl EgressProxyConfig {
    /// Загружает конфигурацию прокси из системного окружения (`BERRY_EGRESS_PROXY_*`).
    pub fn from_env() -> Result<Self> {
        let env_map: HashMap<String, String> = std::env::vars().collect();
        Self::from_env_map(&env_map)
    }

    /// Загружает конфигурацию прокси из переданной карты переменных окружения.
    pub fn from_env_map(env: &HashMap<String, String>) -> Result<Self> {
        let bind_host = env
            .get("BERRY_EGRESS_PROXY_BIND_HOST")
            .map(|s| s.trim())
            .filter(|s| !s.is_empty())
            .unwrap_or(DEFAULT_BIND_HOST)
            .to_string();

        let port = match env
            .get("BERRY_EGRESS_PROXY_PORT")
            .map(|s| s.trim())
            .filter(|s| !s.is_empty())
        {
            None => DEFAULT_PORT,
            Some(raw) => raw.parse::<u16>().map_err(|_| {
                AppError::validation(format!(
                    "Некорректный порт BERRY_EGRESS_PROXY_PORT: '{raw}'"
                ))
            })?,
        };

        let allowed_domains = parse_allowed_domains(
            env.get("BERRY_EGRESS_PROXY_ALLOWED_DOMAINS")
                .map(String::as_str),
        );
        let allow_ports = parse_allow_ports(
            env.get("BERRY_EGRESS_PROXY_ALLOW_PORTS")
                .map(String::as_str),
        )?;
        let max_connections = match env
            .get("BERRY_EGRESS_PROXY_MAX_CONNECTIONS")
            .map(|s| s.trim())
            .filter(|s| !s.is_empty())
        {
            None => DEFAULT_MAX_CONNECTIONS,
            Some(raw) => raw
                .parse::<usize>()
                .ok()
                .filter(|&v| v > 0)
                .ok_or_else(|| {
                    AppError::validation(format!(
                        "Некорректное значение BERRY_EGRESS_PROXY_MAX_CONNECTIONS: '{raw}'"
                    ))
                })?,
        };
        let is_production = env
            .get("BERRY_ENVIRONMENT")
            .map(|s| s.trim())
            .is_some_and(|v| v.eq_ignore_ascii_case("production"));

        // Изолированный egress-proxy использует ТОЛЬКО выделенный секрет политики
        // и никогда не читает BERRY_MASTER_KEY.
        let policy_hmac_secret = env
            .get(ENV_EGRESS_POLICY_SECRET)
            .map(|s| s.trim())
            .filter(|s| !s.is_empty())
            .or_else(|| {
                env.get(ENV_SANDBOX_EGRESS_POLICY_SECRET_ALIAS)
                    .map(|s| s.trim())
                    .filter(|s| !s.is_empty())
            })
            .map(ToString::to_string);

        if is_production && policy_hmac_secret.is_none() {
            return Err(AppError::validation(
                "В production для Berry Egress Proxy обязателен BERRY_EGRESS_PROXY_POLICY_SECRET",
            ));
        }

        let explicit_require_auth = match env
            .get("BERRY_EGRESS_PROXY_REQUIRE_POLICY_AUTH")
            .map(|s| s.trim())
            .filter(|s| !s.is_empty())
        {
            None => None,
            Some(raw) => match raw.to_ascii_lowercase().as_str() {
                "1" | "true" | "yes" | "on" => Some(true),
                "0" | "false" | "no" | "off" => Some(false),
                _ => {
                    return Err(AppError::validation(format!(
                        "Некорректное значение BERRY_EGRESS_PROXY_REQUIRE_POLICY_AUTH: '{raw}'"
                    )));
                }
            },
        };
        if is_production && explicit_require_auth == Some(false) {
            return Err(AppError::validation(
                "В production запрещено отключать BERRY_EGRESS_PROXY_REQUIRE_POLICY_AUTH",
            ));
        }
        let require_policy_auth = explicit_require_auth.unwrap_or(policy_hmac_secret.is_some());
        if require_policy_auth && policy_hmac_secret.is_none() {
            return Err(AppError::validation(
                "BERRY_EGRESS_PROXY_REQUIRE_POLICY_AUTH=true требует заданный BERRY_EGRESS_PROXY_POLICY_SECRET",
            ));
        }

        Ok(Self {
            bind_host,
            port,
            policy: EgressPolicy {
                allowed_domains,
                allow_ports,
                max_connections,
                policy_hmac_secret,
                require_policy_auth,
                ..EgressPolicy::default()
            },
        })
    }
}

/// Разбирает comma-separated список разрешённых доменов из окружения.
pub fn parse_allowed_domains(raw: Option<&str>) -> Vec<String> {
    let Some(raw) = raw else {
        return Vec::new();
    };
    let mut domains = Vec::new();
    let mut seen = HashSet::new();
    for part in raw.split(',') {
        let cleaned = part.trim();
        if !cleaned.is_empty() && seen.insert(cleaned.to_string()) {
            domains.push(cleaned.to_string());
        }
    }
    domains
}

/// Разбирает comma-separated список разрешённых портов из окружения.
pub fn parse_allow_ports(raw: Option<&str>) -> Result<Vec<u16>> {
    let Some(raw) = raw.map(str::trim).filter(|s| !s.is_empty()) else {
        return Ok(DEFAULT_ALLOW_PORTS.to_vec());
    };
    let mut ports = Vec::new();
    let mut seen = HashSet::new();
    for part in raw.split(',') {
        let cleaned = part.trim();
        if cleaned.is_empty() {
            continue;
        }
        let port = cleaned.parse::<u16>().map_err(|_| {
            AppError::validation(format!(
                "Некорректный номер порта в BERRY_EGRESS_PROXY_ALLOW_PORTS: '{part}'"
            ))
        })?;
        if port == 0 {
            return Err(AppError::validation(
                "Порт должен находиться в диапазоне 1..65535",
            ));
        }
        if seen.insert(port) {
            ports.push(port);
        }
    }
    if ports.is_empty() {
        Ok(DEFAULT_ALLOW_PORTS.to_vec())
    } else {
        Ok(ports)
    }
}

/// Возвращает стандартные переменные окружения прокси (`HTTP_PROXY`/`HTTPS_PROXY`/`NO_PROXY`).
pub fn proxy_env(proxy_url: &str, no_proxy: &str) -> Result<HashMap<String, String>> {
    let cleaned = proxy_url.trim();
    if cleaned.is_empty() {
        return Err(AppError::validation("proxy_url не должен быть пустым"));
    }
    let mut env = HashMap::with_capacity(6);
    env.insert("HTTP_PROXY".to_string(), cleaned.to_string());
    env.insert("HTTPS_PROXY".to_string(), cleaned.to_string());
    env.insert("http_proxy".to_string(), cleaned.to_string());
    env.insert("https_proxy".to_string(), cleaned.to_string());
    env.insert("NO_PROXY".to_string(), no_proxy.to_string());
    env.insert("no_proxy".to_string(), no_proxy.to_string());
    Ok(env)
}

/// Выводит доменно-изолированный 32-байтовый ключ HMAC для аутентификации per-request политики прокси.
pub fn derive_egress_policy_key(raw_secret: &str) -> [u8; 32] {
    let mut hasher = Sha256::new();
    hasher.update(b"berry:egress_policy:v1:");
    hasher.update(raw_secret.as_bytes());
    let digest = hasher.finalize();
    let mut key = [0u8; 32];
    key.copy_from_slice(&digest);
    key
}

/// Извлекает секрет подписи политики egress-прокси из `Settings` или окружения.
///
/// Приоритет: `settings.sandbox_egress_proxy_policy_secret` -> `BERRY_EGRESS_PROXY_POLICY_SECRET`
/// (или алиас `BERRY_SANDBOX_EGRESS_PROXY_POLICY_SECRET`). В `production` откат на мастер-ключ
/// запрещён; вне `production` допускается fallback на `master_key`/`master_keys` при отсутствии
/// выделенного секрета.
pub fn resolve_egress_policy_secret(settings: &Settings) -> Option<String> {
    if let Some(secret) = settings
        .sandbox_egress_proxy_policy_secret
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        return Some(secret.to_string());
    }
    for env_key in [
        ENV_EGRESS_POLICY_SECRET,
        ENV_SANDBOX_EGRESS_POLICY_SECRET_ALIAS,
    ] {
        if let Ok(raw) = std::env::var(env_key) {
            let trimmed = raw.trim();
            if !trimmed.is_empty() {
                return Some(trimmed.to_string());
            }
        }
    }
    if settings.is_production() {
        return None;
    }
    if let Some(mk) = settings
        .master_key
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        return Some(mk.to_string());
    }
    settings.master_keys.as_deref().and_then(|raw| {
        raw.split(',')
            .map(str::trim)
            .find(|s| !s.is_empty())
            .map(|entry| {
                entry
                    .split_once(':')
                    .map_or(entry, |(_, key)| key)
                    .trim()
                    .to_string()
            })
            .filter(|s| !s.is_empty())
    })
}

/// Кодирует per-request политику `allowed_domains` в пару `(username, password)` для Basic `Proxy-Authorization`.
///
/// Формат: `username = "berry-policy.<base64url(domains_csv)>"`, `password = hex(HMAC-SHA256(key, username))`
/// (либо `"narrow"` при отсутствии HMAC-секрета только для непустого явного списка доменов).
/// При пустом `allowed_domains` и заданном `hmac_secret` формирует подписанный wildcard-сентинел `"*"`.
pub fn encode_policy_proxy_credential(
    allowed_domains: &[String],
    hmac_secret: Option<&str>,
) -> Result<(String, String)> {
    let secret = hmac_secret.map(str::trim).filter(|s| !s.is_empty());
    let mut cleaned = Vec::new();
    let mut seen = HashSet::new();
    for raw in allowed_domains {
        let d = raw.trim().to_ascii_lowercase();
        if !d.is_empty() && seen.insert(d.clone()) {
            if d.contains([',', '\r', '\n', '\0', ' ', '\t']) {
                return Err(AppError::validation(format!(
                    "Некорректный домен в allowed_domains: '{d}'"
                )));
            }
            cleaned.push(d);
        }
    }

    let csv =
        if cleaned.is_empty() || (cleaned.len() == 1 && cleaned[0] == POLICY_WILDCARD_SENTINEL) {
            if secret.is_none() {
                return Err(AppError::validation(
                    "Wildcard-политика прокси '*' требует HMAC-секрет политики",
                ));
            }
            POLICY_WILDCARD_SENTINEL.to_string()
        } else {
            if cleaned.iter().any(|d| d == POLICY_WILDCARD_SENTINEL) {
                return Err(AppError::validation(
                    "Сентинел '*' нельзя смешивать с явными доменами в allowed_domains",
                ));
            }
            if cleaned.len() > MAX_POLICY_DOMAINS {
                return Err(AppError::validation(format!(
                    "Слишком много доменов в allowed_domains (максимум {MAX_POLICY_DOMAINS})"
                )));
            }
            cleaned.sort();
            cleaned.join(",")
        };

    let payload = B64_URL_SAFE_NO_PAD.encode(csv.as_bytes());
    let username = format!("{POLICY_USER_PREFIX}{payload}");
    let password = match secret {
        Some(secret) => {
            let key = derive_egress_policy_key(secret);
            let mut mac = HmacSha256::new_from_slice(&key)
                .map_err(|_| AppError::internal("Не удалось инициализировать HMAC политики"))?;
            mac.update(username.as_bytes());
            hex::encode(mac.finalize().into_bytes())
        }
        None => "narrow".to_string(),
    };
    Ok((username, password))
}

/// Встраивает per-policy Basic-учётные данные `allowed_domains` в URL прокси
/// (`http://berry-policy.<payload>:<mac>@host:port`), чтобы стандартные HTTP-клиенты
/// автоматически передавали заголовок `Proxy-Authorization`.
///
/// Если задан `hmac_secret`, учётные данные добавляются ВСЕГДА (для пустого `allowed_domains` —
/// подписанный wildcard-сентинел `"*"`), чтобы работала строгая аутентификация `require_policy_auth=true`.
pub fn build_policy_proxy_url(
    base_proxy_url: &str,
    allowed_domains: &[String],
    hmac_secret: Option<&str>,
) -> Result<String> {
    let cleaned = base_proxy_url.trim();
    if cleaned.is_empty() {
        return Err(AppError::validation("proxy_url не должен быть пустым"));
    }
    let secret = hmac_secret.map(str::trim).filter(|s| !s.is_empty());
    let has_domains = allowed_domains.iter().any(|d| !d.trim().is_empty());
    if !has_domains && secret.is_none() {
        return Ok(cleaned.to_string());
    }
    let mut parsed = Url::parse(cleaned)
        .map_err(|_| AppError::validation("Некорректный URL Berry Egress Proxy"))?;
    let (user, pass) = encode_policy_proxy_credential(allowed_domains, secret)?;
    parsed
        .set_username(&user)
        .map_err(|()| AppError::validation("Не удалось встроить политику доменов в URL прокси"))?;
    parsed
        .set_password(Some(&pass))
        .map_err(|()| AppError::validation("Не удалось встроить подпись политики в URL прокси"))?;
    Ok(parsed.to_string().trim_end_matches('/').to_string())
}

/// Формирует переменные окружения прокси (`HTTP_PROXY`/`HTTPS_PROXY`/`NO_PROXY`) с опциональной
/// per-policy аутентификацией `allowed_domains` через `Proxy-Authorization`.
pub fn proxy_env_with_domains(
    proxy_url: &str,
    no_proxy: &str,
    allowed_domains: &[String],
    hmac_secret: Option<&str>,
) -> Result<HashMap<String, String>> {
    let effective = build_policy_proxy_url(proxy_url, allowed_domains, hmac_secret)?;
    proxy_env(&effective, no_proxy)
}

/// Разбирает и при наличии `hmac_secret` криптографически проверяет per-request политику доменов
/// из заголовка `Proxy-Authorization: Basic ...`.
///
/// Подписанный wildcard-сентинел (`berry-policy.<b64url("*"):hmac>`) принимается исключительно при
/// заданном `hmac_secret` и успешной проверке HMAC; неподписанный или поддельный wildcard
/// безоговорочно отклоняется.
pub fn parse_proxy_authorization_policy(
    headers: &[(String, String)],
    hmac_secret: Option<&str>,
    require_auth: bool,
) -> std::result::Result<Option<Vec<String>>, EgressError> {
    let secret = hmac_secret.map(str::trim).filter(|s| !s.is_empty());
    let mut auth_headers = headers
        .iter()
        .filter(|(name, _)| name.eq_ignore_ascii_case("proxy-authorization"))
        .map(|(_, v)| v.trim());

    let Some(raw) = auth_headers.next() else {
        if require_auth {
            return Err(EgressError::Blocked {
                reason: "proxy_auth_required",
                host: String::new(),
                port: 0,
            });
        }
        return Ok(None);
    };
    if auth_headers.next().is_some() {
        return Err(EgressError::Blocked {
            reason: "invalid_proxy_auth",
            host: String::new(),
            port: 0,
        });
    }

    let Some((scheme, encoded)) = raw.split_once(char::is_whitespace) else {
        if require_auth {
            return Err(EgressError::Blocked {
                reason: "invalid_proxy_auth",
                host: String::new(),
                port: 0,
            });
        }
        return Ok(None);
    };
    if !scheme.eq_ignore_ascii_case("basic") {
        if require_auth {
            return Err(EgressError::Blocked {
                reason: "invalid_proxy_auth",
                host: String::new(),
                port: 0,
            });
        }
        return Ok(None);
    }

    let decoded_bytes = B64_STANDARD
        .decode(encoded.trim())
        .map_err(|_| EgressError::Blocked {
            reason: "invalid_proxy_auth",
            host: String::new(),
            port: 0,
        })?;
    let decoded_str = String::from_utf8(decoded_bytes).map_err(|_| EgressError::Blocked {
        reason: "invalid_proxy_auth",
        host: String::new(),
        port: 0,
    })?;
    let Some((username, password)) = decoded_str.split_once(':') else {
        return Err(EgressError::Blocked {
            reason: "invalid_proxy_auth",
            host: String::new(),
            port: 0,
        });
    };

    let Some(payload) = username.strip_prefix(POLICY_USER_PREFIX) else {
        if require_auth {
            return Err(EgressError::Blocked {
                reason: "invalid_proxy_auth",
                host: String::new(),
                port: 0,
            });
        }
        return Ok(None);
    };

    if require_auth && secret.is_none() {
        return Err(EgressError::Blocked {
            reason: "invalid_policy_signature",
            host: String::new(),
            port: 0,
        });
    }

    if let Some(secret) = secret {
        let sig_bytes = hex::decode(password.trim()).map_err(|_| EgressError::Blocked {
            reason: "invalid_policy_signature",
            host: String::new(),
            port: 0,
        })?;
        let key = derive_egress_policy_key(secret);
        let mut mac = HmacSha256::new_from_slice(&key).map_err(|_| EgressError::Blocked {
            reason: "invalid_policy_signature",
            host: String::new(),
            port: 0,
        })?;
        mac.update(username.as_bytes());
        if mac.verify_slice(&sig_bytes).is_err() {
            return Err(EgressError::Blocked {
                reason: "invalid_policy_signature",
                host: String::new(),
                port: 0,
            });
        }
    }

    let domains_bytes = B64_URL_SAFE_NO_PAD
        .decode(payload)
        .map_err(|_| EgressError::Blocked {
            reason: "invalid_policy_payload",
            host: String::new(),
            port: 0,
        })?;
    let domains_csv = String::from_utf8(domains_bytes).map_err(|_| EgressError::Blocked {
        reason: "invalid_policy_payload",
        host: String::new(),
        port: 0,
    })?;

    if domains_csv.trim() == POLICY_WILDCARD_SENTINEL {
        if secret.is_none() {
            return Err(EgressError::Blocked {
                reason: "invalid_policy_signature",
                host: String::new(),
                port: 0,
            });
        }
        return Ok(None);
    }

    let domains = parse_allowed_domains(Some(&domains_csv));
    if domains.is_empty()
        || domains.len() > MAX_POLICY_DOMAINS
        || domains.iter().any(|d| d == POLICY_WILDCARD_SENTINEL)
    {
        return Err(EgressError::Blocked {
            reason: "invalid_policy_payload",
            host: String::new(),
            port: 0,
        });
    }
    Ok(Some(domains))
}

/// Стандартный резолвер per-request политики доменов из `Proxy-Authorization`.
pub fn default_policy_resolver(
    headers: &[(String, String)],
    policy: &EgressPolicy,
) -> std::result::Result<Option<Vec<String>>, EgressError> {
    parse_proxy_authorization_policy(
        headers,
        policy.policy_hmac_secret.as_deref(),
        policy.require_policy_auth,
    )
}

/// Вычисляет эффективную политику запроса, пересекая глобальный `allowed_domains` с
/// динамической per-request политикой (клиент может только сужать, но не расширять доступ).
pub fn resolve_effective_policy(
    base: &EgressPolicy,
    headers: &[(String, String)],
    custom_resolver: Option<&PolicyResolver>,
) -> std::result::Result<EgressPolicy, EgressError> {
    let dynamic_domains = match custom_resolver {
        Some(resolver) => resolver(headers, base)?,
        None => default_policy_resolver(headers, base)?,
    };
    let Some(req_domains) = dynamic_domains else {
        return Ok(base.clone());
    };
    let mut effective = base.clone();
    effective.request_allowed_domains = req_domains;
    Ok(effective)
}

/// Ошибки обработки запроса в `Berry Egress Proxy`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum EgressError {
    /// Запрос отклонён политикой безопасности (`403 Forbidden`).
    Blocked {
        reason: &'static str,
        host: String,
        port: u16,
    },
    /// Не удалось разрешить DNS апстрима (`502 Bad Gateway`).
    ResolutionFailed {
        reason: &'static str,
        host: String,
        port: u16,
    },
    /// Некорректный HTTP-запрос клиента / попытка request smuggling (`400 Bad Request`).
    BadRequest(&'static str),
    /// Ошибка протокола или обрыв соединения апстрима (`502 Bad Gateway`).
    UpstreamProtocol(&'static str),
}

/// Возвращает `true` только для глобально маршрутизируемого публичного IP.
///
/// Разворачивает IPv4-mapped IPv6 (`::ffff:...`) в IPv4 и строго блокирует:
/// - loopback (`127.0.0.0/8`, `::1`);
/// - RFC 1918 (`10/8`, `172.16/12`, `192.168/16`) и IPv6 ULA (`fc00::/7`);
/// - link-local (`169.254/16`, `fe80::/10`) и cloud metadata (`169.254.169.254`,
///   `100.100.100.200`, `fd00:ec2::254`);
/// - CGNAT (`100.64.0.0/10`), site-local (`fec0::/10`), NAT64 (`64:ff9b::/96`, `64:ff9b:1::/48`);
/// - 6to4 (`2002::/16`), Teredo (`2001::/32`), documentation, benchmarking, multicast,
///   unspecified и reserved диапазоны.
pub fn is_public_ip(ip: IpAddr) -> bool {
    match ip {
        IpAddr::V4(v4) => is_public_ipv4(v4),
        IpAddr::V6(v6) => {
            if let Some(v4) = v6.to_ipv4_mapped() {
                return is_public_ipv4(v4);
            }
            is_public_ipv6(v6)
        }
    }
}

fn is_public_ipv4(ip: Ipv4Addr) -> bool {
    if ip == AWS_IPV4_META_IP || ip == ALIBABA_META_IP {
        return false;
    }
    let [a, b, c, _d] = ip.octets();
    // 0.0.0.0/8 (unspecified / this network)
    if a == 0 {
        return false;
    }
    // 10.0.0.0/8 (RFC 1918)
    if a == 10 {
        return false;
    }
    // 100.64.0.0/10 (RFC 6598 CGNAT + Alibaba metadata 100.100.100.200)
    if a == 100 && (64..=127).contains(&b) {
        return false;
    }
    // 127.0.0.0/8 (loopback)
    if a == 127 {
        return false;
    }
    // 169.254.0.0/16 (link-local + AWS/GCP/Azure IMDS)
    if a == 169 && b == 254 {
        return false;
    }
    // 172.16.0.0/12 (RFC 1918)
    if a == 172 && (16..=31).contains(&b) {
        return false;
    }
    // 192.0.0.0/24 (IETF protocol assignments) и 192.0.2.0/24 (TEST-NET-1)
    if a == 192 && b == 0 && (c == 0 || c == 2) {
        return false;
    }
    // 192.88.99.0/24 (6to4 relay anycast)
    if a == 192 && b == 88 && c == 99 {
        return false;
    }
    // 192.168.0.0/16 (RFC 1918)
    if a == 192 && b == 168 {
        return false;
    }
    // 198.18.0.0/15 (benchmarking)
    if a == 198 && (b == 18 || b == 19) {
        return false;
    }
    // 198.51.100.0/24 (TEST-NET-2)
    if a == 198 && b == 51 && c == 100 {
        return false;
    }
    // 203.0.113.0/24 (TEST-NET-3)
    if a == 203 && b == 0 && c == 113 {
        return false;
    }
    // 224.0.0.0/4 (multicast) и 240.0.0.0/4 (reserved + 255.255.255.255 broadcast)
    if a >= 224 {
        return false;
    }
    true
}

fn is_public_ipv6(ip: Ipv6Addr) -> bool {
    if ip == AWS_IPV6_IMDS_IP || ip.is_loopback() || ip.is_unspecified() || ip.is_multicast() {
        return false;
    }
    let segs = ip.segments();
    // NAT64 well-known 64:ff9b::/96 и local 64:ff9b:1::/48
    if segs[0] == 0x0064 && segs[1] == 0xff9b {
        return false;
    }
    // ULA fc00::/7, link-local fe80::/10, site-local fec0::/10
    if (segs[0] & 0xfe00) == 0xfc00 || (segs[0] & 0xffc0) == 0xfe80 || (segs[0] & 0xffc0) == 0xfec0
    {
        return false;
    }
    // Только IANA Global Unicast 2000::/3
    if (segs[0] & 0xe000) != 0x2000 {
        return false;
    }
    // 2001::/32 (Teredo)
    if segs[0] == 0x2001 && segs[1] == 0x0000 {
        return false;
    }
    // 2001:2::/48 (benchmarking)
    if segs[0] == 0x2001 && segs[1] == 0x0002 && segs[2] == 0x0000 {
        return false;
    }
    // 2001:10::/28 и 2001:20::/28 (ORCHID / ORCHIDv2)
    if segs[0] == 0x2001 && ((segs[1] & 0xfff0) == 0x0010 || (segs[1] & 0xfff0) == 0x0020) {
        return false;
    }
    // 2001:db8::/32 (documentation)
    if segs[0] == 0x2001 && segs[1] == 0x0db8 {
        return false;
    }
    // 2002::/16 (6to4)
    if segs[0] == 0x2002 {
        return false;
    }
    true
}

/// Проверяет домен по белому списку (регистронезависимо):
/// - пустой список разрешает любой домен;
/// - `example.com`: точное совпадение;
/// - `*.example.com`: только поддомены;
/// - `.example.com`: домен и все его поддомены.
pub fn is_domain_allowed(host: &str, allowed_domains: &[String]) -> bool {
    if allowed_domains.is_empty() {
        return true;
    }
    let normalized_host = host.trim().trim_end_matches('.').to_ascii_lowercase();
    if normalized_host.is_empty() {
        return false;
    }
    for raw_pattern in allowed_domains {
        let pattern = raw_pattern
            .trim()
            .trim_end_matches('.')
            .to_ascii_lowercase();
        if pattern.is_empty() {
            continue;
        }
        if let Some(suffix) = pattern.strip_prefix("*.") {
            if !suffix.is_empty() && normalized_host.ends_with(&format!(".{suffix}")) {
                return true;
            }
        } else if let Some(suffix) = pattern.strip_prefix('.') {
            if !suffix.is_empty()
                && (normalized_host == suffix || normalized_host.ends_with(&format!(".{suffix}")))
            {
                return true;
            }
        } else if normalized_host == pattern {
            return true;
        }
    }
    false
}

fn is_ip_explicitly_allowed(candidates: &[String], allowed_domains: &[String]) -> bool {
    let norm: HashSet<String> = candidates
        .iter()
        .map(|s| s.trim().to_ascii_lowercase())
        .filter(|s| !s.is_empty())
        .collect();
    for raw in allowed_domains {
        let mut pat = raw.trim().to_ascii_lowercase();
        if pat.starts_with('[') && pat.ends_with(']') && pat.len() >= 2 {
            pat = pat[1..pat.len() - 1].to_string();
        }
        if !pat.is_empty() && !pat.starts_with('*') && !pat.starts_with('.') && norm.contains(&pat)
        {
            return true;
        }
    }
    false
}

fn canonical_ip(ip: IpAddr) -> IpAddr {
    match ip {
        IpAddr::V6(v6) => match v6.to_ipv4_mapped() {
            Some(v4) => IpAddr::V4(v4),
            None => IpAddr::V6(v6),
        },
        IpAddr::V4(v4) => IpAddr::V4(v4),
    }
}

fn normalize_hostname(raw_host: &str, port: u16) -> std::result::Result<String, EgressError> {
    let stripped = raw_host.trim();
    if stripped.is_empty()
        || stripped.bytes().any(|b| b <= 0x20 || b == 0x7f)
        || stripped.contains(['/', '?', '#', '@', '%'])
    {
        return Err(EgressError::Blocked {
            reason: "invalid_host",
            host: raw_host.to_string(),
            port,
        });
    }
    let without_dot = stripped.trim_end_matches('.');
    if without_dot.is_empty() || without_dot.starts_with('.') || without_dot.contains("..") {
        return Err(EgressError::Blocked {
            reason: "invalid_host",
            host: raw_host.to_string(),
            port,
        });
    }
    let lower = without_dot.to_ascii_lowercase();
    if lower.starts_with('-') {
        return Err(EgressError::Blocked {
            reason: "invalid_host",
            host: raw_host.to_string(),
            port,
        });
    }
    Ok(lower)
}

/// Проверяет порт, домен (до DNS-запроса!) и все A/AAAA записи хоста, возвращая
/// список провалидированных `SocketAddr` для прямого DNS-pinned подключения.
pub async fn resolve_and_validate(
    host: &str,
    port: u16,
    policy: &EgressPolicy,
) -> std::result::Result<Vec<SocketAddr>, EgressError> {
    resolve_and_validate_with(host, port, policy, |h, p| async move {
        let resolved = tokio::net::lookup_host((h.as_str(), p))
            .await
            .map_err(|_| ())?;
        Ok(resolved.map(|sa| sa.ip()).collect())
    })
    .await
}

/// Тестируемый вариант `resolve_and_validate` с подменяемым DNS-резолвером.
pub async fn resolve_and_validate_with<F, Fut>(
    host: &str,
    port: u16,
    policy: &EgressPolicy,
    resolver: F,
) -> std::result::Result<Vec<SocketAddr>, EgressError>
where
    F: FnOnce(String, u16) -> Fut,
    Fut: std::future::Future<Output = std::result::Result<Vec<IpAddr>, ()>>,
{
    let mut clean_host = host.trim();
    if clean_host.starts_with('[') && clean_host.ends_with(']') && clean_host.len() >= 2 {
        clean_host = &clean_host[1..clean_host.len() - 1];
    }
    if clean_host.is_empty() {
        return Err(EgressError::Blocked {
            reason: "invalid_host",
            host: host.to_string(),
            port,
        });
    }

    if port == 0 || !policy.allow_ports.contains(&port) {
        return Err(EgressError::Blocked {
            reason: "port_not_allowed",
            host: clean_host.to_string(),
            port,
        });
    }

    // Блокируем IPv6 с zone/scope_id (`fe80::1%eth0`).
    if clean_host.contains('%') {
        return Err(EgressError::Blocked {
            reason: "invalid_host",
            host: clean_host.to_string(),
            port,
        });
    }

    // Ветка 1: IP-литерал.
    if let Ok(ip_lit) = clean_host.parse::<IpAddr>() {
        if !policy.allow_private_for_tests && !is_public_ip(ip_lit) {
            return Err(EgressError::Blocked {
                reason: "non_public_ip",
                host: clean_host.to_string(),
                port,
            });
        }
        let canon = canonical_ip(ip_lit);
        let ip_candidates = [
            clean_host.to_string(),
            ip_lit.to_string(),
            canon.to_string(),
        ];
        if !policy.allowed_domains.is_empty()
            && !is_ip_explicitly_allowed(&ip_candidates, &policy.allowed_domains)
        {
            return Err(EgressError::Blocked {
                reason: "domain_not_allowed",
                host: clean_host.to_string(),
                port,
            });
        }
        if !policy.request_allowed_domains.is_empty()
            && !is_ip_explicitly_allowed(&ip_candidates, &policy.request_allowed_domains)
        {
            return Err(EgressError::Blocked {
                reason: "domain_not_allowed",
                host: clean_host.to_string(),
                port,
            });
        }
        return Ok(vec![SocketAddr::new(canon, port)]);
    }

    // Ветка 2: доменное имя.
    let normalized_host = normalize_hostname(clean_host, port)?;

    // Проверка allowlist (глобального и per-request пересечения) ДО DNS-запроса (защита от DNS-эксфильтрации).
    if !policy.allowed_domains.is_empty()
        && !is_domain_allowed(&normalized_host, &policy.allowed_domains)
    {
        return Err(EgressError::Blocked {
            reason: "domain_not_allowed",
            host: normalized_host,
            port,
        });
    }
    if !policy.request_allowed_domains.is_empty()
        && !is_domain_allowed(&normalized_host, &policy.request_allowed_domains)
    {
        return Err(EgressError::Blocked {
            reason: "domain_not_allowed",
            host: normalized_host,
            port,
        });
    }

    // RFC 6761: localhost и *.localhost всегда зарезервированы под loopback.
    if !policy.allow_private_for_tests
        && (normalized_host == "localhost" || normalized_host.ends_with(".localhost"))
    {
        return Err(EgressError::Blocked {
            reason: "non_public_ip",
            host: normalized_host,
            port,
        });
    }

    let resolved_ips = resolver(normalized_host.clone(), port)
        .await
        .map_err(|()| EgressError::ResolutionFailed {
            reason: "dns_resolution_failed",
            host: normalized_host.clone(),
            port,
        })?;

    if resolved_ips.is_empty() {
        return Err(EgressError::ResolutionFailed {
            reason: "dns_empty_result",
            host: normalized_host,
            port,
        });
    }

    // Проверяем ВСЕ A/AAAA записи: хотя бы один непубличный IP отклоняет запрос.
    let mut validated = Vec::with_capacity(resolved_ips.len());
    let mut seen = HashSet::new();
    for ip in resolved_ips {
        if !policy.allow_private_for_tests && !is_public_ip(ip) {
            return Err(EgressError::Blocked {
                reason: "non_public_ip",
                host: normalized_host,
                port,
            });
        }
        let canon = canonical_ip(ip);
        if seen.insert(canon) {
            validated.push(SocketAddr::new(canon, port));
        }
    }

    Ok(validated)
}

// --- Разбор HTTP-запросов, защита от request smuggling и фильтрация заголовков ---

/// Разобранный заголовок входящего HTTP-запроса к egress-прокси.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ParsedRequestHead {
    pub method: String,
    pub target: String,
    pub version: String,
    pub headers: Vec<(String, String)>,
    pub content_length: Option<u64>,
    pub is_chunked: bool,
}

fn is_valid_token(s: &str) -> bool {
    !s.is_empty()
        && s.bytes().all(|b| {
            b.is_ascii_alphanumeric()
                || matches!(
                    b,
                    b'!' | b'#'
                        | b'$'
                        | b'%'
                        | b'&'
                        | b'\''
                        | b'*'
                        | b'+'
                        | b'-'
                        | b'.'
                        | b'^'
                        | b'_'
                        | b'`'
                        | b'|'
                        | b'~'
                )
        })
}

fn has_control_chars(s: &str, allow_htab: bool) -> bool {
    s.bytes().any(|b| {
        if allow_htab && b == b'\t' {
            false
        } else {
            b < 0x20 || b == 0x7f
        }
    })
}

/// Разбирает строки заголовков HTTP (строго без obs-fold и управляющих символов).
pub fn parse_headers(lines: &[&[u8]]) -> std::result::Result<Vec<(String, String)>, EgressError> {
    let mut headers = Vec::with_capacity(lines.len());
    for raw_line in lines {
        if raw_line.contains(&b'\r') || raw_line.contains(&b'\n') {
            return Err(EgressError::BadRequest("invalid_header_line"));
        }
        let line = decode_latin1(raw_line);
        if line.is_empty() || line.starts_with(' ') || line.starts_with('\t') {
            return Err(EgressError::BadRequest("obs_fold_not_allowed"));
        }
        let Some((name, rest)) = line.split_once(':') else {
            return Err(EgressError::BadRequest("malformed_header"));
        };
        if !is_valid_token(name) {
            return Err(EgressError::BadRequest("invalid_header_name"));
        }
        let value = rest.trim_matches([' ', '\t']);
        if has_control_chars(value, true) {
            return Err(EgressError::BadRequest("invalid_header_value"));
        }
        headers.push((name.to_string(), value.to_string()));
    }
    Ok(headers)
}

/// Проверяет заголовки фрейминга `Content-Length` и `Transfer-Encoding` для защиты от smuggling.
pub fn extract_body_framing(
    headers: &[(String, String)],
) -> std::result::Result<(Option<u64>, bool), EgressError> {
    let mut content_lengths: Vec<u64> = Vec::new();
    let mut transfer_codings: Vec<String> = Vec::new();

    for (name, value) in headers {
        if name.eq_ignore_ascii_case("content-length") {
            for part in value.split(',') {
                let p = part.trim();
                if p.is_empty() || !p.bytes().all(|b| b.is_ascii_digit()) {
                    return Err(EgressError::BadRequest("invalid_content_length"));
                }
                let parsed = p
                    .parse::<u64>()
                    .map_err(|_| EgressError::BadRequest("invalid_content_length"))?;
                content_lengths.push(parsed);
            }
        } else if name.eq_ignore_ascii_case("transfer-encoding") {
            for coding in value.split(',') {
                let cleaned = coding.trim().to_ascii_lowercase();
                if !cleaned.is_empty() {
                    transfer_codings.push(cleaned);
                }
            }
        }
    }

    if !content_lengths.is_empty() && !transfer_codings.is_empty() {
        return Err(EgressError::BadRequest("conflicting_body_framing"));
    }
    if !transfer_codings.is_empty() {
        if transfer_codings.len() != 1 || transfer_codings[0] != "chunked" {
            return Err(EgressError::BadRequest("unsupported_transfer_encoding"));
        }
        return Ok((None, true));
    }
    if let Some(&first) = content_lengths.first() {
        if content_lengths.iter().any(|&v| v != first) {
            return Err(EgressError::BadRequest("conflicting_content_length"));
        }
        return Ok((Some(first), false));
    }
    Ok((None, false))
}

/// Разбирает сырой блок заголовков HTTP-запроса (завершающийся `\r\n\r\n`).
pub fn parse_request_head(raw_head: &[u8]) -> std::result::Result<ParsedRequestHead, EgressError> {
    let Some(without_end) = raw_head.strip_suffix(b"\r\n\r\n") else {
        return Err(EgressError::BadRequest("incomplete_headers"));
    };
    let lines = split_crlf(without_end);
    let Some((&first_line, rest_lines)) = lines.split_first() else {
        return Err(EgressError::BadRequest("empty_request_line"));
    };
    if first_line.is_empty() || first_line.contains(&b'\r') || first_line.contains(&b'\n') {
        return Err(EgressError::BadRequest("invalid_request_line"));
    }
    let req_line = decode_latin1(first_line);
    let parts: Vec<&str> = req_line.split(' ').collect();
    if parts.len() != 3 {
        return Err(EgressError::BadRequest("malformed_request_line"));
    }
    let (method, target, version) = (parts[0], parts[1], parts[2]);
    if version != "HTTP/1.1" && version != "HTTP/1.0" {
        return Err(EgressError::BadRequest("unsupported_http_version"));
    }
    if method != "CONNECT" && !ALLOWED_HTTP_METHODS.contains(&method) {
        return Err(EgressError::BadRequest("unsupported_method"));
    }
    if target.is_empty() || has_control_chars(target, false) {
        return Err(EgressError::BadRequest("invalid_request_target"));
    }

    let headers = parse_headers(rest_lines)?;
    let (content_length, is_chunked) = extract_body_framing(&headers)?;

    Ok(ParsedRequestHead {
        method: method.to_string(),
        target: target.to_string(),
        version: version.to_string(),
        headers,
        content_length,
        is_chunked,
    })
}

/// Удаляет RFC 9110 hop-by-hop заголовки (включая `Proxy-Authorization`) и заголовки,
/// перечисленные в `Connection` (сохраняя защищённые `Content-Length` и `Transfer-Encoding`).
pub fn filter_hop_by_hop(headers: &[(String, String)], drop_host: bool) -> Vec<(String, String)> {
    let mut dynamic_hop: HashSet<String> = HashSet::new();
    for (name, value) in headers {
        if name.eq_ignore_ascii_case("connection") {
            for token in value.split(',') {
                let cleaned = token.trim().to_ascii_lowercase();
                if !cleaned.is_empty() && !PROTECTED_FRAMING_HEADERS.contains(&cleaned.as_str()) {
                    dynamic_hop.insert(cleaned);
                }
            }
        }
    }

    headers
        .iter()
        .filter(|(name, _)| {
            let lower = name.to_ascii_lowercase();
            if drop_host && lower == "host" {
                return false;
            }
            !HOP_BY_HOP_HEADERS.contains(&lower.as_str()) && !dynamic_hop.contains(&lower)
        })
        .cloned()
        .collect()
}

/// Разбирает authority-цель `CONNECT host:port` или `CONNECT [ipv6]:port`.
pub fn parse_connect_authority(target: &str) -> std::result::Result<(String, u16), EgressError> {
    if target.is_empty() || target.contains(['/', '?', '#', '@', ' ', '\t', '\r', '\n']) {
        return Err(EgressError::BadRequest("invalid_connect_target"));
    }
    let (host, port_str) = if let Some(rest) = target.strip_prefix('[') {
        let Some((h, after)) = rest.split_once("]:") else {
            return Err(EgressError::BadRequest("invalid_ipv6_connect_target"));
        };
        (h, after)
    } else {
        if target.matches(':').count() != 1 {
            return Err(EgressError::BadRequest("invalid_connect_authority"));
        }
        let Some((h, p)) = target.rsplit_once(':') else {
            return Err(EgressError::BadRequest("invalid_connect_authority"));
        };
        (h, p)
    };
    if host.is_empty() || port_str.is_empty() || !port_str.bytes().all(|b| b.is_ascii_digit()) {
        return Err(EgressError::BadRequest("invalid_connect_port"));
    }
    let port = port_str
        .parse::<u16>()
        .map_err(|_| EgressError::BadRequest("port_out_of_range"))?;
    if port == 0 {
        return Err(EgressError::BadRequest("port_out_of_range"));
    }
    Ok((host.to_string(), port))
}

/// Разбирает абсолютный HTTP-целевой URL вида `http://host[:port]/path?query`.
pub fn parse_http_target(target: &str) -> std::result::Result<(String, u16, String), EgressError> {
    if target.is_empty() || has_control_chars(target, false) || target.contains([' ', '\t']) {
        return Err(EgressError::BadRequest("invalid_http_target"));
    }
    let parsed = Url::parse(target).map_err(|_| EgressError::BadRequest("invalid_http_target"))?;
    if !parsed.scheme().eq_ignore_ascii_case("http") {
        return Err(EgressError::BadRequest("unsupported_scheme"));
    }
    if !parsed.username().is_empty() || parsed.password().is_some() {
        return Err(EgressError::BadRequest("userinfo_not_allowed"));
    }
    let raw_host = parsed
        .host_str()
        .ok_or(EgressError::BadRequest("missing_host"))?;
    let host = raw_host
        .trim_start_matches('[')
        .trim_end_matches(']')
        .to_string();
    if host.is_empty() {
        return Err(EgressError::BadRequest("missing_host"));
    }
    let port = parsed.port().unwrap_or(80);
    if port == 0 {
        return Err(EgressError::BadRequest("port_out_of_range"));
    }
    let path = if parsed.path().is_empty() {
        "/"
    } else {
        parsed.path()
    };
    let origin_target = match parsed.query() {
        Some(q) => format!("{path}?{q}"),
        None => path.to_string(),
    };
    Ok((host, port, origin_target))
}

fn format_host_header(host: &str, port: u16) -> String {
    let formatted_host = if host.contains(':') {
        format!("[{host}]")
    } else {
        host.to_string()
    };
    if port == 80 {
        formatted_host
    } else {
        format!("{formatted_host}:{port}")
    }
}

fn decode_latin1(bytes: &[u8]) -> String {
    bytes.iter().map(|&b| b as char).collect()
}

fn split_crlf(data: &[u8]) -> Vec<&[u8]> {
    let mut parts = Vec::new();
    let mut start = 0;
    let mut i = 0;
    while i + 1 < data.len() {
        if data[i] == b'\r' && data[i + 1] == b'\n' {
            parts.push(&data[start..i]);
            i += 2;
            start = i;
        } else {
            i += 1;
        }
    }
    parts.push(&data[start..]);
    parts
}

type ParsedResponseHead = (String, u16, Vec<(String, String)>);

fn parse_response_head(raw_head: &[u8]) -> std::result::Result<ParsedResponseHead, EgressError> {
    let Some(without_end) = raw_head.strip_suffix(b"\r\n\r\n") else {
        return Err(EgressError::UpstreamProtocol("incomplete_response_headers"));
    };
    let lines = split_crlf(without_end);
    let Some((&first_line, rest_lines)) = lines.split_first() else {
        return Err(EgressError::UpstreamProtocol("empty_status_line"));
    };
    let status_line = decode_latin1(first_line);
    let mut parts = status_line.splitn(3, ' ');
    let version = parts
        .next()
        .ok_or(EgressError::UpstreamProtocol("malformed_status_line"))?;
    let code_str = parts
        .next()
        .ok_or(EgressError::UpstreamProtocol("malformed_status_line"))?;
    if !version.starts_with("HTTP/1.")
        || code_str.len() != 3
        || !code_str.bytes().all(|b| b.is_ascii_digit())
    {
        return Err(EgressError::UpstreamProtocol("invalid_status_code"));
    }
    let status_code = code_str
        .parse::<u16>()
        .map_err(|_| EgressError::UpstreamProtocol("invalid_status_code"))?;
    let headers =
        parse_headers(rest_lines).map_err(|_| EgressError::UpstreamProtocol("bad_headers"))?;
    Ok((status_line, status_code, headers))
}

fn build_error_response(status: &str, body: &[u8]) -> Vec<u8> {
    let head = format!(
        "HTTP/1.1 {status}\r\nContent-Type: text/plain\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
        body.len()
    );
    let mut out = Vec::with_capacity(head.len() + body.len());
    out.extend_from_slice(head.as_bytes());
    out.extend_from_slice(body);
    out
}

async fn send_error<W: AsyncWrite + Unpin>(writer: &mut W, status: &str, body: &[u8]) {
    let resp = build_error_response(status, body);
    let _ = writer.write_all(&resp).await;
    let _ = writer.flush().await;
}

async fn send_proxy_auth_required<W: AsyncWrite + Unpin>(writer: &mut W) {
    let head = format!(
        "HTTP/1.1 407 Proxy Authentication Required\r\nProxy-Authenticate: Basic realm=\"berry-egress\"\r\nContent-Type: text/plain\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
        BODY_PROXY_AUTH_REQUIRED.len()
    );
    let mut out = Vec::with_capacity(head.len() + BODY_PROXY_AUTH_REQUIRED.len());
    out.extend_from_slice(head.as_bytes());
    out.extend_from_slice(BODY_PROXY_AUTH_REQUIRED);
    let _ = writer.write_all(&out).await;
    let _ = writer.flush().await;
}

/// Читает HTTP-блок заголовков до `\r\n\r\n` с контролем максимального размера и таймаута.
async fn read_header_block<R: AsyncBufReadExt + Unpin>(
    reader: &mut R,
    max_bytes: usize,
    timeout: Duration,
) -> std::result::Result<Option<Vec<u8>>, HeaderReadError> {
    let fut = async {
        let mut buf = Vec::with_capacity(1024);
        loop {
            let chunk = reader.fill_buf().await.map_err(|_| HeaderReadError::Io)?;
            if chunk.is_empty() {
                if buf.is_empty() {
                    return Ok(None);
                }
                return Err(HeaderReadError::BadRequest("incomplete_headers"));
            }
            let prev_len = buf.len();
            let search_start = prev_len.saturating_sub(3);
            let remaining = (max_bytes + 1).saturating_sub(prev_len);
            let to_take = chunk.len().min(remaining);
            buf.extend_from_slice(&chunk[..to_take]);

            if let Some(rel_pos) = find_crlf_crlf(&buf[search_start..]) {
                let end_pos = search_start + rel_pos + 4;
                let consumed_from_chunk = end_pos - prev_len;
                reader.consume(consumed_from_chunk);
                buf.truncate(end_pos);
                if buf.len() > max_bytes {
                    return Err(HeaderReadError::BadRequest("headers_too_large"));
                }
                return Ok(Some(buf));
            }
            reader.consume(to_take);
            if buf.len() > max_bytes {
                return Err(HeaderReadError::BadRequest("headers_too_large"));
            }
        }
    };

    tokio::time::timeout(timeout, fut)
        .await
        .map_err(|_| HeaderReadError::Timeout)?
}

enum HeaderReadError {
    Timeout,
    BadRequest(&'static str),
    Io,
}

fn find_crlf_crlf(data: &[u8]) -> Option<usize> {
    data.windows(4).position(|w| w == b"\r\n\r\n")
}

async fn read_line_crlf<R: AsyncBufReadExt + Unpin>(
    reader: &mut R,
    max_bytes: usize,
    timeout: Duration,
) -> std::result::Result<Vec<u8>, BodyPipeError> {
    let fut = async {
        let mut buf = Vec::with_capacity(64);
        loop {
            let chunk = reader.fill_buf().await.map_err(|_| BodyPipeError::Io)?;
            if chunk.is_empty() {
                return Err(BodyPipeError::Framing("unexpected_eof"));
            }
            let prev_len = buf.len();
            let search_start = prev_len.saturating_sub(1);
            let remaining = (max_bytes + 1).saturating_sub(prev_len);
            let to_take = chunk.len().min(remaining);
            buf.extend_from_slice(&chunk[..to_take]);
            if let Some(rel_pos) = buf[search_start..].windows(2).position(|w| w == b"\r\n") {
                let end_pos = search_start + rel_pos + 2;
                let consumed = end_pos - prev_len;
                reader.consume(consumed);
                buf.truncate(end_pos);
                if buf.len() > max_bytes {
                    return Err(BodyPipeError::Framing("line_too_large"));
                }
                return Ok(buf);
            }
            reader.consume(to_take);
            if buf.len() > max_bytes {
                return Err(BodyPipeError::Framing("line_too_large"));
            }
        }
    };
    tokio::time::timeout(timeout, fut)
        .await
        .map_err(|_| BodyPipeError::Timeout)?
}

enum BodyPipeError {
    Timeout,
    Framing(&'static str),
    Io,
}

async fn pipe_fixed_length<R: AsyncRead + Unpin, W: AsyncWrite + Unpin>(
    reader: &mut R,
    writer: &mut W,
    mut remaining: u64,
    idle_timeout: Duration,
) -> std::result::Result<(), BodyPipeError> {
    let mut buf = vec![0u8; CHUNK_BUF_SIZE];
    while remaining > 0 {
        let to_read = (remaining as usize).min(buf.len());
        let n = tokio::time::timeout(idle_timeout, reader.read(&mut buf[..to_read]))
            .await
            .map_err(|_| BodyPipeError::Timeout)?
            .map_err(|_| BodyPipeError::Io)?;
        if n == 0 {
            return Err(BodyPipeError::Framing("unexpected_eof"));
        }
        tokio::time::timeout(idle_timeout, writer.write_all(&buf[..n]))
            .await
            .map_err(|_| BodyPipeError::Timeout)?
            .map_err(|_| BodyPipeError::Io)?;
        remaining -= n as u64;
    }
    tokio::time::timeout(idle_timeout, writer.flush())
        .await
        .map_err(|_| BodyPipeError::Timeout)?
        .map_err(|_| BodyPipeError::Io)?;
    Ok(())
}

async fn pipe_chunked_body<R: AsyncBufReadExt + Unpin, W: AsyncWrite + Unpin>(
    reader: &mut R,
    writer: &mut W,
    idle_timeout: Duration,
) -> std::result::Result<(), BodyPipeError> {
    loop {
        let size_line = read_line_crlf(reader, MAX_CHUNK_LINE_BYTES, idle_timeout).await?;
        let raw_token = size_line[..size_line.len() - 2]
            .split(|&b| b == b';')
            .next()
            .unwrap_or(b"");
        let token_str = std::str::from_utf8(raw_token)
            .map_err(|_| BodyPipeError::Framing("invalid_chunk_size"))?
            .trim();
        if token_str.is_empty() || !token_str.bytes().all(|b| b.is_ascii_hexdigit()) {
            return Err(BodyPipeError::Framing("invalid_chunk_size"));
        }
        let chunk_size = u64::from_str_radix(token_str, 16)
            .map_err(|_| BodyPipeError::Framing("invalid_chunk_size"))?;

        tokio::time::timeout(idle_timeout, writer.write_all(&size_line))
            .await
            .map_err(|_| BodyPipeError::Timeout)?
            .map_err(|_| BodyPipeError::Io)?;

        if chunk_size == 0 {
            let mut trailer_lines = 0usize;
            let mut trailer_bytes = 0usize;
            loop {
                let trailer = read_line_crlf(reader, MAX_CHUNK_LINE_BYTES, idle_timeout).await?;
                if trailer == b"\r\n" {
                    tokio::time::timeout(idle_timeout, writer.write_all(&trailer))
                        .await
                        .map_err(|_| BodyPipeError::Timeout)?
                        .map_err(|_| BodyPipeError::Io)?;
                    tokio::time::timeout(idle_timeout, writer.flush())
                        .await
                        .map_err(|_| BodyPipeError::Timeout)?
                        .map_err(|_| BodyPipeError::Io)?;
                    return Ok(());
                }
                trailer_lines += 1;
                trailer_bytes = trailer_bytes.saturating_add(trailer.len());
                if trailer_lines > MAX_CHUNK_TRAILER_LINES
                    || trailer_bytes > MAX_CHUNK_TRAILER_BYTES
                {
                    return Err(BodyPipeError::Framing("chunk_trailers_too_large"));
                }
                tokio::time::timeout(idle_timeout, writer.write_all(&trailer))
                    .await
                    .map_err(|_| BodyPipeError::Timeout)?
                    .map_err(|_| BodyPipeError::Io)?;
            }
        }

        pipe_fixed_length(reader, writer, chunk_size, idle_timeout).await?;
        let mut crlf = [0u8; 2];
        tokio::time::timeout(idle_timeout, reader.read_exact(&mut crlf))
            .await
            .map_err(|_| BodyPipeError::Timeout)?
            .map_err(|_| BodyPipeError::Framing("missing_chunk_crlf"))?;
        if &crlf != b"\r\n" {
            return Err(BodyPipeError::Framing("malformed_chunk_crlf"));
        }
        tokio::time::timeout(idle_timeout, writer.write_all(&crlf))
            .await
            .map_err(|_| BodyPipeError::Timeout)?
            .map_err(|_| BodyPipeError::Io)?;
    }
}

async fn pipe_until_eof<R: AsyncRead + Unpin, W: AsyncWrite + Unpin>(
    reader: &mut R,
    writer: &mut W,
    idle_timeout: Duration,
) -> std::result::Result<(), BodyPipeError> {
    let mut buf = vec![0u8; CHUNK_BUF_SIZE];
    loop {
        let n = tokio::time::timeout(idle_timeout, reader.read(&mut buf))
            .await
            .map_err(|_| BodyPipeError::Timeout)?
            .map_err(|_| BodyPipeError::Io)?;
        if n == 0 {
            let _ = writer.flush().await;
            return Ok(());
        }
        tokio::time::timeout(idle_timeout, writer.write_all(&buf[..n]))
            .await
            .map_err(|_| BodyPipeError::Timeout)?
            .map_err(|_| BodyPipeError::Io)?;
    }
}

async fn dial_pinned(
    targets: &[SocketAddr],
    connect_timeout: Duration,
) -> std::result::Result<TcpStream, DialError> {
    let fut = async {
        for &addr in targets {
            if let Ok(stream) = TcpStream::connect(addr).await {
                return Ok(stream);
            }
        }
        Err(DialError::Io)
    };

    tokio::time::timeout(connect_timeout, fut)
        .await
        .map_err(|_| DialError::Timeout)?
}

enum DialError {
    Timeout,
    Io,
}

async fn relay_tunnel<CR, CW, UR, UW>(
    mut client_reader: CR,
    mut client_writer: CW,
    mut upstream_reader: UR,
    mut upstream_writer: UW,
    idle_timeout: Duration,
) where
    CR: AsyncRead + Unpin + Send,
    CW: AsyncWrite + Unpin + Send,
    UR: AsyncRead + Unpin + Send,
    UW: AsyncWrite + Unpin + Send,
{
    let origin = Instant::now();
    let last_activity_ms = Arc::new(AtomicU64::new(0));
    let timeout_ms = idle_timeout.as_millis().min(u64::MAX as u128) as u64;

    let act1 = Arc::clone(&last_activity_ms);
    let act2 = Arc::clone(&last_activity_ms);

    let c2u = async move {
        let mut buf = vec![0u8; CHUNK_BUF_SIZE];
        loop {
            let now_ms = origin.elapsed().as_millis().min(u64::MAX as u128) as u64;
            let last = act1.load(Ordering::Relaxed);
            if now_ms.saturating_sub(last) >= timeout_ms {
                return Err(());
            }
            let wait = Duration::from_millis(
                timeout_ms
                    .saturating_sub(now_ms.saturating_sub(last))
                    .max(1),
            );
            match tokio::time::timeout(wait, client_reader.read(&mut buf)).await {
                Ok(Ok(0)) => {
                    let _ = upstream_writer.shutdown().await;
                    return Ok(());
                }
                Ok(Ok(n)) => {
                    let t = origin.elapsed().as_millis().min(u64::MAX as u128) as u64;
                    act1.store(t, Ordering::Relaxed);
                    if upstream_writer.write_all(&buf[..n]).await.is_err() {
                        return Err(());
                    }
                }
                Ok(Err(_)) => return Err(()),
                Err(_) => {
                    let cur = origin.elapsed().as_millis().min(u64::MAX as u128) as u64;
                    if cur.saturating_sub(act1.load(Ordering::Relaxed)) >= timeout_ms {
                        return Err(());
                    }
                }
            }
        }
    };

    let u2c = async move {
        let mut buf = vec![0u8; CHUNK_BUF_SIZE];
        loop {
            let now_ms = origin.elapsed().as_millis().min(u64::MAX as u128) as u64;
            let last = act2.load(Ordering::Relaxed);
            if now_ms.saturating_sub(last) >= timeout_ms {
                return Err(());
            }
            let wait = Duration::from_millis(
                timeout_ms
                    .saturating_sub(now_ms.saturating_sub(last))
                    .max(1),
            );
            match tokio::time::timeout(wait, upstream_reader.read(&mut buf)).await {
                Ok(Ok(0)) => {
                    let _ = client_writer.shutdown().await;
                    return Ok(());
                }
                Ok(Ok(n)) => {
                    let t = origin.elapsed().as_millis().min(u64::MAX as u128) as u64;
                    act2.store(t, Ordering::Relaxed);
                    if client_writer.write_all(&buf[..n]).await.is_err() {
                        return Err(());
                    }
                }
                Ok(Err(_)) => return Err(()),
                Err(_) => {
                    let cur = origin.elapsed().as_millis().min(u64::MAX as u128) as u64;
                    if cur.saturating_sub(act2.load(Ordering::Relaxed)) >= timeout_ms {
                        return Err(());
                    }
                }
            }
        }
    };

    let _ = tokio::try_join!(c2u, u2c);
}

async fn handle_client_connection(
    stream: TcpStream,
    policy: Arc<EgressPolicy>,
    policy_resolver: Option<PolicyResolver>,
) {
    let (read_half, mut client_writer) = stream.into_split();
    let mut client_reader = BufReader::new(read_half);

    let raw_head = match read_header_block(
        &mut client_reader,
        policy.max_header_bytes,
        policy.idle_timeout,
    )
    .await
    {
        Ok(Some(bytes)) => bytes,
        Ok(None) | Err(HeaderReadError::Timeout) | Err(HeaderReadError::Io) => return,
        Err(HeaderReadError::BadRequest(reason)) => {
            tracing::debug!(reason, "egress.bad_request");
            send_error(&mut client_writer, "400 Bad Request", BODY_BAD_REQUEST).await;
            return;
        }
    };

    let req = match parse_request_head(&raw_head) {
        Ok(parsed) => parsed,
        Err(EgressError::BadRequest(reason)) => {
            tracing::debug!(reason, "egress.bad_request");
            send_error(&mut client_writer, "400 Bad Request", BODY_BAD_REQUEST).await;
            return;
        }
        Err(_) => {
            send_error(&mut client_writer, "400 Bad Request", BODY_BAD_REQUEST).await;
            return;
        }
    };

    let effective_policy =
        match resolve_effective_policy(&policy, &req.headers, policy_resolver.as_ref()) {
            Ok(p) => p,
            Err(EgressError::Blocked {
                reason: "proxy_auth_required",
                ..
            }) => {
                tracing::warn!(
                    reason = "proxy_auth_required",
                    "egress.policy_auth_required"
                );
                send_proxy_auth_required(&mut client_writer).await;
                return;
            }
            Err(EgressError::Blocked { reason, .. }) => {
                tracing::warn!(reason, "egress.policy_blocked");
                send_error(&mut client_writer, "403 Forbidden", BODY_FORBIDDEN).await;
                return;
            }
            Err(_) => {
                send_error(&mut client_writer, "400 Bad Request", BODY_BAD_REQUEST).await;
                return;
            }
        };

    if req.method == "CONNECT" {
        handle_connect(&req, &effective_policy, client_reader, &mut client_writer).await;
    } else {
        handle_http(
            &req,
            &effective_policy,
            &mut client_reader,
            &mut client_writer,
        )
        .await;
    }
}

async fn handle_connect<R, W>(
    req: &ParsedRequestHead,
    policy: &EgressPolicy,
    client_reader: R,
    client_writer: &mut W,
) where
    R: AsyncRead + Unpin + Send,
    W: AsyncWrite + Unpin + Send,
{
    let (host, port) = match parse_connect_authority(&req.target) {
        Ok(hp) => hp,
        Err(_) => {
            send_error(client_writer, "400 Bad Request", BODY_BAD_REQUEST).await;
            return;
        }
    };

    let targets = match resolve_and_validate(&host, port, policy).await {
        Ok(t) => t,
        Err(EgressError::Blocked { reason, host, port }) => {
            tracing::warn!(host, port, reason, "egress.blocked");
            send_error(client_writer, "403 Forbidden", BODY_FORBIDDEN).await;
            return;
        }
        Err(EgressError::ResolutionFailed { reason, host, port }) => {
            tracing::warn!(host, port, reason, "egress.resolution_failed");
            send_error(client_writer, "502 Bad Gateway", BODY_BAD_GATEWAY).await;
            return;
        }
        Err(_) => {
            send_error(client_writer, "400 Bad Request", BODY_BAD_REQUEST).await;
            return;
        }
    };

    let upstream = match dial_pinned(&targets, policy.connect_timeout).await {
        Ok(stream) => stream,
        Err(DialError::Timeout) => {
            tracing::warn!(host, port, "egress.upstream_timeout");
            send_error(client_writer, "504 Gateway Timeout", BODY_GATEWAY_TIMEOUT).await;
            return;
        }
        Err(DialError::Io) => {
            tracing::warn!(host, port, "egress.upstream_error");
            send_error(client_writer, "502 Bad Gateway", BODY_BAD_GATEWAY).await;
            return;
        }
    };

    if client_writer
        .write_all(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        .await
        .is_err()
        || client_writer.flush().await.is_err()
    {
        return;
    }

    let (upstream_reader, upstream_writer) = upstream.into_split();
    relay_tunnel(
        client_reader,
        client_writer,
        upstream_reader,
        upstream_writer,
        policy.idle_timeout,
    )
    .await;
}

async fn handle_http<R, W>(
    req: &ParsedRequestHead,
    policy: &EgressPolicy,
    client_reader: &mut R,
    client_writer: &mut W,
) where
    R: AsyncBufReadExt + Unpin + Send,
    W: AsyncWrite + Unpin + Send,
{
    let (host, port, origin_target) = match parse_http_target(&req.target) {
        Ok(v) => v,
        Err(_) => {
            send_error(client_writer, "400 Bad Request", BODY_BAD_REQUEST).await;
            return;
        }
    };

    let targets = match resolve_and_validate(&host, port, policy).await {
        Ok(t) => t,
        Err(EgressError::Blocked { reason, host, port }) => {
            tracing::warn!(host, port, reason, "egress.blocked");
            send_error(client_writer, "403 Forbidden", BODY_FORBIDDEN).await;
            return;
        }
        Err(EgressError::ResolutionFailed { reason, host, port }) => {
            tracing::warn!(host, port, reason, "egress.resolution_failed");
            send_error(client_writer, "502 Bad Gateway", BODY_BAD_GATEWAY).await;
            return;
        }
        Err(_) => {
            send_error(client_writer, "400 Bad Request", BODY_BAD_REQUEST).await;
            return;
        }
    };

    let upstream = match dial_pinned(&targets, policy.connect_timeout).await {
        Ok(stream) => stream,
        Err(DialError::Timeout) => {
            tracing::warn!(host, port, "egress.upstream_timeout");
            send_error(client_writer, "504 Gateway Timeout", BODY_GATEWAY_TIMEOUT).await;
            return;
        }
        Err(DialError::Io) => {
            tracing::warn!(host, port, "egress.upstream_error");
            send_error(client_writer, "502 Bad Gateway", BODY_BAD_GATEWAY).await;
            return;
        }
    };

    let (up_read_half, mut upstream_writer) = upstream.into_split();
    let mut upstream_reader = BufReader::new(up_read_half);

    let outbound_headers = filter_hop_by_hop(&req.headers, true);
    let mut head_str = format!(
        "{} {} HTTP/1.1\r\nHost: {}\r\n",
        req.method,
        origin_target,
        format_host_header(&host, port)
    );
    for (name, value) in &outbound_headers {
        head_str.push_str(name);
        head_str.push_str(": ");
        head_str.push_str(value);
        head_str.push_str("\r\n");
    }
    head_str.push_str("Connection: close\r\n\r\n");

    if upstream_writer
        .write_all(head_str.as_bytes())
        .await
        .is_err()
        || upstream_writer.flush().await.is_err()
    {
        send_error(client_writer, "502 Bad Gateway", BODY_BAD_GATEWAY).await;
        return;
    }

    // Стриминг тела запроса клиента к апстриму.
    let body_res = if req.is_chunked {
        pipe_chunked_body(client_reader, &mut upstream_writer, policy.idle_timeout).await
    } else if let Some(len) = req.content_length.filter(|&l| l > 0) {
        pipe_fixed_length(
            client_reader,
            &mut upstream_writer,
            len,
            policy.idle_timeout,
        )
        .await
    } else {
        Ok(())
    };
    if let Err(err) = body_res {
        match err {
            BodyPipeError::Framing(reason) => {
                tracing::warn!(reason, "egress.body_framing_error");
                send_error(client_writer, "400 Bad Request", BODY_BAD_REQUEST).await;
            }
            BodyPipeError::Timeout => {
                send_error(client_writer, "504 Gateway Timeout", BODY_GATEWAY_TIMEOUT).await;
            }
            BodyPipeError::Io => {
                send_error(client_writer, "502 Bad Gateway", BODY_BAD_GATEWAY).await;
            }
        }
        return;
    }

    // Чтение заголовков ответа апстрима (пропуская до 5 промежуточных 1xx ответов).
    let mut info_count = 0usize;
    let (status_line, status_code, resp_headers) = loop {
        let raw_resp = match read_header_block(
            &mut upstream_reader,
            policy.max_header_bytes,
            policy.idle_timeout,
        )
        .await
        {
            Ok(Some(bytes)) => bytes,
            Ok(None) | Err(HeaderReadError::BadRequest(_)) | Err(HeaderReadError::Io) => {
                send_error(client_writer, "502 Bad Gateway", BODY_BAD_GATEWAY).await;
                return;
            }
            Err(HeaderReadError::Timeout) => {
                send_error(client_writer, "504 Gateway Timeout", BODY_GATEWAY_TIMEOUT).await;
                return;
            }
        };

        let Ok((sline, code, hdrs)) = parse_response_head(&raw_resp) else {
            send_error(client_writer, "502 Bad Gateway", BODY_BAD_GATEWAY).await;
            return;
        };
        if (100..200).contains(&code) && code != 101 {
            info_count += 1;
            if info_count > MAX_INFO_RESPONSES {
                send_error(client_writer, "502 Bad Gateway", BODY_BAD_GATEWAY).await;
                return;
            }
            if client_writer.write_all(&raw_resp).await.is_err()
                || client_writer.flush().await.is_err()
            {
                return;
            }
            continue;
        }
        break (sline, code, hdrs);
    };

    let filtered_resp_headers = filter_hop_by_hop(&resp_headers, false);
    let mut resp_head = format!("{status_line}\r\n");
    for (name, value) in &filtered_resp_headers {
        resp_head.push_str(name);
        resp_head.push_str(": ");
        resp_head.push_str(value);
        resp_head.push_str("\r\n");
    }
    resp_head.push_str("Connection: close\r\n\r\n");

    if client_writer.write_all(resp_head.as_bytes()).await.is_err()
        || client_writer.flush().await.is_err()
    {
        return;
    }

    if req.method == "HEAD" || matches!(status_code, 204 | 304) {
        return;
    }

    let Ok((resp_len, resp_chunked)) = extract_body_framing(&resp_headers) else {
        return;
    };

    let _ = if resp_chunked {
        pipe_chunked_body(&mut upstream_reader, client_writer, policy.idle_timeout).await
    } else if let Some(len) = resp_len {
        if len > 0 {
            pipe_fixed_length(
                &mut upstream_reader,
                client_writer,
                len,
                policy.idle_timeout,
            )
            .await
        } else {
            Ok(())
        }
    } else {
        pipe_until_eof(&mut upstream_reader, client_writer, policy.idle_timeout).await
    };
}

/// Запущенный TCP-listener `Berry Egress Proxy` (удобен для получения фактического адреса при `port = 0`).
pub struct BoundEgressProxy {
    listener: TcpListener,
    local_addr: SocketAddr,
    policy: Arc<EgressPolicy>,
    policy_resolver: Option<PolicyResolver>,
}

impl BoundEgressProxy {
    /// Возвращает фактический локальный адрес (`host:port`).
    pub fn local_addr(&self) -> SocketAddr {
        self.local_addr
    }

    /// Возвращает URL вида `http://host:port`.
    pub fn proxy_url(&self) -> String {
        match self.local_addr {
            SocketAddr::V4(v4) => format!("http://{}:{}", v4.ip(), v4.port()),
            SocketAddr::V6(v6) => format!("http://[{}]:{}", v6.ip(), v6.port()),
        }
    }

    /// Подключает кастомный резолвер per-request политики доменов.
    pub fn with_policy_resolver(mut self, resolver: PolicyResolver) -> Self {
        self.policy_resolver = Some(resolver);
        self
    }

    /// Обслуживает входящие соединения (с ограничением `max_connections` через `Semaphore`) до `shutdown`.
    pub async fn serve(self, shutdown: CancellationToken) -> Result<()> {
        let mut tasks = JoinSet::new();
        let max_conns = self.policy.max_connections.max(1);
        let semaphore = Arc::new(Semaphore::new(max_conns));
        tracing::info!(
            addr = %self.local_addr,
            allowed_domains_count = self.policy.allowed_domains.len(),
            allow_ports = ?self.policy.allow_ports,
            max_connections = max_conns,
            "egress.proxy_started"
        );

        loop {
            let permit = tokio::select! {
                _ = shutdown.cancelled() => {
                    break;
                }
                Some(_) = tasks.join_next(), if !tasks.is_empty() => {
                    continue;
                }
                res = Arc::clone(&semaphore).acquire_owned() => {
                    match res {
                        Ok(p) => p,
                        Err(_) => break,
                    }
                }
            };

            tokio::select! {
                _ = shutdown.cancelled() => {
                    drop(permit);
                    break;
                }
                Some(_) = tasks.join_next(), if !tasks.is_empty() => {
                    drop(permit);
                }
                accept_res = self.listener.accept() => {
                    match accept_res {
                        Ok((stream, _peer)) => {
                            let policy = Arc::clone(&self.policy);
                            let resolver = self.policy_resolver.clone();
                            tasks.spawn(async move {
                                let _permit = permit;
                                handle_client_connection(stream, policy, resolver).await;
                            });
                        }
                        Err(err) => {
                            drop(permit);
                            tracing::warn!(error = %err, "egress.accept_error");
                        }
                    }
                }
            }
        }

        tasks.abort_all();
        while tasks.join_next().await.is_some() {}
        tracing::info!("egress.proxy_stopped");
        Ok(())
    }
}

/// Привязывает TCP-сокет `Berry Egress Proxy` к `bind_host:port`.
pub async fn bind_egress_proxy(config: EgressProxyConfig) -> Result<BoundEgressProxy> {
    let bind_addr = format!("{}:{}", config.bind_host, config.port);
    let listener = TcpListener::bind(&bind_addr).await.map_err(|err| {
        AppError::internal(format!(
            "Не удалось открыть сокет Berry Egress Proxy на {bind_addr}: {err}"
        ))
    })?;
    let local_addr = listener.local_addr().map_err(|err| {
        AppError::internal(format!("Не удалось определить адрес egress-прокси: {err}"))
    })?;
    Ok(BoundEgressProxy {
        listener,
        local_addr,
        policy: Arc::new(config.policy),
        policy_resolver: None,
    })
}

/// Запускает `Berry Egress Proxy` и обслуживает соединения до сигнала `shutdown`.
pub async fn serve_egress_proxy(
    config: EgressProxyConfig,
    shutdown: CancellationToken,
) -> Result<()> {
    let bound = bind_egress_proxy(config).await?;
    bound.serve(shutdown).await
}

#[cfg(test)]
mod tests {
    use std::sync::atomic::AtomicBool;

    use super::*;

    #[test]
    fn is_public_ip_blocks_all_non_public_and_metadata_ranges() {
        let public = [
            "1.1.1.1",
            "8.8.8.8",
            "93.184.216.34",
            "2606:4700:4700::1111",
            "::ffff:8.8.8.8",
        ];
        for raw in public {
            let ip: IpAddr = raw.parse().unwrap();
            assert!(is_public_ip(ip), "expected {raw} to be public");
        }

        let blocked = [
            "0.0.0.0",
            "10.0.0.1",
            "100.64.0.1",
            "100.100.100.200",
            "127.0.0.1",
            "169.254.169.254",
            "172.16.0.1",
            "192.168.1.1",
            "192.0.2.1",
            "192.88.99.1",
            "198.18.0.1",
            "198.51.100.1",
            "203.0.113.1",
            "224.0.0.1",
            "240.0.0.1",
            "255.255.255.255",
            "::",
            "::1",
            "::ffff:127.0.0.1",
            "::ffff:169.254.169.254",
            "::ffff:100.100.100.200",
            "::ffff:10.0.0.1",
            "fc00::1",
            "fd00:ec2::254",
            "fe80::1",
            "fec0::1",
            "64:ff9b::1.1.1.1",
            "64:ff9b:1::1",
            "2001::1",
            "2001:db8::1",
            "2002::1",
            "ff02::1",
        ];
        for raw in blocked {
            let ip: IpAddr = raw.parse().unwrap();
            assert!(!is_public_ip(ip), "expected {raw} to be blocked");
        }
    }

    #[test]
    fn domain_allowlist_matching_rules() {
        let empty: Vec<String> = vec![];
        assert!(is_domain_allowed("anything.example", &empty));

        let domains = vec![
            "exact.com".to_string(),
            "*.sub.org".to_string(),
            ".both.net".to_string(),
        ];
        assert!(is_domain_allowed("EXACT.COM.", &domains));
        assert!(!is_domain_allowed("a.exact.com", &domains));

        assert!(is_domain_allowed("api.sub.org", &domains));
        assert!(is_domain_allowed("a.b.sub.org", &domains));
        assert!(!is_domain_allowed("sub.org", &domains));

        assert!(is_domain_allowed("both.net", &domains));
        assert!(is_domain_allowed("x.both.net", &domains));
        assert!(!is_domain_allowed("notboth.net", &domains));
    }

    #[tokio::test]
    async fn allowlist_checked_before_dns_and_dual_homed_rejected() {
        let dns_called = Arc::new(AtomicBool::new(false));
        let policy = EgressPolicy {
            allowed_domains: vec!["allowed.example".to_string()],
            allow_ports: vec![443],
            ..Default::default()
        };

        let flag = Arc::clone(&dns_called);
        let res = resolve_and_validate_with("evil.example", 443, &policy, move |_, _| async move {
            flag.store(true, Ordering::SeqCst);
            Ok(vec!["1.1.1.1".parse().unwrap()])
        })
        .await;
        assert!(matches!(
            res,
            Err(EgressError::Blocked {
                reason: "domain_not_allowed",
                ..
            })
        ));
        assert!(
            !dns_called.load(Ordering::SeqCst),
            "DNS must NOT be called for blocked domain"
        );

        // Dual-homed (1 public + 1 private) must reject entire request.
        let dual = resolve_and_validate_with("allowed.example", 443, &policy, |_, _| async {
            Ok(vec![
                "1.1.1.1".parse().unwrap(),
                "169.254.169.254".parse().unwrap(),
            ])
        })
        .await;
        assert!(matches!(
            dual,
            Err(EgressError::Blocked {
                reason: "non_public_ip",
                ..
            })
        ));

        // localhost blocked even if allowlist is empty.
        let open_policy = EgressPolicy::default();
        let loc = resolve_and_validate_with("sub.localhost", 443, &open_policy, |_, _| async {
            Ok(vec!["1.1.1.1".parse().unwrap()])
        })
        .await;
        assert!(matches!(
            loc,
            Err(EgressError::Blocked {
                reason: "non_public_ip",
                ..
            })
        ));
    }

    #[test]
    fn smuggling_and_hop_by_hop_sanitization() {
        // Dual Content-Length + Transfer-Encoding -> 400
        let dual = b"POST http://example.com/ HTTP/1.1\r\nHost: example.com\r\nContent-Length: 5\r\nTransfer-Encoding: chunked\r\n\r\n";
        assert!(matches!(
            parse_request_head(dual),
            Err(EgressError::BadRequest("conflicting_body_framing"))
        ));

        // Conflicting Content-Length -> 400
        let conflict_cl =
            b"POST http://example.com/ HTTP/1.1\r\nContent-Length: 5\r\nContent-Length: 10\r\n\r\n";
        assert!(matches!(
            parse_request_head(conflict_cl),
            Err(EgressError::BadRequest("conflicting_content_length"))
        ));

        // Non-chunked Transfer-Encoding -> 400
        let bad_te =
            b"POST http://example.com/ HTTP/1.1\r\nTransfer-Encoding: gzip, chunked\r\n\r\n";
        assert!(matches!(
            parse_request_head(bad_te),
            Err(EgressError::BadRequest("unsupported_transfer_encoding"))
        ));

        // Hop-by-hop headers stripped, including Connection-nominated headers, keeping Content-Length!
        let headers = vec![
            ("Host".to_string(), "example.com".to_string()),
            (
                "Proxy-Authorization".to_string(),
                "Basic secret".to_string(),
            ),
            (
                "Connection".to_string(),
                "keep-alive, X-Custom-Hop, Content-Length".to_string(),
            ),
            ("X-Custom-Hop".to_string(), "drop-me".to_string()),
            ("Content-Length".to_string(), "42".to_string()),
            ("X-Keep".to_string(), "ok".to_string()),
        ];
        let filtered = filter_hop_by_hop(&headers, true);
        let names: Vec<&str> = filtered.iter().map(|(k, _)| k.as_str()).collect();
        assert_eq!(names, vec!["Content-Length", "X-Keep"]);
    }

    #[test]
    fn config_from_env_parses_values() {
        let mut env = HashMap::new();
        env.insert("BERRY_EGRESS_PROXY_BIND_HOST".into(), "127.0.0.1".into());
        env.insert("BERRY_EGRESS_PROXY_PORT".into(), "8128".into());
        env.insert(
            "BERRY_EGRESS_PROXY_ALLOWED_DOMAINS".into(),
            "github.com, *.npmjs.org, github.com".into(),
        );
        env.insert("BERRY_EGRESS_PROXY_ALLOW_PORTS".into(), "443, 8443".into());

        let cfg = EgressProxyConfig::from_env_map(&env).unwrap();
        assert_eq!(cfg.bind_host, "127.0.0.1");
        assert_eq!(cfg.port, 8128);
        assert_eq!(
            cfg.policy.allowed_domains,
            vec!["github.com", "*.npmjs.org"]
        );
        assert_eq!(cfg.policy.allow_ports, vec![443, 8443]);
    }

    #[tokio::test]
    async fn live_loopback_proxy_http_forward_connect_tunnel_and_ssrf_block() {
        // 1. Запускаем локальный echo-апстрим (HTTP и raw TCP tunnel).
        let upstream_listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let upstream_addr = upstream_listener.local_addr().unwrap();

        let upstream_task = tokio::spawn(async move {
            // Запрос 1: HTTP forward
            let (mut s1, _) = upstream_listener.accept().await.unwrap();
            let mut buf = vec![0u8; 4096];
            let n = s1.read(&mut buf).await.unwrap();
            let req_text = String::from_utf8_lossy(&buf[..n]).to_string();
            // Проверяем, что Proxy-Authorization удалён!
            assert!(!req_text.contains("Proxy-Authorization"));
            assert!(req_text.contains("GET /hello?x=1 HTTP/1.1"));
            let resp = b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\nX-Upstream: yes\r\n\r\nworld";
            s1.write_all(resp).await.unwrap();
            s1.shutdown().await.unwrap();

            // Запрос 2: CONNECT tunnel echo
            let (mut s2, _) = upstream_listener.accept().await.unwrap();
            let mut tbuf = [0u8; 64];
            let tn = s2.read(&mut tbuf).await.unwrap();
            assert_eq!(&tbuf[..tn], b"ping-tunnel");
            s2.write_all(b"pong-tunnel").await.unwrap();
            s2.shutdown().await.unwrap();
        });

        // 2. Запускаем прокси с allow_private_for_tests=true на порту upstream.
        let cfg = EgressProxyConfig {
            bind_host: "127.0.0.1".to_string(),
            port: 0,
            policy: EgressPolicy {
                allowed_domains: vec![],
                allow_ports: vec![upstream_addr.port()],
                connect_timeout: Duration::from_secs(5),
                idle_timeout: Duration::from_secs(5),
                max_header_bytes: 16_384,
                allow_private_for_tests: true,
                ..EgressPolicy::default()
            },
        };
        let bound = bind_egress_proxy(cfg).await.unwrap();
        let proxy_addr = bound.local_addr();
        let shutdown = CancellationToken::new();
        let shutdown_clone = shutdown.clone();
        let proxy_task = tokio::spawn(async move {
            let _ = bound.serve(shutdown_clone).await;
        });

        // Тест A: HTTP forward через прокси.
        let mut c1 = TcpStream::connect(proxy_addr).await.unwrap();
        let http_req = format!(
            "GET http://127.0.0.1:{}/hello?x=1 HTTP/1.1\r\nHost: 127.0.0.1:{}\r\nProxy-Authorization: Basic dXNlcjpwYXNz\r\n\r\n",
            upstream_addr.port(),
            upstream_addr.port()
        );
        c1.write_all(http_req.as_bytes()).await.unwrap();
        let mut resp1 = Vec::new();
        c1.read_to_end(&mut resp1).await.unwrap();
        let resp1_str = String::from_utf8_lossy(&resp1);
        assert!(resp1_str.starts_with("HTTP/1.1 200 OK\r\n"));
        assert!(resp1_str.ends_with("\r\n\r\nworld"));

        // Тест B: CONNECT туннель через прокси.
        let mut c2 = TcpStream::connect(proxy_addr).await.unwrap();
        let connect_req = format!(
            "CONNECT 127.0.0.1:{} HTTP/1.1\r\nHost: 127.0.0.1:{}\r\n\r\n",
            upstream_addr.port(),
            upstream_addr.port()
        );
        c2.write_all(connect_req.as_bytes()).await.unwrap();
        let mut cr2 = BufReader::new(c2);
        let established = read_header_block(&mut cr2, 4096, Duration::from_secs(5))
            .await
            .ok()
            .flatten()
            .unwrap();
        assert!(
            String::from_utf8_lossy(&established)
                .starts_with("HTTP/1.1 200 Connection Established")
        );
        let inner = cr2.get_mut();
        inner.write_all(b"ping-tunnel").await.unwrap();
        inner.shutdown().await.unwrap();
        let mut tunnel_out = Vec::new();
        cr2.read_to_end(&mut tunnel_out).await.unwrap();
        assert_eq!(tunnel_out, b"pong-tunnel");

        // Тест C: запрещённый порт -> 403 Forbidden.
        let mut c3 = TcpStream::connect(proxy_addr).await.unwrap();
        c3.write_all(b"CONNECT 127.0.0.1:22 HTTP/1.1\r\nHost: 127.0.0.1:22\r\n\r\n")
            .await
            .unwrap();
        let mut resp3 = Vec::new();
        c3.read_to_end(&mut resp3).await.unwrap();
        assert!(String::from_utf8_lossy(&resp3).starts_with("HTTP/1.1 403 Forbidden"));

        // Тест D: request smuggling -> 400 Bad Request.
        let mut c4 = TcpStream::connect(proxy_addr).await.unwrap();
        c4.write_all(b"POST http://127.0.0.1:80/ HTTP/1.1\r\nContent-Length: 4\r\nTransfer-Encoding: chunked\r\n\r\n")
            .await
            .unwrap();
        let mut resp4 = Vec::new();
        c4.read_to_end(&mut resp4).await.unwrap();
        assert!(String::from_utf8_lossy(&resp4).starts_with("HTTP/1.1 400 Bad Request"));

        shutdown.cancel();
        let _ = proxy_task.await;
        let _ = upstream_task.await;
    }

    #[tokio::test]
    async fn chunked_body_rejects_leading_plus_and_oversized_trailers() {
        // Ведущий '+' в размере чанка должен отклоняться (защита от chunk smuggling).
        let plus_body = b"+5\r\nhello\r\n0\r\n\r\n";
        let mut reader = BufReader::new(&plus_body[..]);
        let mut out = Vec::new();
        let res = pipe_chunked_body(&mut reader, &mut out, Duration::from_secs(2)).await;
        assert!(matches!(
            res,
            Err(BodyPipeError::Framing("invalid_chunk_size"))
        ));

        // > 64 строк trailer должны отклоняться.
        let mut many_trailers = Vec::from(&b"0\r\n"[..]);
        for i in 0..=MAX_CHUNK_TRAILER_LINES {
            many_trailers.extend_from_slice(format!("X-T{i}: v\r\n").as_bytes());
        }
        many_trailers.extend_from_slice(b"\r\n");
        let mut reader2 = BufReader::new(&many_trailers[..]);
        let mut out2 = Vec::new();
        let res2 = pipe_chunked_body(&mut reader2, &mut out2, Duration::from_secs(2)).await;
        assert!(matches!(
            res2,
            Err(BodyPipeError::Framing("chunk_trailers_too_large"))
        ));

        // > 16 KiB суммарного размера trailer должны отклоняться.
        let mut huge_trailers = Vec::from(&b"0\r\n"[..]);
        let line_val = "a".repeat(2000);
        for i in 0..10 {
            huge_trailers.extend_from_slice(format!("X-Big-{i}: {line_val}\r\n").as_bytes());
        }
        huge_trailers.extend_from_slice(b"\r\n");
        let mut reader3 = BufReader::new(&huge_trailers[..]);
        let mut out3 = Vec::new();
        let res3 = pipe_chunked_body(&mut reader3, &mut out3, Duration::from_secs(2)).await;
        assert!(matches!(
            res3,
            Err(BodyPipeError::Framing("chunk_trailers_too_large"))
        ));
    }

    #[tokio::test]
    async fn per_request_proxy_authorization_narrows_never_widens_and_verifies_hmac() {
        let secret = "super-hmac-secret-for-egress";
        let global = EgressPolicy {
            allowed_domains: vec![".github.com".to_string()],
            allow_ports: vec![443],
            policy_hmac_secret: Some(secret.to_string()),
            ..EgressPolicy::default()
        };

        // Запрашиваем [api.github.com, evil.com] — прокси должен разрешить api.github.com,
        // заблокировать gist.github.com (сужение) и заблокировать evil.com (нельзя расширить global!).
        let (user, pass) = encode_policy_proxy_credential(
            &["api.github.com".to_string(), "evil.com".to_string()],
            Some(secret),
        )
        .unwrap();
        let auth_b64 = B64_STANDARD.encode(format!("{user}:{pass}"));
        let headers = vec![(
            "Proxy-Authorization".to_string(),
            format!("Basic {auth_b64}"),
        )];

        let eff = resolve_effective_policy(&global, &headers, None).unwrap();
        assert_eq!(
            eff.request_allowed_domains,
            vec!["api.github.com", "evil.com"]
        );

        // api.github.com разрешён пересечением.
        let ok = resolve_and_validate_with("api.github.com", 443, &eff, |_, _| async {
            Ok(vec!["1.1.1.1".parse().unwrap()])
        })
        .await;
        assert!(ok.is_ok());

        // gist.github.com разрешён глобально, но отсечён per-request сужением!
        let narrowed = resolve_and_validate_with("gist.github.com", 443, &eff, |_, _| async {
            Ok(vec!["1.1.1.1".parse().unwrap()])
        })
        .await;
        assert!(matches!(
            narrowed,
            Err(EgressError::Blocked {
                reason: "domain_not_allowed",
                ..
            })
        ));

        // evil.com указан в per-request, но ЗАПРЕЩЁН глобально — расширить политику невозможно!
        let widened = resolve_and_validate_with("evil.com", 443, &eff, |_, _| async {
            Ok(vec!["1.1.1.1".parse().unwrap()])
        })
        .await;
        assert!(matches!(
            widened,
            Err(EgressError::Blocked {
                reason: "domain_not_allowed",
                ..
            })
        ));

        // Поддельная HMAC-подпись отклоняется с invalid_policy_signature.
        let bad_b64 = B64_STANDARD.encode(format!("{user}:{}", "00".repeat(32)));
        let bad_headers = vec![(
            "Proxy-Authorization".to_string(),
            format!("Basic {bad_b64}"),
        )];
        let bad_res = resolve_effective_policy(&global, &bad_headers, None);
        assert!(matches!(
            bad_res,
            Err(EgressError::Blocked {
                reason: "invalid_policy_signature",
                ..
            })
        ));

        // build_policy_proxy_url корректно встраивает user:pass в URL.
        let built = build_policy_proxy_url(
            "http://egress:3128",
            &["pypi.org".to_string()],
            Some(secret),
        )
        .unwrap();
        let parsed = Url::parse(&built).unwrap();
        assert!(parsed.username().starts_with(POLICY_USER_PREFIX));
        assert!(parsed.password().is_some_and(|p| p.len() == 64));
    }

    #[tokio::test]
    async fn live_proxy_enforces_hmac_policy_and_connection_semaphore() {
        let secret = "proxy-test-hmac-secret";
        let cfg = EgressProxyConfig {
            bind_host: "127.0.0.1".to_string(),
            port: 0,
            policy: EgressPolicy {
                allowed_domains: vec![],
                request_allowed_domains: vec![],
                allow_ports: vec![443],
                connect_timeout: Duration::from_secs(2),
                idle_timeout: Duration::from_secs(2),
                max_header_bytes: 8_192,
                max_connections: 2,
                policy_hmac_secret: Some(secret.to_string()),
                require_policy_auth: false,
                allow_private_for_tests: false,
            },
        };
        let bound = bind_egress_proxy(cfg).await.unwrap();
        let proxy_addr = bound.local_addr();
        let shutdown = CancellationToken::new();
        let shutdown_clone = shutdown.clone();
        let proxy_task = tokio::spawn(async move {
            let _ = bound.serve(shutdown_clone).await;
        });

        // Невалидная подпись -> 403 Forbidden.
        let (user, _pass) =
            encode_policy_proxy_credential(&["example.com".to_string()], Some(secret)).unwrap();
        let forged = B64_STANDARD.encode(format!("{user}:{}", "ff".repeat(32)));
        let mut c_bad = TcpStream::connect(proxy_addr).await.unwrap();
        c_bad
            .write_all(
                format!(
                    "CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\nProxy-Authorization: Basic {forged}\r\n\r\n"
                )
                .as_bytes(),
            )
            .await
            .unwrap();
        let mut resp_bad = Vec::new();
        c_bad.read_to_end(&mut resp_bad).await.unwrap();
        assert!(String::from_utf8_lossy(&resp_bad).starts_with("HTTP/1.1 403 Forbidden"));

        // Валидная подпись с allowlist=[allowed.example], но запрос к other.example -> 403 Forbidden.
        let (u2, p2) =
            encode_policy_proxy_credential(&["allowed.example".to_string()], Some(secret)).unwrap();
        let valid_auth = B64_STANDARD.encode(format!("{u2}:{p2}"));
        let mut c_denied = TcpStream::connect(proxy_addr).await.unwrap();
        c_denied
            .write_all(
                format!(
                    "CONNECT other.example:443 HTTP/1.1\r\nHost: other.example:443\r\nProxy-Authorization: Basic {valid_auth}\r\n\r\n"
                )
                .as_bytes(),
            )
            .await
            .unwrap();
        let mut resp_denied = Vec::new();
        c_denied.read_to_end(&mut resp_denied).await.unwrap();
        assert!(String::from_utf8_lossy(&resp_denied).starts_with("HTTP/1.1 403 Forbidden"));

        shutdown.cancel();
        let _ = proxy_task.await;
    }

    #[test]
    fn config_from_env_fail_closed_policy_auth_and_dedicated_secret() {
        // BERRY_MASTER_KEY никогда не подхватывается внутри egress-proxy.
        let mut env_master_only = HashMap::new();
        env_master_only.insert(
            "BERRY_MASTER_KEY".into(),
            "master-key-must-be-ignored".into(),
        );
        let cfg = EgressProxyConfig::from_env_map(&env_master_only).unwrap();
        assert!(cfg.policy.policy_hmac_secret.is_none());
        assert!(!cfg.policy.require_policy_auth);

        // В production без BERRY_EGRESS_PROXY_POLICY_SECRET (даже с BERRY_MASTER_KEY) — fail closed.
        let mut env_prod_missing = env_master_only.clone();
        env_prod_missing.insert("BERRY_ENVIRONMENT".into(), "production".into());
        assert!(EgressProxyConfig::from_env_map(&env_prod_missing).is_err());

        // При заданном секрете require_policy_auth по умолчанию true.
        let mut env_secret = HashMap::new();
        env_secret.insert(
            ENV_EGRESS_POLICY_SECRET.into(),
            "dedicated-egress-secret".into(),
        );
        let cfg_secret = EgressProxyConfig::from_env_map(&env_secret).unwrap();
        assert_eq!(
            cfg_secret.policy.policy_hmac_secret.as_deref(),
            Some("dedicated-egress-secret")
        );
        assert!(cfg_secret.policy.require_policy_auth);

        // Вне production require_policy_auth можно явно переключить в false.
        let mut env_dev_override = env_secret.clone();
        env_dev_override.insert(
            "BERRY_EGRESS_PROXY_REQUIRE_POLICY_AUTH".into(),
            "false".into(),
        );
        let cfg_dev = EgressProxyConfig::from_env_map(&env_dev_override).unwrap();
        assert!(!cfg_dev.policy.require_policy_auth);

        // В production отключать require_policy_auth запрещено.
        let mut env_prod_disable = env_dev_override;
        env_prod_disable.insert("BERRY_ENVIRONMENT".into(), "production".into());
        assert!(EgressProxyConfig::from_env_map(&env_prod_disable).is_err());

        // В production с выделенным секретом запускается с require_policy_auth = true.
        let mut env_prod_ok = env_secret;
        env_prod_ok.insert("BERRY_ENVIRONMENT".into(), "production".into());
        let cfg_prod = EgressProxyConfig::from_env_map(&env_prod_ok).unwrap();
        assert!(cfg_prod.policy.require_policy_auth);
    }

    #[test]
    fn resolve_egress_policy_secret_prefers_dedicated_and_blocks_master_fallback_in_prod() {
        let mut dev = Settings {
            environment: "development".to_string(),
            master_key: Some("dev-master-key".to_string()),
            sandbox_egress_proxy_policy_secret: Some("dedicated-secret".to_string()),
            ..Settings::default()
        };
        assert_eq!(
            resolve_egress_policy_secret(&dev).as_deref(),
            Some("dedicated-secret")
        );

        dev.sandbox_egress_proxy_policy_secret = None;
        if std::env::var(ENV_EGRESS_POLICY_SECRET).is_err()
            && std::env::var(ENV_SANDBOX_EGRESS_POLICY_SECRET_ALIAS).is_err()
        {
            assert_eq!(
                resolve_egress_policy_secret(&dev).as_deref(),
                Some("dev-master-key")
            );

            let prod = Settings {
                environment: "production".to_string(),
                master_key: Some("prod-master-key".to_string()),
                sandbox_egress_proxy_policy_secret: None,
                ..Settings::default()
            };
            assert!(resolve_egress_policy_secret(&prod).is_none());
        }
    }

    #[test]
    fn egress_policy_debug_redacts_policy_hmac_secret() {
        let secret = "UltraSecretEgressHmacKey987654321";
        let policy = EgressPolicy {
            policy_hmac_secret: Some(secret.to_string()),
            require_policy_auth: true,
            ..EgressPolicy::default()
        };
        let dbg = format!("{policy:?}");
        assert!(
            !dbg.contains(secret),
            "EgressPolicy Debug leaked policy_hmac_secret: {dbg}"
        );
        assert!(dbg.contains("[REDACTED]"));

        let cfg = EgressProxyConfig {
            policy,
            ..EgressProxyConfig::default()
        };
        let cfg_dbg = format!("{cfg:?}");
        assert!(!cfg_dbg.contains(secret));
        assert!(cfg_dbg.contains("[REDACTED]"));
    }

    #[tokio::test]
    async fn require_policy_auth_rejects_missing_and_forged_and_supports_signed_domains_and_wildcard()
     {
        let secret = "fail-closed-egress-secret-32bytes";
        let mut env = HashMap::new();
        env.insert("BERRY_EGRESS_PROXY_BIND_HOST".into(), "127.0.0.1".into());
        env.insert("BERRY_EGRESS_PROXY_PORT".into(), "0".into());
        env.insert(ENV_EGRESS_POLICY_SECRET.into(), secret.into());

        let cfg = EgressProxyConfig::from_env_map(&env).unwrap();
        assert!(cfg.policy.require_policy_auth);

        // 1. Отсутствующий Proxy-Authorization отклоняется (proxy_auth_required -> 407).
        let missing = resolve_effective_policy(&cfg.policy, &[], None);
        assert!(matches!(
            missing,
            Err(EgressError::Blocked {
                reason: "proxy_auth_required",
                ..
            })
        ));

        // 2. Поддельный неподписанный berry-policy.* отклоняется (invalid_policy_signature -> 403).
        let forged_domains_b64 = B64_URL_SAFE_NO_PAD.encode(b"api.github.com");
        let forged_unsigned =
            B64_STANDARD.encode(format!("{POLICY_USER_PREFIX}{forged_domains_b64}:narrow"));
        let forged_headers = vec![(
            "Proxy-Authorization".to_string(),
            format!("Basic {forged_unsigned}"),
        )];
        assert!(matches!(
            resolve_effective_policy(&cfg.policy, &forged_headers, None),
            Err(EgressError::Blocked {
                reason: "invalid_policy_signature",
                ..
            })
        ));

        // 3. Подписанный allowed_domains=["api.github.com"] разрешает api.github.com и блокирует evil.example.
        let (u_gh, p_gh) =
            encode_policy_proxy_credential(&["api.github.com".to_string()], Some(secret)).unwrap();
        let gh_headers = vec![(
            "Proxy-Authorization".to_string(),
            format!("Basic {}", B64_STANDARD.encode(format!("{u_gh}:{p_gh}"))),
        )];
        let eff_gh = resolve_effective_policy(&cfg.policy, &gh_headers, None).unwrap();
        assert!(
            resolve_and_validate_with("api.github.com", 443, &eff_gh, |_, _| async {
                Ok(vec!["1.1.1.1".parse().unwrap()])
            })
            .await
            .is_ok()
        );
        assert!(matches!(
            resolve_and_validate_with("evil.example", 443, &eff_gh, |_, _| async {
                Ok(vec!["1.1.1.1".parse().unwrap()])
            })
            .await,
            Err(EgressError::Blocked {
                reason: "domain_not_allowed",
                ..
            })
        ));

        // 4. Подписанный wildcard-сентинел "*" принимается ТОЛЬКО с валидным HMAC и отклоняется без подписи.
        let built_wildcard =
            build_policy_proxy_url("http://egress:3128", &[], Some(secret)).unwrap();
        let parsed_wc = Url::parse(&built_wildcard).unwrap();
        let wc_user = parsed_wc.username().to_string();
        let wc_pass = parsed_wc.password().unwrap().to_string();
        assert_eq!(
            wc_user,
            format!("{POLICY_USER_PREFIX}{}", B64_URL_SAFE_NO_PAD.encode(b"*"))
        );
        let wc_headers = vec![(
            "Proxy-Authorization".to_string(),
            format!(
                "Basic {}",
                B64_STANDARD.encode(format!("{wc_user}:{wc_pass}"))
            ),
        )];
        let eff_wc = resolve_effective_policy(&cfg.policy, &wc_headers, None).unwrap();
        assert!(eff_wc.request_allowed_domains.is_empty());
        assert!(
            resolve_and_validate_with("pypi.org", 443, &eff_wc, |_, _| async {
                Ok(vec!["1.1.1.1".parse().unwrap()])
            })
            .await
            .is_ok()
        );

        // Неподписанный wildcard "*" отклоняется даже при policy_hmac_secret = None!
        let unsigned_wc = B64_STANDARD.encode(format!("{wc_user}:narrow"));
        let unsigned_wc_headers = vec![(
            "Proxy-Authorization".to_string(),
            format!("Basic {unsigned_wc}"),
        )];
        assert!(matches!(
            parse_proxy_authorization_policy(&unsigned_wc_headers, Some(secret), true),
            Err(EgressError::Blocked {
                reason: "invalid_policy_signature",
                ..
            })
        ));
        assert!(matches!(
            parse_proxy_authorization_policy(&unsigned_wc_headers, None, false),
            Err(EgressError::Blocked {
                reason: "invalid_policy_signature",
                ..
            })
        ));
        assert!(encode_policy_proxy_credential(&[], None).is_err());
        assert!(encode_policy_proxy_credential(&["*".to_string()], None).is_err());

        // 5. Живой TCP-тест: без Proxy-Authorization -> 407 Proxy Authentication Required,
        // с поддельным berry-policy.* -> 403 Forbidden.
        let bound = bind_egress_proxy(cfg).await.unwrap();
        let proxy_addr = bound.local_addr();
        let shutdown = CancellationToken::new();
        let shutdown_clone = shutdown.clone();
        let proxy_task = tokio::spawn(async move {
            let _ = bound.serve(shutdown_clone).await;
        });

        let mut c_unauth = TcpStream::connect(proxy_addr).await.unwrap();
        c_unauth
            .write_all(b"CONNECT api.github.com:443 HTTP/1.1\r\nHost: api.github.com:443\r\n\r\n")
            .await
            .unwrap();
        let mut resp_unauth = Vec::new();
        c_unauth.read_to_end(&mut resp_unauth).await.unwrap();
        let resp_unauth_str = String::from_utf8_lossy(&resp_unauth);
        assert!(
            resp_unauth_str.starts_with("HTTP/1.1 407 Proxy Authentication Required"),
            "expected 407, got: {resp_unauth_str}"
        );
        assert!(resp_unauth_str.contains("Proxy-Authenticate: Basic"));

        let mut c_forged = TcpStream::connect(proxy_addr).await.unwrap();
        c_forged
            .write_all(
                format!(
                    "CONNECT api.github.com:443 HTTP/1.1\r\nHost: api.github.com:443\r\nProxy-Authorization: Basic {forged_unsigned}\r\n\r\n"
                )
                .as_bytes(),
            )
            .await
            .unwrap();
        let mut resp_forged = Vec::new();
        c_forged.read_to_end(&mut resp_forged).await.unwrap();
        assert!(
            String::from_utf8_lossy(&resp_forged).starts_with("HTTP/1.1 403 Forbidden"),
            "expected 403 for forged unsigned policy"
        );

        shutdown.cancel();
        let _ = proxy_task.await;
    }
}
