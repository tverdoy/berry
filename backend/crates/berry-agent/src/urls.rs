//! Строгая SSRF-валидация `base_url` и `proxy_url` провайдеров и DNS-pinned HTTP-клиент.
//!
//! Защита от SSRF и DNS rebinding:
//! - Для `base_url` разрешаются только глобально маршрутизируемые IP-адреса (с развёртыванием
//!   IPv4-mapped IPv6 `::ffff:...`), если не включён dev-флаг `allow_private`.
//! - Для `proxy_url` допускаются публичные, RFC1918, IPv6 ULA (кроме AWS IMDS `fd00:ec2::254`),
//!   CGNAT/Tailscale (кроме Alibaba metadata `100.100.100.200`) и loopback, но строго блокируются
//!   link-local (`169.254.0.0/16`, `fe80::/10`), cloud metadata, site-local (`fec0::/10`),
//!   multicast, unspecified, broadcast и зарезервированные диапазоны (`240.0.0.0/4`).
//! - `build_pinned_http_client` фиксирует DNS через `reqwest::ClientBuilder::resolve_to_addrs`,
//!   отключает редиректы (`redirect::Policy::none()`) и системные env-прокси (`no_proxy()`).

use std::collections::BTreeSet;
use std::net::{IpAddr, Ipv4Addr, Ipv6Addr, SocketAddr};
use std::time::Duration;

use berry_core::{AppError, Result, Settings, is_sensitive_value};
use url::Url;

const PROXY_SCHEMES: &[&str] = &["http", "https", "socks5"];
const ALIBABA_META_IP: Ipv4Addr = Ipv4Addr::new(100, 100, 100, 200);
const AWS_IPV6_IMDS_IP: Ipv6Addr = Ipv6Addr::new(0xfd00, 0x0ec2, 0, 0, 0, 0, 0, 0x0254);

/// Таймауты сетевого взаимодействия с провайдером моделей.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ProviderHttpTimeouts {
    /// Таймаут установки TCP/TLS-соединения.
    pub connect: Duration,
    /// Таймаут ожидания очередного чанка ответа (не обрывает длинный активный поток).
    pub read: Duration,
    /// Таймаут записи тела запроса.
    pub write: Duration,
}

impl ProviderHttpTimeouts {
    /// Собирает таймауты из конфигурации `Settings`.
    pub fn from_settings(settings: &Settings) -> Self {
        Self {
            connect: secs_to_duration(settings.agent_provider_connect_timeout_seconds, 10.0),
            read: secs_to_duration(settings.agent_provider_timeout_seconds, 60.0),
            write: secs_to_duration(settings.agent_provider_write_timeout_seconds, 30.0),
        }
    }
}

impl Default for ProviderHttpTimeouts {
    fn default() -> Self {
        Self {
            connect: Duration::from_secs(10),
            read: Duration::from_secs(60),
            write: Duration::from_secs(30),
        }
    }
}

/// Разобранный и синтаксически проверенный `base_url` провайдера.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ParsedBaseUrl {
    pub scheme: String,
    pub host: String,
    pub port: u16,
    pub normalized: String,
}

/// Проверенный и DNS-разрешённый целевой URL провайдера для pinning.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ValidatedTargetUrl {
    pub normalized: String,
    pub host: String,
    pub port: u16,
    pub addrs: Vec<SocketAddr>,
}

/// Разобранный и синтаксически проверенный `proxy_url` провайдера.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ParsedProxyUrl {
    pub scheme: String,
    pub host: String,
    pub port: u16,
    pub normalized: String,
}

/// Разворачивает IPv4-mapped IPv6 (`::ffff:a.b.c.d`) в чистый `IpAddr::V4`.
pub fn unwrap_ipv4_mapped(ip: IpAddr) -> IpAddr {
    match ip {
        IpAddr::V6(v6) => match v6.to_ipv4_mapped() {
            Some(v4) => IpAddr::V4(v4),
            None => IpAddr::V6(v6),
        },
        IpAddr::V4(v4) => IpAddr::V4(v4),
    }
}

/// Возвращает `true`, если IPv4-адрес относится к глобально маршрутизируемым публичным сетям.
pub fn is_global_ipv4(ip: Ipv4Addr) -> bool {
    let [a, b, c, _d] = ip.octets();
    // 0.0.0.0/8 (this network / unspecified)
    if a == 0 {
        return false;
    }
    // 10.0.0.0/8 (RFC 1918)
    if a == 10 {
        return false;
    }
    // 100.64.0.0/10 (RFC 6598 CGNAT, включает Alibaba metadata 100.100.100.200)
    if a == 100 && (64..=127).contains(&b) {
        return false;
    }
    // 127.0.0.0/8 (loopback)
    if a == 127 {
        return false;
    }
    // 169.254.0.0/16 (link-local + cloud IMDS 169.254.169.254)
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
    // 192.88.99.0/24 (6to4 relay anycast, deprecated)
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

/// Возвращает `true`, если IPv6-адрес является глобально маршрутизируемым публичным unicast.
pub fn is_global_ipv6(ip: Ipv6Addr) -> bool {
    if let Some(v4) = ip.to_ipv4_mapped() {
        return is_global_ipv4(v4);
    }
    let segs = ip.segments();
    // В IANA только 2000::/3 выделен под Global Unicast.
    if (segs[0] & 0xe000) != 0x2000 {
        return false;
    }
    // 2001:db8::/32 (documentation)
    if segs[0] == 0x2001 && segs[1] == 0x0db8 {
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
    // 2002::/16 (6to4 — не считается глобальным для SSRF-защиты)
    if segs[0] == 0x2002 {
        return false;
    }
    true
}

/// Возвращает `true` для любого неглобального IP (private, loopback, link-local, CGNAT, metadata,
/// site-local, multicast, reserved, IPv4-mapped IPv6).
pub fn is_blocked_address(ip: IpAddr) -> bool {
    match unwrap_ipv4_mapped(ip) {
        IpAddr::V4(v4) => !is_global_ipv4(v4),
        IpAddr::V6(v6) => !is_global_ipv6(v6),
    }
}

/// Возвращает `true` для запрещённых адресов хоста прокси: link-local, cloud metadata,
/// site-local, multicast, unspecified, broadcast и зарезервированных диапазонов.
///
/// Публичные адреса, RFC1918, IPv6 ULA (`fc00::/7`, кроме AWS IMDS `fd00:ec2::254`),
/// loopback (`127.0.0.0/8`, `::1`) и CGNAT/Tailscale (`100.64.0.0/10`, кроме `100.100.100.200`)
/// разрешены.
pub fn is_blocked_proxy_address(ip: IpAddr) -> bool {
    match unwrap_ipv4_mapped(ip) {
        IpAddr::V4(v4) => {
            if v4.is_loopback() {
                return false;
            }
            let [a, b, _c, _d] = v4.octets();
            if v4 == ALIBABA_META_IP || v4.is_broadcast() || a == 0 || a >= 240 {
                return true;
            }
            if v4.is_link_local() || v4.is_multicast() || v4.is_unspecified() {
                return true;
            }
            // Допускаем публичные, RFC1918 и CGNAT (кроме 100.100.100.200 выше).
            let is_rfc1918 =
                a == 10 || (a == 172 && (16..=31).contains(&b)) || (a == 192 && b == 168);
            let is_cgnat = a == 100 && (64..=127).contains(&b);
            !(is_global_ipv4(v4) || is_rfc1918 || is_cgnat)
        }
        IpAddr::V6(v6) => {
            if v6.is_loopback() {
                return false;
            }
            if v6 == AWS_IPV6_IMDS_IP || v6.is_unspecified() || v6.is_multicast() {
                return true;
            }
            let segs = v6.segments();
            // link-local fe80::/10 и site-local fec0::/10
            if (segs[0] & 0xffc0) == 0xfe80 || (segs[0] & 0xffc0) == 0xfec0 {
                return true;
            }
            // ULA fc00::/7 (кроме AWS IMDS, проверенного выше)
            let is_ula = (segs[0] & 0xfe00) == 0xfc00;
            !(is_global_ipv6(v6) || is_ula)
        }
    }
}

/// Синтаксически проверяет и нормализует `base_url` провайдера без обращения к DNS.
pub fn parse_base_url_syntax(raw: &str) -> Result<ParsedBaseUrl> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return Err(AppError::validation(
            "Base URL провайдера должен использовать схему HTTPS",
        ));
    }
    let parsed = Url::parse(trimmed).map_err(|_| {
        AppError::validation("Base URL провайдера должен быть корректным URL со схемой HTTPS")
    })?;
    let scheme = parsed.scheme().to_ascii_lowercase();
    if scheme != "https" && scheme != "http" {
        return Err(AppError::validation(
            "Base URL провайдера должен использовать схему HTTPS",
        ));
    }
    let host_raw = parsed
        .host_str()
        .ok_or_else(|| AppError::validation("Base URL провайдера должен содержать имя хоста"))?;
    if !parsed.username().is_empty() || parsed.password().is_some() {
        return Err(AppError::validation(
            "Base URL провайдера не должен содержать учётные данные",
        ));
    }
    let clean_host = host_raw
        .trim_start_matches('[')
        .trim_end_matches(']')
        .to_ascii_lowercase();
    if clean_host.is_empty() {
        return Err(AppError::validation(
            "Base URL провайдера должен содержать имя хоста",
        ));
    }
    let port = parsed
        .port_or_known_default()
        .ok_or_else(|| AppError::validation("Base URL провайдера содержит некорректный порт"))?;

    let formatted_host = format_host_for_url(&clean_host);
    let hostport = match parsed.port() {
        Some(p) => format!("{formatted_host}:{p}"),
        None => formatted_host,
    };
    let clean_path = parsed.path().trim_end_matches('/');
    let normalized = format!("{scheme}://{hostport}{clean_path}");

    Ok(ParsedBaseUrl {
        scheme,
        host: clean_host,
        port,
        normalized,
    })
}

/// Синтаксически проверяет и нормализует `proxy_url` провайдера без обращения к DNS.
pub fn parse_proxy_url(raw: &str) -> Result<ParsedProxyUrl> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return Err(AppError::validation("URL прокси не может быть пустым"));
    }
    if trimmed
        .chars()
        .any(|ch| matches!(ch, '\r' | '\n' | '\t' | ' '))
    {
        return Err(AppError::validation(
            "URL прокси содержит недопустимые символы",
        ));
    }
    let parsed = Url::parse(trimmed)
        .map_err(|_| AppError::validation("URL прокси содержит некорректный формат или порт"))?;
    let scheme = parsed.scheme().to_ascii_lowercase();
    if !PROXY_SCHEMES.contains(&scheme.as_str()) {
        return Err(AppError::validation(
            "URL прокси должен использовать схему http, https или socks5",
        ));
    }
    let host_raw = parsed
        .host_str()
        .ok_or_else(|| AppError::validation("URL прокси должен содержать имя хоста"))?;
    let clean_host = host_raw
        .trim_start_matches('[')
        .trim_end_matches(']')
        .to_ascii_lowercase();
    if clean_host.is_empty() {
        return Err(AppError::validation(
            "URL прокси должен содержать имя хоста",
        ));
    }
    if parsed.port() == Some(0) {
        return Err(AppError::validation(
            "Порт прокси должен находиться в диапазоне 1..65535",
        ));
    }
    let path = parsed.path();
    if !path.is_empty() && path != "/" {
        return Err(AppError::validation("URL прокси не должен содержать путь"));
    }
    if parsed.query().is_some() || parsed.fragment().is_some() {
        return Err(AppError::validation(
            "URL прокси не должен содержать параметры запроса или фрагмент",
        ));
    }

    let default_port = match scheme.as_str() {
        "http" => 80,
        "https" => 443,
        "socks5" => 1080,
        _ => 1080,
    };
    let effective_port = parsed.port().unwrap_or(default_port);

    let formatted_host = format_host_for_url(&clean_host);
    let hostport = match parsed.port() {
        Some(p) => format!("{formatted_host}:{p}"),
        None => formatted_host,
    };

    // Извлекаем raw userinfo из authority, чтобы не сломать percent-encoding пароля.
    let authority = extract_raw_authority(trimmed);
    let normalized = match authority.rsplit_once('@') {
        Some((userinfo, _)) if !userinfo.is_empty() => format!("{scheme}://{userinfo}@{hostport}"),
        _ => format!("{scheme}://{hostport}"),
    };

    Ok(ParsedProxyUrl {
        scheme,
        host: clean_host,
        port: effective_port,
        normalized,
    })
}

/// Возвращает безопасную маску URL прокси без пароля и чувствительного username.
pub fn mask_proxy_url(raw: &str) -> String {
    let trimmed = raw.trim();
    let Ok(parsed) = Url::parse(trimmed) else {
        return berry_core::MASK.to_string();
    };
    let scheme = parsed.scheme().to_ascii_lowercase();
    let host_raw = parsed.host_str().unwrap_or("");
    let clean_host = host_raw
        .trim_start_matches('[')
        .trim_end_matches(']')
        .to_ascii_lowercase();
    let formatted_host = format_host_for_url(&clean_host);
    let hostport = match parsed.port() {
        Some(p) => format!("{formatted_host}:{p}"),
        None => formatted_host,
    };

    let authority = extract_raw_authority(trimmed);
    let Some((userinfo, _)) = authority.rsplit_once('@') else {
        return format!("{scheme}://{hostport}");
    };
    if userinfo.is_empty() {
        return format!("{scheme}://{hostport}");
    }

    let username = parsed.username();
    let password = parsed.password();
    let decoded_user = percent_decode_lossy(username);
    if !username.is_empty()
        && password.is_some_and(|p| !p.is_empty())
        && !is_sensitive_value(username)
        && !is_sensitive_value(&decoded_user)
    {
        format!("{scheme}://{username}:********@{hostport}")
    } else {
        format!("{scheme}://********@{hostport}")
    }
}

/// Разрешает имя хоста (или литеральный IP) в отсортированный список уникальных IP-адресов.
pub async fn resolve_host(host: &str) -> Result<Vec<IpAddr>> {
    let clean = host.trim_start_matches('[').trim_end_matches(']');
    if let Ok(ip) = clean.parse::<IpAddr>() {
        return Ok(vec![ip]);
    }
    let resolved = tokio::net::lookup_host((clean, 443))
        .await
        .map_err(|_| AppError::validation("Не удалось разрешить имя хоста"))?;
    let mut set = BTreeSet::new();
    for addr in resolved {
        set.insert(addr.ip());
    }
    Ok(set.into_iter().collect())
}

/// Разрешает хост целевого провайдера и проверяет все адреса по политике SSRF.
pub async fn resolve_and_validate_host(
    hostname: &str,
    scheme: &str,
    allow_private: bool,
) -> Result<Vec<IpAddr>> {
    let addresses = resolve_host(hostname)
        .await
        .map_err(|_| AppError::validation("Не удалось разрешить имя хоста провайдера"))?;
    if addresses.is_empty() {
        return Err(AppError::validation(
            "Не удалось разрешить имя хоста провайдера",
        ));
    }

    if scheme == "http" {
        if !allow_private {
            return Err(AppError::validation(
                "Base URL провайдера должен использовать схему HTTPS",
            ));
        }
        if addresses.iter().any(|ip| !is_blocked_address(*ip)) {
            tracing::info!(
                host = hostname,
                reason = "http_public_address",
                addresses = addresses.len(),
                "provider.url_rejected"
            );
            return Err(AppError::validation(
                "HTTP допускается только для приватных, loopback и link-local адресов",
            ));
        }
    } else if !allow_private {
        let blocked_count = addresses
            .iter()
            .filter(|ip| is_blocked_address(**ip))
            .count();
        if blocked_count > 0 {
            tracing::info!(
                host = hostname,
                reason = "private_address",
                addresses = blocked_count,
                "provider.url_rejected"
            );
            return Err(AppError::validation(
                "Адрес провайдера разрешается в приватную, loopback или link-local сеть",
            ));
        }
    }

    Ok(addresses)
}

/// Разрешает хост прокси и проверяет, что ни один адрес не попадает в запрещённые сети.
pub async fn resolve_and_validate_proxy_host(hostname: &str) -> Result<Vec<IpAddr>> {
    let addresses = resolve_host(hostname)
        .await
        .map_err(|_| AppError::validation("Не удалось разрешить имя хоста прокси"))?;
    if addresses.is_empty() {
        return Err(AppError::validation(
            "Не удалось разрешить имя хоста прокси",
        ));
    }
    let blocked_count = addresses
        .iter()
        .filter(|ip| is_blocked_proxy_address(**ip))
        .count();
    if blocked_count > 0 {
        tracing::info!(
            host = hostname,
            reason = "blocked_proxy_address",
            addresses = blocked_count,
            "provider.proxy_url_rejected"
        );
        return Err(AppError::validation(
            "Адрес прокси разрешается в запрещённый link-local, metadata или служебный диапазон",
        ));
    }
    Ok(addresses)
}

fn is_localhost_hostname(host: &str) -> bool {
    host == "localhost" || host.ends_with(".localhost") || host == "localhost.localdomain"
}

fn is_metadata_hostname(host: &str) -> bool {
    matches!(host, "metadata.google.internal" | "metadata.goog")
}

/// Синтаксически проверяет `base_url` провайдера, схему, `localhost` и литеральный IP
/// без выполнения сетевого DNS-запроса (безопасно вызывать внутри транзакции БД).
pub fn validate_provider_base_url_syntax(raw: &str, allow_private: bool) -> Result<String> {
    let parsed = parse_base_url_syntax(raw)?;

    if parsed.scheme == "http" && !allow_private {
        return Err(AppError::validation(
            "Base URL провайдера должен использовать схему HTTPS",
        ));
    }

    if !allow_private && (is_localhost_hostname(&parsed.host) || is_metadata_hostname(&parsed.host))
    {
        return Err(AppError::validation(
            "Адрес провайдера разрешается в приватную, loopback или link-local сеть",
        ));
    }

    if let Ok(ip) = parsed.host.parse::<IpAddr>() {
        if parsed.scheme == "http" {
            if !is_blocked_address(ip) {
                return Err(AppError::validation(
                    "HTTP допускается только для приватных, loopback и link-local адресов",
                ));
            }
        } else if !allow_private && is_blocked_address(ip) {
            return Err(AppError::validation(
                "Адрес провайдера разрешается в приватную, loopback или link-local сеть",
            ));
        }
    }

    Ok(parsed.normalized)
}

/// Синтаксически проверяет `proxy_url` провайдера, метаданные облака и литеральный IP
/// без выполнения сетевого DNS-запроса (безопасно вызывать внутри транзакции БД).
pub fn validate_provider_proxy_url_syntax(raw: &str) -> Result<String> {
    let parsed = parse_proxy_url(raw)?;

    if is_metadata_hostname(&parsed.host) {
        return Err(AppError::validation(
            "Адрес прокси разрешается в запрещённый link-local, metadata или служебный диапазон",
        ));
    }

    if let Ok(ip) = parsed.host.parse::<IpAddr>()
        && is_blocked_proxy_address(ip)
    {
        return Err(AppError::validation(
            "Адрес прокси разрешается в запрещённый link-local, metadata или служебный диапазон",
        ));
    }

    Ok(parsed.normalized)
}

/// Проверяет `base_url` провайдера (синтаксис + DNS + SSRF) и возвращает нормализованный URL.
pub async fn validate_provider_base_url(url: &str, allow_private: bool) -> Result<String> {
    let validated = validate_and_resolve_provider_url(url, allow_private).await?;
    Ok(validated.normalized)
}

/// Проверяет `base_url` провайдера и возвращает нормализованный URL вместе с DNS-адресами для pinning.
pub async fn validate_and_resolve_provider_url(
    url: &str,
    allow_private: bool,
) -> Result<ValidatedTargetUrl> {
    let parsed = parse_base_url_syntax(url)?;
    let ips = resolve_and_validate_host(&parsed.host, &parsed.scheme, allow_private).await?;
    let addrs = ips
        .into_iter()
        .map(|ip| SocketAddr::new(ip, parsed.port))
        .collect();
    Ok(ValidatedTargetUrl {
        normalized: parsed.normalized,
        host: parsed.host,
        port: parsed.port,
        addrs,
    })
}

/// Проверяет `proxy_url` провайдера (синтаксис + DNS + SSRF) и возвращает нормализованный URL.
pub async fn validate_provider_proxy_url(url: &str) -> Result<String> {
    let parsed = parse_proxy_url(url)?;
    let _ = resolve_and_validate_proxy_host(&parsed.host).await?;
    Ok(parsed.normalized)
}

/// Строит `reqwest::Client` с DNS-pinning (`resolve_to_addrs`), отключёнными редиректами
/// (`Policy::none()`), отключёнными env-прокси (`no_proxy()`) и опциональным проверенным прокси
/// (`http://`, `https://`, `socks5://`).
pub async fn build_pinned_http_client(
    target_host: &str,
    addrs: &[SocketAddr],
    proxy_url: Option<&str>,
    timeouts: ProviderHttpTimeouts,
) -> Result<reqwest::Client> {
    if target_host.trim().is_empty() || addrs.is_empty() {
        return Err(AppError::validation(
            "Для DNS-pinning требуются целевой хост и непустой список адресов",
        ));
    }

    let mut builder = reqwest::Client::builder()
        .redirect(reqwest::redirect::Policy::none())
        .no_proxy()
        .connect_timeout(timeouts.connect)
        .read_timeout(timeouts.read)
        .resolve_to_addrs(target_host, addrs);

    if let Some(raw_proxy) = proxy_url.map(str::trim).filter(|s| !s.is_empty()) {
        let parsed_proxy = parse_proxy_url(raw_proxy)?;
        let proxy_ips = resolve_and_validate_proxy_host(&parsed_proxy.host).await?;
        let proxy_addrs: Vec<SocketAddr> = proxy_ips
            .into_iter()
            .map(|ip| SocketAddr::new(ip, parsed_proxy.port))
            .collect();
        builder = builder.resolve_to_addrs(&parsed_proxy.host, &proxy_addrs);

        let proxy = reqwest::Proxy::all(&parsed_proxy.normalized)
            .map_err(|_| AppError::validation("Некорректная конфигурация прокси провайдера"))?;
        builder = builder.proxy(proxy);
    }

    builder
        .build()
        .map_err(|_| AppError::internal("Не удалось инициализировать HTTP-клиент провайдера"))
}

fn format_host_for_url(clean_host: &str) -> String {
    if clean_host.contains(':') {
        format!("[{clean_host}]")
    } else {
        clean_host.to_string()
    }
}

fn extract_raw_authority(raw_url: &str) -> &str {
    let after_scheme = match raw_url.split_once("://") {
        Some((_, rest)) => rest,
        None => raw_url,
    };
    after_scheme.split(['/', '?', '#']).next().unwrap_or("")
}

fn percent_decode_lossy(input: &str) -> String {
    let bytes = input.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'%' && i + 2 < bytes.len() {
            if let (Some(hi), Some(lo)) = (hex_val(bytes[i + 1]), hex_val(bytes[i + 2])) {
                out.push((hi << 4) | lo);
                i += 3;
                continue;
            }
        }
        out.push(bytes[i]);
        i += 1;
    }
    String::from_utf8_lossy(&out).into_owned()
}

fn hex_val(b: u8) -> Option<u8> {
    match b {
        b'0'..=b'9' => Some(b - b'0'),
        b'a'..=b'f' => Some(b - b'a' + 10),
        b'A'..=b'F' => Some(b - b'A' + 10),
        _ => None,
    }
}

fn secs_to_duration(secs: f64, fallback_secs: f64) -> Duration {
    let effective = if secs.is_finite() && secs > 0.0 {
        secs
    } else {
        fallback_secs
    };
    Duration::from_secs_f64(effective)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ssrf_blocks_private_metadata_cgnat_and_ipv4_mapped() {
        // Публичные глобальные адреса разрешены.
        assert!(!is_blocked_address("8.8.8.8".parse().unwrap()));
        assert!(!is_blocked_address("1.1.1.1".parse().unwrap()));
        assert!(!is_blocked_address("2606:4700:4700::1111".parse().unwrap()));
        assert!(!is_blocked_address("2001:4860:4860::8888".parse().unwrap()));
        assert!(!is_blocked_address("::ffff:8.8.8.8".parse().unwrap()));

        // Все приватные, loopback, link-local, CGNAT, metadata, site-local, multicast, reserved.
        let blocked_ips = [
            "0.0.0.0",
            "10.0.0.1",
            "100.64.0.1",
            "100.100.100.200",
            "127.0.0.1",
            "169.254.169.254",
            "172.16.0.1",
            "192.168.1.1",
            "192.0.2.1",
            "198.18.0.1",
            "224.0.0.1",
            "240.0.0.1",
            "255.255.255.255",
            "::",
            "::1",
            "::ffff:127.0.0.1",
            "::ffff:169.254.169.254",
            "::ffff:10.0.0.1",
            "::ffff:100.100.100.200",
            "fc00::1",
            "fd00:ec2::254",
            "fe80::1",
            "fec0::1",
            "ff02::1",
            "2001:db8::1",
            "2002::1",
        ];
        for raw in blocked_ips {
            let ip: IpAddr = raw.parse().unwrap();
            assert!(is_blocked_address(ip), "expected {raw} to be blocked");
        }
    }

    #[test]
    fn proxy_address_policy_allows_private_and_loopback_but_blocks_metadata() {
        // Разрешённые для прокси: public, RFC1918, loopback, CGNAT/Tailscale, ULA.
        let allowed = [
            "8.8.8.8",
            "127.0.0.1",
            "::1",
            "::ffff:127.0.0.1",
            "10.0.0.2",
            "172.16.10.5",
            "192.168.1.10",
            "100.64.0.10",
            "fd12:3456:789a::1",
            "2606:4700:4700::1111",
        ];
        for raw in allowed {
            let ip: IpAddr = raw.parse().unwrap();
            assert!(
                !is_blocked_proxy_address(ip),
                "expected proxy {raw} to be allowed"
            );
        }

        // Запрещённые для прокси: link-local, metadata, site-local, multicast, unspecified, reserved.
        let blocked = [
            "169.254.169.254",
            "100.100.100.200",
            "::ffff:169.254.169.254",
            "::ffff:100.100.100.200",
            "fd00:ec2::254",
            "fe80::1",
            "fec0::1",
            "ff02::1",
            "0.0.0.0",
            "::",
            "224.0.0.1",
            "240.0.0.1",
            "255.255.255.255",
        ];
        for raw in blocked {
            let ip: IpAddr = raw.parse().unwrap();
            assert!(
                is_blocked_proxy_address(ip),
                "expected proxy {raw} to be blocked"
            );
        }
    }

    #[test]
    fn base_url_and_proxy_url_syntax_and_masking() {
        let ok = parse_base_url_syntax("https://api.openai.com/v1/").unwrap();
        assert_eq!(ok.normalized, "https://api.openai.com/v1");
        assert_eq!(ok.host, "api.openai.com");
        assert_eq!(ok.port, 443);

        assert!(parse_base_url_syntax("ftp://api.openai.com").is_err());
        assert!(parse_base_url_syntax("https://user:pass@api.openai.com").is_err());
        assert!(parse_base_url_syntax("https://").is_err());

        let proxy = parse_proxy_url("SOCKS5://alice:s3cr3t@Proxy.Local:1080/").unwrap();
        assert_eq!(proxy.scheme, "socks5");
        assert_eq!(proxy.host, "proxy.local");
        assert_eq!(proxy.port, 1080);
        assert_eq!(proxy.normalized, "socks5://alice:s3cr3t@proxy.local:1080");

        assert!(parse_proxy_url("ftp://proxy.local:1080").is_err());
        assert!(parse_proxy_url("http://proxy.local:8080/path").is_err());
        assert!(parse_proxy_url("http://proxy.local:8080?q=1").is_err());
        assert!(parse_proxy_url("http://proxy.local:8080#frag").is_err());
        assert!(parse_proxy_url("http://proxy.local:8080\r\nX: y").is_err());

        assert_eq!(
            mask_proxy_url("socks5://alice:secret@proxy.example.com:1080"),
            "socks5://alice:********@proxy.example.com:1080"
        );
        assert_eq!(
            mask_proxy_url("http://sk-proj-1234567890abcdefghij:pass@proxy.example.com:8080"),
            "http://********@proxy.example.com:8080"
        );
        assert_eq!(mask_proxy_url("http://[::1]:8080"), "http://[::1]:8080");
    }

    #[tokio::test]
    async fn validate_base_url_enforces_allow_private_and_builds_pinned_client() {
        // Loopback запрещён при allow_private=false.
        assert!(
            validate_provider_base_url("https://127.0.0.1:8443/v1", false)
                .await
                .is_err()
        );
        assert!(
            validate_provider_base_url("http://127.0.0.1:8080/v1", false)
                .await
                .is_err()
        );

        // При allow_private=true допускается локальный HTTP/HTTPS, но HTTP к публичному IP запрещён!
        let local = validate_provider_base_url("http://127.0.0.1:8080/v1/", true)
            .await
            .unwrap();
        assert_eq!(local, "http://127.0.0.1:8080/v1");
        assert!(
            validate_provider_base_url("http://8.8.8.8/v1", true)
                .await
                .is_err()
        );

        // Публичный HTTPS-адрес проходит.
        let public = validate_and_resolve_provider_url("https://1.1.1.1/v1/", false)
            .await
            .unwrap();
        assert_eq!(public.normalized, "https://1.1.1.1/v1");
        assert_eq!(public.addrs.len(), 1);

        // Прокси на loopback проходит, на AWS IMDS блокируется.
        let ok_proxy = validate_provider_proxy_url("socks5://127.0.0.1:1080")
            .await
            .unwrap();
        assert_eq!(ok_proxy, "socks5://127.0.0.1:1080");
        assert!(
            validate_provider_proxy_url("http://169.254.169.254:80")
                .await
                .is_err()
        );
        assert!(
            validate_provider_proxy_url("http://100.100.100.200:80")
                .await
                .is_err()
        );

        // Сборка pinned HTTP-клиента (с прокси и без прокси).
        let direct = build_pinned_http_client(
            "api.example.com",
            &["1.1.1.1:443".parse().unwrap()],
            None,
            ProviderHttpTimeouts::default(),
        )
        .await;
        assert!(direct.is_ok());

        let proxied = build_pinned_http_client(
            "api.example.com",
            &["1.1.1.1:443".parse().unwrap()],
            Some("socks5://127.0.0.1:1080"),
            ProviderHttpTimeouts::default(),
        )
        .await;
        assert!(proxied.is_ok());
    }

    #[test]
    fn syntactic_provider_url_validation_does_zero_dns_and_blocks_localhost_and_private_literals() {
        // Несуществующий домен проходит синтаксическую проверку без DNS I/O.
        assert_eq!(
            validate_provider_base_url_syntax("https://no-dns-needed.invalid/v1/", false).unwrap(),
            "https://no-dns-needed.invalid/v1"
        );
        // localhost и приватные/metadata литеральные IP блокируются без DNS.
        for bad in [
            "https://localhost:8443/v1",
            "https://api.localhost/v1",
            "https://127.0.0.1/v1",
            "https://[::1]/v1",
            "https://10.0.0.5/v1",
            "https://169.254.169.254/v1",
            "https://metadata.google.internal/v1",
            "http://api.openai.com/v1",
        ] {
            assert!(
                validate_provider_base_url_syntax(bad, false).is_err(),
                "expected {bad} to be rejected when allow_private=false"
            );
        }

        // При allow_private=true допускаются локальные HTTP/HTTPS, но HTTP к публичному IP запрещён.
        assert_eq!(
            validate_provider_base_url_syntax("http://127.0.0.1:8080/v1/", true).unwrap(),
            "http://127.0.0.1:8080/v1"
        );
        assert_eq!(
            validate_provider_base_url_syntax("http://localhost:8080/v1/", true).unwrap(),
            "http://localhost:8080/v1"
        );
        assert!(validate_provider_base_url_syntax("http://8.8.8.8/v1", true).is_err());

        // Прокси: несуществующий хост и loopback/RFC1918 проходят без DNS; metadata блокируется.
        assert_eq!(
            validate_provider_proxy_url_syntax("socks5://proxy.invalid:1080/").unwrap(),
            "socks5://proxy.invalid:1080"
        );
        assert_eq!(
            validate_provider_proxy_url_syntax("http://127.0.0.1:8080").unwrap(),
            "http://127.0.0.1:8080"
        );
        assert!(validate_provider_proxy_url_syntax("http://169.254.169.254:80").is_err());
        assert!(validate_provider_proxy_url_syntax("http://100.100.100.200:80").is_err());
        assert!(validate_provider_proxy_url_syntax("http://[fd00:ec2::254]:80").is_err());
        assert!(validate_provider_proxy_url_syntax("http://metadata.google.internal:80").is_err());
    }
}
