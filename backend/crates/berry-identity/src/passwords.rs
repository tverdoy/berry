//! Хеширование паролей Argon2id (`time_cost=3, memory_cost=65536, parallelism=4, output_len=32`),
//! проверка стойкости пароля, выравнивание времени ответа и валидация имени пользователя.

use std::sync::OnceLock;

use argon2::password_hash::SaltString;
use argon2::{
    Algorithm, Argon2, Params, PasswordHash, PasswordHasher as _, PasswordVerifier as _, Version,
};
use berry_core::{AppError, Result};
use rand::RngCore as _;
use rand::rngs::OsRng;
use regex::Regex;

/// Минимально допустимая длина пароля (в символах Unicode).
pub const MIN_PASSWORD_LENGTH: usize = 12;

/// Максимально допустимая длина пароля (в символах Unicode).
pub const MAX_PASSWORD_LENGTH: usize = 256;

/// Параметр итераций Argon2id (совместим с Python `argon2-cffi`).
pub const ARGON2_TIME_COST: u32 = 3;

/// Параметр памяти Argon2id в КиБ (64 МиБ, совместим с Python `argon2-cffi`).
pub const ARGON2_MEMORY_COST_KIB: u32 = 65_536;

/// Параметр параллелизма Argon2id (совместим с Python `argon2-cffi`).
pub const ARGON2_PARALLELISM: u32 = 4;

/// Длина выходного хеша Argon2id в байтах.
pub const ARGON2_OUTPUT_LEN: usize = 32;

/// Длина криптостойкой соли в байтах.
pub const ARGON2_SALT_LEN: usize = 16;

/// Регулярное выражение допустимого имени пользователя (3..=64 символа, нижний регистр).
pub const USERNAME_REGEX_PATTERN: &str = r"^[a-z0-9][a-z0-9_.-]{2,63}$";

// Резервный валидный PHC-хеш Argon2id на невозможный случай ошибки при ленивой инициализации.
const FALLBACK_DUMMY_HASH: &str = "$argon2id$v=19$m=65536,t=3,p=4$AAAAAAAAAAAAAAAAAAAAAA$AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA";

static USERNAME_REGEX: OnceLock<Regex> = OnceLock::new();
static TIMING_EQUALIZER_HASH: OnceLock<String> = OnceLock::new();

fn username_regex() -> &'static Regex {
    USERNAME_REGEX.get_or_init(|| {
        Regex::new(USERNAME_REGEX_PATTERN).expect("статический regex username корректен")
    })
}

fn build_argon2_params() -> Result<Params> {
    Params::new(
        ARGON2_MEMORY_COST_KIB,
        ARGON2_TIME_COST,
        ARGON2_PARALLELISM,
        Some(ARGON2_OUTPUT_LEN),
    )
    .map_err(|_| AppError::internal("Некорректные параметры Argon2id"))
}

fn build_argon2<'a>() -> Result<Argon2<'a>> {
    let params = build_argon2_params()?;
    Ok(Argon2::new(Algorithm::Argon2id, Version::V0x13, params))
}

fn timing_equalizer_hash() -> &'static str {
    TIMING_EQUALIZER_HASH.get_or_init(|| {
        hash_password_sync("berry-timing-equalizer")
            .unwrap_or_else(|_| FALLBACK_DUMMY_HASH.to_string())
    })
}

/// Нормализует имя пользователя: обрезает пробелы и приводит к нижнему регистру.
pub fn normalize_username(raw: &str) -> String {
    raw.trim().to_lowercase()
}

/// Нормализует и проверяет имя пользователя по формату `^[a-z0-9][a-z0-9_.-]{2,63}$`.
pub fn validate_username(raw: &str) -> Result<String> {
    let normalized = normalize_username(raw);
    if !username_regex().is_match(&normalized) {
        return Err(AppError::validation(
            "Имя пользователя: 3–64 символа, латиница, цифры, точка, дефис и подчёркивание",
        ));
    }
    Ok(normalized)
}

/// Проверяет минимальную политику пароля: длина от `12` до `256` символов.
pub fn validate_password_strength(password: &str) -> Result<()> {
    let len = password.chars().count();
    if len < MIN_PASSWORD_LENGTH {
        return Err(AppError::validation(format!(
            "Пароль должен содержать не менее {MIN_PASSWORD_LENGTH} символов"
        )));
    }
    if len > MAX_PASSWORD_LENGTH {
        return Err(AppError::validation(format!(
            "Пароль должен содержать не более {MAX_PASSWORD_LENGTH} символов"
        )));
    }
    Ok(())
}

/// Синхронно хеширует пароль алгоритмом Argon2id с 16-байтной случайной солью в PHC-формате.
///
/// Для асинхронного кода используйте [`hash_password`], выполняющую CPU-нагрузку в `spawn_blocking`.
pub fn hash_password_sync(password: &str) -> Result<String> {
    let hasher = build_argon2()?;
    let mut salt_bytes = [0u8; ARGON2_SALT_LEN];
    OsRng.fill_bytes(&mut salt_bytes);
    let salt = SaltString::encode_b64(&salt_bytes)
        .map_err(|_| AppError::internal("Не удалось закодировать соль пароля"))?;
    let hash = hasher
        .hash_password(password.as_bytes(), &salt)
        .map_err(|_| AppError::internal("Не удалось выполнить хеширование пароля"))?;
    Ok(hash.to_string())
}

/// Синхронно проверяет пароль против PHC-хеша Argon2 (совместим с Python `argon2-cffi`).
///
/// Любая ошибка парсинга или несовпадения безопасно трактуется как `false`.
pub fn verify_password_sync(password_hash: &str, password: &str) -> bool {
    let Ok(parsed) = PasswordHash::new(password_hash) else {
        return false;
    };
    Argon2::default()
        .verify_password(password.as_bytes(), &parsed)
        .is_ok()
}

/// Проверяет, требует ли сохранённый PHC-хеш перехеширования текущими параметрами Argon2id.
pub fn needs_rehash(password_hash: &str) -> bool {
    let Ok(parsed) = PasswordHash::new(password_hash) else {
        return true;
    };
    if parsed.algorithm.as_str() != Algorithm::Argon2id.as_str() {
        return true;
    }
    if parsed.version != Some(Version::V0x13.into()) {
        return true;
    }
    let Ok(params) = Params::try_from(&parsed) else {
        return true;
    };
    if params.m_cost() != ARGON2_MEMORY_COST_KIB
        || params.t_cost() != ARGON2_TIME_COST
        || params.p_cost() != ARGON2_PARALLELISM
    {
        return true;
    }
    match parsed.hash {
        Some(output) => output.len() != ARGON2_OUTPUT_LEN,
        None => true,
    }
}

/// Асинхронно хеширует пароль Argon2id в пуле блокирующих потоков (`tokio::task::spawn_blocking`).
pub async fn hash_password(password: &str) -> Result<String> {
    let owned = password.to_owned();
    tokio::task::spawn_blocking(move || hash_password_sync(&owned))
        .await
        .map_err(|_| AppError::internal("Сбой фоновой задачи хеширования пароля"))?
}

/// Асинхронно проверяет пароль против PHC-хеша в `tokio::task::spawn_blocking`.
pub async fn verify_password(password_hash: &str, password: &str) -> Result<bool> {
    let hash_owned = password_hash.to_owned();
    let pass_owned = password.to_owned();
    tokio::task::spawn_blocking(move || verify_password_sync(&hash_owned, &pass_owned))
        .await
        .map_err(|_| AppError::internal("Сбой фоновой задачи проверки пароля"))
}

/// Проверяет пароль с выравниванием времени ответа для несуществующих/неактивных аккаунтов.
///
/// Если `password_hash` равен `None`, выполняется полноценная проверка Argon2id против
/// фиктивного хеша и всегда возвращается `Ok(false)` — время ответа не выдаёт существование аккаунта.
pub async fn verify_password_or_dummy(password_hash: Option<&str>, password: &str) -> Result<bool> {
    let pass_owned = password.to_owned();
    match password_hash {
        Some(real_hash) => {
            let hash_owned = real_hash.to_owned();
            tokio::task::spawn_blocking(move || verify_password_sync(&hash_owned, &pass_owned))
                .await
                .map_err(|_| AppError::internal("Сбой фоновой задачи проверки пароля"))
        }
        None => tokio::task::spawn_blocking(move || {
            let _ = verify_password_sync(timing_equalizer_hash(), &pass_owned);
            false
        })
        .await
        .map_err(|_| AppError::internal("Сбой фоновой задачи проверки пароля")),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const SAMPLE_PASSWORD: &str = "correct-horse-battery";

    #[test]
    fn hash_is_argon2id_phc_compatible_with_python_argon2_cffi() {
        let first = hash_password_sync(SAMPLE_PASSWORD).expect("hash 1");
        let second = hash_password_sync(SAMPLE_PASSWORD).expect("hash 2");

        // Точный формат Python argon2-cffi: $argon2id$v=19$m=65536,t=3,p=4$<salt>$<hash>
        assert!(first.starts_with("$argon2id$v=19$m=65536,t=3,p=4$"));
        assert!(!first.contains(SAMPLE_PASSWORD));
        assert_ne!(first, second);

        let parts: Vec<&str> = first.split('$').collect();
        // ["", "argon2id", "v=19", "m=65536,t=3,p=4", "<22-char salt>", "<43-char hash>"]
        assert_eq!(parts.len(), 6);
        assert_eq!(parts[4].len(), 22); // 16 байт в base64 без padding
        assert_eq!(parts[5].len(), 43); // 32 байта в base64 без padding

        assert!(verify_password_sync(&first, SAMPLE_PASSWORD));
        assert!(!verify_password_sync(&first, "wrong-password-value"));
        assert!(!verify_password_sync("not-a-valid-hash", SAMPLE_PASSWORD));
        assert!(!needs_rehash(&first));
        assert!(needs_rehash("broken-hash"));
    }

    #[test]
    fn verifies_python_argon2_cffi_vector() {
        // Реальный PHC-хеш, сгенерированный Python `argon2-cffi`
        // `PasswordHasher(time_cost=3, memory_cost=65536, parallelism=4, hash_len=32, salt_len=16, type=Type.ID)`
        // для пароля `correct-horse-battery`.
        const PYTHON_ARGON2_CFFI_HASH: &str = "$argon2id$v=19$m=65536,t=3,p=4$9vBeY7tJ7mpidsAjCo4KeA$zon5mb3VEXJm3GjnIWXJv/w96NVsnfniTNz9jgowGrY";

        assert!(verify_password_sync(
            PYTHON_ARGON2_CFFI_HASH,
            SAMPLE_PASSWORD
        ));
        assert!(!verify_password_sync(
            PYTHON_ARGON2_CFFI_HASH,
            "wrong-password-value"
        ));
        assert!(!needs_rehash(PYTHON_ARGON2_CFFI_HASH));

        // Проверяем, что хеш с устаревшими параметрами помечается как требующий перехеширования,
        // но при этом продолжает успешно верифицироваться.
        let salt = SaltString::encode_b64(b"berry-salt-12345").expect("salt");
        let legacy_params = Params::new(16_384, 2, 1, Some(32)).expect("legacy params");
        let legacy_hasher = Argon2::new(Algorithm::Argon2id, Version::V0x13, legacy_params);
        let legacy_phc = legacy_hasher
            .hash_password(SAMPLE_PASSWORD.as_bytes(), &salt)
            .expect("legacy hash")
            .to_string();
        assert!(verify_password_sync(&legacy_phc, SAMPLE_PASSWORD));
        assert!(needs_rehash(&legacy_phc));
    }

    #[tokio::test]
    async fn async_hash_verify_and_timing_dummy_work() {
        let hashed = hash_password(SAMPLE_PASSWORD).await.expect("async hash");
        assert!(
            verify_password(&hashed, SAMPLE_PASSWORD)
                .await
                .expect("async verify")
        );
        assert!(
            !verify_password(&hashed, "wrong-password-123")
                .await
                .expect("async verify wrong")
        );
        assert!(
            verify_password_or_dummy(Some(&hashed), SAMPLE_PASSWORD)
                .await
                .expect("verify real")
        );
        // Даже передача строки-эквалайзера для отсутствующего пользователя всегда возвращает false.
        assert!(
            !verify_password_or_dummy(None, "berry-timing-equalizer")
                .await
                .expect("verify dummy")
        );
    }

    #[test]
    fn password_strength_bounds() {
        assert!(validate_password_strength("short").is_err());
        assert!(validate_password_strength(&"a".repeat(MIN_PASSWORD_LENGTH - 1)).is_err());
        assert!(validate_password_strength(&"a".repeat(MIN_PASSWORD_LENGTH)).is_ok());
        assert!(validate_password_strength(&"a".repeat(MAX_PASSWORD_LENGTH)).is_ok());
        assert!(validate_password_strength(&"a".repeat(MAX_PASSWORD_LENGTH + 1)).is_err());
    }

    #[test]
    fn username_validation_and_normalization() {
        assert_eq!(
            validate_username("  Alice_01.dev-1 ").expect("valid"),
            "alice_01.dev-1"
        );
        assert_eq!(validate_username("abc").expect("min 3 chars"), "abc");
        assert_eq!(
            validate_username(&"a".repeat(64))
                .expect("max 64 chars")
                .len(),
            64
        );
        assert!(validate_username("ab").is_err());
        assert!(validate_username(&"a".repeat(65)).is_err());
        assert!(validate_username("-leading-dash").is_err());
        assert!(validate_username("_leading_underscore").is_err());
        assert!(validate_username(".leading.dot").is_err());
        assert!(validate_username("bad space").is_err());
        assert!(validate_username("кириллица").is_err());
    }
}
