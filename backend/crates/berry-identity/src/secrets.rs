//! Криптостойкая генерация и хеширование секретных токенов (сессии, приглашения, PAT).

use base64::Engine as _;
use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use rand::RngCore as _;
use rand::rngs::OsRng;
use sha2::{Digest as _, Sha256};
use subtle::ConstantTimeEq as _;

/// Размер случайного секрета в байтах (256 бит энтропии).
pub const TOKEN_BYTES: usize = 32;

/// Префикс Personal Access Token (`ber_pat_...`).
pub const PAT_PREFIX: &str = "ber_pat_";

/// Генерирует криптостойкий токен: `prefix` + 32 случайных байта в `URL_SAFE_NO_PAD`.
///
/// В БД сохраняется только результат [`hash_token`], сырой токен показывается клиенту один раз.
pub fn generate_token(prefix: &str) -> String {
    let mut bytes = [0u8; TOKEN_BYTES];
    OsRng.fill_bytes(&mut bytes);
    let encoded = URL_SAFE_NO_PAD.encode(bytes);
    let mut out = String::with_capacity(prefix.len() + encoded.len());
    out.push_str(prefix);
    out.push_str(&encoded);
    out
}

/// Вычисляет 64-символьный SHA-256 hex-хеш (в нижнем регистре) для хранения токена в БД.
pub fn hash_token(raw: &str) -> String {
    let digest = Sha256::digest(raw.as_bytes());
    hex::encode(digest)
}

/// Сравнивает две строки за постоянное время (защита от timing-атак для CSRF и секретов).
pub fn constant_time_eq(left: &str, right: &str) -> bool {
    bool::from(left.as_bytes().ct_eq(right.as_bytes()))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn generate_token_has_entropy_prefix_and_url_safe_charset() {
        let plain = generate_token("");
        let pat = generate_token(PAT_PREFIX);
        let pat2 = generate_token(PAT_PREFIX);

        // 32 байта в base64url без padding дают ровно 43 символа.
        assert_eq!(plain.len(), 43);
        assert!(pat.starts_with(PAT_PREFIX));
        assert_eq!(pat.len(), PAT_PREFIX.len() + 43);
        assert_ne!(pat, pat2);
        assert!(
            pat.bytes()
                .all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_')
        );
    }

    #[test]
    fn hash_token_is_lowercase_64_hex_matching_sha256_vector() {
        // Известный вектор SHA-256("") и SHA-256("ber_pat_test").
        let empty_hash = hash_token("");
        assert_eq!(
            empty_hash,
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        );
        let pat_hash = hash_token("ber_pat_test");
        assert_eq!(pat_hash.len(), 64);
        assert!(
            pat_hash
                .bytes()
                .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
        );
        assert_eq!(pat_hash, hash_token("ber_pat_test"));
        assert_ne!(pat_hash, hash_token("ber_pat_other"));
    }

    #[test]
    fn constant_time_eq_compares_exact_bytes() {
        assert!(constant_time_eq("csrf-abc-123", "csrf-abc-123"));
        assert!(!constant_time_eq("csrf-abc-123", "csrf-abc-124"));
        assert!(!constant_time_eq("short", "longer-string"));
        assert!(constant_time_eq("", ""));
    }
}
