//! Централизованная редакция секретов в логах, событиях, трейсах и выводах тулзов.

use std::collections::HashSet;

use once_cell::sync::Lazy;
use regex::Regex;
use serde_json::{Map, Value};
use url::Url;
use uuid::Uuid;

/// Маркер заменённого секрета.
pub const MASK: &str = "[REDACTED]";
/// Максимальная глубина рекурсии редакции JSON-объектов.
pub const MAX_DEPTH: usize = 12;

static SENSITIVE_KEY_RE: Lazy<Regex> = Lazy::new(|| {
    Regex::new(
        r"(?i)(pass(word|wd|phrase)?|secret|token|api[_-]?key|apikey|authorization|auth[_-]?header|cookie|credential|private[_-]?key|session[_-]?key|client[_-]?secret)",
    )
    .expect("valid sensitive key regex")
});

static TOKEN_COUNTER_KEYS: Lazy<HashSet<&'static str>> = Lazy::new(|| {
    HashSet::from([
        "input_tokens",
        "output_tokens",
        "cached_tokens",
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "reasoning_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "cache_creation_tokens",
        "tokens",
        "spent_tokens",
    ])
});

static SENSITIVE_VALUE_PATTERNS: Lazy<Vec<Regex>> = Lazy::new(|| {
    vec![
        Regex::new(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
        )
        .expect("pem block regex"),
        Regex::new(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----").expect("pem header regex"),
        Regex::new(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}").expect("auth header regex"),
        Regex::new(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{16,}").expect("sk key regex"),
        Regex::new(r"\bber_(?:pat|sess)_[A-Za-z0-9_-]{16,}").expect("berry token regex"),
        Regex::new(r"\bgithub_pat_[A-Za-z0-9_]{20,}").expect("github pat regex"),
        Regex::new(r"\bgh[pousr]_[A-Za-z0-9]{20,}").expect("gh token regex"),
        Regex::new(r"\bglpat-[A-Za-z0-9_-]{16,}").expect("gitlab pat regex"),
        Regex::new(r"\bAKIA[0-9A-Z]{16}\b").expect("aws key regex"),
        Regex::new(r"\bAIza[0-9A-Za-z_-]{20,}").expect("google key regex"),
        Regex::new(r"\bxox[baprs]-[A-Za-z0-9-]{16,}").expect("slack key regex"),
        Regex::new(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")
            .expect("jwt regex"),
    ]
});

static URL_CREDS_RE: Lazy<Regex> = Lazy::new(|| {
    Regex::new(r#"([a-zA-Z][a-zA-Z0-9+.-]*://)([^\s/?#@"'<>]+)@"#).expect("url creds")
});

static QUERY_SECRET_RE: Lazy<Regex> = Lazy::new(|| {
    Regex::new(
        r"(?i)([?&](?:token|access_token|refresh_token|api_key|apikey|secret|password|passwd|auth|key)=)([^&\s#]+)",
    )
    .expect("query secret")
});

static PATH_SECRET_SEG_RE: Lazy<Regex> =
    Lazy::new(|| Regex::new(r"^[A-Za-z0-9_\-=]{20,}$").expect("path segment"));

/// Проверяет, является ли имя ключа чувствительным (кроме счётчиков токенов LLM).
pub fn is_sensitive_key(key: &str) -> bool {
    let lower = key.to_ascii_lowercase();
    if TOKEN_COUNTER_KEYS.contains(lower.as_str()) {
        return false;
    }
    SENSITIVE_KEY_RE.is_match(&lower)
}

/// Проверяет, содержит ли строковое значение узнаваемый секрет.
pub fn is_sensitive_value(value: &str) -> bool {
    SENSITIVE_VALUE_PATTERNS.iter().any(|re| re.is_match(value))
        || URL_CREDS_RE.is_match(value)
        || QUERY_SECRET_RE.is_match(value)
}

/// Редактирует секреты внутри произвольной строки.
pub fn redact_str(input: &str) -> String {
    let mut out = input.to_string();
    for re in SENSITIVE_VALUE_PATTERNS.iter() {
        if re.is_match(&out) {
            out = re.replace_all(&out, MASK).into_owned();
        }
    }
    if URL_CREDS_RE.is_match(&out) {
        out = URL_CREDS_RE
            .replace_all(&out, format!("$1{MASK}@"))
            .into_owned();
    }
    if QUERY_SECRET_RE.is_match(&out) {
        out = QUERY_SECRET_RE
            .replace_all(&out, format!("$1{MASK}"))
            .into_owned();
    }
    out
}

/// Дополнительно заменяет явные известные секреты проекта, затем применяет `redact_str`.
pub fn redact_str_with_secrets(input: &str, known_secrets: &[String]) -> String {
    let mut out = input.to_string();
    for secret in known_secrets {
        if secret.len() >= 4 && out.contains(secret.as_str()) {
            out = out.replace(secret.as_str(), MASK);
        }
    }
    redact_str(&out)
}

/// Рекурсивно редактирует `serde_json::Value` с ограничением глубины `MAX_DEPTH`.
pub fn redact_value(value: &Value) -> Value {
    redact_value_depth(value, 0)
}

fn redact_value_depth(value: &Value, depth: usize) -> Value {
    if depth >= MAX_DEPTH {
        return Value::String("[TRUNCATED]".to_string());
    }
    match value {
        Value::String(s) => Value::String(redact_str(s)),
        Value::Array(items) => Value::Array(
            items
                .iter()
                .map(|item| redact_value_depth(item, depth + 1))
                .collect(),
        ),
        Value::Object(map) => {
            let mut out = Map::with_capacity(map.len());
            for (k, v) in map {
                if is_sensitive_key(k) {
                    out.insert(k.clone(), Value::String(MASK.to_string()));
                } else {
                    out.insert(k.clone(), redact_value_depth(v, depth + 1));
                }
            }
            Value::Object(out)
        }
        other => other.clone(),
    }
}

/// Редактирует HTTP-путь и query-строку: длинные не-UUID сегменты (>=20 символов) заменяются на `[REDACTED]`.
pub fn redact_path(raw: &str) -> String {
    let (path, query) = match raw.split_once('?') {
        Some((p, q)) => (p, Some(q)),
        None => (raw, None),
    };
    let redacted_path = path
        .split('/')
        .map(|seg| {
            if seg.is_empty() || Uuid::parse_str(seg).is_ok() {
                seg.to_string()
            } else if PATH_SECRET_SEG_RE.is_match(seg) {
                MASK.to_string()
            } else {
                redact_str(seg)
            }
        })
        .collect::<Vec<_>>()
        .join("/");

    match query {
        Some(q) => {
            let with_q = format!("?{q}");
            let redacted_q = redact_str(&with_q);
            format!("{redacted_path}{redacted_q}")
        }
        None => redacted_path,
    }
}

/// Маскирует секрет для ответов API: `"********"` при длине <= 4, иначе `"********" + последние 4 символа`.
pub fn mask_secret(value: &str) -> String {
    let chars: Vec<char> = value.chars().collect();
    if chars.len() <= 4 {
        "********".to_string()
    } else {
        let tail: String = chars[chars.len() - 4..].iter().collect();
        format!("********{tail}")
    }
}

/// Маскирует URL прокси провайдера: скрывает пароль (и чувствительный username).
pub fn mask_proxy_url(raw: &str) -> String {
    let Ok(parsed) = Url::parse(raw) else {
        return MASK.to_string();
    };
    let scheme = parsed.scheme();
    let host = parsed.host_str().unwrap_or("");
    let port_suffix = parsed.port().map(|p| format!(":{p}")).unwrap_or_default();
    let user = parsed.username();
    let pass = parsed.password();

    if user.is_empty() && pass.is_none() {
        return format!("{scheme}://{host}{port_suffix}");
    }
    if pass.is_some() && !user.is_empty() && !is_sensitive_value(user) {
        format!("{scheme}://{user}:********@{host}{port_suffix}")
    } else {
        format!("{scheme}://********@{host}{port_suffix}")
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn sensitive_keys_and_token_counters() {
        assert!(is_sensitive_key("api_key"));
        assert!(is_sensitive_key("Authorization"));
        assert!(is_sensitive_key("password"));
        assert!(is_sensitive_key("client_secret"));
        assert!(!is_sensitive_key("input_tokens"));
        assert!(!is_sensitive_key("total_tokens"));
        assert!(!is_sensitive_key("spent_tokens"));
    }

    #[test]
    fn redacts_tokens_urls_and_paths() {
        assert_eq!(
            redact_str("Authorization: Bearer abcdefgh123456"),
            "Authorization: [REDACTED]"
        );
        assert_eq!(
            redact_str("key sk-proj-1234567890abcdefghij"),
            "key [REDACTED]"
        );
        assert_eq!(
            redact_str("pat ber_pat_1234567890abcdefghij"),
            "pat [REDACTED]"
        );
        assert_eq!(
            redact_str("postgresql://berry:supersecret@localhost:5433/berry"),
            "postgresql://[REDACTED]@localhost:5433/berry"
        );
        assert_eq!(
            redact_str("https://my-secret-token@github.com/org/repo.git"),
            "https://[REDACTED]@github.com/org/repo.git"
        );
        assert_eq!(
            redact_str("https://:onlypassword@git.internal/repo.git"),
            "https://[REDACTED]@git.internal/repo.git"
        );
        assert_eq!(
            redact_str("https://example.com/users/alice@example.com"),
            "https://example.com/users/alice@example.com"
        );
        assert_eq!(
            redact_str("https://example.com?email=alice@example.com"),
            "https://example.com?email=alice@example.com"
        );
        assert!(is_sensitive_value("https://onlytoken@git.example.com/a/b"));
        assert!(is_sensitive_value("https://:onlypass@git.example.com/a/b"));
        let uuid = Uuid::new_v4();
        let p = "/api/auth/invites/superlonginvitetoken1234567890?token=xyz";
        assert_eq!(
            redact_path(p),
            "/api/auth/invites/[REDACTED]?token=[REDACTED]"
        );
        let p2 = format!("/api/tasks/{uuid}");
        assert_eq!(redact_path(&p2), p2);
    }

    #[test]
    fn redacts_json_and_masks_secrets() {
        let v = json!({
            "api_key": "sk-12345678901234567890",
            "input_tokens": 42,
            "nested": { "msg": "Bearer secretvalue123456" }
        });
        let r = redact_value(&v);
        assert_eq!(r["api_key"], MASK);
        assert_eq!(r["input_tokens"], 42);
        assert_eq!(r["nested"]["msg"], MASK);
        assert_eq!(mask_secret("1234"), "********");
        assert_eq!(mask_secret("sk-abcdef1234"), "********1234");
        assert_eq!(
            mask_proxy_url("socks5://alice:secret@proxy.example.com:1080"),
            "socks5://alice:********@proxy.example.com:1080"
        );
    }
}
